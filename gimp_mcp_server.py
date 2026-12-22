#!/usr/bin/env python3
# GIMP MCP Server Script — improved fork
# Adds: new_canvas, check_server, restart_server, no bitmap size restrictions

from mcp.server.mcpserver import MCPServer, Context, Image
from mcp.server.mcpserver.exceptions import ToolError
import argparse
import asyncio
import concurrent.futures
import functools
import os
import re
import shutil
import sys
import socket
import queue
import tempfile
import threading
import json
import logging
import base64
import traceback
import time
from pathlib import Path
from importlib import resources
from typing import Any, Literal

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger("GimpMCPServer")

GIMP_HOST = 'localhost'
DEFAULT_GIMP_PORT = 9877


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
        logger.warning(f"Ignoring invalid GIMP_MCP_PORT={value!r}; using {DEFAULT_GIMP_PORT}")
        return DEFAULT_GIMP_PORT
    return port


GIMP_PORT = _port_from_env()

DEFAULT_GIMP_TIMEOUT = 300.0


def _timeout_from_env():
    """GIMP_MCP_TIMEOUT: seconds to wait for GIMP to reply to one command."""
    value = os.environ.get("GIMP_MCP_TIMEOUT", "").strip()
    if not value:
        return DEFAULT_GIMP_TIMEOUT
    try:
        timeout = float(value)
    except ValueError:
        timeout = 0.0
    # Rejects nan and inf too: they make settimeout() fail or wait forever.
    if not 0 < timeout < float("inf"):
        logger.warning(f"Ignoring invalid GIMP_MCP_TIMEOUT={value!r}; using {DEFAULT_GIMP_TIMEOUT:g}")
        return DEFAULT_GIMP_TIMEOUT
    return timeout


GIMP_TIMEOUT = _timeout_from_env()

# Must match PLUGIN_VERSION in gimp-mcp-plugin.py and version in pyproject.toml
# (tests/test_version_handshake.py checks this).
SERVER_VERSION = "0.12.0"


def _parse_version(value):
    """Turn "1.2.3" into (1, 2, 3) so versions compare numerically; None if not parseable."""
    try:
        return tuple(int(part) for part in str(value).split("."))
    except ValueError:
        return None


def version_status(plugin_version):
    """Compare the GIMP plugin's reported version with this server's.

    Returns {"plugin_version", "server_version", "version_ok"}, plus a "version_warning"
    telling the user what to update when they don't match. Plugins from before the
    handshake don't report a version and count as outdated.
    """
    status = {
        "plugin_version": plugin_version,
        "server_version": SERVER_VERSION,
        "version_ok": plugin_version == SERVER_VERSION,
    }
    if status["version_ok"]:
        return status
    update_plugin = (
        f"Update the plugin: run `{install_plugin_command()}`, then restart GIMP."
    )
    plugin, server = _parse_version(plugin_version), _parse_version(SERVER_VERSION)
    if plugin_version is None:
        status["version_warning"] = (
            f"The GIMP plugin is older than this MCP server (v{SERVER_VERSION}) and doesn't "
            f"report a version, so some tools may fail. {update_plugin}"
        )
    elif plugin is not None and server is not None and plugin > server:
        status["version_warning"] = (
            f"The MCP server (v{SERVER_VERSION}) is older than the GIMP plugin "
            f"(v{plugin_version}), so some tools may fail. Update the server "
            f"({_update_server_hint()}) and restart your MCP client."
        )
    else:
        status["version_warning"] = (
            f"The GIMP plugin (v{plugin_version}) doesn't match this MCP server "
            f"(v{SERVER_VERSION}), so some tools may fail. {update_plugin}"
        )
    return status

class GimpConnection:
    def __init__(self, host=GIMP_HOST, port=GIMP_PORT):
        self.host = host
        self.port = port
        self.sock = None

    def connect(self):
        if self.sock:
            return
        try:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.settimeout(10)
            self.sock.connect((self.host, self.port))
            # 10s was too short for flattening/scaling multi-layer PSDs and 16-bit renders
            self.sock.settimeout(GIMP_TIMEOUT)
            logger.info(f"Connected to GIMP at {self.host}:{self.port}")
        except Exception as e:
            self.sock = None
            logger.error(f"Failed to connect: {e}")
            raise ConnectionError(f"Could not connect to GIMP at {self.host}:{self.port}. Ensure the MCP server is running in GIMP (Tools > MCP > Start MCP Server, or enable autostart in Tools > MCP > MCP Server Settings) and that GIMP_MCP_PORT matches its port.")

    def disconnect(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None

    def send_command(self, command_type, params=None):
        if not self.sock:
            self.connect()
        command = {"type": command_type, "params": params or {"args": []}}
        try:
            self.sock.sendall(json.dumps(command).encode('utf-8') + b'\n')
            response_data = b''
            while True:
                chunk = self.sock.recv(8192)
                if not chunk:
                    break
                response_data += chunk
                try:
                    json.loads(response_data.decode('utf-8'))
                    break
                except (json.JSONDecodeError, UnicodeDecodeError):
                    continue
            return json.loads(response_data.decode('utf-8'))
        except TimeoutError:
            logger.error(f"GIMP did not reply within {GIMP_TIMEOUT:g} s")
            raise Exception(
                f"GIMP did not reply within {GIMP_TIMEOUT:g} s. GIMP may still be running the "
                f"command, so check the image before retrying (a command that was still "
                f"waiting for an earlier one to finish is dropped, unless that one finished "
                f"at the same moment). For longer commands, set GIMP_MCP_TIMEOUT (seconds) in "
                f"your MCP client config."
            )
        except Exception as e:
            logger.error(f"Communication error: {e}")
            raise Exception(f"Error communicating with GIMP: {e}")
        finally:
            self.disconnect()

def get_gimp_connection():
    """Open a new connection for each call, so calls running at the same time
    (a cancelled call still finishing in async mode) never share a socket."""
    conn = GimpConnection()
    conn.connect()
    return conn

def _read_doc(name):
    """Read a guidance doc from docs/ in a checkout, or from the installed package.

    pyproject.toml ships docs/*.md in the wheel as the gimp_mcp_docs package.
    """
    local = Path(__file__).parent / "docs" / name
    if local.is_file():
        return local.read_text(encoding="utf-8")
    return resources.files("gimp_mcp_docs").joinpath(name).read_text(encoding="utf-8")

# MCP server
mcp = MCPServer("GimpMCP", version=SERVER_VERSION, instructions=(
    "GIMP integration through MCP — with new_canvas, check_server, restart_server. "
    "When the GIMP plugin's version differs from this server's, every tool result carries a "
    "version_warning: pass it on to the user, since some tools may fail or behave differently "
    "until they update."))

# Tool bodies block on socket I/O to the plugin, so they run on one worker thread
# instead of on the MCP server's event loop (issue #83). The event loop stays free to answer
# pings and handle cancellation while GIMP works.
#
# The single worker takes calls from a FIFO queue, so they reach GIMP one at a time, in
# the order they arrived, and never overlap. A cancelled call returns to the client at
# once: if the worker had already started the tool, GIMP still finishes the command; if
# it was still queued, or the worker was still checking the plugin's version for it
# (issue #112), the tool never runs.
_gimp_calls = queue.SimpleQueue()


def _gimp_worker():
    while True:
        future, fn, args, kwargs, check_version = _gimp_calls.get()
        if not future.set_running_or_notify_cancel():
            continue  # cancelled while queued
        try:
            warning = _plugin_version_warning() if check_version else None
            # Future.cancel() can't stop a running call, so _GimpCallWaiter.cancel()
            # sets this instead. Nothing of the tool has reached GIMP yet.
            if future.client_cancelled:
                future.set_exception(concurrent.futures.CancelledError())
                continue
            future.set_result(_run_tool(fn, args, kwargs, warning))
        except BaseException as e:
            future.set_exception(e)


# Daemon, so the process can exit even while GIMP is still working on a command.
threading.Thread(target=_gimp_worker, name="gimp-calls", daemon=True).start()


class _GimpCallWaiter(asyncio.Future):
    """What a tool wrapper awaits while its call is queued or running.

    Cancelling it cancels the queued call immediately. asyncio.wrap_future would only
    do that on the next event-loop iteration, and by then the worker may have started
    a call the client was already told is cancelled.
    """

    def __init__(self, call):
        super().__init__()
        self._call = call  # the concurrent.futures.Future the worker runs
        call.client_cancelled = False
        loop = self.get_loop()
        call.add_done_callback(lambda c: loop.call_soon_threadsafe(self._copy_outcome, c))

    def cancel(self, msg=None):
        # Tells the worker not to start the tool if it's still checking the version.
        self._call.client_cancelled = True
        self._call.cancel()  # stops the call if the worker hasn't started it yet
        return super().cancel(msg)

    def _copy_outcome(self, call):
        if self.done():
            return
        if call.cancelled():
            super().cancel()
        elif call.exception() is not None:
            self.set_exception(call.exception())
        else:
            self.set_result(call.result())


# Issue #112: with `uvx gimp-mcp-plugin@latest` the server updates whenever the MCP client
# restarts, while the plugin stays at the version last installed. Every tool call therefore
# reports a version mismatch, not only check_server and get_gimp_info: otherwise a new
# tool fails with "Unknown command type", and a new parameter or a plugin-side fix is
# silently missing.
#
# The worker thread is the only one that reads or writes this. "warning" is None while
# the versions match; "checked" says whether they have been compared yet. A match is
# checked only once per server process: a server update starts a new process, and
# install-plugin installs the plugin matching the server. A mismatch is checked again
# before every call, so the warning goes away as soon as the user updates the plugin and
# restarts GIMP, without restarting the MCP client.
_plugin_version = {"checked": False, "warning": None}


def _remember_version_status(status):
    """Record a version_status() result for the version check on later tool calls."""
    _plugin_version["checked"] = True
    _plugin_version["warning"] = status.get("version_warning")


def _plugin_version_warning():
    """The version_warning for the GIMP plugin, or None if it matches or can't be checked.

    If GIMP can't be reached, or get_gimp_info fails, there is no warning: the tool's own
    call then reports what is wrong, and the next call checks again.
    """
    if _plugin_version["checked"] and _plugin_version["warning"] is None:
        return None
    try:
        result = get_gimp_connection().send_command("get_gimp_info")
    except Exception as e:
        logger.info(f"Version check skipped: {e}")
        return None
    if not isinstance(result, dict) or result.get("status") != "success":
        return None
    results = result.get("results")
    plugin_version = results.get("mcp_plugin_version") if isinstance(results, dict) else None
    _remember_version_status(version_status(plugin_version))
    return _plugin_version["warning"]


def _add_version_warning(result, warning):
    """Return a tool's result with the version warning added, in a form its type allows."""
    if isinstance(result, dict):
        return {**result, "version_warning": warning}
    if isinstance(result, str):
        return f"{result}\n\nversion_warning: {warning}"
    if isinstance(result, Image):
        # Image tools have no output schema, so a list of content blocks is fine.
        return [result, f"version_warning: {warning}"]
    return result


def _run_tool(fn, args, kwargs, warning):
    """Run a tool body on the worker thread, adding the version warning, if any."""
    if warning is None:
        return fn(*args, **kwargs)
    try:
        result = fn(*args, **kwargs)
    except Exception as e:
        # The wrapper reports str(e) to the client.
        raise Exception(f"{e}\n\nversion_warning: {warning}") from e
    return _add_version_warning(result, warning)


def gimp_tool(*tool_args, check_version=True, **tool_kwargs):
    """Like @mcp.tool(), but runs the blocking tool body on the GIMP worker thread.

    The MCP server gets an async wrapper; the module keeps the plain sync function, so
    tools can still call each other (restart_server -> check_server) and tests can
    call them directly.

    With check_version, a call made while the GIMP plugin's version differs from the
    server's returns the version_warning along with its result or error (issue #112).
    The tools that report the versions themselves turn it off.
    """
    def decorate(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            call = concurrent.futures.Future()
            waiter = _GimpCallWaiter(call)
            _gimp_calls.put((call, fn, args, kwargs, check_version))
            try:
                return await waiter
            except Exception as e:
                # mcp 2.x shows the client only "Error executing tool X" for other
                # exceptions; a ToolError keeps the message (GIMP's error, the timeout
                # hint, ...) that the model needs.
                raise ToolError(str(e)) from e
        mcp.tool(*tool_args, **tool_kwargs)(wrapper)
        return fn
    return decorate


@gimp_tool(check_version=False)
def check_server(ctx: Context) -> dict:
    """Check whether the GIMP MCP plugin socket is reachable and responding.

    Returns a status dict:
    - connected: bool
    - host / port: where it tried
    - timeout_seconds: how long each command waits for GIMP (GIMP_MCP_TIMEOUT)
    - gimp_version: if connected successfully
    - plugin_version / server_version / version_ok: whether the GIMP plugin matches this server
    - version_warning: present when they don't match; pass it on to the user
    - error: description if not connected, or if GIMP is reachable but get_gimp_info failed
      (connected stays true and no version check is done)

    Use this before any other operation to verify the GIMP plugin is running.
    If not connected, open GIMP and run Tools > MCP > Start MCP Server.
    """
    try:
        test_conn = GimpConnection(GIMP_HOST, GIMP_PORT)
        test_conn.connect()
        result = test_conn.send_command("get_gimp_info")
    except Exception as e:
        return {"connected": False, "host": GIMP_HOST, "port": GIMP_PORT,
                "timeout_seconds": GIMP_TIMEOUT, "error": str(e)}
    if result.get("status") != "success":
        # The plugin answered, so it's reachable, but without info there's no version to
        # compare. Report the error rather than a misleading "plugin is outdated" warning.
        return {
            "connected": True,
            "host": GIMP_HOST,
            "port": GIMP_PORT,
            "timeout_seconds": GIMP_TIMEOUT,
            "error": f"get_gimp_info failed: {result.get('error', 'Unknown error')}",
        }
    results = result.get("results", {})
    version = results.get("version", {}).get("version_method", "unknown")
    status = version_status(results.get("mcp_plugin_version"))
    _remember_version_status(status)
    return {
        "connected": True,
        "host": GIMP_HOST,
        "port": GIMP_PORT,
        "timeout_seconds": GIMP_TIMEOUT,
        "gimp_version": version,
        **status,
    }


@gimp_tool(check_version=False)
def restart_server(ctx: Context) -> dict:
    """Drop and re-establish the connection to the GIMP MCP plugin.

    Use this when:
    - GIMP was restarted after Claude Code was already running
    - The socket connection dropped mid-session
    - check_server() shows not connected but GIMP is open

    Returns the new connection status (same format as check_server).
    """
    # Every call opens its own connection, so there's no shared socket to drop.
    # This runs on the GIMP worker thread (see gimp_tool), so the sleep doesn't block the event loop.
    time.sleep(0.5)
    return check_server(ctx)


@gimp_tool()
def new_canvas(
    ctx: Context,
    width: int,
    height: int,
    name: str = "Untitled",
    color_mode: str = "RGB",
    fill: str = "white",
    resolution: int = 72
) -> dict:
    """Create a new blank canvas in GIMP and open it in a display window.

    Parameters:
    - width: Canvas width in pixels
    - height: Canvas height in pixels
    - name: Name of the background layer (default: "Untitled"). It doesn't name the
            image: GIMP shows a new image as "[Untitled]" until it is saved
    - color_mode: "RGB" (default), "RGBA", "GRAY", "GRAYA"
    - fill: Fill color for the background layer. Any CSS color name or
            hex string: "white" (default), "black", "transparent",
            "#FF5733", "rgb(100,200,50)", etc.
    - resolution: DPI resolution, 1-1048576 (default: 72)

    Returns:
    - image_id: internal GIMP image ID
    - width / height: confirmed dimensions
    - color_mode: confirmed mode
    - display_opened: whether a GIMP window was opened (always false when GIMP runs
      without a GUI, e.g. gimp -i)
    - warning: present when GIMP has a GUI but the window could not be opened; the
      image was still created and other tools can use it

    Examples:
    - new_canvas(1024, 1024) — white 1024x1024 RGB canvas
    - new_canvas(1920, 1080, name="Background", fill="black")
    - new_canvas(512, 512, color_mode="RGBA", fill="transparent")
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("new_canvas", {
            "width": width,
            "height": height,
            "name": name,
            "color_mode": color_mode,
            "fill": fill,
            "resolution": resolution,
        })
        if result["status"] != "success":
            raise Exception(result.get("error", "Unknown error"))
        return result["results"]
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"Failed to create new canvas: {e}")


@gimp_tool()
def get_image_bitmap(ctx: Context, max_width: int | None = None, max_height: int | None = None, region: dict | None = None, image_index: int = 0) -> Image:
    """Get the current open image in GIMP as an Image object with optional scaling and region selection.

    No size restrictions — pass any max_width/max_height you need.
    For large images, omit max_width/max_height to get the full resolution.

    Supports two main use cases:
    1. Full image with optional scaling (pass max_width/max_height)
    2. Region extraction with optional scaling (pass region dict)

    Parameters:
    - image_index: Which open image to fetch (default: 0 = most recent)
    - max_width, max_height: Bounds for scaling (aspect-ratio preserved), at least 1.
      Either can be given alone. They only shrink: an image already within them is
      returned at its own size. Omit both for full resolution.
    - region: Dictionary with keys (origin_x, origin_y, width and height are required;
      omit region, not pass {}, for the full image):
        - origin_x, origin_y: Top-left corner of region to extract, at least 0
        - width, height: Dimensions of region to extract, at least 1
        - max_width, max_height: Optional scaling for the extracted region, at least 1;
          either one replaces the top-level bounds

    The bitmap is the visible composite (hidden and 0%-opacity layers are left out,
    blend modes and layer filters apply), as GIMP displays it: a visible channel,
    including Quick Mask, tints it. An image with nothing visible returns an
    error, as does one whose visible layers all lie outside the canvas, unless the
    layer or a group above it has a visible filter (a drop shadow can reach the
    canvas from outside it). The user's selection and clipboard are not changed.

    Examples:
    - Full image at full res: get_image_bitmap()
    - Full image scaled: get_image_bitmap(max_width=2048, max_height=2048)
    - Region: get_image_bitmap(region={"origin_x": 0, "origin_y": 0, "width": 512, "height": 512})

    Returns:
    - Image object containing PNG data in MCP-compliant format
    - Includes width, height, and base64-encoded image data

    The returned Image object automatically handles base64 encoding and MIME types
    according to the Model Context Protocol specification.

    Raises:
    - RuntimeError if no image is open, region is invalid, or export fails
    """
    try:

        logger.info("Requesting current image bitmap from GIMP...")

        conn = get_gimp_connection()
        
        # Build parameters for the bitmap request
        params = {"image_index": image_index}
        if max_width is not None:
            params["max_width"] = max_width
        if max_height is not None:
            params["max_height"] = max_height
        if region is not None:
            params["region"] = region
            
        result = conn.send_command("get_image_bitmap", params)
        if result["status"] == "success":
            # Extract the base64 image data 
            image_info = result["results"]
            base64_data = image_info["image_data"]

            as_bytes = base64.b64decode(base64_data)

            # Return as MCP Image object (base64 data will be handled automatically)
            return Image(data=as_bytes, format="png")
        else:
            raise Exception(f"GIMP error: {result.get('error', 'Unknown error')}")
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"Failed to get image bitmap: {e}")


@gimp_tool()
def get_image_metadata(ctx: Context, image_index: int = 0) -> dict:
    """Get metadata about an open image in GIMP without the bitmap data.

    Parameters:
    - image_index: Which open image to describe (default: 0 = most recent)

    Returns detailed information about the image including:
    - Image dimensions (width, height)
    - Color mode and base type
    - Number of layers and channels
    - File information if available
    - Layer structure and properties
    
    This is much faster than get_image_bitmap() since it doesn't export the actual image data.
    Perfect for when you only need to know image properties for decision making.
    
    Returns:
    - Dictionary containing comprehensive image metadata
    - Raises exception if no images are open
    """
    try:
        logger.info("Requesting current image metadata from GIMP...")
        
        conn = get_gimp_connection()
        result = conn.send_command("get_image_metadata", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        else:
            raise Exception(f"GIMP error: {result.get('error', 'Unknown error')}")
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"Failed to get image metadata: {e}")


@gimp_tool(check_version=False)
def get_gimp_info(ctx: Context) -> dict:
    """Get comprehensive information about the GIMP installation and environment.

    Returns detailed information about GIMP that AI assistants need to understand
    the current environment, including:
    - GIMP version and build information
    - Installation paths and directories
    - Available plugins and procedures
    - System configuration
    - Runtime environment details
    - timeout_seconds: how long each command waits for GIMP (GIMP_MCP_TIMEOUT)

    This information helps AI assistants provide better support and troubleshooting
    by understanding the specific GIMP setup they're working with.

    Returns:
    - Dictionary containing comprehensive GIMP environment information
    - Raises exception if GIMP connection fails
    """
    try:
        logger.info("Requesting GIMP environment information...")

        conn = get_gimp_connection()
        result = conn.send_command("get_gimp_info")
        if result["status"] == "success":
            info = result["results"]
            status = version_status(info.get("mcp_plugin_version"))
            _remember_version_status(status)
            info.update(status)
            info["timeout_seconds"] = GIMP_TIMEOUT
            return info
        else:
            raise Exception(f"GIMP error: {result.get('error', 'Unknown error')}")
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"Failed to get GIMP info: {e}")

@gimp_tool()
def get_state_snapshot(
    ctx: Context,
    image_index: int = 0,
    max_size: int = 512,
    region: dict | None = None,
    label: str = ""
) -> Image:
    """Return a live visual snapshot of the current image state — no file save needed.

    AI agents call this to get immediate visual feedback after any edit operation,
    letting them verify results and decide next steps without saving to disk.

    Parameters:
    - image_index: Which open image to snapshot (default: 0 = most recent)
    - max_size: Maximum width/height of the returned preview in pixels (default: 512,
                0 = no scaling). Only shrinks: a smaller image or region comes back
                at its own size
    - region: Optional dict {x, y, width, height} to zoom into a specific area.
              Values must be integers, not booleans. x and y default to 0 and must
              be at least 0; width and height are required and must be at least 1.
              e.g. {"x": 200, "y": 300, "width": 100, "height": 80} for mouth area
    - label: Optional annotation label (logged but not drawn — for agent bookkeeping)

    Returns:
    - RGBA PNG of the visible composite (hidden and 0%-opacity layers are left out,
      blend modes and layer filters apply), as GIMP displays it: a visible channel,
      including Quick Mask, tints it. An image with nothing visible returns an
      error, as does one whose visible layers all lie outside the canvas, unless the
      layer or a group above it has a visible filter (a drop shadow can reach the
      canvas from outside it). The user's selection and clipboard are not changed.

    Typical agent workflow:
        1. open_image / new_canvas
        2. <edit operations>
        3. get_state_snapshot()          ← see result, decide next step
        4. <more edits>
        5. get_state_snapshot(region={"x":200,"y":300,"width":100,"height":80})
        6. export_image when satisfied
    """
    try:
        if label:
            logger.info(f"[snapshot] {label}")
        # The plug-in would report this as max_width / max_height, which the
        # caller never passed
        if max_size is not None and max_size < 0:
            raise ValueError(f"max_size must be at least 0 (0 means no scaling), got {max_size}")
        params: dict = {"image_index": image_index}
        if max_size:
            params["max_width"]  = max_size
            params["max_height"] = max_size
        if region is not None:
            for key, minimum in [("x", 0), ("y", 0), ("width", 1), ("height", 1)]:
                if key in ("width", "height") and key not in region:
                    raise ValueError(f"Region parameter '{key}' is required")
                value = region.get(key, 0)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"Region parameter '{key}' must be of type int, got {type(value).__name__}")
                if value < minimum:
                    raise ValueError(f"Region parameter '{key}' must be at least {minimum}, got {value}")
            params["region"] = {
                "origin_x": region.get("x", 0),
                "origin_y": region.get("y", 0),
                "width":    region["width"],
                "height":   region["height"],
            }
        conn = get_gimp_connection()
        result = conn.send_command("get_image_bitmap", params)
        if result["status"] == "success":
            img_info  = result["results"]
            b64_data  = img_info["image_data"]
            raw_bytes = base64.b64decode(b64_data)
            return Image(data=raw_bytes, format="png")
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"get_state_snapshot failed: {e}")


@gimp_tool()
def get_context_state(ctx: Context) -> dict:
    """Get the current GIMP context state (colors, brush, settings).

    IMPORTANT: Context state can be changed by the user in GIMP UI at any time.
    Check context state before operations that depend on specific settings.

    Returns information about:
    - Foreground and background colors, as sRGB like get_pixel_color: color_hex
      ("#rrggbb"), color_rgb ([r, g, b], 0-255) and alpha (0-255); a color GIMP
      can't read has an "error" key instead
    - Current brush and its properties
    - Opacity setting (0-100%)
    - Paint/blend mode
    - Feather state and radius
    - Antialiasing state

    Use cases:
    - Verify colors before drawing operations
    - Check if feathering is enabled (avoid unwanted blurry edges)
    - Ensure correct opacity and blend mode
    - Detect if user changed settings in GIMP UI

    Returns:
    - Dictionary containing current context state
    - Raises exception if unable to get context state
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("get_context_state", params={})
        if result["status"] == "success":
            return result["results"]
        else:
            raise Exception(f"GIMP error: {result.get('error', 'Unknown error')}")
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"Failed to get context state: {e}")


@gimp_tool()
def call_api(ctx: Context, api_path: str, args: list = [], kwargs: dict = {}) -> str:
    """Call GIMP 3.2 API methods through PyGObject console.

    GIMP MCP Protocol:
    - args[0] is "pyGObject-console" to run code, or "pyGObject-eval" to evaluate expressions
    - args[1] is a list of Python code strings, run one after another
    - Commands execute in persistent context - imports and variables persist
    - Always call Gimp.displays_flush() after drawing operations

    For image operations, use get_image_bitmap()
    which return proper MCP Image objects that Claude can process directly.

    GUIDANCE PROMPTS:
    - For common operations and best practices, invoke the 'gimp_best_practices' prompt
    - For complex multi-element drawings with layers, invoke the 'gimp_iterative_workflow' prompt

    Optional Initialization Pattern:
    ["images = Gimp.get_images()", "image1 = images[0]",
     "layers = image1.get_layers()", "layer1 = layers[0]", "drawable1 = layer1"]

    Common Operations:
    - Draw line: ["Gimp.pencil(drawable1, [0, 0, 200, 200])", "Gimp.displays_flush()"]
    - Set color: ["from gi.repository import Gegl", "red_color = Gegl.Color.new('red')", 
                  "Gimp.context_set_foreground(red_color)"]
    - Draw ellipse: ["Gimp.Image.select_ellipse(image1, Gimp.ChannelOps.REPLACE, 100, 100, 30, 20)",
                     "Gimp.Drawable.edit_fill(drawable1, Gimp.FillType.FOREGROUND)",
                     "Gimp.Selection.none(image1)", "Gimp.displays_flush()"]
    - Paint curve: ["Gimp.paintbrush_default(drawable1, [50.0, 50.0, 150.0, 200.0, 250.0, 50.0, 350.0, 200.0])", 
                    "Gimp.displays_flush()"]
    - Draw bezier curve: ["path = Gimp.Path.new(image1, 'my_bezier_path')", 
                          "image1.insert_path(path, None, 0)",
                          "stroke_id = path.bezier_stroke_new_moveto(100, 100)",
                          "path.bezier_stroke_cubicto(stroke_id, 150, 50, 250, 150, 300, 100)",
                          "Gimp.Drawable.edit_stroke_item(drawable1, path)",
                          "Gimp.Selection.none(image1)", "Gimp.displays_flush()"]
    - Get open filenames: ["print([x.get_file().get_path() for x in Gimp.get_images()])"]
    - Copy layer between images: ["image1 = Gimp.get_images()[0]", "image2 = Gimp.get_images()[1]",
                                  "width = image1.get_width()", "height = image1.get_height()",
                                  "image1.select_rectangle(Gimp.ChannelOps.REPLACE, 0, 0, width, height)",
                                  "image1_layers = image1.get_selected_layers()", "drawable = image1_layers[0]",
                                  "Gimp.edit_copy([drawable])", "image2_layers = image2.get_layers()",
                                  "target_drawable = image2_layers[0]", "floating_sel = Gimp.edit_paste(target_drawable, True)[0]",
                                  "Gimp.floating_sel_anchor(floating_sel)", "Gimp.displays_flush()"]
    - New image: ["image1 = Gimp.Image.new(350, 800, Gimp.ImageBaseType.RGB)",
                  "layer1 = Gimp.Layer.new(image1, 'Background', 350, 800, Gimp.ImageType.RGB_IMAGE, 100, Gimp.LayerMode.NORMAL)",
                  "image1.insert_layer(layer1, None, 0)", "drawable1 = layer1",
                  "white_color = Gegl.Color.new('white')", "Gimp.context_set_background(white_color)",
                  "Gimp.Drawable.edit_fill(drawable1, Gimp.FillType.BACKGROUND)", "Gimp.Display.new(image1)"]
    
    Important Tips:
    - When filling layers with color, ensure layer has alpha channel using Gimp.Layer.add_alpha()
    - Use Gimp.Drawable.fill() for reliable full-layer fills
    - Build colors from hex, e.g. Gegl.Color.new("#ff8000"): Gegl reads rgb(...)/rgba(...) values as linear, so rgb(255, ...) clamps to white
    - After drawing operations, always call Gimp.displays_flush()
    - After selection operations for drawing, unselect with Gimp.Selection.none(image1)
    - A GIMP call that fails doesn't raise or show a message in GIMP: it returns False or
      None (Procedure.run() returns its status first). Check the result, and read GIMP's
      reason with Gimp.get_pdb().get_last_error()
    - Run GIMP procedures non-interactively, or they can open a dialog in GIMP and wait
      for someone to close it. When a procedure has a "run-mode" argument, set it to
      Gimp.RunMode.NONINTERACTIVE: gimp-file-save, gimp-file-load, gimp-xcf-save and
      gimp-xcf-load default to interactive. Pass it to the wrappers too, e.g.
      Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, image1, Gio.File.new_for_path(path), None)
    - Report back with print() in pyGObject-console mode (it returns what you print), or
      with the expression itself in pyGObject-eval mode (print() returns "None" there); not
      with Gimp.message(), which shows a message window in GIMP unless its Error Console is open
    - Before creating a Gimp.DrawableFilter yourself, check that the operation can be a
      layer filter: describe_filter lists the ones that can (add_filter checks this for you)

    GIMP 3.2 API Changes:
    - Use Gimp.get_images() instead of deprecated Gimp.list_images()
    - Use image.get_layers() instead of Gimp.get_active_layer()
    - gimpfu module not available in GIMP 3.2
    - Colors: Gegl.Color.new("#ff8000"). Besides hex, Gegl.Color.new() knows only the 16 basic
      HTML color names (red, navy, ...) and "transparent"/"none"; it turns any other name,
      such as "orange", into cyan without an error, so use hex
    - Full API documentation: https://developer.gimp.org/api/3.0/libgimp/

    Parameters:
    - api_path: Pass "exec"; the plugin doesn't read it
    - args: ["pyGObject-console", ["code", ...]] runs each string as Python code and
      returns what it prints, one string per entry. ["pyGObject-eval", ["expression", ...]]
      evaluates each expression and returns its value as a string (str(value)); it can
      read variables that earlier calls set. Any mode other than "pyGObject-eval" (or
      "python-fu-eval") runs code like "pyGObject-console". If a string raises, the call
      returns that error: the strings before it have run, but their output is lost.
    - kwargs: Not used

    Returns:
    - JSON list of the results, or "Error: " and the error message
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("call_api", {"api_path": api_path, "args": args, "kwargs": kwargs})
        if result["status"] == "success":
            return json.dumps(result["results"])
        else:
            return f"Error: {json.dumps(result['error'])}"
    except Exception as e:
        return f"Error: {e}"

@mcp.prompt(
    description="GIMP MCP best practices for common operations - filling shapes, bezier paths, and variable persistence"
)
def gimp_best_practices() -> str:
    """Returns guidance on best practices for GIMP operations via MCP.

    This prompt provides critical DO/DON'T patterns that help AI assistants
    and users avoid common mistakes when working with GIMP through MCP.
    """
    return _read_doc("best_practices.md")

@mcp.prompt(
    description="Iterative workflow guidance for building complex images with proper validation and layer management"
)
def gimp_iterative_workflow() -> str:
    """Returns comprehensive guidance on iterative workflow with GIMP MCP.

    This prompt teaches AI assistants how to:
    - Plan layer structures before drawing
    - Work incrementally with continuous validation
    - Self-critique using get_image_bitmap()
    - Fix problems properly instead of painting over them
    - Leverage GIMP's professional features for clean, organized work
    """
    return _read_doc("iterative_workflow.md")

# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 1 — File Operations
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def open_image(ctx: Context, file_path: str) -> dict:
    """Open an image file in GIMP and create a display window.

    Parameters:
    - file_path: Absolute path to the image file to open (PNG, JPEG, TIFF, etc.)

    Returns:
    - image_id: internal GIMP image ID
    - width / height: image dimensions in pixels
    - color_mode: RGB / Grayscale / Indexed
    - num_layers: number of layers in the image
    - display_opened: whether a GIMP display window was created (always false when
      GIMP runs without a GUI, e.g. gimp -i)
    - warning: present when GIMP has a GUI but the window could not be opened; the
      image was still opened and other tools can use it
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("open_image", {"file_path": file_path})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"open_image failed: {e}")


@gimp_tool()
def open_image_as_layer(
    ctx: Context,
    file_path: str,
    image_index: int = 0,
    layer_name: str | None = None,
    position: int = 0,
    scale: Literal["none", "fit", "canvas"] = "none",
    offset_x: int | None = None,
    offset_y: int | None = None,
) -> dict:
    """Import an image file as a new layer in an open image.

    Use this to bring another image (texture, reference, cutout, background) into
    the image being edited. No new image window is opened. Unlike GIMP's
    File > Open as Layers, which keeps a file's layers separate, the file's visible
    content always becomes one new layer: a multi-layer file (XCF, PSD, ORA) is
    merged, and transparency is kept. The layer is converted to the image's color
    mode; in an indexed image its colors are reduced to that image's palette, so
    convert the image to RGB first to keep them. An animated GIF loads as one
    visible layer per frame, so the imported layer is all frames stacked (for a GIF
    of opaque full-size frames, that looks like the last frame); multi-page files
    may behave the same way. The new layer becomes the selected layer, so tools
    that default to the selected layer act on it. If the image has a floating
    selection (a user can make one in GIMP), anchor it first, with call_api:
    Gimp.floating_sel_anchor(image.get_floating_sel()). Until then the new layer
    isn't selected, and position 0 puts it second from the top (the result reports
    the real position).

    Parameters:
    - file_path: Absolute path to the image file to import (PNG, JPEG, XCF, etc.);
      a leading "~" is expanded. Relative paths are rejected.
    - image_index: Index of the image to add the layer to (default 0)
    - layer_name: Name for the new layer (default: the file name without extension).
      GIMP adds a suffix such as " #1" if the name is taken; the result has the real name.
    - position: Stack position, 0 = top (default); larger values go further down.
      A value past the bottom puts the layer at the bottom.
    - scale: "none" = the file's own size (default); "fit" = scale up or down to fit
      inside the canvas, keeping the aspect ratio; "canvas" = stretch to the canvas size
    - offset_x, offset_y: Position of the layer's top-left corner on the canvas.
      Each one left out is centered on the canvas.

    Returns:
    - layer_name, layer_id: the new layer
    - width, height: layer size after scaling
    - offset_x, offset_y: where the layer was placed
    - position: the layer's actual stack position (0 = top)
    - source_width, source_height: the file's own dimensions
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("open_image_as_layer", {
            # Expanded here: a Snap GIMP's own home directory is not the user's.
            "file_path": os.path.expanduser(file_path),
            "image_index": image_index,
            "layer_name": layer_name,
            "position": position,
            "scale": scale,
            "offset_x": offset_x,
            "offset_y": offset_y,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"open_image_as_layer failed: {e}")


@gimp_tool()
def save_xcf(ctx: Context, file_path: str, image_index: int = 0) -> dict:
    """Save the current image as a GIMP XCF file (preserves all layers and metadata).

    Parameters:
    - file_path: Absolute path for the output .xcf file
    - image_index: Index of the image to save (default 0 = first open image)

    Returns:
    - status: "success" or "error"
    - file_path: confirmed output path
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("save_xcf", {"file_path": file_path, "image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"save_xcf failed: {e}")


@gimp_tool()
def export_image(
    ctx: Context,
    file_path: str,
    format: str = "png",
    quality: int = 90,
    flatten: bool = True,
    image_index: int = 0
) -> dict:
    """Export the current image to a raster file (PNG, JPEG, WEBP, TIFF, BMP).

    Parameters:
    - file_path: Absolute path for the output file
    - format: Output format — "png" (default), "jpeg"/"jpg", "webp", "tiff"/"tif", "bmp";
      other formats are rejected
    - quality: JPEG/WEBP quality 0-100 (default 90; ignored for PNG/TIFF/BMP)
    - flatten: Combine the visible layers into one, at canvas size, before export (default
      True). PNG, WEBP and TIFF keep transparent pixels; JPEG and BMP are flattened, so
      they get the background color. With False, the format's exporter gets the layers
      (TIFF writes each one as a page)
    - image_index: Index of the image to export (default 0)

    Returns:
    - status, file_path, format, file_size_bytes
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("export_image", {
            "file_path": file_path,
            "format": format,
            "quality": quality,
            "flatten": flatten,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"export_image failed: {e}")


@gimp_tool()
def batch_export(
    ctx: Context,
    output_dir: str,
    format: str = "png",
    quality: int = 90,
    name_pattern: str = "{name}",
    image_index: int | None = None
) -> dict:
    """Export all open images (or a specific one) to a directory.

    Parameters:
    - output_dir: Directory to write exported files into
    - format: "png" (default), "jpeg"/"jpg", "webp", "tiff"/"tif", "bmp"; other formats are rejected
    - quality: JPEG/WEBP quality 0-100 (default 90)
    - name_pattern: Filename template — use {name} for image name, {index} for position
    - image_index: If set, export only that image; omit to export all open images

    Returns:
    - exported: list of {file_path, name, width, height}
    - count: number of files written
    - errors: list of {index, error} for images that failed to export
    When no image could be exported, the call fails with each image's error instead.
    An invalid name_pattern or duplicate output names in the same resolved
    directory stop the batch before any files are written. Include {index} to
    give same-named images distinct paths.
    If a destination refers to a file already written by this batch, the later
    export is skipped and reported in errors. Other existing files can be replaced.
    """
    try:
        params: dict = {
            "output_dir": output_dir,
            "format": format,
            "quality": quality,
            "name_pattern": name_pattern,
        }
        if image_index is not None:
            params["image_index"] = image_index
        conn = get_gimp_connection()
        result = conn.send_command("batch_export", params)
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"batch_export failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 2 — Image Adjustments
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def auto_levels(ctx: Context, image_index: int = 0, layer_name: str | None = None) -> dict:
    """Automatically stretch the tonal range of an image (auto levels / auto stretch contrast).

    Parameters:
    - image_index: Index of the target image (default 0)
    - layer_name: Name of the layer to adjust; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("auto_levels", {"image_index": image_index, "layer_name": layer_name})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"auto_levels failed: {e}")


@gimp_tool()
def adjust_curves(
    ctx: Context,
    preset: str = "s_curve",
    points: list | None = None,
    channel: str = "value",
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Adjust tonal curves for a layer.

    Parameters:
    - preset: Built-in curve shape — "s_curve" (default), "lighten", "darken", "contrast"
    - points: Custom control points as [[input, output], ...] (overrides preset):
              2-1024 points, each value 0-255, inputs in any order but no two
              alike. A flat list [input, output, input, output, ...] works too.
              Anything else is an error, and the layer is left as it was.
    - channel: "value" (all), "red", "green", "blue", "alpha". "alpha" needs a layer
               with an alpha channel; "red", "green" and "blue" need an RGB layer.
               An indexed layer is an error: convert the image first.
    - image_index: Target image index (default 0)
    - layer_name: Layer to adjust; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("adjust_curves", {
            "preset": preset,
            "points": points,
            "channel": channel,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"adjust_curves failed: {e}")


@gimp_tool()
def adjust_brightness_contrast(
    ctx: Context,
    brightness: int = 0,
    contrast: int = 0,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Adjust brightness and contrast of a layer.

    Parameters:
    - brightness: -127 to +127 (default 0)
    - contrast: -127 to +127 (default 0)
    - image_index: Target image index (default 0)
    - layer_name: Layer to adjust; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("adjust_brightness_contrast", {
            "brightness": brightness,
            "contrast": contrast,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"adjust_brightness_contrast failed: {e}")


@gimp_tool()
def adjust_hue_saturation(
    ctx: Context,
    hue: float = 0,
    saturation: float = 0,
    lightness: float = 0,
    color_range: str = "all",
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Adjust hue, saturation, and lightness of a layer.

    Parameters:
    - hue: Hue rotation -180 to +180 (default 0)
    - saturation: Saturation shift -100 to +100 (default 0)
    - lightness: Lightness shift -100 to +100 (default 0)
    - color_range: "all", "red", "yellow", "green", "cyan", "blue", "magenta" (default "all")
    - image_index: Target image index (default 0)
    - layer_name: Layer to adjust; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("adjust_hue_saturation", {
            "hue": hue,
            "saturation": saturation,
            "lightness": lightness,
            "color_range": color_range,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"adjust_hue_saturation failed: {e}")


@gimp_tool()
def adjust_color_balance(
    ctx: Context,
    cyan_red: float = 0,
    magenta_green: float = 0,
    yellow_blue: float = 0,
    range: str = "midtones",
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Adjust color balance (shadows / midtones / highlights) of a layer.

    Parameters:
    - cyan_red: -100 to +100 (negative = cyan, positive = red; default 0)
    - magenta_green: -100 to +100 (default 0)
    - yellow_blue: -100 to +100 (default 0)
    - range: "shadows", "midtones" (default), "highlights"
    - image_index: Target image index (default 0)
    - layer_name: Layer to adjust; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("adjust_color_balance", {
            "cyan_red": cyan_red,
            "magenta_green": magenta_green,
            "yellow_blue": yellow_blue,
            "range": range,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"adjust_color_balance failed: {e}")


@gimp_tool()
def sharpen(
    ctx: Context,
    amount: float = 50.0,
    radius: float = 3.0,
    threshold: int = 0,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Sharpen a layer using unsharp mask.

    Parameters:
    - amount: Sharpening strength in percent, 0-30000 (default 50.0)
    - radius: Blur radius for the mask in pixels, 0-1500 (default 3.0)
    - threshold: Minimum difference before sharpening is applied, a whole number 0-255
      (default 0)
    - image_index: Target image index (default 0)
    - layer_name: Layer to sharpen; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("sharpen", {
            "amount": amount,
            "radius": radius,
            "threshold": threshold,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"sharpen failed: {e}")


@gimp_tool()
def blur(
    ctx: Context,
    radius_x: float = 5.0,
    radius_y: float = 5.0,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Apply Gaussian blur to a layer.

    Parameters:
    - radius_x: Horizontal blur radius in pixels, 0-1500 (default 5.0)
    - radius_y: Vertical blur radius in pixels, 0-1500 (default 5.0)
    - image_index: Target image index (default 0)
    - layer_name: Layer to blur; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("blur", {
            "radius_x": radius_x,
            "radius_y": radius_y,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"blur failed: {e}")


@gimp_tool()
def denoise(
    ctx: Context,
    strength: int = 50,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Reduce noise in a layer using GEGL noise-reduction.

    Parameters:
    - strength: Noise reduction strength 0-100 (default 50)
    - image_index: Target image index (default 0)
    - layer_name: Layer to denoise; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("denoise", {
            "strength": strength,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"denoise failed: {e}")


@gimp_tool()
def desaturate(
    ctx: Context,
    mode: str = "luminosity",
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Convert a layer to grayscale (desaturate).

    The image stays RGB. A grayscale layer is already gray: it is left as it is, and the
    call succeeds. An indexed image is an error; convert it first (convert_color_mode RGB).

    Parameters:
    - mode: Desaturation algorithm — "luminosity" (default), "luma", "average", "lightness"
    - image_index: Target image index (default 0)
    - layer_name: Layer to desaturate; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("desaturate", {
            "mode": mode,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"desaturate failed: {e}")


@gimp_tool()
def invert_colors(
    ctx: Context,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Invert all colors in a layer (create a negative).

    Parameters:
    - image_index: Target image index (default 0)
    - layer_name: Layer to invert; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("invert_colors", {
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"invert_colors failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 3 — Resize & Transform
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def scale_image(
    ctx: Context,
    width: int,
    height: int,
    interpolation: str = "cubic",
    image_index: int = 0
) -> dict:
    """Scale an image to exact pixel dimensions.

    Parameters:
    - width: Target width in pixels
    - height: Target height in pixels
    - interpolation: "cubic" (default), "linear", "none"
    - image_index: Target image index (default 0)

    Returns: {status, width, height}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("scale_image", {
            "width": width,
            "height": height,
            "interpolation": interpolation,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"scale_image failed: {e}")


@gimp_tool()
def scale_to_fit(
    ctx: Context,
    max_width: int,
    max_height: int,
    interpolation: str = "cubic",
    image_index: int = 0
) -> dict:
    """Scale an image to fit within a bounding box, preserving aspect ratio.

    Parameters:
    - max_width: Maximum allowed width in pixels
    - max_height: Maximum allowed height in pixels
    - interpolation: "cubic" (default), "linear", "none"
    - image_index: Target image index (default 0)

    Returns: {status, width, height} — final dimensions after scaling
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("scale_to_fit", {
            "max_width": max_width,
            "max_height": max_height,
            "interpolation": interpolation,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"scale_to_fit failed: {e}")


@gimp_tool()
def crop_to_selection(
    ctx: Context,
    autocrop: bool = False,
    image_index: int = 0
) -> dict:
    """Crop the image canvas to the current selection bounds.

    The selection itself stays. With no selection (and autocrop off) this returns
    an error and changes nothing.

    Parameters:
    - autocrop: If True, auto-detect crop bounds instead of using selection (default False)
    - image_index: Target image index (default 0)

    Returns: {status, x, y, width, height}: the selection's bounds that the image
    was cropped to. With autocrop, only {status, cropped, width, height}: the image's new size,
    and cropped=False (image left unchanged) when there was nothing to trim.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("crop_to_selection", {
            "autocrop": autocrop,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"crop_to_selection failed: {e}")


@gimp_tool()
def crop_to_rect(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    image_index: int = 0
) -> dict:
    """Crop the image canvas to an explicit rectangle.

    Parameters:
    - x, y: Top-left corner of the crop rectangle
    - width, height: Dimensions of the crop rectangle
    - image_index: Target image index (default 0)

    Returns: {status, x, y, width, height}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("crop_to_rect", {
            "x": x,
            "y": y,
            "width": width,
            "height": height,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"crop_to_rect failed: {e}")


@gimp_tool()
def rotate_image(
    ctx: Context,
    angle: float,
    image_index: int = 0
) -> dict:
    """Rotate the entire image.

    Parameters:
    - angle: Rotation in degrees, clockwise (negative = counter-clockwise).
             Multiples of 90 rotate losslessly. Other angles rotate every
             layer, channel, path and the selection about the image centre with
             interpolation, and resize the canvas to fit the rotated image; the
             uncovered corners are transparent. Layers are kept (nothing is
             flattened). A layer, channel or path with locked contents or
             position is an error, and the image is left unchanged.
    - image_index: Target image index (default 0)

    Returns status dict with the angle and the new width and height.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("rotate_image", {
            "angle": angle,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"rotate_image failed: {e}")


@gimp_tool()
def flip_image(
    ctx: Context,
    direction: str = "horizontal",
    image_index: int = 0
) -> dict:
    """Flip the entire image horizontally or vertically.

    Parameters:
    - direction: "horizontal" (default) or "vertical"
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("flip_image", {
            "direction": direction,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"flip_image failed: {e}")


@gimp_tool()
def resize_canvas(
    ctx: Context,
    width: int,
    height: int,
    anchor: str = "center",
    fill: str = "transparent",
    image_index: int = 0
) -> dict:
    """Resize the image canvas without scaling the content.

    Parameters:
    - width, height: New canvas dimensions in pixels
    - anchor: Position of existing content — "center" (default), "top-left", "top",
              "top-right", "left", "right", "bottom-left", "bottom", "bottom-right"
    - fill: Color for new canvas areas — CSS color or "transparent"
    - image_index: Target image index (default 0)

    Returns: {status, width, height, offset_x, offset_y}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("resize_canvas", {
            "width": width,
            "height": height,
            "anchor": anchor,
            "fill": fill,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"resize_canvas failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 4 — Selections
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def select_rectangle(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    operation: str = "replace",
    feather: float = 0,
    image_index: int = 0
) -> dict:
    """Create a rectangular selection.

    Parameters:
    - x, y: Top-left corner of the selection
    - width, height: Dimensions of the selection
    - operation: "replace" (default), "add", "subtract", "intersect"
    - feather: Feather radius in pixels, 0 or more (default 0 = no feather)
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("select_rectangle", {
            "x": x, "y": y, "width": width, "height": height,
            "operation": operation, "feather": feather, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"select_rectangle failed: {e}")


@gimp_tool()
def select_ellipse(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    operation: str = "replace",
    feather: float = 0,
    image_index: int = 0
) -> dict:
    """Create an elliptical selection.

    Parameters:
    - x, y: Top-left corner of the bounding box
    - width, height: Bounding box dimensions
    - operation: "replace" (default), "add", "subtract", "intersect"
    - feather: Feather radius in pixels, 0 or more (default 0 = no feather)
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("select_ellipse", {
            "x": x, "y": y, "width": width, "height": height,
            "operation": operation, "feather": feather, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"select_ellipse failed: {e}")


@gimp_tool()
def select_by_color(
    ctx: Context,
    color: str,
    threshold: int = 15,
    operation: str = "replace",
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Select regions by color similarity.

    The threshold is a color-similarity tolerance in 0-255 sRGB units: a pixel
    is selected when its color is within that distance of the target. The
    selection is global to the sampled layer, so a higher threshold also
    selects other regions with similar colors — a black shape over a gray
    background selects the background too at threshold 128. Inspect the
    selection after raising the threshold. The threshold is also not a hard
    cutoff: GIMP's antialiasing may partially select pixels whose color is
    slightly beyond it.

    For a shape blended into the sampled layer, its anti-aliased edges are a
    gradient between the target and the surrounding color, so at the default
    threshold 15 only the solid core of the shape is selected and its
    anti-aliased fringe is missed. To select a full anti-aliased shape, raise
    the threshold toward 128 and/or follow with modify_selection (operation
    "grow") to bridge the fringe. A shape drawn on a transparent part of the
    layer is different: its fringe pixels are its own color at partial opacity,
    which may already match the target at the default threshold.

    Parameters:
    - color: Target color as CSS name, hex (#rrggbb), or rgb() string
    - threshold: Color similarity tolerance in 0-255 sRGB units, a whole number
      (default 15); see above for anti-aliased edges and similar colors
    - operation: "replace" (default), "add", "subtract", "intersect"
    - image_index: Target image index (default 0)
    - layer_name: Layer to sample from; defaults to the selected layer, else the top layer

    Returns an error, and leaves the selection as it was, when no pixel of the
    layer matches the color.

    Returns: {status, has_selection, x, y, width, height} — the bounds of the
    resulting selection; x/y/width/height are left out when subtract or
    intersect leaves nothing selected.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("select_by_color", {
            "color": color,
            "threshold": threshold,
            "operation": operation,
            "image_index": image_index,
            "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"select_by_color failed: {e}")


@gimp_tool()
def select_all(ctx: Context, image_index: int = 0) -> dict:
    """Select the entire image canvas.

    Parameters:
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("select_all", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"select_all failed: {e}")


@gimp_tool()
def select_none(ctx: Context, image_index: int = 0) -> dict:
    """Remove / deselect all selections.

    Parameters:
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("select_none", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"select_none failed: {e}")


@gimp_tool()
def invert_selection(ctx: Context, image_index: int = 0) -> dict:
    """Invert the current selection (select what is not selected).

    Parameters:
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("invert_selection", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"invert_selection failed: {e}")


@gimp_tool()
def modify_selection(
    ctx: Context,
    operation: str,
    amount: float = 0,
    image_index: int = 0
) -> dict:
    """Grow, shrink, feather, border, or sharpen the current selection.

    Parameters:
    - operation: "grow", "shrink", "feather", "border", "sharpen"
    - amount: Pixel radius, 0 or more (default 0): a whole number for
      grow/shrink/border, any number for feather; ignored for sharpen
    - image_index: Target image index (default 0)

    Returns {status, has_selection}, plus x, y, width, height (the selection's
    bounds) when something is still selected. A shrink or border can leave
    nothing selected, and on an empty selection the operations do nothing;
    has_selection is then false.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("modify_selection", {
            "operation": operation,
            "amount": amount,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"modify_selection failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 5 — Layer Operations
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def create_layer(
    ctx: Context,
    name: str = "New Layer",
    width: int | None = None,
    height: int | None = None,
    fill: str = "transparent",
    opacity: float = 100,
    blend_mode: str = "NORMAL",
    position: int = -1,
    image_index: int = 0
) -> dict:
    """Create and insert a new layer into an image.

    Parameters:
    - name: Layer name (default "New Layer")
    - width, height: Layer dimensions in pixels, from 1 to 524288 inclusive;
      omitted or None values use the corresponding image dimension. Zero is invalid.
    - fill: Initial fill — "transparent" (default), "white", "black", or any CSS color;
      it covers the whole layer, whatever the selection
    - opacity: Layer opacity 0-100 (default 100)
    - blend_mode: NORMAL (default), MULTIPLY, SCREEN, OVERLAY, DARKEN, LIGHTEN, DODGE,
      BURN, HARD_LIGHT, SOFT_LIGHT, DIFFERENCE, HUE, SATURATION, COLOR, LUMINOSITY,
      or DISSOLVE, or any other GIMP layer mode by name (ADDITION, SUBTRACT, DIVIDE,
      GRAIN_EXTRACT, NORMAL_LEGACY, ...). Names are case-insensitive and accept spaces or
      hyphens for underscores. LUMINOSITY means HSV Value; LUMINANCE is GIMP's separate
      Luminance mode. GIMP_MCP_PROTOCOL.md ("Blend mode names") lists every name. A mode
      GIMP refuses on a layer (BEHIND, BEHIND_LEGACY, COLOR_ERASE_LEGACY, REPLACE,
      OVERWRITE) is an error, and so is one GIMP changes on a new layer (PASS_THROUGH).
      OVERLAY_LEGACY is an error too: GIMP treats it as SOFTLIGHT_LEGACY, so use that.
    - position: 0 or more = index among the image's top-level layers, counted from
      the top (0 = top); a value past the bottom puts the layer at the bottom.
      -1 (default) = directly above the selected layer, inside its group if it is in
      one; if a group is selected, at the top inside it. With several selected:
      above the highest if they are non-group layers with the same parent; at the
      top inside a selected group if the others are non-group layers directly
      inside it; otherwise, or with nothing selected, at the top of the image.
      Other negative values are rejected.
      The new layer becomes the selected layer. If the image has a floating
      selection (a user can make one in GIMP), anchor it first, with call_api:
      Gimp.floating_sel_anchor(image.get_floating_sel()). Until then the new layer
      isn't selected, and position 0 puts it second from the top.
    - image_index: Target image index (default 0)

    Returns: {layer_name, layer_id, width, height, position, parent}; position is where
    the layer landed (0 = top), which can differ from the value passed in. parent is
    the name of the layer group it went into (only possible with -1), and position is
    then its index in that group; null at the top level.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("create_layer", {
            "name": name, "width": width, "height": height,
            "fill": fill, "opacity": opacity, "blend_mode": blend_mode,
            "position": position, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"create_layer failed: {e}")


@gimp_tool()
def duplicate_layer(
    ctx: Context,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Duplicate a layer and insert the copy directly above it, in the same layer group.

    Parameters:
    - layer_name: Name of the layer to duplicate, also inside a layer group; defaults to
      the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns: {layer_name, layer_id}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("duplicate_layer", {
            "layer_name": layer_name,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"duplicate_layer failed: {e}")


@gimp_tool()
def delete_layer(
    ctx: Context,
    layer_name: str | None = None,
    layer_index: int | None = None,
    image_index: int = 0
) -> dict:
    """Delete a layer from an image.

    Parameters:
    - layer_name: Name of the layer to delete, also inside a layer group
    - layer_index: Position of the layer among the image's top-level layers, 0 = top
      (alternative to layer_name)
    - image_index: Target image index (default 0)

    Provide either layer_name or layer_index. If neither is given, defaults to the
    selected layer, else the top layer.

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("delete_layer", {
            "layer_name": layer_name,
            "layer_index": layer_index,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"delete_layer failed: {e}")


@gimp_tool()
def rename_layer(
    ctx: Context,
    new_name: str,
    old_name: str | None = None,
    layer_index: int | None = None,
    image_index: int = 0
) -> dict:
    """Rename a layer.

    Parameters:
    - new_name: New name for the layer
    - old_name: Current name of the layer to rename, also inside a layer group
    - layer_index: Position of the layer among the image's top-level layers, 0 = top
      (alternative to old_name)
    - image_index: Target image index (default 0)

    Returns: {old_name, new_name}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("rename_layer", {
            "old_name": old_name,
            "layer_index": layer_index,
            "new_name": new_name,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"rename_layer failed: {e}")


@gimp_tool()
def set_layer_properties(
    ctx: Context,
    layer_name: str | None = None,
    layer_index: int | None = None,
    opacity: float | None = None,
    blend_mode: str | None = None,
    visible: bool | None = None,
    image_index: int = 0
) -> dict:
    """Set properties on an existing layer.

    Parameters:
    - layer_name / layer_index: Identify the layer; layer_name also finds layers inside
      groups, and layer_index is its position among the image's top-level layers, 0 = top
      (defaults to the selected layer, else the top layer)
    - opacity: New opacity 0-100 (omit to leave unchanged)
    - blend_mode: NORMAL, MULTIPLY, SCREEN, OVERLAY, DARKEN, LIGHTEN, DODGE, BURN,
      HARD_LIGHT, SOFT_LIGHT, DIFFERENCE, HUE, SATURATION, COLOR, LUMINOSITY, or
      DISSOLVE, or any other GIMP layer mode by name (ADDITION, SUBTRACT, DIVIDE,
      GRAIN_EXTRACT, NORMAL_LEGACY, ...), including every name list_layers reports.
      Names are case-insensitive and accept spaces or hyphens for underscores.
      LUMINOSITY means HSV Value; LUMINANCE is GIMP's separate Luminance mode.
      GIMP_MCP_PROTOCOL.md ("Blend mode names") lists every name. BEHIND, BEHIND_LEGACY,
      COLOR_ERASE_LEGACY, REPLACE and OVERWRITE are errors on a layer, and PASS_THROUGH
      works on a layer group only (GIMP's error is returned for any other layer).
      OVERLAY_LEGACY is an error too: GIMP treats it as SOFTLIGHT_LEGACY, so use that.
      Omit or pass an empty string to leave unchanged.
    - visible: True/False visibility (omit to leave unchanged)
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("set_layer_properties", {
            "layer_name": layer_name, "layer_index": layer_index,
            "opacity": opacity, "blend_mode": blend_mode,
            "visible": visible, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"set_layer_properties failed: {e}")


@gimp_tool()
def reorder_layer(
    ctx: Context,
    new_position: int,
    layer_name: str | None = None,
    layer_index: int | None = None,
    image_index: int = 0
) -> dict:
    """Move a layer to a new stack position.

    Parameters:
    - new_position: Target stack index among the layer's siblings, counted from the
      top: 0 = top, 1 = second from the top, and so on; a value past the bottom moves
      the layer to the bottom, and a negative value moves it to the top. A layer inside
      a layer group stays in that group, and new_position is its index there.
    - layer_name / layer_index: Identify the layer (defaults to the selected layer;
      if several are selected, any one of them, so select only one). layer_name also
      finds layers inside groups; layer_index counts only the image's top-level
      layers, 0 = top. A layer just made by create_layer is already selected. But
      while the image has a floating selection, that is always the selected layer,
      so leaving both out moves it. Anchor it before calling create_layer: anchoring
      afterwards selects the layer it was pasted on, not the new one.
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("reorder_layer", {
            "layer_name": layer_name, "layer_index": layer_index,
            "new_position": new_position, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"reorder_layer failed: {e}")


@gimp_tool()
def flatten_image(ctx: Context, image_index: int = 0) -> dict:
    """Flatten all layers into a single background layer.

    Parameters:
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("flatten_image", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"flatten_image failed: {e}")


@gimp_tool()
def merge_visible_layers(ctx: Context, image_index: int = 0) -> dict:
    """Merge all visible layers into a single layer.

    Parameters:
    - image_index: Target image index (default 0)

    Returns: {layer_name, layer_id}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("merge_visible_layers", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"merge_visible_layers failed: {e}")


@gimp_tool()
def list_layers(ctx: Context, image_index: int = 0) -> dict:
    """List all layers in an image with their properties.

    Parameters:
    - image_index: Target image index (default 0)

    Returns: {layers: [{index, name, id, visible, opacity, blend_mode, width, height,
    has_alpha, offsets: [x, y]}], count}. blend_mode is a name create_layer and
    set_layer_properties take (NORMAL, MULTIPLY, ...); a mode they don't take is
    named after GIMP's (ADDITION, NORMAL_LEGACY, ...).
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("list_layers", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"list_layers failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 6 — Color & Paint
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def fill_layer(
    ctx: Context,
    color: str,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Fill an entire layer with a solid color.

    Parameters:
    - color: Fill color as CSS name, hex, or rgb() string; a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - layer_name: Layer to fill; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Fills the whole layer, also any part outside the canvas, whatever is selected,
    and leaves the selection as it was (fill_selection fills only the selection). A layer with locked alpha keeps its
    transparent pixels transparent.

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("fill_layer", {
            "color": color, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"fill_layer failed: {e}")


@gimp_tool()
def fill_selection(
    ctx: Context,
    color: str | None = None,
    fill_type: str | None = None,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Fill the current selection with a color or fill type.

    Returns an error when nothing is selected; use fill_layer to fill a
    whole layer.

    Parameters:
    - color: Fill color as CSS name, hex, or rgb() string. Used unless fill_type is
             "background", "pattern" or "transparent"; omit it to fill with the
             current foreground color (opaque). A translucent color (rgba(),
             #rrggbbaa) blends over the pixels; alpha 0 is an error
    - fill_type: "foreground" (default), "background", "pattern", or "transparent"
                 (clears the selected pixels)
    - image_index: Target image index (default 0)
    - layer_name: Target layer; defaults to the selected layer, else the top layer

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("fill_selection", {
            "color": color, "fill_type": fill_type,
            "image_index": image_index, "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"fill_selection failed: {e}")


@gimp_tool()
def set_colors(
    ctx: Context,
    foreground: str | None = None,
    background: str | None = None
) -> dict:
    """Set the GIMP foreground and/or background color.

    Parameters:
    - foreground: New foreground color (CSS name, hex, rgb()); omit to leave unchanged
    - background: New background color; omit to leave unchanged

    Returns: {foreground, background} confirmation dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("set_colors", {
            "foreground": foreground, "background": background,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"set_colors failed: {e}")


@gimp_tool()
def draw_line(
    ctx: Context,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    color: str | None = None,
    width: float = 2.0,
    tool: str = "pencil",
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Draw a straight line on a layer.

    Parameters:
    - x1, y1: Start point
    - x2, y2: End point
    - color: Stroke color (CSS / hex / rgb); uses current foreground if omitted;
             a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - width: Stroke width in pixels, 1-10000 (default 2.0)
    - tool: "pencil" (default, hard edge) or "paintbrush" (soft edge)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("draw_line", {
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "color": color, "width": width, "tool": tool,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"draw_line failed: {e}")


@gimp_tool()
def draw_rectangle(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    color: str | None = None,
    line_width: float = 2.0,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Draw a rectangle outline (stroke only) on a layer.

    Parameters:
    - x, y: Top-left corner
    - width, height: Rectangle dimensions
    - color: Stroke color; uses current foreground if omitted; a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - line_width: Stroke width in pixels, more than 0 and at most 2000 (default 2.0)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("draw_rectangle", {
            "x": x, "y": y, "width": width, "height": height,
            "color": color, "line_width": line_width,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"draw_rectangle failed: {e}")


@gimp_tool()
def draw_ellipse(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    color: str | None = None,
    line_width: float = 2.0,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Draw an ellipse outline (stroke only) on a layer.

    Parameters:
    - x, y: Top-left corner of the bounding box
    - width, height: Bounding box dimensions
    - color: Stroke color; uses current foreground if omitted; a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - line_width: Stroke width in pixels, more than 0 and at most 2000 (default 2.0)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("draw_ellipse", {
            "x": x, "y": y, "width": width, "height": height,
            "color": color, "line_width": line_width,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"draw_ellipse failed: {e}")


@gimp_tool()
def fill_rectangle(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    color: str,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Fill a rectangular region with a solid color.

    Parameters:
    - x, y: Top-left corner
    - width, height: Rectangle dimensions
    - color: Fill color (CSS name, hex, or rgb() string); a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("fill_rectangle", {
            "x": x, "y": y, "width": width, "height": height,
            "color": color, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"fill_rectangle failed: {e}")


@gimp_tool()
def fill_ellipse(
    ctx: Context,
    x: int,
    y: int,
    width: int,
    height: int,
    color: str,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Fill an elliptical region with a solid color.

    Parameters:
    - x, y: Top-left corner of the bounding box
    - width, height: Bounding box dimensions
    - color: Fill color (CSS name, hex, or rgb() string); a translucent color (rgba(), #rrggbbaa) blends over the pixels; alpha 0 is an error
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("fill_ellipse", {
            "x": x, "y": y, "width": width, "height": height,
            "color": color, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"fill_ellipse failed: {e}")


@gimp_tool()
def gradient_fill(
    ctx: Context,
    color1: str = "black",
    color2: str = "white",
    x1: float = 0,
    y1: float = 0,
    x2: float | None = None,
    y2: float | None = None,
    gradient_type: str = "linear",
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Fill a layer or selection with a gradient.

    Parameters:
    - color1: Start color (default "black")
    - color2: End color (default "white")
    - x1, y1: Gradient start point in image coordinates, also on a layer moved
      away from the image's corner (default top-left 0,0)
    - x2, y2: Gradient end point in image coordinates (defaults to bottom-right of image)
    - gradient_type: "linear" (default) or "radial"
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("gradient_fill", {
            "color1": color1, "color2": color2,
            "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "gradient_type": gradient_type,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"gradient_fill failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 7 — Text
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def add_text(
    ctx: Context,
    text: str,
    x: int = 0,
    y: int = 0,
    font: str = "Sans-serif",
    size: int = 24,
    color: str = "black",
    image_index: int = 0
) -> dict:
    """Add a text layer to an image.

    Parameters:
    - text: The text string to render
    - x, y: Position of the text layer's top-left corner (default 0, 0)
    - font: Font name, as listed by list_fonts (default "Sans-serif"). Common
      GIMP 2 aliases (such as "Sans") resolve to their GIMP 3 names; an unknown
      name falls back to a default font and adds a warning to the result.
    - size: Font size in pixels, above 0 and at most 8192 (default 24)
    - color: Text color (CSS name, hex, or rgb() string; default "black")
    - image_index: Target image index (default 0)

    Returns: {layer_name, layer_id, text_width, text_height, position, font},
    plus requested_font when it differs from font and warning when a fallback
    font was substituted.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("add_text", {
            "text": text, "x": x, "y": y,
            "font": font, "size": size, "color": color,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"add_text failed: {e}")


@gimp_tool()
def edit_text(
    ctx: Context,
    layer_name: str,
    text: str | None = None,
    font: str | None = None,
    size: float | None = None,
    color: str | None = None,
    image_index: int = 0
) -> dict:
    """Edit an existing text layer's content or formatting.

    Parameters:
    - layer_name: Name of the text layer to edit
    - text: New text content (omit to leave unchanged; pass an empty string to clear it)
    - font: New font name, as listed by list_fonts (omit, or pass an empty name,
      to leave unchanged). Common GIMP 2 aliases resolve to their GIMP 3 names; an unknown name falls
      back to a default font and adds a warning to the result.
    - size: New font size in pixels, above 0 and at most 8192 (omit to leave unchanged)
    - color: New text color (omit to leave unchanged)
    - image_index: Target image index (default 0)

    Returns {status, layer_name}, plus font (the applied font) when a font name was
    given, requested_font when it differs from font, and warning when a fallback font
    was substituted. layer_name is the layer's name after the edit: GIMP names a text
    layer after its text until it is renamed, so new text renames such a layer; a
    renamed layer keeps its name. A layer that isn't a text layer is an error, and
    nothing changes.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("edit_text", {
            "layer_name": layer_name, "text": text,
            "font": font, "size": size, "color": color,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"edit_text failed: {e}")


@gimp_tool()
def list_fonts(ctx: Context, filter: str | None = None) -> dict:
    """List available fonts installed in GIMP.

    Parameters:
    - filter: Optional string to filter font names (case-insensitive substring match)

    Returns: {fonts: [font_name, ...], count}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("list_fonts", {"filter": filter})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"list_fonts failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 8 — Filters & Effects
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def apply_drop_shadow(
    ctx: Context,
    offset_x: int = 5,
    offset_y: int = 5,
    blur_radius: float = 10,
    color: str = "black",
    opacity: float = 60,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Apply a drop shadow effect to a layer.

    Parameters:
    - offset_x, offset_y: Shadow offset in pixels (default 5, 5)
    - blur_radius: Shadow softness radius (default 10)
    - color: Shadow color (default "black"); its alpha scales opacity
             (rgba(0,0,0,0.5) at opacity 60 gives 30)
    - opacity: Shadow opacity 0-100 (default 60)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_drop_shadow", {
            "offset_x": offset_x, "offset_y": offset_y,
            "blur_radius": blur_radius, "color": color, "opacity": opacity,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_drop_shadow failed: {e}")


@gimp_tool()
def apply_gaussian_blur(
    ctx: Context,
    radius: float = 5.0,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Apply Gaussian blur as a destructive filter operation.

    Parameters:
    - radius: Blur radius in pixels, 0-1500 (default 5.0)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_gaussian_blur", {
            "radius": radius, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_gaussian_blur failed: {e}")


@gimp_tool()
def apply_pixelate(
    ctx: Context,
    block_size: int = 10,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Pixelate a layer using a mosaic/block effect.

    Parameters:
    - block_size: Size of each mosaic block in pixels, 1-2147483647 (default 10)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_pixelate", {
            "block_size": block_size, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_pixelate failed: {e}")


@gimp_tool()
def apply_emboss(
    ctx: Context,
    azimuth: float = 315,
    elevation: float = 45,
    depth: float = 2,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Apply an emboss (bas-relief) effect to a layer.

    Parameters:
    - azimuth: Light direction in degrees 0-360 (default 315 = top-left)
    - elevation: Light elevation angle 0-180; 90 = light from straight above (default 45)
    - depth: Effect depth/intensity, 1-100 (default 2)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_emboss", {
            "azimuth": azimuth, "elevation": elevation, "depth": depth,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_emboss failed: {e}")


@gimp_tool()
def apply_vignette(
    ctx: Context,
    softness: float = 0.8,
    shape: str = "circle",
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Apply a vignette darkening effect around the edges of a layer.

    Parameters:
    - softness: Edge softness / fade width, 0.0-1.0 (default 0.8)
    - shape: "circle" (default), "square", "diamond", "horizontal" or "vertical"
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_vignette", {
            "softness": softness, "shape": shape,
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_vignette failed: {e}")


@gimp_tool()
def apply_noise(
    ctx: Context,
    amount: float = 0.2,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Add noise/grain to a layer.

    Parameters:
    - amount: Noise intensity 0.0-1.0 (default 0.2)
    - layer_name: Target layer; defaults to the selected layer, else the top layer
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("apply_noise", {
            "amount": amount, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"apply_noise failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Live (non-destructive) filters
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def describe_filter(ctx: Context, operation: str | None = None) -> dict:
    """List the operations add_filter can use, or describe one operation's properties.

    Parameters:
    - operation: A GEGL operation such as "gegl:dropshadow" ("dropshadow" works too).
      Omit it to list every operation a layer filter can use.

    Returns:
    - Without operation: {operations: [{operation, title}], count}
    - With operation: {operation, title, description, properties: [{name, type, default,
      description, minimum, maximum, choices}]}. type is "number", "integer", "boolean",
      "choice" (one of choices), "color" (any color the other tools take; reported as hex)
      or "text". minimum/maximum are left out when unbounded. A property with
      settable: false (a curve, a buffer, ...) can only be set through call_api.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("describe_filter", {"operation": operation})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"describe_filter failed: {e}")


@gimp_tool()
def add_filter(
    ctx: Context,
    operation: str,
    properties: dict[str, Any] | None = None,
    name: str | None = None,
    blend_mode: str = "REPLACE",
    opacity: float = 100,
    visible: bool = True,
    grow_layer: bool = False,
    layer_name: str | None = None,
    image_index: int = 0
) -> dict:
    """Add a live (non-destructive) filter to a layer; it can be changed or removed later.

    Unlike the apply_* tools, which bake the effect into the pixels, the filter stays on
    the layer (GIMP shows it under the layer's fx icon): edit_filter changes it,
    remove_filter takes it off, merge_filters makes the layer's visible filters
    permanent. Use this when the effect may need tuning, e.g. a glow or shadow whose
    strength you'll check with get_image_bitmap.

    Parameters:
    - operation: A GEGL operation, e.g. "gegl:gaussian-blur", "gegl:dropshadow",
      "gegl:inner-glow", "gegl:bloom" ("gaussian-blur" works too). describe_filter with
      no operation lists them all; GEGL's compositors and GIMP's blend modes can't be
      layer filters.
    - properties: The operation's settings, e.g. {"std-dev-x": 8, "std-dev-y": 8};
      describe_filter lists them with their ranges. Omitted ones keep their defaults.
      Colors take any color the other tools take ("#ff8000", "orange", ...). If GIMP
      doesn't keep a value as given (also blend_mode or opacity), the filter isn't added
      and the error says which.
    - name: Name shown in GIMP (default: the operation name)
    - blend_mode: How the filter's result combines with the layer: REPLACE (default;
      the result replaces the layer's pixels) or a layer blend mode (NORMAL, MULTIPLY,
      SCREEN, OVERLAY, ...)
    - opacity: 0-100 (default 100)
    - visible: False to add it switched off
    - grow_layer: Also enlarge the layer to cover the whole canvas. A filter can't draw
      outside its layer, so a glow or shadow on a layer that ends at its content is cut
      off at the layer's edges. A layer without an alpha channel gets one, so the added
      area is transparent. Not for text layers, whose text GIMP would then no longer
      change, or layers with an active layer mask, whose new area GIMP would fill with
      black: put the layer in a layer group with a transparent canvas-sized layer and
      add the filter to the group (gimp_best_practices prompt has the recipe).
      Refused for a layer whose position is locked.
    - layer_name: Target layer, also inside groups; defaults to the selected layer, else
      the top layer. Layer groups take filters too.
    - image_index: Target image index (default 0)

    The new filter goes on top of the layer's filters, so it applies to their result.

    Returns the filter as list_filters reports it (with its id, for edit_filter and
    remove_filter), plus layer_name and layer_grown.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("add_filter", {
            "operation": operation, "properties": properties, "name": name,
            "blend_mode": blend_mode, "opacity": opacity, "visible": visible,
            "grow_layer": grow_layer, "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"add_filter failed: {e}")


@gimp_tool()
def list_filters(ctx: Context, layer_name: str | None = None, image_index: int = 0) -> dict:
    """List a layer's live filters with their current settings.

    Parameters:
    - layer_name: Layer, also inside groups; defaults to the selected layer, else the
      top layer
    - image_index: Target image index (default 0)

    Returns: {layer_name, filters: [{id, name, operation, blend_mode, opacity (0-100),
    visible, properties}], count}. The top filter, applied last, comes first, as in GIMP.
    Filters added in GIMP itself or saved in an XCF are listed too. properties leaves
    out the ones the filter tools can't set (curves, buffers, ...); colors are sRGB hex.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("list_filters", {
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"list_filters failed: {e}")


@gimp_tool()
def edit_filter(
    ctx: Context,
    filter_id: int,
    properties: dict[str, Any] | None = None,
    blend_mode: str | None = None,
    opacity: float | None = None,
    visible: bool | None = None,
) -> dict:
    """Change a live filter's settings, blend mode, opacity or visibility.

    Parameters:
    - filter_id: The filter's id, from add_filter or list_filters
    - properties: Settings to change, e.g. {"std-dev-x": 20}; others keep their values.
      If GIMP doesn't keep a value as given (also blend_mode or opacity), the error says
      which, and the filter's settings, blend mode and opacity are put back and read
      back to check, compared as list_filters reports them (numbers to within a millionth,
      colors as 8-bit hex; properties the tools can't set, such as a curve, aren't
      compared). If they can't be restored, the error says the filter may have changed.
      Blending Options still go back to Auto, see below.
    - blend_mode: REPLACE or a layer blend mode (NORMAL, MULTIPLY, SCREEN, ...)
    - opacity: 0-100
    - visible: False hides the filter, True shows it again
    Omitted parameters stay as they are.

    GIMP's Edit > Undo can't undo an edit: after a change to settings, blend mode or
    opacity, the first Undo changes nothing, and a visibility change adds no Undo step.
    When settings, blend mode or opacity change, Blending Options set in GIMP's filter
    dialog (blend space, composite mode) go back to Auto. On gimp:colorize, saturation 0 sets the hue to 0,
    so give the hue again when raising the saturation; and on an image whose color
    profile isn't sRGB, changing its hue, saturation, lightness or color can fail:
    remove the filter and add it again with all its settings, blend mode, opacity and
    visibility instead (it then goes on top of the layer's other filters).

    Returns the filter as list_filters reports it.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("edit_filter", {
            "filter_id": filter_id, "properties": properties, "blend_mode": blend_mode,
            "opacity": opacity, "visible": visible,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"edit_filter failed: {e}")


@gimp_tool()
def remove_filter(ctx: Context, filter_id: int) -> dict:
    """Remove a live filter from its layer; the layer's pixels are unchanged.

    Parameters:
    - filter_id: The filter's id, from add_filter or list_filters

    Returns {status, layer_name, remaining}: remaining is how many filters the layer
    still has.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("remove_filter", {"filter_id": filter_id})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"remove_filter failed: {e}")


@gimp_tool()
def merge_filters(ctx: Context, layer_name: str | None = None, image_index: int = 0) -> dict:
    """Make a layer's visible live filters permanent: apply them to its pixels and remove them.

    All visible filters at once, as GIMP's own Merge Filters does. Hidden filters are
    skipped and stay live, so to keep a filter live, hide it (edit_filter visible=False)
    before merging. Layer groups and layers with locked pixels can't be merged into.

    Parameters:
    - layer_name: Layer, also inside groups; defaults to the selected layer, else the
      top layer
    - image_index: Target image index (default 0)

    Returns {status, layer_name, merged, hidden_kept}: how many filters were applied, and
    how many hidden ones are still on the layer.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("merge_filters", {
            "layer_name": layer_name, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"merge_filters failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 9 — Export Pipelines
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def export_icon_sizes(
    ctx: Context,
    output_dir: str,
    platform: str = "android",
    source_image_index: int = 0,
    format: str = "png"
) -> dict:
    """Export an image as a complete icon set for Android or iOS.

    Android sizes: 48 (mdpi), 72 (hdpi), 96 (xhdpi), 144 (xxhdpi),
                   192 (xxxhdpi), 512 (Play Store)
    iOS sizes: 20x1/2/3, 29x1/2/3, 40x2/3, 60x2/3, 76x1/2, 83.5x2, 1024x1

    If an icon would overwrite the source image's own file, returns an error and
    writes nothing. Other existing files with an icon's name are overwritten.

    Parameters:
    - output_dir: Directory to write icon files into
    - platform: "android" (default) or "ios"
    - source_image_index: Image to use as source (default 0)
    - format: Output format — "png" (default), "jpeg"/"jpg", "webp", "tiff"/"tif", "bmp"

    Returns: {exported: [{size, file_path}], count, platform}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("export_icon_sizes", {
            "output_dir": output_dir, "platform": platform,
            "source_image_index": source_image_index, "format": format,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"export_icon_sizes failed: {e}")


@gimp_tool()
def export_web_optimized(
    ctx: Context,
    output_dir: str,
    jpeg_quality: int = 85,
    png_compression: int = 9,
    max_width: int | None = None,
    max_height: int | None = None,
    image_index: int = 0
) -> dict:
    """Export an image as both JPEG and PNG, choosing the smaller format.

    Parameters:
    - output_dir: Directory to write output files
    - jpeg_quality: JPEG quality 0-100 (default 85)
    - png_compression: PNG compression level 0-9 (default 9)
    - max_width / max_height: Optional scaling before export
    - image_index: Source image index (default 0)

    Returns: {jpeg_path, jpeg_size, png_path, png_size, recommendation}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("export_web_optimized", {
            "output_dir": output_dir,
            "jpeg_quality": jpeg_quality,
            "png_compression": png_compression,
            "max_width": max_width,
            "max_height": max_height,
            "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"export_web_optimized failed: {e}")


@gimp_tool()
def warp_region(
    ctx: Context,
    vectors: list,
    image_index: int = 0,
    layer_name: str | None = None,
) -> dict:
    """Warp / liquify a region of the image by pushing pixels in a direction.

    Works like GIMP's Warp Transform tool in "Move pixels" mode. Ideal for
    subtle facial expression edits — e.g. turning a neutral mouth into a smile
    by pushing the mouth corners upward. An active selection limits the change.
    All vectors are applied together as one undo step.

    Parameters:
    - vectors: List of warp stroke dicts, each with:
        - x, y      : center of the warp influence (image pixels; required)
        - dx, dy    : push direction — negative dy = push upward (required,
                      not both 0; no longer than the layer's diagonal plus
                      the radius)
        - radius    : influence radius in pixels, 0.5-5000 (default: 40)
        - amount    : deform strength, above 0 up to 1 (default: 0.3); at 1 the
                      center moves about the full dx/dy
    - image_index: Which open image to edit (default: 0)
    - layer_name: Target layer; omit to use the selected layer, else the top layer.
      A layer group or a layer with locked pixels (its own or its group's) is an error.

    A vector whose influence doesn't reach the layer is an error, and nothing
    is warped.

    Examples — make a character smile:
        warp_region(vectors=[
            {"x": 215, "y": 355, "dx":  5, "dy": -8, "radius": 18, "amount": 0.45},
            {"x": 295, "y": 355, "dx": -5, "dy": -8, "radius": 18, "amount": 0.45},
            {"x": 255, "y": 370, "dx":  0, "dy": -4, "radius": 22, "amount": 0.30},
        ])

    Returns: {"warped_vectors": N, "layer": name}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("warp_region", {
            "image_index": image_index,
            "layer_name":  layer_name,
            "vectors":     vectors,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"warp_region failed: {e}")


@gimp_tool()
def batch_resize(
    ctx: Context,
    width: int | None = None,
    height: int | None = None,
    scale_factor: float | None = None,
    maintain_aspect: bool = True
) -> dict:
    """Resize all open images to a common target size.

    Parameters:
    - width / height: Target dimensions in whole pixels, above 0 (provide one or both)
    - scale_factor: Proportional scale, above 0 (e.g. 0.5 = 50%); overrides
      width/height if set
    - maintain_aspect: Preserve aspect ratio (default True). With only one
      dimension the other follows; with both, each image fits inside
      width x height.

    One of width, height or scale_factor is required. Bad values, no open
    images, or a result above GIMP's 524288-pixel limit for any image are
    errors, and no image is resized. An image already at its target size is
    left untouched (scaled: false).

    Returns: {results: [{image_id, old_width, old_height, new_width, new_height,
    scaled}], count}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("batch_resize", {
            "width": width, "height": height,
            "scale_factor": scale_factor, "maintain_aspect": maintain_aspect,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"batch_resize failed: {e}")


@gimp_tool()
def export_sprite_sheet(
    ctx: Context,
    output_path: str,
    columns: int | None = None,
    padding: int = 0,
    source: str = "layers",
    image_index: int = 0
) -> dict:
    """Combine multiple frames into a sprite sheet PNG with a transparent background.

    Every cell has the size of the first frame; larger frames are cut to it. Each frame is
    drawn at full opacity in Normal mode, with its mask and filters; hidden layers are made
    visible and included.

    Parameters:
    - output_path: Absolute path for the output PNG file
    - columns: Number of columns in the grid (defaults to square root of frame count)
    - padding: Pixel gap between frames (default 0)
    - source: "layers" (each layer is a frame, starting at the layer's top-left corner;
      default) or "images" (each open image's top layer is a frame, at its position on
      the canvas; newest image first)
    - image_index: Source image when source="layers" (default 0)

    Returns: {file_path, columns, rows, frame_width, frame_height, count}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("export_sprite_sheet", {
            "output_path": output_path, "columns": columns,
            "padding": padding, "source": source, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"export_sprite_sheet failed: {e}")


@gimp_tool()
def export_social_media_kit(
    ctx: Context,
    output_dir: str,
    platforms: list | None = None,
    image_index: int = 0
) -> dict:
    """Export an image resized for multiple social media platforms.

    Platform sizes (all in pixels):
    - instagram_square: 1080x1080
    - instagram_story: 1080x1920
    - twitter_header: 1500x500
    - facebook_cover: 820x312
    - youtube_thumbnail: 1280x720

    Parameters:
    - output_dir: Directory to write output files
    - platforms: List of platform names to export (omit for all five)
    - image_index: Source image index (default 0)

    Returns: {exported: [{platform, file_path, width, height}], count}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("export_social_media_kit", {
            "output_dir": output_dir, "platforms": platforms, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"export_social_media_kit failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# CATEGORY 10 — Utility
# ─────────────────────────────────────────────────────────────────────────────

@gimp_tool()
def list_images(ctx: Context) -> dict:
    """List all images currently open in GIMP.

    Returns:
    - images: list of {index, image_id, name, width, height, color_mode,
                       num_layers, file_path, is_dirty}
    - count: total number of open images
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("list_images", {})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"list_images failed: {e}")


@gimp_tool()
def set_active_image(ctx: Context, image_index: int) -> dict:
    """Raise a specific image's window to the front in GIMP.

    Only windows the plug-in opened (open_image, new_canvas) can be raised.
    For an image whose window was opened in GIMP directly or by call_api code
    (Gimp.Display.new), or was closed, this fails with an error; other tools
    still work on it by image_index.

    Parameters:
    - image_index: Index of the image to activate (from list_images)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("set_active_image", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"set_active_image failed: {e}")


@gimp_tool()
def undo(ctx: Context, steps: int = 1, image_index: int = 0) -> dict:
    """NOT SUPPORTED on GIMP 3.x: this tool always fails.

    GIMP 3.x gives plug-ins no way to perform an undo: its API only groups
    operations into undo steps. The call raises with an explanation rather
    than undoing anything (scriptable undo is tracked in issue #86).

    Do not plan a workflow around being able to undo. Instead:
    - work on a copy (duplicate_layer) and delete it to revert, or
    - check with get_state_snapshot before a change that is hard to reverse.

    A human can still press Ctrl+Z in GIMP. Most drawing and editing tools
    group their changes, so one Ctrl+Z reverts the whole operation; others
    (e.g. selection tools, call_api code) may take several.

    Parameters:
    - steps: Ignored (kept for client compatibility)
    - image_index: Ignored (kept for client compatibility)
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("undo", {"steps": steps, "image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"undo failed: {e}")


@gimp_tool()
def redo(ctx: Context, steps: int = 1, image_index: int = 0) -> dict:
    """NOT SUPPORTED on GIMP 3.x: this tool always fails.

    Same limitation as undo: GIMP 3.x gives plug-ins no way to perform a
    redo. The call raises with an explanation rather than redoing anything.
    A human can still press Ctrl+Y in GIMP.

    Parameters:
    - steps: Ignored (kept for client compatibility)
    - image_index: Ignored (kept for client compatibility)
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("redo", {"steps": steps, "image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"redo failed: {e}")


@gimp_tool()
def convert_color_mode(
    ctx: Context,
    mode: str,
    num_colors: int = 256,
    image_index: int = 0
) -> dict:
    """Convert an image to a different color mode.

    Parameters:
    - mode: "RGB", "RGBA", "GRAY", "GRAYA", or "INDEXED". RGBA and GRAYA also
            add an alpha channel to every layer. An image already in the
            requested mode is left as it is.
    - num_colors: Number of colors for INDEXED mode, 1-256 (default 256), no dithering.
                  INDEXED needs an 8-bit non-linear image without layer groups.
                  An image that is already INDEXED keeps its palette; to use
                  fewer colors, convert it to RGB first.
    - image_index: Target image index (default 0)

    Returns status dict.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("convert_color_mode", {
            "mode": mode, "num_colors": num_colors, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"convert_color_mode failed: {e}")


@gimp_tool()
def close_image(
    ctx: Context,
    image_index: int = 0,
    save_first: bool = False
) -> dict:
    """Close an image, optionally saving as XCF first.

    Closes images whose window the plug-in opened (open_image, new_canvas) or
    that have no window. An image whose window was opened in GIMP directly, or
    by call_api code (Gimp.Display.new), can't be closed from here: this fails
    with an error and the image stays open.

    Unsaved changes are discarded without asking. Pass save_first=True to keep
    them as XCF (export_image flattens by default, so it doesn't keep layers).
    The XCF goes next to the image's file as <name>.xcf. If that file exists and
    isn't the image's own file, this fails with an error and the image stays
    open, unsaved; use save_xcf with another path, then close without save_first.

    Parameters:
    - image_index: Index of the image to close (default 0)
    - save_first: If True, save as XCF before closing (default False)

    Returns {"status": "success"}, plus saved_path with save_first: the XCF's
    path. An image that has no file (never saved, e.g. from new_canvas) goes to
    gimp_backup_<id>.xcf in the temp folder, replacing an older backup of that name.
    If the image was saved but can't be closed, the error says where it went.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("close_image", {
            "image_index": image_index, "save_first": save_first,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"close_image failed: {e}")


@gimp_tool()
def get_selection_bounds(ctx: Context, image_index: int = 0) -> dict:
    """Get the bounding rectangle of the current selection.

    Parameters:
    - image_index: Target image index (default 0)

    Returns: {has_selection, x, y, width, height}
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("get_selection_bounds", {"image_index": image_index})
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"get_selection_bounds failed: {e}")


@gimp_tool()
def get_pixel_color(
    ctx: Context,
    x: int,
    y: int,
    image_index: int = 0,
    layer_name: str | None = None
) -> dict:
    """Get the color of a single pixel.

    Parameters:
    - x, y: Pixel coordinates relative to the layer's top-left corner (whole numbers).
      For a layer that covers the canvas at offset (0, 0), these are image
      coordinates; otherwise subtract the layer's offsets (list_layers). A point
      outside the layer is an error that gives the layer's size and offsets.
    - image_index: Target image index (default 0)
    - layer_name: Layer to sample from; defaults to the selected layer, else the top layer

    Returns: {color_hex, color_rgb: [r, g, b], alpha}
    - color_hex / color_rgb: 8-bit sRGB values (0-255), i.e. what is shown on
      screen and written to PNG export. A pixel painted #ff5733 reads back as
      "#ff5733" / [255, 87, 51].
    - alpha: 0-255 (255 = fully opaque).
    Reads only the given layer, not the composite of all visible layers.
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("get_pixel_color", {
            "x": x, "y": y, "image_index": image_index, "layer_name": layer_name,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"get_pixel_color failed: {e}")


@gimp_tool()
def get_histogram(
    ctx: Context,
    channel: str = "value",
    image_index: int = 0
) -> dict:
    """Get histogram statistics for a channel of the selected layer (else the top layer).

    Parameters:
    - channel: "value" (the brightest of red, green and blue; default), "luminance"
      (perceived brightness), "red", "green", "blue", "alpha". A grayscale layer has
      only "value" and, with an alpha channel, "alpha"; "alpha" needs a layer with an
      alpha channel.
    - image_index: Target image index (default 0)

    Returns: {mean, median, std_dev, pixels, count}
    - mean, median, std_dev: on a 0-255 scale, whatever the image's precision
    - pixels: number of pixels counted; with a selection, only the selected pixels
      count, so select_none first for the whole layer
    - count: pixels in the counted range, which is the full range, so it equals pixels
    """
    try:
        conn = get_gimp_connection()
        result = conn.send_command("get_histogram", {
            "channel": channel, "image_index": image_index,
        })
        if result["status"] == "success":
            return result["results"]
        raise Exception(result.get("error", "Unknown error"))
    except Exception as e:
        traceback.print_exc()
        raise Exception(f"get_histogram failed: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# Plugin installation (`gimp-mcp-plugin install-plugin`)
# ─────────────────────────────────────────────────────────────────────────────

PLUGIN_NAME = "gimp-mcp-plugin"
# Shipped next to this module, both in a git checkout and in the installed package
# (pyproject.toml lists it as an extra module).
PLUGIN_SOURCE = Path(__file__).resolve().parent / f"{PLUGIN_NAME}.py"


def _running_from_checkout():
    """True when running from a source checkout rather than an installed package."""
    return not {"site-packages", "dist-packages"} & set(Path(__file__).resolve().parts)


def install_plugin_command():
    """The command that installs the plugin matching this server's version."""
    if _running_from_checkout():
        return f'uv run --directory "{Path(__file__).resolve().parent}" gimp_mcp_server.py install-plugin'
    return f"uvx gimp-mcp-plugin@{SERVER_VERSION} install-plugin"


def _update_server_hint():
    """How to update the server, for the version warning."""
    if _running_from_checkout():
        return "git pull in the gimp-mcp checkout"
    return "use gimp-mcp-plugin@latest in your MCP client config"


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


def install_plugin(gimp_dir=None, dry_run=False):
    """Copy the bundled plugin into GIMP's plug-ins folder. Returns a summary dict."""
    gimp_dir = Path(gimp_dir).expanduser() if gimp_dir else find_gimp_config_dir()
    if gimp_dir is None:
        raise RuntimeError(
            "No GIMP 3 config folder found. Start GIMP once so it creates one, or pass "
            "--gimp-dir with the folder shown in GIMP's Edit > Preferences > Folders "
            "(the parent of its plug-ins folder, e.g. ~/.config/GIMP/3.2)."
        )
    if not PLUGIN_SOURCE.is_file():
        raise RuntimeError(f"Bundled plugin not found at {PLUGIN_SOURCE}")
    target = gimp_dir / "plug-ins" / PLUGIN_NAME / f"{PLUGIN_NAME}.py"
    result = {
        "gimp_dir": str(gimp_dir),
        "target": str(target),
        "previous_version": _file_plugin_version(target),
        "new_version": _file_plugin_version(PLUGIN_SOURCE),
        "dry_run": dry_run,
    }
    if not dry_run:
        _copy_plugin(target)
    return result


def _copy_plugin(target):
    """Copy the bundled plugin to target, replacing it only once the new copy is complete.

    Writing to a temp file first means a failed copy (e.g. disk full) leaves any
    installed plugin intact instead of truncated.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copyfile(PLUGIN_SOURCE, tmp)
        if os.name != "nt":
            tmp.chmod(0o755)  # GIMP only runs plug-ins that are executable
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
    return 0


def main(argv=None):
    """Run the MCP server, or `install-plugin` to install the GIMP plugin."""
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "install-plugin":
        sys.exit(_install_plugin_cli(argv[1:]))
    if argv:
        print("usage: gimp-mcp-plugin [install-plugin [--gimp-dir DIR] [--dry-run]]",
              file=sys.stderr)
        sys.exit(2)
    mcp.run()


if __name__ == "__main__":
    main()