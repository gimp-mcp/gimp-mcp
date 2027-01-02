#!/usr/bin/env python3
"""Tests for the versions the project reports (issue #94).

- PLUGIN_VERSION, SERVER_VERSION and pyproject.toml's version must match.
- check_server and get_gimp_info report the plugin's version, and check_server says when
  GIMP can't be reached.

(tests/test_mcp_http.py checks the version MCP clients see, and tests/test_stdio_bridge.py
what happens with a plugin that is too old.)

Run with: uv run tests/test_version_handshake.py
Exits 0 on pass, 1 on fail.
"""
import copy
import os
import re
import sys
import tomllib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, os.pardir)
sys.path.insert(0, ROOT)

import gimp_mcp_server as server  # noqa: E402
import gimp_mcp_tools as tools  # noqa: E402

failures = []


def check(name, condition, detail=""):
    print(f"{'PASS' if condition else 'FAIL'}: {name}{f' ({detail})' if detail and not condition else ''}")
    if not condition:
        failures.append(name)


# Versions are kept in sync. The plugin is read as text because it imports gi.
with open(os.path.join(ROOT, "pyproject.toml"), "rb") as f:
    pyproject_version = tomllib.load(f)["project"]["version"]
with open(os.path.join(ROOT, "gimp-mcp-plugin.py"), encoding="utf-8") as f:
    match = re.search(r'^PLUGIN_VERSION = "([^"]+)"', f.read(), re.MULTILINE)
plugin_version = match.group(1) if match else None

check("plugin defines PLUGIN_VERSION", plugin_version is not None)
check("SERVER_VERSION matches pyproject.toml", server.SERVER_VERSION == pyproject_version,
      f"{server.SERVER_VERSION} != {pyproject_version}")
check("PLUGIN_VERSION matches SERVER_VERSION", plugin_version == server.SERVER_VERSION,
      f"{plugin_version} != {server.SERVER_VERSION}")


def reply_with(response):
    """Make every plug-in command answer with a copy of response."""
    tools.set_command_runner(lambda command_type, params: copy.deepcopy(response))


gimp_details = {"version": {"version_method": "3.2.8"}, "directories": {"user_directory": "/tmp/gimp"},
                "mcp_plugin_version": "0.4.0"}
reply_with({"status": "success", "results": gimp_details})
s = tools.check_server()
check("check_server reports the versions of GIMP and the plugin",
      s == {"connected": True, "gimp_version": "3.2.8", "plugin_version": "0.4.0"}, str(s))
s = tools.get_gimp_info()
check("get_gimp_info returns GIMP's info", s == gimp_details, str(s))

reply_with({"status": "error", "error": "boom"})
s = tools.check_server()
check("check_server reports a get_gimp_info error, still connected",
      s["connected"] is True and "boom" in s.get("error", ""), str(s))


def unreachable(command_type, params):
    raise ConnectionError("Could not connect to GIMP")


tools.set_command_runner(unreachable)
s = tools.check_server()
check("check_server reports that GIMP can't be reached",
      s == {"connected": False, "error": "Could not connect to GIMP"}, str(s))

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
