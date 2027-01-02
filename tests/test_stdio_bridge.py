#!/usr/bin/env python3
"""Tests for the stdio bridge (`uvx gimp-mcp-plugin`), which passes MCP messages on to GIMP.

Starts gimp_mcp_server.py as an MCP client would. The other end is the plug-in's real server,
with gi.repository stubbed and a fake execute_command, so no GIMP is needed.

- The official SDK's client works through it, with the current protocol and the older one.
- Tool calls reach GIMP in the order they were sent, and a cancelled one that waits never runs,
  whether GIMP's replies are streamed or not.
- A request that GIMP doesn't answer holds up neither tool calls nor cancellations.
- While GIMP isn't running, the tools are still listed, and calls say what to do. Once it
  runs, calls work without restarting the client.
- A plug-in too old to speak MCP over HTTP, or another program on the port, is reported.
- A connection that ends before the reply, also in the middle of a stream, is reported.

Run with the project environment (needs the mcp package): uv run tests/test_stdio_bridge.py
Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import anyio
from mcp import Client, StdioServerParameters

HERE = os.path.dirname(os.path.abspath(__file__))
BRIDGE = os.path.join(HERE, os.pardir, "gimp_mcp_server.py")
sys.path.insert(0, HERE)

from test_menu_check_restart import (free_port, install_gi_stub, load_plugin,  # noqa: E402
                                     start_server, stop_server)

sys.path.insert(0, os.path.join(HERE, os.pardir))
import gimp_mcp_http  # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(f"{'PASS' if condition else 'FAIL'}: {name}{f' ({detail})' if detail and not condition else ''}")
    if not condition:
        failures.append(name)


commands = []  # what the fake GIMP ran
release = threading.Event()


def execute_command(self, request):
    request = json.loads(request)
    params = request.get("params") or {}
    commands.append(params.get("name", request["type"]))
    if params.get("name") == "gate":
        release.wait(5)
    if request["type"] == "undo":
        return {"status": "error", "error": "nothing to undo"}
    return {"status": "success", "results": {"name": params.get("name"), "mcp_plugin_version": "x"}}


class RawClient:
    """Writes messages to a bridge's stdin and reads them from its stdout."""

    def __init__(self, port):
        self.process = subprocess.Popen(
            [sys.executable, BRIDGE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={**os.environ, "GIMP_MCP_PORT": str(port)})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.process.stdin.close()
        try:
            self.exit_code = self.process.wait(5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.exit_code = None
        self.process.stdout.close()

    def send(self, method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            message["id"] = request_id
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        self.process.stdin.flush()

    def receive(self):
        # A reply that never comes ends the test with an error instead of blocking it.
        watchdog = threading.Timer(15, self.process.kill)
        watchdog.start()
        try:
            return json.loads(self.process.stdout.readline())
        finally:
            watchdog.cancel()

    def call(self, name, arguments=None, request_id=1):
        self.send("tools/call", {"name": name, "arguments": arguments or {}}, request_id)
        return self.receive()["result"]


async def test_sdk_client(port, mode):
    bridge = StdioServerParameters(command=sys.executable, args=[BRIDGE],
                                   env={**os.environ, "GIMP_MCP_PORT": str(port)})
    async with Client(bridge, mode=mode) as client:
        check(f"({mode}) connects with the version the client prefers",
              client.protocol_version == {"auto": "2026-07-28", "legacy": "2025-11-25"}[mode],
              client.protocol_version)
        listed = (await client.list_tools()).tools
        check(f"({mode}) lists the tools", len(listed) > 80, len(listed))
        r = await client.call_tool("new_canvas", {"width": 1, "height": 1, "name": "blåbær"})
        check(f"({mode}) calls a tool", not r.is_error
              and json.loads(r.content[0].text)["name"] == "blåbær", r)
        r = await client.call_tool("undo", {})
        check(f"({mode}) passes on GIMP's error", r.is_error and "nothing to undo" in r.content[0].text, r)
        text = (await client.get_prompt("gimp_iterative_workflow")).messages[0].content.text
        check(f"({mode}) passes on a prompt", text.startswith("# Iterative Workflow"), text[:50])


def canvas(name):
    return {"name": "new_canvas", "arguments": {"width": 1, "height": 1, "name": name}}


def test_order_and_cancel(port, streamed=False):
    """With streamed, calls wait until the plug-in has started to stream its reply."""
    how = "(streamed) " if streamed else ""
    stream_start = 2 * gimp_mcp_http.DISCONNECT_POLL if streamed else 0
    commands.clear()
    release.clear()
    with RawClient(port) as client:
        for i, name in enumerate(["gate", "b", "c", "d"]):
            client.send("tools/call", canvas(name), i)
        while not commands:
            time.sleep(0.01)
        time.sleep(stream_start)
        client.send("notifications/cancelled", {"requestId": 2})
        client.send("ping", request_id="p")
        check(f"{how}other requests are answered while a tool runs", client.receive()["id"] == "p")
        release.set()
        ids = [client.receive()["id"] for _ in range(3)]
        check(f"{how}tool calls run in the order they were sent, without the cancelled one",
              commands == ["gate", "b", "d"] and ids == [0, 1, 3], f"{commands} {ids}")

        # A call that GIMP already runs can't be stopped, but the client gets no reply to it.
        commands.clear()
        release.clear()
        client.send("tools/call", canvas("gate"), 10)
        while not commands:
            time.sleep(0.01)
        time.sleep(stream_start)
        client.send("notifications/cancelled", {"requestId": 10})
        client.send("tools/call", canvas("next"), 11)
        time.sleep(0.4)
        release.set()
        check(f"{how}a cancelled call that runs gets no reply, and the next one works",
              client.receive()["id"] == 11 and commands == ["gate", "next"], commands)

        client.process.stdin.write(b"{nope\n[1]\n")
        client.process.stdin.flush()
        codes = [client.receive()["error"]["code"] for _ in range(2)]
        check("lines that aren't MCP messages get errors", codes == [-32700, -32600], codes)
    check("the bridge exits when the client closes stdin", client.exit_code == 0, client.exit_code)


def test_gimp_not_running(mod):
    port = free_port()
    with RawClient(port) as client:
        client.send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                   "clientInfo": {"name": "test", "version": "1"}}, 0)
        check("without GIMP, the client can still connect",
              client.receive()["result"]["protocolVersion"] == "2025-11-25")
        client.send("notifications/initialized")
        client.send("tools/list", request_id=1)
        check("... and list the tools", len(client.receive()["result"]["tools"]) > 80)
        result = client.call("undo")
        check("... and a tool call says how to start the server", result["isError"]
              and "Tools > MCP > Start MCP Server" in result["content"][0]["text"], result)
        status = json.loads(client.call("check_server")["content"][0]["text"])
        check("... and check_server reports it", status["connected"] is False
              and "Could not connect" in status["error"], status)

        server, thread = start_server(mod, port)
        try:
            status = json.loads(client.call("check_server")["content"][0]["text"])
            check("once GIMP runs, calls work without a restart",
                  status.get("connected") is True and status["plugin_version"] == "x", status)
        finally:
            stop_server(server, thread)


def test_other_listener(name, answer, expected):
    """A tool call when something other than a current plug-in listens on the port."""
    with socket.create_server(("127.0.0.1", 0)) as listener:
        def serve():
            while True:
                try:
                    client, _ = listener.accept()
                except OSError:
                    return
                with client:
                    client.recv(65536)
                    client.sendall(answer)

        threading.Thread(target=serve, daemon=True).start()
        with RawClient(listener.getsockname()[1]) as client:
            result = client.call("undo")
            check(name, result["isError"] and expected in result["content"][0]["text"], result)


def test_stalled_request():
    """The port accepts a ping but never answers it. Tool calls and cancellations still get through."""
    called, stalled, answer = [], threading.Event(), threading.Event()

    def serve(client):
        with client:
            request = b""
            while b"\r\n\r\n" not in request or not request.endswith(b"}"):
                request += client.recv(65536)
            message = json.loads(request.split(b"\r\n\r\n", 1)[1])
            if message["method"] == "ping":
                stalled.set()
                answer.wait(20)
            else:
                called.append(message["id"])
                if message["id"] == 1:
                    time.sleep(0.5)  # 2 waits for its turn meanwhile
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {}}).encode()
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                           b"Content-Length: %d\r\n\r\n%s" % (len(body), body))

    def accept():
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=serve, args=(client,), daemon=True).start()

    with socket.create_server(("127.0.0.1", 0)) as listener:
        threading.Thread(target=accept, daemon=True).start()
        with RawClient(listener.getsockname()[1]) as client:
            client.send("ping", request_id="p")
            stalled.wait(10)
            for i in (1, 2, 3):
                client.send("tools/call", canvas(str(i)), i)
            client.send("notifications/cancelled", {"requestId": 2})
            ids = []
            try:
                ids = [client.receive()["id"] for _ in range(2)]
            except ValueError:
                pass  # no reply: receive() has stopped the bridge
            check("a stalled ping holds up neither tool calls nor a cancellation",
                  ids == [1, 3] and called == [1, 3], f"{ids} {called}")
            answer.set()
            if ids:
                check("... and is still answered later", client.receive()["id"] == "p")


def test_requests_before_the_end_of_input():
    with RawClient(free_port()) as client:
        client.send("tools/list", request_id=1)
        client.send("prompts/list", request_id=2)
        client.process.stdin.close()
        check("requests sent just before stdin closes are answered, in order",
              [client.receive()["id"] for _ in range(2)] == [1, 2])


install_gi_stub()
plugin = load_plugin()
plugin.MCPPlugin.execute_command = execute_command

port = free_port()
server, thread = start_server(plugin, port)
try:
    for mode in ("auto", "legacy"):
        anyio.run(test_sdk_client, port, mode)
    test_order_and_cancel(port)
    gimp_mcp_http.STREAM_AFTER = 0
    test_order_and_cancel(port, streamed=True)
finally:
    stop_server(server, thread)

test_stalled_request()
test_requests_before_the_end_of_input()
test_gimp_not_running(plugin)
test_other_listener("a plug-in without MCP over HTTP: says to update it",
                    b'{"status": "error", "error": "Malformed request: not JSON"}\n', "install-plugin")
test_other_listener("another program on the port: says so",
                    b"HTTP/1.1 404 Not Found\r\nContent-Type: text/html\r\nContent-Length: 2\r\n\r\nno",
                    "another program")
test_other_listener("a connection that is closed without an answer: says so", b"", "connection to GIMP was lost")
STREAM = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n: GIMP is still working\r\n\r\n"
EVENT = (b'event: message\r\ndata: {"jsonrpc": "2.0", "id": 1, "result": {"isError": true, '
         b'"content": [{"type": "text", "text": "streamed error"}]}}\r\n\r\n')
test_other_listener("a streamed reply is passed on", STREAM + EVENT, "streamed error")
test_other_listener("a stream that ends without the reply: says so", STREAM, "connection to GIMP was lost")
test_other_listener("a stream that is cut off in the reply: says so", STREAM + EVENT[:60],
                    "connection to GIMP was lost")

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
