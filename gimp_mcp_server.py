#!/usr/bin/env python3
"""Connects MCP clients that start a command to the MCP server in GIMP, and installs the plug-in.

The MCP server runs inside GIMP (gimp-mcp-plugin.py) at http://localhost:9877/mcp. Clients that
can use that URL don't need this program. Others, such as chats in Claude Desktop, start it
with `uvx gimp-mcp-plugin`: it passes each message from stdin to the URL, and each reply to
stdout. `gimp-mcp-plugin install-plugin` copies the plug-in into GIMP.
"""
import argparse
import http.client
import json
import os
import queue
import re
import shutil
import socket
import sys
import tempfile
import threading
from pathlib import Path

import gimp_mcp_tools
from gimp_mcp_http import (MCP_PATH, VERSION_KEY, McpServer, RpcError, check_message,
                           encode_header, is_request_id)

GIMP_HOST = "localhost"
DEFAULT_GIMP_PORT = 9877

# Must match PLUGIN_VERSION in gimp-mcp-plugin.py and version in pyproject.toml
# (tests/test_version_handshake.py checks this).
SERVER_VERSION = "0.12.0"

CONNECT_TIMEOUT = 10
# The plug-in sends a sign of life every 15 seconds while GIMP works on a command, so a
# longer silence means that it hangs, not that the command is slow.
SILENCE_TIMEOUT = 120


def _log(message):
    print(f"[gimp-mcp-plugin] {message}", file=sys.stderr, flush=True)


def _port_from_env():
    """GIMP_MCP_PORT must match the port set in GIMP's Tools > MCP > MCP Server Settings."""
    value = os.environ.get("GIMP_MCP_PORT", "").strip()
    if not value:
        return DEFAULT_GIMP_PORT
    try:
        port = int(value)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        _log(f"Ignoring invalid GIMP_MCP_PORT={value!r}; using {DEFAULT_GIMP_PORT}")
        return DEFAULT_GIMP_PORT
    return port


# ─────────────────────────────────────────────────────────────────────────────
# Bridge from stdio to the MCP server in GIMP
# ─────────────────────────────────────────────────────────────────────────────

class GimpUnavailable(Exception):
    """The MCP server in GIMP didn't answer. The message tells the user what to do."""


class _Exchange:
    """One request passed on to GIMP. cancel() can be called from another thread."""

    def __init__(self, port, message):
        self.message = message
        self.cancelled = False
        self._port = port
        self._socket = None
        self._lock = threading.Lock()

    def cancel(self):
        """Close the connection. The plug-in then drops the call, unless GIMP already runs it."""
        with self._lock:
            self.cancelled = True
            if self._socket is not None:
                try:
                    self._socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already closed

    def replies(self):
        """Send the request and yield the messages GIMP answers with, the reply being the last."""
        connection = http.client.HTTPConnection(GIMP_HOST, self._port, timeout=CONNECT_TIMEOUT)
        try:
            yield from self._replies(connection)
        except http.client.BadStatusLine as e:
            if isinstance(e, http.client.RemoteDisconnected):
                raise GimpUnavailable(self._lost_connection()) from e
            # Plug-ins up to 0.12 answer anything but their own JSON commands with a JSON error.
            raise GimpUnavailable(
                f"The GIMP plugin is older than this MCP server (v{SERVER_VERSION}). Update it: "
                f"run `{install_plugin_command()}`, then restart GIMP.") from e
        except TimeoutError as e:
            raise GimpUnavailable(
                f"GIMP has not answered for {SILENCE_TIMEOUT} s. Check whether it still "
                f"responds, and look at the image before retrying.") from e
        except (OSError, http.client.HTTPException) as e:
            raise GimpUnavailable(self._lost_connection()) from e
        finally:
            connection.close()

    @staticmethod
    def _lost_connection():
        return ("The connection to GIMP was lost. The command may still have run, so check the "
                "image before retrying.")

    def _replies(self, connection):
        try:
            connection.connect()
        except OSError as e:
            raise GimpUnavailable(
                f"Could not connect to GIMP at {GIMP_HOST}:{self._port}. Ensure the MCP server "
                f"is running in GIMP (Tools > MCP > Start MCP Server, or enable autostart in "
                f"Tools > MCP > MCP Server Settings) and that GIMP_MCP_PORT matches its port."
            ) from e
        with self._lock:
            self._socket = connection.sock
            if self.cancelled:
                return
        connection.sock.settimeout(SILENCE_TIMEOUT)
        connection.request("POST", MCP_PATH, json.dumps(self.message).encode("utf-8"),
                           self._headers())
        response = connection.getresponse()
        kind = response.headers.get_content_type()
        if kind == "text/event-stream":
            for line in response:
                # A line without its end was cut off with the connection.
                if line.startswith(b"data:") and line.endswith(b"\n"):
                    message = json.loads(line[len(b"data:"):])
                    yield message
                    if "method" not in message and message.get("id") == self.message["id"]:
                        return
            # The end of the connection ends the stream, so losing GIMP raises no error here.
            raise GimpUnavailable(self._lost_connection())
        body = response.read()
        if kind != "application/json":
            raise GimpUnavailable(
                f"{GIMP_HOST}:{self._port} answered with HTTP status {response.status}: "
                f"{body[:200].decode('utf-8', 'replace')}. If another program uses this port, "
                f"choose a different one in Tools > MCP > MCP Server Settings in GIMP, and set "
                f"GIMP_MCP_PORT to it.")
        yield json.loads(body)

    def _headers(self):
        headers = {"Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        params = self.message.get("params") or {}
        version = (params.get("_meta") or {}).get(VERSION_KEY)
        if version is not None:  # 2026-07-28 and later repeat parts of the body in headers
            headers["MCP-Protocol-Version"] = str(version)
            headers["Mcp-Method"] = self.message["method"]
            if isinstance(params.get("name"), str):
                headers["Mcp-Name"] = encode_header(params["name"])
        return headers


class Bridge:
    """Passes MCP messages between a client on stdio and the MCP server in GIMP.

    Tool calls are passed on one at a time, in the order they came. GIMP runs one command at a
    time anyway, and requests sent side by side could overtake each other. Other requests have
    their own queue, so that a tool call doesn't hold them up. Neither blocks the thread that reads
    stdin, which has to see cancellations.
    """

    def __init__(self, port, output):
        self._port = port
        self._output = output
        self._output_lock = threading.Lock()
        self._tool_calls = queue.SimpleQueue()
        self._other_requests = queue.SimpleQueue()
        self._exchanges = {}  # request id -> _Exchange, for requests that haven't ended
        self._exchanges_lock = threading.Lock()
        # Stands in while GIMP can't be reached: clients usually start before GIMP does, and
        # drop a server that can't list its tools. Tool calls then say what is wrong.
        self._problem = ""
        self._stand_in = McpServer(gimp_mcp_tools.registry, "GimpMCP", SERVER_VERSION,
                                   gimp_mcp_tools.INSTRUCTIONS)
        gimp_mcp_tools.set_command_runner(self._refuse_command)

    def _refuse_command(self, command_type, params):
        raise ConnectionError(self._problem)

    def run(self, lines):
        """Serve the client's messages, one per line, until it closes stdin."""
        threading.Thread(target=self._work, args=(self._tool_calls,), daemon=True).start()
        others = threading.Thread(target=self._work, args=(self._other_requests,), daemon=True)
        others.start()
        for line in lines:
            if line.strip():
                self._receive(line)
        self._other_requests.put(None)
        others.join(CONNECT_TIMEOUT)  # time to answer what came right before the end

    def _receive(self, line):
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            self._send({"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Parse error"}})
            return
        try:
            check_message(message)
        except RpcError:
            self._send(self._stand_in.answer(message))  # replies with the error
            return
        method = message.get("method")
        if method == "notifications/cancelled":
            request_id = (message.get("params") or {}).get("requestId")
            with self._exchanges_lock:
                exchange = self._exchanges.get(request_id) if is_request_id(request_id) else None
            if exchange is not None:
                exchange.cancel()
        elif method is not None and "id" in message:
            exchange = _Exchange(self._port, message)
            if method == "initialize":
                self._pass_on(exchange)  # here, so that nothing sent after it can overtake it
                return
            with self._exchanges_lock:
                self._exchanges[message["id"]] = exchange
            (self._tool_calls if method == "tools/call" else self._other_requests).put(exchange)

    def _work(self, requests):
        """Pass on the requests of one queue in turn, until a None."""
        while (exchange := requests.get()) is not None:
            if not exchange.cancelled:
                self._pass_on(exchange)
            with self._exchanges_lock:
                self._exchanges.pop(exchange.message["id"], None)

    def _pass_on(self, exchange):
        try:
            for reply in exchange.replies():
                if not exchange.cancelled:
                    self._send(reply)
        except GimpUnavailable as e:
            if exchange.cancelled:
                return
            _log(str(e))
            if exchange.message["method"] == "tools/call":  # only these report it, on one thread
                self._problem = str(e)
            self._send(self._stand_in.answer(exchange.message))
        except Exception as e:
            _log(f"Unexpected error: {e!r}")
            self._send({"jsonrpc": "2.0", "id": exchange.message["id"],
                        "error": {"code": -32603, "message": f"Internal error: {e}"}})

    def _send(self, message):
        if message is None:
            return
        with self._output_lock:
            self._output.write(json.dumps(message).encode("utf-8") + b"\n")
            self._output.flush()


# ─────────────────────────────────────────────────────────────────────────────
# Plugin installation (`gimp-mcp-plugin install-plugin`)
# ─────────────────────────────────────────────────────────────────────────────

PLUGIN_NAME = "gimp-mcp-plugin"
HERE = Path(__file__).resolve().parent
# Shipped next to this module, both in a git checkout and in the installed package
# (pyproject.toml lists it as an extra module).
PLUGIN_SOURCE = HERE / f"{PLUGIN_NAME}.py"


def _running_from_checkout():
    """True when running from a source checkout rather than an installed package."""
    return not {"site-packages", "dist-packages"} & set(Path(__file__).resolve().parts)


def install_plugin_command():
    """The command that installs the plugin matching this server's version."""
    if _running_from_checkout():
        return f'uv run --directory "{Path(__file__).resolve().parent}" gimp_mcp_server.py install-plugin'
    return f"uvx gimp-mcp-plugin@{SERVER_VERSION} install-plugin"


def _parse_version(value):
    """Turn "1.2.3" into (1, 2, 3) so versions compare numerically; None if not parseable."""
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return None


def _gimp_config_bases():
    """Directories that hold GIMP's per-version config dirs (3.0, 3.2, ...) on this platform."""
    home = Path.home()
    if os.name == "nt":
        return _windows_config_bases()
    if sys.platform == "darwin":
        return [home / "Library" / "Application Support" / "GIMP"]
    xdg = os.environ.get("XDG_CONFIG_HOME") or str(home / ".config")
    return [
        Path(xdg) / "GIMP",
        home / "snap" / "gimp" / "current" / ".config" / "GIMP",  # Snap
        home / ".var" / "app" / "org.gimp.GIMP" / "config" / "GIMP",  # Flatpak
    ]


def _windows_config_bases():
    """%APPDATA%\\GIMP, then the GIMP folders of MSIX (Microsoft Store) packages.

    An MSIX GIMP whose %APPDATA%\\GIMP\\<ver> folder doesn't exist keeps its config in
    %LOCALAPPDATA%\\Packages\\<package>\\LocalCache\\Roaming\\GIMP (see GIMP's gimpenv.c).
    """
    bases = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        bases.append(Path(appdata) / "GIMP")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        bases += sorted((Path(local) / "Packages").glob("*/LocalCache/Roaming/GIMP"))
    return bases


def find_gimp_config_dir():
    """Return the newest GIMP 3.x per-user config dir, or None if GIMP 3 was never started.

    GIMP creates a new dir per minor version (3.0, 3.2, ...); GIMP3_DIRECTORY overrides it.
    On a version tie, the earlier base in _gimp_config_bases() wins.
    """
    override = os.environ.get("GIMP3_DIRECTORY")
    if override:
        path = Path(override).expanduser()
        # GIMP resolves a relative GIMP3_DIRECTORY against the home dir, not the cwd.
        return path if path.is_absolute() else Path.home() / path
    candidates = []
    for priority, base in enumerate(_gimp_config_bases()):
        if not base.is_dir():
            continue
        for child in base.iterdir():
            version = _parse_version(child.name)
            if child.is_dir() and version and version[0] == 3:
                candidates.append((version, -priority, child))
    return max(candidates)[2] if candidates else None


def _file_plugin_version(path):
    """PLUGIN_VERSION from a plugin file, "unknown" for one predating it, None if missing."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    match = re.search(r'^PLUGIN_VERSION = "([^"]+)"', text, re.MULTILINE)
    return match.group(1) if match else "unknown"


def _plugin_files():
    """The files the plugin consists of: path in its folder in GIMP -> source file."""
    docs = HERE / "docs"
    if not docs.is_dir():
        docs = HERE / "gimp_mcp_docs"  # their name in the installed package
    return {
        "docs/best_practices.md": docs / "best_practices.md",
        "docs/iterative_workflow.md": docs / "iterative_workflow.md",
        "gimp_mcp_http.py": HERE / "gimp_mcp_http.py",
        "gimp_mcp_tools.py": HERE / "gimp_mcp_tools.py",
        # Last, so a new plugin is never left without the files it needs.
        f"{PLUGIN_NAME}.py": PLUGIN_SOURCE,
    }


def install_plugin(gimp_dir=None, dry_run=False):
    """Copy the bundled plugin into GIMP's plug-ins folder. Returns a summary dict."""
    gimp_dir = Path(gimp_dir).expanduser() if gimp_dir else find_gimp_config_dir()
    if gimp_dir is None:
        raise RuntimeError(
            "No GIMP 3 config folder found. Start GIMP once so it creates one, or pass "
            "--gimp-dir with the folder shown in GIMP's Edit > Preferences > Folders "
            "(the parent of its plug-ins folder, e.g. ~/.config/GIMP/3.2)."
        )
    files = _plugin_files()
    for source in files.values():
        if not source.is_file():
            raise RuntimeError(f"Bundled plugin file not found at {source}")
    target = gimp_dir / "plug-ins" / PLUGIN_NAME / f"{PLUGIN_NAME}.py"
    result = {
        "gimp_dir": str(gimp_dir),
        "target": str(target),
        "previous_version": _file_plugin_version(target),
        "new_version": _file_plugin_version(PLUGIN_SOURCE),
        "dry_run": dry_run,
    }
    if not dry_run:
        for name, source in files.items():
            _copy_file(source, target.parent / name)
    return result


def _copy_file(source, target):
    """Copy source to target, replacing it only once the new copy is complete.

    Writing to a temp file first means a failed copy (e.g. disk full) leaves any
    installed file intact instead of truncated.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copyfile(source, tmp)
        if os.name != "nt":
            # GIMP only runs plug-ins that are executable
            tmp.chmod(0o755 if source == PLUGIN_SOURCE else 0o644)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _install_plugin_cli(argv):
    """`install-plugin` subcommand: parse arguments, install, print a summary. Returns the exit code."""
    parser = argparse.ArgumentParser(
        prog="gimp-mcp-plugin install-plugin",
        description="Install or update the GIMP MCP plugin into GIMP 3's plug-ins folder.",
    )
    parser.add_argument("--gimp-dir", help="GIMP config folder, e.g. ~/.config/GIMP/3.2 "
                        "(default: the newest GIMP 3.x folder found)")
    parser.add_argument("--dry-run", action="store_true", help="show what would be done")
    args = parser.parse_args(argv)
    try:
        r = install_plugin(args.gimp_dir, args.dry_run)
    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    previous = r["previous_version"]
    change = "new install" if previous is None else f"replacing version {previous}"
    verb = "Would install" if r["dry_run"] else "Installed"
    print(f"{verb} GIMP MCP plugin {r['new_version']} ({change})")
    print(f"  into {r['target']}")
    if not r["dry_run"]:
        print("Restart GIMP to load it, then start it from Tools > MCP > Start MCP Server.")
        print(f"MCP clients then connect to http://{GIMP_HOST}:{DEFAULT_GIMP_PORT}{MCP_PATH}")
    return 0


def main(argv=None):
    """Connect an MCP client on stdio to GIMP, or `install-plugin` to install the GIMP plugin."""
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "install-plugin":
        sys.exit(_install_plugin_cli(argv[1:]))
    if argv:
        print("usage: gimp-mcp-plugin [install-plugin [--gimp-dir DIR] [--dry-run]]",
              file=sys.stderr)
        sys.exit(2)
    # Anything printed by accident must not end up between the messages on stdout.
    output, sys.stdout = sys.stdout.buffer, sys.stderr
    try:
        Bridge(_port_from_env(), output).run(sys.stdin.buffer)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
