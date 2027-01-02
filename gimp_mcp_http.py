"""The MCP server that runs inside the GIMP plug-in: MCP over Streamable HTTP.

Only the standard library is used. GIMP runs plug-ins with its own bundled Python, where
the official MCP SDK isn't installed, and its compiled dependencies may not load at all
(on macOS, GIMP's Python is signed with library validation on).

Two generations of the protocol are served on the same URL:
- 2026-07-28 ("modern"): every POST stands alone, with its protocol version in
  params._meta and in the headers. There is no handshake and no session.
- 2025-11-25 and older ("legacy"): clients open with an initialize request.

tests/test_mcp_http.py checks both against the official SDK's client.
"""
import base64
import binascii
import json
import math
import queue
import selectors
import socket
import threading
import time
import traceback
import typing
import uuid
from http.server import BaseHTTPRequestHandler
from inspect import Parameter, cleandoc, signature
from types import UnionType
from urllib.parse import urlsplit

MCP_PATH = "/mcp"
MODERN_VERSION = "2026-07-28"
LEGACY_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

# Keys in a modern request's params._meta, and in a modern result's _meta
VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
REQUEST_CANCELLED = -32000
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

MAX_BODY_BYTES = 16 * 1024 * 1024
CONNECTION_TIMEOUT = 300  # seconds to wait for a client to send or to read
# A call that takes longer than STREAM_AFTER is answered as an event stream, with a sign of
# life every PING_INTERVAL. Clients give up on a silent server: Claude Code allows
# 60 seconds until the response starts, then 5 minutes without progress.
STREAM_AFTER = 10
PING_INTERVAL = 15
DISCONNECT_POLL = 0.25  # seconds between checks that a waiting client is still there

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


# ─────────────────────────────────────────────────────────────────────────────
# Tools
# ─────────────────────────────────────────────────────────────────────────────

class Image:
    """A tool result sent to the client as an image."""

    def __init__(self, data, format="png"):
        self.data = data
        self.format = format


class ArgumentsError(ValueError):
    """The arguments of a tool call don't fit the tool's parameters."""


def _to_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().lower()
        if word in ("true", "t", "yes", "y", "on", "1"):
            return True
        if word in ("false", "f", "no", "n", "off", "0"):
            return False
    raise ValueError("must be true or false")


def _to_float(value):
    if isinstance(value, (bool, int, float, str)):
        try:
            return float(value)
        except (ValueError, OverflowError):
            pass
    raise ValueError("must be a number")


def _to_int(value):
    if isinstance(value, int):
        return int(value)  # a bool becomes 0 or 1
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    try:
        number = _to_float(value)
    except ValueError:
        number = math.nan
    if not number.is_integer():
        raise ValueError("must be a whole number")
    return int(number)


def _instance_of(kind, description):
    def convert(value):
        if not isinstance(value, kind):
            raise ValueError(f"must be {description}")
        return value
    return convert


# Parameter type -> (JSON schema, function that converts an argument or raises ValueError).
# Conversions are lenient, since models send numbers as strings and the like.
_PARAMETER_TYPES = {
    bool: ({"type": "boolean"}, _to_bool),
    int: ({"type": "integer"}, _to_int),
    float: ({"type": "number"}, _to_float),
    str: ({"type": "string"}, _instance_of(str, "a string")),
    list: ({"type": "array", "items": {}}, _instance_of(list, "a list")),
    dict: ({"type": "object", "additionalProperties": True}, _instance_of(dict, "an object")),
}


class _Parameter:
    """One tool parameter: its JSON schema, and how to read an argument for it."""

    def __init__(self, name, annotation, default):
        self.name = name
        self.required = default is Parameter.empty
        self.default = default
        members = [annotation]
        if typing.get_origin(annotation) in (typing.Union, UnionType):
            members = list(typing.get_args(annotation))
        self.optional = type(None) in members
        members = [m for m in members if m is not type(None)]
        if len(members) != 1:
            raise TypeError(f"Parameter {name!r} has an unsupported type: {annotation}")
        self.kind = typing.get_origin(members[0]) or members[0]
        if self.kind is typing.Literal:
            choices = typing.get_args(members[0])
            schema = {"enum": list(choices), "type": "string"}

            def convert(value):
                if value not in choices:
                    raise ValueError(f"must be one of {', '.join(map(repr, choices))}")
                return value
            self._convert = convert
        elif self.kind in _PARAMETER_TYPES:
            schema, self._convert = _PARAMETER_TYPES[self.kind]
        else:
            raise TypeError(f"Parameter {name!r} has an unsupported type: {annotation}")
        self.schema = {"anyOf": [schema, {"type": "null"}]} if self.optional else dict(schema)
        if not self.required:
            self.schema["default"] = default

    def read(self, value):
        """The argument converted to the parameter's type. Raises ValueError if it doesn't fit."""
        if isinstance(value, str) and self.kind in (list, dict):
            # Some clients send lists and objects as JSON text.
            try:
                value = json.loads(value)
            except ValueError:
                pass
        if self.optional and (value is None or value == "null"):
            return None
        return self._convert(value)


class Tool:
    """A function offered as an MCP tool, described by its docstring and type hints."""

    def __init__(self, fn, name=None):
        self.fn = fn
        self.name = name or fn.__name__
        hints = typing.get_type_hints(fn)
        self.parameters = [_Parameter(p.name, hints[p.name], p.default)
                           for p in signature(fn).parameters.values()]
        self.returns_text = hints.get("return") is str

    def definition(self):
        """The tool's entry in a tools/list result."""
        schema = {"type": "object", "properties": {p.name: p.schema for p in self.parameters}}
        required = [p.name for p in self.parameters if p.required]
        if required:
            schema["required"] = required
        entry = {"name": self.name, "description": cleandoc(self.fn.__doc__ or ""),
                 "inputSchema": schema}
        if self.returns_text:
            entry["outputSchema"] = {"type": "object", "required": ["result"],
                                     "properties": {"result": {"type": "string"}}}
        return entry

    def read_arguments(self, arguments):
        """Convert a call's arguments. Unknown ones are ignored; missing or bad ones raise."""
        values, problems = {}, []
        for parameter in self.parameters:
            if parameter.name not in arguments:
                if parameter.required:
                    problems.append(f"{parameter.name} is required")
                continue
            value = arguments[parameter.name]
            try:
                values[parameter.name] = parameter.read(value)
            except ValueError as e:
                problems.append(f"{parameter.name} {e}, got {json.dumps(value)[:100]}")
        if problems:
            raise ArgumentsError(f"Invalid arguments: {'; '.join(problems)}")
        return values


class ToolRegistry:
    """The tools and prompts an McpServer offers, in the order they were registered."""

    def __init__(self):
        self.tools = {}
        self.prompts = {}

    def tool(self, name=None):
        """Decorator that offers a function as a tool. The function itself is unchanged."""
        def decorate(fn):
            tool = Tool(fn, name)
            self.tools[tool.name] = tool
            return fn
        return decorate

    def prompt(self, description):
        """Decorator that offers a function returning text as a prompt without arguments."""
        def decorate(fn):
            self.prompts[fn.__name__] = (description, fn)
            return fn
        return decorate

    def call(self, name, arguments):
        """Run a tool and return its tools/call result. Failures are results too, not exceptions."""
        tool = self.tools.get(name)
        if tool is None:
            return _error_result(f"Unknown tool: {name}")
        try:
            return _tool_result(tool, tool.fn(**tool.read_arguments(arguments)))
        # BaseException: code run by call_api can raise SystemExit, which would end the thread
        # that runs every tool call.
        except BaseException as e:
            return _error_result(f"Error executing tool {name}: {e}")


def _text(text):
    return {"type": "text", "text": text}


def _error_result(message):
    return {"content": [_text(message)], "isError": True}


def _tool_result(tool, value):
    if isinstance(value, Image):
        content = {"type": "image", "mimeType": f"image/{value.format}",
                   "data": base64.b64encode(value.data).decode("ascii")}
        return {"content": [content], "isError": False}
    if tool.returns_text:
        return {"content": [_text(value)], "structuredContent": {"result": value},
                "isError": False}
    return {"content": [_text(_dumps(value))], "isError": False}


def _dumps(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


# ─────────────────────────────────────────────────────────────────────────────
# Protocol
# ─────────────────────────────────────────────────────────────────────────────

class RpcError(Exception):
    """A request that gets a JSON-RPC error. status is the HTTP status for modern clients."""

    def __init__(self, code, message, data=None, status=200):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data
        self.status = status


def _error_reply(request_id, error):
    body = {"code": error.code, "message": error.message}
    if error.data is not None:
        body["data"] = error.data
    return {"jsonrpc": "2.0", "id": request_id, "error": body}


def _result_reply(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _meta(params):
    meta = params.get("_meta")
    return meta if isinstance(meta, dict) else {}


def is_modern(message):
    """True if a message carries its own protocol version, as 2026-07-28 requires."""
    return VERSION_KEY in _meta(message.get("params") or {})


def is_request_id(value):
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def check_message(message):
    """Raise RpcError unless message is one JSON-RPC request, notification or response."""
    valid = isinstance(message, dict) and message.get("jsonrpc") == "2.0"
    if valid and "method" in message:
        valid = (isinstance(message["method"], str) and is_request_id(message.get("id", 0))
                 and isinstance(message.get("params", {}), dict))
    elif valid:
        valid = "result" in message or "error" in message
    if not valid:
        raise RpcError(INVALID_REQUEST, "Body must be a single JSON-RPC message", status=400)


class _ToolCall:
    """A tool call that waits for its turn, runs, and hands over its result."""

    def __init__(self, run, client_left=None):
        self._run = run
        self._client_left = client_left
        self._lock = threading.Lock()
        self._state = "queued"  # -> "running" -> "done"; "cancelled" from either of the first two
        self._ended = threading.Event()
        self.result = None

    @property
    def cancelled(self):
        return self._state == "cancelled"

    def execute(self):
        """Run the call, unless it was cancelled or its client left while it waited."""
        with self._lock:
            if self._state != "queued":
                return
            # The thread that waits for the result only looks every DISCONNECT_POLL seconds.
            if self._client_left is not None and self._client_left():
                self._state = "cancelled"
                self._ended.set()
                return
            self._state = "running"
        result = self._run()
        with self._lock:
            if self._state == "running":
                self.result = result
                self._state = "done"
        self._ended.set()

    def cancel(self):
        """A call that hasn't started never runs. A running one finishes, but its result is dropped."""
        with self._lock:
            if self._state != "done":
                self._state = "cancelled"
        self._ended.set()

    def wait(self, timeout=None):
        """Wait until the call is done or cancelled. False if it still isn't after timeout."""
        return self._ended.wait(timeout)


class McpServer:
    """Answers MCP requests with the tools and prompts of a ToolRegistry.

    Tool calls run one at a time on one worker thread, in the order they arrive, since GIMP
    can only do one thing at a time. Everything else is answered at once.

    Each call holds call_lock while it runs. A call that waits for the lock hasn't started, so it
    can still be cancelled.
    """

    def __init__(self, registry, name, version, instructions, call_lock=None):
        self.registry = registry
        self.info = {"name": name, "version": version}
        self.instructions = instructions
        self._queue = queue.SimpleQueue()
        self._call_lock = call_lock or threading.Lock()
        self._worker = None
        self._lock = threading.Lock()
        # Legacy calls in progress by (session id, request id), for notifications/cancelled
        self._legacy_calls = {}

    def answer(self, message):
        """Answer one message directly, without HTTP. Returns the reply, None for a notification."""
        try:
            check_message(message)
            if "method" not in message or "id" not in message:
                return None
            params = message.get("params") or {}
            if message["method"] == "tools/call":
                call = self.start_call(params)
                call.wait()
                result = call.result
            else:
                result = self.result_for(message["method"], params, is_modern(message))
            return _result_reply(message["id"], self.finish(result, is_modern(message)))
        except RpcError as e:
            request_id = message.get("id") if isinstance(message, dict) else None
            return _error_reply(request_id, e)

    def result_for(self, method, params, modern):
        """The result of any request but tools/call."""
        listing = {"ttlMs": 0, "cacheScope": "private"} if modern else {}
        if method == "tools/list":
            return {"tools": [t.definition() for t in self.registry.tools.values()], **listing}
        if method == "prompts/list":
            return {"prompts": [{"name": name, "description": description, "arguments": []}
                                for name, (description, _) in self.registry.prompts.items()],
                    **listing}
        if method == "prompts/get":
            name = params.get("name")
            if not isinstance(name, str) or name not in self.registry.prompts:
                raise RpcError(INVALID_PARAMS, f"Unknown prompt: {name}")
            description, fn = self.registry.prompts[name]
            return {"description": description,
                    "messages": [{"role": "user", "content": _text(fn())}]}
        server = {"capabilities": {"tools": {"listChanged": False},
                                   "prompts": {"listChanged": False}},
                  "instructions": self.instructions}
        if modern and method == "server/discover":
            return {"supportedVersions": [MODERN_VERSION], **server, **listing}
        if not modern and method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[-1]
            return {"protocolVersion": version, "serverInfo": self.info, **server}
        if not modern and method == "ping":
            return {}
        raise RpcError(METHOD_NOT_FOUND, "Method not found", method, status=404)

    def finish(self, result, modern):
        """Add what every modern result carries."""
        if not modern:
            return result
        return {**result, "resultType": "complete", "_meta": {SERVER_INFO_KEY: self.info}}

    def start_call(self, params, client_left=None):
        """Queue a tools/call request and return its _ToolCall.

        client_left() is asked, on the worker thread, right before the call would start.
        """
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or not isinstance(arguments, (dict, type(None))):
            raise RpcError(INVALID_PARAMS, "Invalid request parameters")
        call = _ToolCall(lambda: self.registry.call(name, arguments or {}), client_left)
        with self._lock:
            if self._worker is None:
                # Daemon, so the process can exit while GIMP is still working on a command.
                self._worker = threading.Thread(target=self._run_calls, name="mcp-tool-calls",
                                                daemon=True)
                self._worker.start()
            self._queue.put(call)
        return call

    def _run_calls(self):
        while True:
            call = self._queue.get()
            with self._call_lock:
                call.execute()

    def track_legacy_call(self, key, call):
        with self._lock:
            self._legacy_calls[key] = call

    def forget_legacy_call(self, key, call):
        with self._lock:
            if self._legacy_calls.get(key) is call:
                del self._legacy_calls[key]

    def cancel_legacy_call(self, key):
        with self._lock:
            call = self._legacy_calls.get(key)
        if call is not None:
            call.cancel()

    def serve_connection(self, connection, address):
        """Serve the HTTP requests of one client connection until it closes, then close it."""
        try:
            _HttpHandler(connection, address, self)
        except OSError as e:
            print(f"[MCP] HTTP connection error: {e}")
        finally:
            connection.close()


# ─────────────────────────────────────────────────────────────────────────────
# HTTP
# ─────────────────────────────────────────────────────────────────────────────

class _HttpError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _is_loopback(netloc):
    """True if a "host" or "host:port" names this machine."""
    try:
        parts = urlsplit(f"//{netloc}")
        return parts.hostname in LOOPBACK_HOSTS and (parts.port or 1) > 0
    except ValueError:
        return False


def encode_header(value):
    """A value as the Mcp-Name header carries it: base64 when it isn't plain ASCII."""
    if value.isascii() and value.isprintable() and value == value.strip() \
            and not value.startswith("=?base64?"):
        return value
    return f"=?base64?{base64.b64encode(value.encode('utf-8')).decode('ascii')}?="


def _decode_header(value):
    if value is None or not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    try:
        return base64.b64decode(value[len("=?base64?"):-len("?=")], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None


class _HttpHandler(BaseHTTPRequestHandler):
    """Serves one connection. self.server is the McpServer."""

    protocol_version = "HTTP/1.1"  # keeps the connection open between requests
    timeout = CONNECTION_TIMEOUT
    disable_nagle_algorithm = True

    def version_string(self):
        return self.server.info["name"]

    def log_message(self, format, *args):
        pass  # one line per request would drown GIMP's own output

    def send_error(self, code, message=None, explain=None):
        """Called by the base class for requests it can't parse."""
        self.close_connection = True
        self._send(code, (message or "Bad request").encode("utf-8", "replace"), "text/plain")

    def _send(self, status, body=b"", content_type="application/json", headers=()):
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, reply, status=200, headers=()):
        self._send(status, _dumps(reply).encode("utf-8"), headers=headers)

    def _refuse_method(self):
        # A body, if any, isn't read, so what follows on the connection can't be trusted.
        self.close_connection = True
        try:
            self._check_sender()
        except _HttpError as e:
            self._send(e.status, str(e).encode(), "text/plain")
            return
        self._send(405, f"This is the GIMP MCP server. MCP clients POST to {MCP_PATH}.".encode(),
                   "text/plain", [("Allow", "POST")])

    do_GET = do_HEAD = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _refuse_method

    def do_POST(self):
        message = None
        try:
            body = self._read_body()
            self._check_sender()
            message = self._parse(body)
            self._handle(message)
        except _HttpError as e:
            self._send(e.status, str(e).encode("utf-8"), "text/plain")
        except RpcError as e:
            request_id = message.get("id") if isinstance(message, dict) else None
            self._send_json(_error_reply(request_id, e), e.status)
        except OSError:
            raise  # the connection is gone or timed out
        except Exception as e:
            traceback.print_exc()
            error = RpcError(INTERNAL_ERROR, f"Internal error: {e}")
            self._send_json(_error_reply(message.get("id") if message else None, error), 500)

    def _read_body(self):
        length = self.headers.get("Content-Length")
        problem = None
        if length is None:
            problem = _HttpError(411, "A Content-Length header is required")
        elif not (length.isascii() and length.isdigit()):
            problem = _HttpError(400, "Invalid Content-Length header")
        elif int(length) > MAX_BODY_BYTES:
            problem = _HttpError(413, f"The request is larger than {MAX_BODY_BYTES} bytes")
        if problem:
            self.close_connection = True  # the unread body would be taken for the next request
            raise problem
        body = self.rfile.read(int(length))
        if len(body) < int(length):
            raise ConnectionError("the client closed the connection halfway through a request")
        return body

    def _check_sender(self):
        """Refuse requests that web pages could send. call_api runs any code it is given.

        A page can make the browser POST to this port, directly (the browser then adds the
        page's Origin) or through a host name it points at 127.0.0.1 (which shows in Host).
        """
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or not _is_loopback(hosts[0]):
            raise _HttpError(421, "Invalid Host header: only localhost is served")
        for origin in self.headers.get_all("Origin", []):
            scheme, _, netloc = origin.partition("://")
            if scheme not in ("http", "https") or not _is_loopback(netloc):
                raise _HttpError(403, "Invalid Origin header: requests from websites are refused")

    def _parse(self, body):
        if self.path.split("?", 1)[0].rstrip("/") != MCP_PATH:
            raise _HttpError(404, f"Not found. The MCP endpoint is {MCP_PATH}")
        if self.headers.get_content_type() != "application/json":
            raise _HttpError(415, "The Content-Type must be application/json")
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            raise RpcError(PARSE_ERROR, "Parse error", status=400) from None
        check_message(message)
        return message

    def _handle(self, message):
        params = message.get("params") or {}
        version = self.headers.get("MCP-Protocol-Version")
        modern = is_modern(message) or (version is not None and version not in LEGACY_VERSIONS)
        session = self.headers.get("Mcp-Session-Id")
        method = message.get("method")

        if "id" not in message or method is None:
            if method == "notifications/cancelled" and not modern:
                request_id = params.get("requestId")
                if is_request_id(request_id):
                    self.server.cancel_legacy_call((session, request_id))
            self._send(202)
            return
        if modern:
            self._check_modern(method, params, version)
        if method == "tools/call":
            self._call_tool(message["id"], params, modern, session)
            return
        try:
            result = self.server.finish(self.server.result_for(method, params, modern), modern)
        except RpcError as e:
            if not modern:
                e.status = 200  # legacy clients read any other status as a transport failure
            raise
        headers = []
        if method == "initialize":
            # Only tells clients apart in notifications/cancelled, since they all count
            # their requests from the same number. It is never checked, so clients carry on
            # with theirs after GIMP restarts.
            headers.append(("Mcp-Session-Id", uuid.uuid4().hex))
        self._send_json(_result_reply(message["id"], result), headers=headers)

    def _check_modern(self, method, params, version):
        """Check what a 2026-07-28 request must carry: the version, and headers matching the body."""
        meta = _meta(params)
        missing = [k for k in (VERSION_KEY, CAPABILITIES_KEY) if k not in meta]
        if missing:
            raise RpcError(INVALID_PARAMS, "params._meta is missing the required key(s): "
                           + ", ".join(missing), status=400)
        if version != meta[VERSION_KEY]:
            raise RpcError(HEADER_MISMATCH, "The MCP-Protocol-Version header does not match "
                           f"params._meta[{VERSION_KEY!r}]", status=400)
        if version != MODERN_VERSION:
            raise RpcError(UNSUPPORTED_VERSION, "Unsupported protocol version",
                           {"supported": [MODERN_VERSION], "requested": version}, status=400)
        if self.headers.get("Mcp-Method") != method:
            raise RpcError(HEADER_MISMATCH, "The Mcp-Method header does not match the request "
                           "body's method", status=400)
        if method in ("tools/call", "prompts/get") \
                and _decode_header(self.headers.get("Mcp-Name")) != params.get("name"):
            raise RpcError(HEADER_MISMATCH, "The Mcp-Name header does not match the request "
                           "body's 'name' parameter", status=400)

    # ── Tool calls ───────────────────────────────────────────────────────────

    def _call_tool(self, request_id, params, modern, session):
        """Run a tool and send its result: as JSON if it's quick, else at the end of a stream."""
        server = self.server
        call = server.start_call(params, self._client_left)
        key = (session, request_id)
        if not modern and session is not None:
            server.track_legacy_call(key, call)
        try:
            streaming = self._wait_for(call, _meta(params).get("progressToken"))
        except OSError:
            call.cancel()  # nobody is left to read the result
            raise
        finally:
            server.forget_legacy_call(key, call)
        if call.cancelled:
            reply = _error_reply(request_id, RpcError(REQUEST_CANCELLED, "Request cancelled"))
        else:
            reply = _result_reply(request_id, server.finish(call.result, modern))
        if streaming:
            self._send_event(reply)
        else:
            self._send_json(reply)

    def _wait_for(self, call, progress_token):
        """Wait for a call to end. Returns whether the response was started as an event stream.

        Raises ConnectionError if the client closes the connection meanwhile. That is how a
        2026-07-28 client cancels a call, and no client can get the result after it.
        """
        accept = self.headers.get("Accept", "*/*")
        can_stream = "text/event-stream" in accept or "*/*" in accept
        started = time.monotonic()
        next_ping = started + STREAM_AFTER
        streaming = False
        while not call.wait(DISCONNECT_POLL):
            if self._client_left():
                raise ConnectionError("the client closed the connection during a tool call")
            now = time.monotonic()
            if not can_stream or now < next_ping:
                continue
            if not streaming:
                self._start_stream()
                streaming = True
            self._ping(progress_token, round(now - started))
            next_ping = now + PING_INTERVAL
        return streaming

    def _client_left(self):
        """True if the client has closed the connection.

        Also called by the worker thread, so it must not change the socket's blocking mode: this
        connection's own thread may be writing to it.
        """
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(self.connection, selectors.EVENT_READ)
                return bool(selector.select(0)) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):  # reset by the client, or already closed here
            return True

    def _start_stream(self):
        self.close_connection = True  # the end of the stream is the end of the connection
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

    def _ping(self, progress_token, seconds):
        if progress_token is None:
            self.wfile.write(b": GIMP is still working\r\n\r\n")
            return
        self._send_event({"jsonrpc": "2.0", "method": "notifications/progress", "params": {
            "progressToken": progress_token, "progress": seconds,
            "message": f"GIMP is still working ({seconds} s)"}})

    def _send_event(self, message):
        self.wfile.write(f"event: message\r\ndata: {_dumps(message)}\r\n\r\n".encode("utf-8"))
