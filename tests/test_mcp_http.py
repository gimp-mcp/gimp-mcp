#!/usr/bin/env python3
"""Tests for the MCP server in the plug-in (gimp_mcp_http.py, gimp_mcp_tools.py).

Runs the plug-in's real server (accept loop, HTTP, tools) on a free localhost port, with
gi.repository stubbed and a fake execute_command, so no GIMP is needed.

- The official SDK's client can list and call the tools and prompts, both with the current
  protocol (2026-07-28) and with the older initialize handshake.
- Tool schemas and argument conversions are the same as the SDK's.
- Requests that a web page could send are refused, and their tools never run.
- Tool calls run one at a time, in order. A slow one is answered as a stream with progress.
- A call that is cancelled, or whose client is gone, before it starts never runs, whether it
  waits for another tool call or for a JSON command.
- The older JSON commands still work on the same port, and don't overlap with tool calls.

Run with the project environment (needs the mcp package): uv run tests/test_mcp_http.py
Exits 0 on pass, 1 on fail.
"""
import base64
import http.client
import json
import os
import socket
import sys
import threading
import time
from typing import Any, Literal

import anyio
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.func_metadata import func_metadata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, os.pardir))

from test_menu_check_restart import (free_port, install_gi_stub, load_plugin,  # noqa: E402
                                     start_server, stop_server)

import gimp_mcp_http as mcp_http  # noqa: E402
import gimp_mcp_tools as tools  # noqa: E402

VERSION = "2026-07-28"
META = {"io.modelcontextprotocol/protocolVersion": VERSION,
        "io.modelcontextprotocol/clientCapabilities": {}}
JSON_HEADERS = {"Content-Type": "application/json",
                "Accept": "application/json, text/event-stream"}

failures = []


def check(name, condition, detail=""):
    print(f"{'PASS' if condition else 'FAIL'}: {name}{f' ({detail})' if detail and not condition else ''}")
    if not condition:
        failures.append(name)


# ── The fake GIMP ────────────────────────────────────────────────────────────

events = []  # "start X" / "end X" of the _test_* tools and the JSON command "slow"
release = threading.Event()  # what _test_gate waits for


def record_run(label, seconds):
    events.append(f"start {label}")
    time.sleep(seconds)
    events.append(f"end {label}")


def execute_command(self, request):
    request = json.loads(request)
    command, params = request["type"], request.get("params")
    if command == "slow":
        record_run("json", 0.3)
    if command == "gate":
        _test_gate("gate")
    if command == "undo":
        return {"status": "error", "error": "nothing to undo"}
    if command == "get_image_bitmap":
        return {"status": "success",
                "results": {"image_data": base64.b64encode(b"\x89PNG fake").decode()}}
    if command == "call_api":
        return {"status": "success", "results": ["prïnted"]}
    return {"status": "success", "results": {"command": command, "params": params}}


@tools.registry.tool(name="_test_slow")
def _test_slow(label: str, seconds: float = 0.01) -> str:
    record_run(label, seconds)
    return label


@tools.registry.tool(name="_test_command")
def _test_command() -> dict:
    return tools.send_command("slow")["results"]


@tools.registry.tool(name="_test_gate")
def _test_gate(label: str) -> str:
    events.append(f"start {label}")
    release.wait(5)
    events.append(f"end {label}")
    return label


@tools.registry.tool(name="_test_exit")
def _test_exit() -> str:
    raise SystemExit("bye")


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.005)
    return True


# ── Raw HTTP ─────────────────────────────────────────────────────────────────

def tool_request(name, arguments=None, modern=True, request_id=1, progress_token=None):
    """(body, headers) of a tools/call request."""
    params = {"name": name, "arguments": arguments or {}}
    headers = dict(JSON_HEADERS)
    if modern:
        params["_meta"] = dict(META)
        headers.update({"MCP-Protocol-Version": VERSION, "Mcp-Method": "tools/call",
                        "Mcp-Name": name})
    if progress_token is not None:
        params.setdefault("_meta", {})["progressToken"] = progress_token
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}, headers


def open_request(port, body, headers, method="POST", path="/mcp"):
    """Send a request without waiting for the response. Returns the connection."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    connection.request(method, path, data, headers)
    return connection


def send(port, body, headers, **kwargs):
    """Send a request. Returns (status, content type, body text)."""
    connection = open_request(port, body, headers, **kwargs)
    response = connection.getresponse()
    text = response.read().decode()
    connection.close()
    return response.status, response.headers.get_content_type(), text


# ── With the SDK's client ────────────────────────────────────────────────────

async def test_sdk_client(port, mode):
    async with Client(f"http://localhost:{port}/mcp", mode=mode) as client:
        expected = {"auto": VERSION, "legacy": "2025-11-25"}[mode]
        check(f"({mode}) the client connects with {expected}",
              client.protocol_version == expected, client.protocol_version)
        check(f"({mode}) the server's version is the plug-in's",
              client.server_info.version == PLUGIN_VERSION, client.server_info)

        listed = [t.name for t in (await client.list_tools()).tools]
        check(f"({mode}) every tool is listed", listed == list(tools.registry.tools),
              f"{len(listed)} listed")

        r = await client.call_tool("list_layers", {"image_index": 3})
        check(f"({mode}) a tool that returns an object", not r.is_error
              and json.loads(r.content[0].text) == {"command": "list_layers",
                                                    "params": {"image_index": 3}}, r)
        r = await client.call_tool("call_api", {"api_path": "exec", "args": ["x", ["1"]]})
        check(f"({mode}) a tool that returns text", not r.is_error
              and json.loads(r.content[0].text) == ["prïnted"]
              and r.structured_content == {"result": r.content[0].text}, r)
        r = await client.call_tool("get_state_snapshot", {})
        check(f"({mode}) a tool that returns an image", not r.is_error
              and r.content[0].mime_type == "image/png"
              and base64.b64decode(r.content[0].data) == b"\x89PNG fake", r)
        r = await client.call_tool("undo", {})
        check(f"({mode}) GIMP's error reaches the client",
              r.is_error and "nothing to undo" in r.content[0].text, r)
        r = await client.call_tool("new_canvas", {"width": 1.5})
        check(f"({mode}) every problem with the arguments is named", r.is_error
              and "width must be a whole number, got 1.5; height is required" in r.content[0].text, r)
        r = await client.call_tool("nope", {})
        check(f"({mode}) an unknown tool is an error", r.is_error, r)

        # Code run by call_api can call exit(), which must not end the worker thread.
        r = await client.call_tool("_test_exit", {})
        check(f"({mode}) a tool that exits is an error", r.is_error and "bye" in r.content[0].text, r)
        r = await client.call_tool("_test_slow", {"label": "after"})
        check(f"({mode}) ... and later calls still run", not r.is_error, r)

        prompts = {p.name for p in (await client.list_prompts()).prompts}
        check(f"({mode}) the prompts are listed",
              prompts == {"gimp_best_practices", "gimp_iterative_workflow"}, prompts)
        text = (await client.get_prompt("gimp_best_practices")).messages[0].content.text
        with open(os.path.join(HERE, os.pardir, "docs", "best_practices.md"), encoding="utf-8") as f:
            check(f"({mode}) a prompt returns its document", text == f.read())

        seen = []

        async def on_progress(progress, total, message):
            seen.append(progress)

        r = await client.call_tool("_test_slow", {"label": "long", "seconds": 1.2},
                                   progress_callback=on_progress)
        check(f"({mode}) a slow call reports progress, then its result",
              not r.is_error and r.content[0].text == "long" and len(seen) >= 2
              and seen == sorted(seen), f"{seen} {r}")


# ── Same as the SDK ──────────────────────────────────────────────────────────

async def test_schemas():
    sdk = MCPServer("reference")
    for tool in tools.registry.tools.values():
        returns_image = tool.fn.__annotations__["return"] is mcp_http.Image
        sdk.add_tool(tool.fn, name=tool.name, structured_output=False if returns_image else None)
    expected = {t.name: t for t in await sdk.list_tools()}
    different = []
    for tool in tools.registry.tools.values():
        ours, theirs = tool.definition(), expected[tool.name]
        if ours["inputSchema"] != theirs.input_schema \
                or ours.get("outputSchema") != theirs.output_schema \
                or ours["description"] != theirs.description.strip():
            different.append(tool.name)
    check(f"the schemas of all {len(expected)} tools are the SDK's", not different, different)


def _every_kind(i: int = 0, f: float = 0, b: bool = False, s: str = "", items: list = [],
                d: dict = {}, any_d: dict[str, Any] | None = None, i_n: int | None = None,
                f_n: float | None = None, b_n: bool | None = None, l_n: list | None = None,
                choice: Literal["none", "fit"] = "none") -> dict:
    return {}


def test_argument_conversions():
    ours, theirs = mcp_http.Tool(_every_kind), func_metadata(_every_kind)
    values = [None, True, False, 0, 1, 2, -3, 1.0, 1.5, "1", " 7 ", "1.0", "1.5", "abc", "",
              "true", "No", "null", "none", "fit", [], [1, "a"], {}, {"a": 1}, "[1, 2]",
              '{"a": 1}', "{broken", "é"]

    def convert(read, name, value):
        try:
            result = read({name: value})[name]
            return type(result), result
        except ValueError:
            return "error"

    different = []
    for parameter in ours.parameters:
        for value in values:
            results = [convert(read, parameter.name, value)
                       for read in (ours.read_arguments, theirs.validate_arguments)]
            if results[0] != results[1]:
                different.append((parameter.name, value, *results))
    check("arguments are converted like the SDK does", not different, different)


# ── Refused requests ─────────────────────────────────────────────────────────

def test_refusals(port):
    body, headers = tool_request("_test_slow", {"label": "refused"})
    events.clear()

    def refused(name, status, change=None, drop=(), data=None, **kwargs):
        h = {k: v for k, v in {**headers, **(change or {})}.items() if k not in drop}
        got = send(port, data if data is not None else body, h, **kwargs)
        check(f"refused with {status}: {name}", got[0] == status, got)
        return got[2]

    for origin in ("https://example.com", "null", "http://localhost.example.com",
                   "http://example.com:9877", "file://", "chrome-extension://localhost"):
        refused(f"a request from {origin}", 403, {"Origin": origin})
    for host in ("example.com", f"example.com:{port}", "localhost.example.com", "127.0.0.1.nip.io"):
        refused(f"a request to the host {host} (DNS rebinding)", 421, {"Host": host})
    refused("text/plain, which a page can send without asking", 415, {"Content-Type": "text/plain"})
    refused("another path", 404, path="/")
    refused("no version header", 400, drop=("MCP-Protocol-Version",))
    refused("a method header that doesn't match", 400, {"Mcp-Method": "tools/list"})
    refused("a name header that doesn't match", 400, {"Mcp-Name": "undo"})
    refused("something that isn't JSON", 400, data=b"{nope")
    refused("a batch", 400, data=[body])
    for method in ("GET", "PUT", "DELETE", "OPTIONS"):
        refused(f"{method}", 405, method=method)
    unknown = {**body, "params": {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "2099-01-01"}}}
    error = json.loads(refused("an unknown protocol version", 400,
                               {"MCP-Protocol-Version": "2099-01-01"}, data=unknown))["error"]
    check("... names the supported one", error["data"]["supported"] == [VERSION], error)

    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(f"POST /mcp HTTP/1.1\r\nHost: localhost:{port}\r\nContent-Type: application/json\r\n"
                  f"Content-Length: {mcp_http.MAX_BODY_BYTES + 1}\r\n\r\n".encode())
        check("refused with 413: a body that is too large", b" 413 " in s.recv(100))

    status, _, _ = send(port, body, {**headers, "Origin": "http://localhost:6274"})
    check("a request from a page on this machine is served", status == 200, status)
    check("no refused request ran its tool", events == ["start refused", "end refused"], events)


# ── Tool calls ───────────────────────────────────────────────────────────────

def test_streaming(port):
    body, headers = tool_request("_test_slow", {"label": "s", "seconds": 0.7}, progress_token="t")
    status, kind, text = send(port, body, headers)
    messages = [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]
    check("a slow call is answered as an event stream", status == 200 and kind == "text/event-stream",
          (status, kind))
    check("... with progress before the result",
          len(messages) >= 2 and all(m["method"] == "notifications/progress"
                                     and m["params"]["progressToken"] == "t" for m in messages[:-1])
          and messages[-1]["result"]["resultType"] == "complete", messages)
    status, kind, _ = send(port, body, {**headers, "Accept": "application/json"})
    check("a client that only accepts JSON gets JSON", (status, kind) == (200, "application/json"), kind)
    body, headers = tool_request("_test_slow", {"label": "q"})
    check("a quick call is answered as JSON", send(port, body, headers)[1] == "application/json")


def test_connection_reuse(port):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    results, sockets = [], set()
    for label in ("one", "two"):
        body, headers = tool_request("_test_slow", {"label": label})
        connection.request("POST", "/mcp", json.dumps(body).encode(), headers)
        results.append(json.loads(connection.getresponse().read())["result"]["content"][0]["text"])
        sockets.add(connection.sock)
    connection.close()
    check("a connection serves several requests",
          results == ["one", "two"] and len(sockets) == 1 and None not in sockets, results)


def test_order(port):
    events.clear()
    connections = []
    for i, seconds in enumerate([0.3, 0.2, 0.1, 0.01]):
        connections.append(open_request(port, *tool_request("_test_slow",
                                                            {"label": str(i), "seconds": seconds})))
        time.sleep(0.03)
    for connection in connections:
        connection.getresponse().read()
        connection.close()
    check("calls run one at a time, in the order they came",
          events == [f"{k} {i}" for i in range(4) for k in ("start", "end")], events)


def test_cancel(port, modern):
    """A runs, B and C wait. B is cancelled: it never runs, and C still does."""
    era = "modern" if modern else "legacy"
    events.clear()
    release.clear()
    session = {} if modern else {"Mcp-Session-Id": "this-client"}

    def start(name, label, request_id):
        body, headers = tool_request(name, {"label": label}, modern, request_id)
        # Only JSON, since the waiting calls would otherwise be answered as streams
        return open_request(port, body, {**headers, **session, "Accept": "application/json"})

    a = start("_test_gate", "A", 1)
    wait_until(lambda: "start A" in events)
    b = start("_test_slow", "B", 2)
    time.sleep(0.1)
    c = start("_test_slow", "C", 3)
    time.sleep(0.1)
    if modern:
        b.sock.shutdown(socket.SHUT_RDWR)  # closing the connection is how a client cancels
        time.sleep(0.6)
    else:
        cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
        send(port, cancel, {**JSON_HEADERS, "Mcp-Session-Id": "another-client"})
        check("(legacy) another client's cancel changes nothing",
              not wait_until(lambda: "end A" in events, 0.1))
        status, _, _ = send(port, cancel, {**JSON_HEADERS, **session})
        check("(legacy) a cancel is acknowledged", status == 202, status)
        reply = json.loads(b.getresponse().read())
        check("(legacy) the cancelled call is answered at once",
              "error" in reply and "end A" not in events, reply)
    release.set()
    result = json.loads(c.getresponse().read())["result"]
    check(f"({era}) a call cancelled while it waits never runs, and the next one does",
          events == ["start A", "end A", "start C", "end C"] and not result["isError"], events)
    for connection in (a, b, c):
        connection.close()


def test_cancel_behind_json_command(port, modern):
    """A tool call that waits for a script's JSON command is cancelled: it never runs."""
    era = "modern" if modern else "legacy"
    events.clear()
    release.clear()
    session = {} if modern else {"Mcp-Session-Id": "this-client"}
    with socket.create_connection(("127.0.0.1", port), timeout=5) as script:
        script.sendall(b'{"type": "gate", "params": {}}\n')
        wait_until(lambda: "start gate" in events)
        body, headers = tool_request("_test_command", modern=modern, request_id=2)
        call = open_request(port, body, {**headers, **session, "Accept": "application/json"})
        time.sleep(0.2)
        if modern:
            call.sock.shutdown(socket.SHUT_RDWR)
            time.sleep(0.6)
        else:
            send(port, {"jsonrpc": "2.0", "method": "notifications/cancelled",
                        "params": {"requestId": 2}}, {**JSON_HEADERS, **session})
            reply = json.loads(call.getresponse().read())
            check("(legacy) a call cancelled behind a JSON command is answered at once",
                  "error" in reply and "end gate" not in events, reply)
        release.set()
        script.makefile().readline()
    call.close()
    send(port, *tool_request("_test_slow", {"label": "next"}))
    check(f"({era}) a call cancelled while it waits for a JSON command never runs, and the next one does",
          events == ["start gate", "end gate", "start next", "end next"], events)


def test_client_gone_when_its_turn_comes(port):
    """The client leaves just before GIMP is free, so its connection hasn't been polled since."""
    poll, mcp_http.DISCONNECT_POLL = mcp_http.DISCONNECT_POLL, 3
    events.clear()
    release.clear()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as script:
            script.sendall(b'{"type": "gate", "params": {}}\n')
            wait_until(lambda: "start gate" in events)
            gone = open_request(port, *tool_request("_test_slow", {"label": "gone"}))
            time.sleep(0.2)
            stays = open_request(port, *tool_request("_test_slow", {"label": "stays"}))
            time.sleep(0.2)
            gone.close()
            release.set()
            script.makefile().readline()
        result = json.loads(stays.getresponse().read())["result"]
        stays.close()
    finally:
        mcp_http.DISCONNECT_POLL = poll
    check("a call whose client has just left never runs, and one whose client waits does",
          events == ["start gate", "end gate", "start stays", "end stays"] and not result["isError"], events)


def test_cancel_running(port):
    events.clear()
    connection = open_request(port, *tool_request("_test_slow", {"label": "gone", "seconds": 0.8}))
    wait_until(lambda: "start gone" in events)
    connection.close()
    send(port, *tool_request("_test_slow", {"label": "next"}))
    check("a running call whose client leaves is finished before the next one starts",
          events == ["start gone", "end gone", "start next", "end next"], events)


def test_json_commands(port):
    """The protocol of the older uvx servers, on the same port."""
    events.clear()
    tool_call = open_request(port, *tool_request("_test_command"))
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b'{"type": "slow", "params": {}}\n')
        reply = json.loads(s.makefile().readline())
    check("a JSON command is still served", reply["results"]["command"] == "slow", reply)
    tool_call.getresponse().read()
    tool_call.close()
    check("... and doesn't overlap with a tool call", events == ["start json", "end json"] * 2, events)


def test_missing_files(mod):
    server = mod.MCPPlugin(port=free_port())

    def missing():
        raise ImportError("No module named 'gimp_mcp_http'")

    server._get_mcp_server = missing
    failure = server._serve_forever()
    check("missing plug-in files are reported when the server starts",
          failure and failure[0] is False and "install-plugin" in failure[1], failure)


install_gi_stub()
plugin = load_plugin()
plugin.MCPPlugin.execute_command = execute_command
PLUGIN_VERSION = plugin.PLUGIN_VERSION

anyio.run(test_schemas)
test_argument_conversions()
test_missing_files(plugin)

mcp_http.STREAM_AFTER = mcp_http.PING_INTERVAL = 0.3
port = free_port()
server, thread = start_server(plugin, port)
try:
    for mode in ("auto", "legacy"):
        anyio.run(test_sdk_client, port, mode)
    test_refusals(port)
    test_streaming(port)
    test_connection_reuse(port)
    test_order(port)
    test_cancel(port, modern=True)
    test_cancel(port, modern=False)
    test_cancel_behind_json_command(port, modern=True)
    test_cancel_behind_json_command(port, modern=False)
    test_client_gone_when_its_turn_comes(port)
    test_cancel_running(port)
    test_json_commands(port)
finally:
    stop_server(server, thread)

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
