#!/usr/bin/env python3
"""Tests for reporting a plugin/server version mismatch on every tool call (issue #112).

- While the versions match, results are unchanged, and the plugin's version is checked
  only once.
- On a mismatch, every tool reports the version_warning: as a key in dict results,
  appended to text results, as a text block after an image, and appended to errors.
- A mismatch is checked again before every call, so the warning goes away once the
  plugin is updated.
- No warning when GIMP can't be reached or get_gimp_info fails; the next call checks again.
- check_server and get_gimp_info record what they find, and don't get the warning twice.
- A call cancelled while the worker checks the version never runs its tool; one cancelled
  after its tool started still finishes, as before.

Calls go through the MCP protocol, with a fake GIMP connection. No GIMP needed.
Run with: uv run tests/test_version_warning_tools.py
Exits 0 on pass, 1 on fail.
"""
import asyncio
import json
import os
import sys
import threading

import anyio
from mcp import Client

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, os.pardir))

import gimp_mcp_server as server  # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(f"{'PASS' if condition else 'FAIL'}: {name}{f' ({detail})' if detail and not condition else ''}")
    if not condition:
        failures.append(name)


server.SERVER_VERSION = "0.4.0"

# The fake GIMP: its plugin version, whether it is reachable, and the commands it got.
gimp = {"plugin_version": "0.4.0", "reachable": True, "info_error": False, "commands": []}
# While hold_info is set, get_gimp_info waits for info_release (a slow version check).
info_started = threading.Event()
info_release = threading.Event()


class FakeConnection:
    def __init__(self, host=None, port=None):
        pass

    def connect(self):
        if not gimp["reachable"]:
            raise ConnectionError("Could not connect to GIMP")

    def send_command(self, command_type, params=None):
        self.connect()
        gimp["commands"].append(command_type)
        if command_type == "get_gimp_info":
            if gimp.get("hold_info"):
                info_started.set()
                info_release.wait(5)
            if gimp["info_error"]:
                return {"status": "error", "error": "boom"}
            return {"status": "success", "results": {"mcp_plugin_version": gimp["plugin_version"]}}
        return {"status": "success", "results": {}}


def fake_get_gimp_connection():
    conn = FakeConnection()
    conn.connect()
    return conn


server.GimpConnection = FakeConnection
server.get_gimp_connection = fake_get_gimp_connection


@server.gimp_tool(name="_test_dict")
def _test_dict() -> dict:
    return {"status": "ok"}


@server.gimp_tool(name="_test_text")
def _test_text() -> str:
    return "printed"


@server.gimp_tool(name="_test_image")
def _test_image() -> server.Image:
    return server.Image(data=b"\x89PNG fake", format="png")


@server.gimp_tool(name="_test_fail")
def _test_fail() -> dict:
    raise Exception("Unknown command type 'new_tool'")


def data(result):
    """A dict tool's result: tools annotated -> dict send it as JSON text."""
    try:
        return json.loads(result.content[0].text)
    except (IndexError, AttributeError, ValueError):
        return {}


edits = []
edit_release = threading.Event()


@server.gimp_tool(name="_test_edit")
def _test_edit(label: str, wait: bool = False) -> dict:
    edits.append(f"start {label}")
    if wait:
        edit_release.wait(5)
    edits.append(f"end {label}")
    return {"status": "ok"}


def info_checks():
    return gimp["commands"].count("get_gimp_info")


def reset(plugin_version):
    server._plugin_version.update(checked=False, warning=None)
    gimp.update(plugin_version=plugin_version, reachable=True, info_error=False, commands=[])


async def main():
    async with Client(server.mcp) as client:
        async def call(name, args=None):
            return await client.call_tool(name, args or {})

        # Matching versions.
        reset("0.4.0")
        r1 = await call("_test_dict")
        r2 = await call("_test_text")
        r3 = await call("select_all")
        check("matching: dict result unchanged",
              not r1.is_error and data(r1) == {"status": "ok"}, str(r1))
        check("matching: text result unchanged",
              not r2.is_error and r2.content[0].text == "printed", str(r2))
        check("matching: a real tool's result has no version_warning",
              not r3.is_error and "version_warning" not in data(r3), str(r3))
        check("matching: the version is checked only once", info_checks() == 1, gimp["commands"])

        # Older plugin.
        reset("0.3.9")
        r = await call("_test_dict")
        warning = data(r).get("version_warning", "")
        check("mismatch: dict result keeps its keys and gets version_warning",
              not r.is_error and data(r).get("status") == "ok"
              and "Update the plugin" in warning and "0.3.9" in warning, str(r))
        r = await call("select_all")
        check("mismatch: a real tool's result gets version_warning",
              not r.is_error and "Update the plugin" in data(r).get("version_warning", ""),
              str(r))
        r = await call("_test_text")
        text = r.content[0].text
        check("mismatch: text result is kept and the warning appended",
              not r.is_error and text.startswith("printed\n\nversion_warning: ")
              and "Update the plugin" in text, str(r))
        r = await call("_test_image")
        check("mismatch: image result gets a text block with the warning",
              not r.is_error and len(r.content) == 2 and r.content[0].type == "image"
              and r.content[1].type == "text" and "Update the plugin" in r.content[1].text, str(r))
        r = await call("_test_fail")
        check("mismatch: an error keeps its message and gets the warning",
              r.is_error and "Unknown command type 'new_tool'" in r.content[0].text
              and "version_warning: " in r.content[0].text and "Update the plugin" in r.content[0].text,
              str(r))
        check("mismatch: the version is checked before every call", info_checks() == 5, gimp["commands"])

        # Newer plugin.
        reset("0.10.0")
        r = await call("_test_dict")
        check("mismatch: newer plugin asks to update the server",
              "Update the server" in data(r).get("version_warning", ""), str(r))

        # The user updates the plugin and restarts GIMP between two calls.
        reset("0.3.9")
        await call("_test_dict")
        gimp["plugin_version"] = "0.4.0"
        r = await call("_test_dict")
        check("updated plugin: the warning goes away without restarting the server",
              data(r) == {"status": "ok"}, str(r))
        await call("_test_dict")
        check("updated plugin: no more checks once the versions match", info_checks() == 2, gimp["commands"])

        # GIMP unreachable: no warning, and the next call checks again.
        reset("0.3.9")
        gimp["reachable"] = False
        r = await call("_test_dict")
        check("unreachable: no warning", data(r) == {"status": "ok"}, str(r))
        r = await call("select_all")
        check("unreachable: the tool reports the connection error, without a warning",
              r.is_error and "Could not connect" in r.content[0].text
              and "version_warning" not in r.content[0].text, str(r))
        check("unreachable: not recorded as checked", not server._plugin_version["checked"])
        gimp["reachable"] = True
        r = await call("_test_dict")
        check("reachable again: the next call checks and warns",
              "Update the plugin" in data(r).get("version_warning", ""), str(r))

        # get_gimp_info fails: no warning.
        reset("0.3.9")
        gimp["info_error"] = True
        r = await call("_test_dict")
        check("get_gimp_info error: no warning", data(r) == {"status": "ok"}, str(r))
        check("get_gimp_info error: not recorded as checked", not server._plugin_version["checked"])

        # check_server and get_gimp_info report the versions once, and record them.
        reset("0.3.9")
        r = await call("check_server")
        sc = data(r)
        check("check_server: reports the mismatch itself, with one get_gimp_info",
              sc.get("version_ok") is False and "Update the plugin" in sc.get("version_warning", "")
              and info_checks() == 1, str(r))
        check("check_server: records the mismatch",
              server._plugin_version["checked"] and "Update the plugin" in (server._plugin_version["warning"] or ""))
        r = await call("get_gimp_info")
        check("get_gimp_info: reports the mismatch itself, with one get_gimp_info",
              "Update the plugin" in data(r).get("version_warning", "")
              and info_checks() == 2, str(r))
        gimp["plugin_version"] = "0.4.0"
        r = await call("restart_server")
        check("restart_server: records a match",
              data(r).get("version_ok") is True
              and server._plugin_version == {"checked": True, "warning": None}, str(r))
        await call("_test_dict")
        check("after check_server found a match, tools don't check again",
              info_checks() == 3, gimp["commands"])


async def wait_until(condition):
    for _ in range(500):
        if condition():
            return True
        await asyncio.sleep(0.01)
    return False


async def test_cancel():
    edit = server.mcp._tool_manager.get_tool("_test_edit").fn

    # Cancelled while the worker checks the version: the tool must not run afterwards.
    reset("0.3.9")
    edits.clear()
    info_started.clear()
    info_release.clear()
    gimp["hold_info"] = True
    task = asyncio.ensure_future(edit(label="a"))
    started = await wait_until(info_started.is_set)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    gimp["hold_info"] = False
    info_release.set()
    r = await edit(label="b")
    check("cancel during the version check: the client gets the cancellation",
          started and task.cancelled(), f"started={started} task={task}")
    check("cancel during the version check: the tool never runs, the next call does",
          edits == ["start b", "end b"] and "Update the plugin" in r.get("version_warning", ""),
          f"{edits} {r}")

    # Cancelled after the tool started: it still finishes, as before.
    edits.clear()
    edit_release.clear()
    task = asyncio.ensure_future(edit(label="c", wait=True))
    started = await wait_until(lambda: "start c" in edits)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    edit_release.set()
    await edit(label="d")
    check("cancel after the tool started: it still finishes before the next call",
          started and task.cancelled() and edits == ["start c", "end c", "start d", "end d"],
          f"started={started} {edits}")


anyio.run(main)
anyio.run(test_cancel)

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
