#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
GIMP MCP Plugin - Model Context Protocol integration for GIMP
Provides bitmap extraction and metadata access functionality
"""

import gi
gi.require_version('Gimp', '3.0')

from gi.repository import Gimp
from gi.repository import GLib
from gi.repository import GObject

import io
import sys
import json
import socket
import traceback
import threading
import time
import base64
import colorsys
import tempfile
import os
import math
import platform
import re
import selectors
import signal
from collections.abc import Mapping

# Constants for configuration and thresholds
MAX_REGION_SIZE = 8192  # Maximum region dimension in pixels
DEFAULT_TIMEOUT_SECONDS = 30  # Default timeout for operations
VIGNETTE_SHAPES = ("circle", "square", "diamond", "horizontal", "vertical")  # gegl:vignette shape

# Reported to the MCP server, which warns when it doesn't match its own version.
# Keep in sync with SERVER_VERSION in gimp_mcp_server.py and version in pyproject.toml
# (tests/test_version_handshake.py checks this).
PLUGIN_VERSION = "0.12.0"

DEFAULT_PORT = 9877
SETTINGS_FILE_NAME = "gimp-mcp.json"
DEFAULT_SETTINGS = {"autostart": False, "port": DEFAULT_PORT}


def N_(message): return message
def _(message): return GLib.dgettext(None, message)


def _settings_path():
    """Settings live in GIMP's per-user config dir (e.g. ~/.config/GIMP/3.2)."""
    return os.path.join(Gimp.directory(), SETTINGS_FILE_NAME)


def load_settings():
    """Read the plug-in settings, falling back to defaults for anything missing or invalid."""
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(_settings_path(), "r", encoding="utf-8") as f:
            stored = json.load(f)
    except FileNotFoundError:
        return settings
    except Exception as e:
        print(f"[MCP] Could not read {_settings_path()}: {e}; using defaults")
        return settings
    if not isinstance(stored, dict):
        print(f"[MCP] {_settings_path()} is not a JSON object; using defaults")
        return settings
    if isinstance(stored.get("autostart"), bool):
        settings["autostart"] = stored["autostart"]
    port = stored.get("port")
    if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
        settings["port"] = port
    return settings


def save_settings(settings):
    path = _settings_path()
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(settings, f, indent=2)
    os.replace(tmp_path, path)


def _exchange(sock, payload, timeout):
    """Send a JSON request on a connected socket and return the parsed reply.

    Returns None if the listener closes, errors, sends something that is not
    JSON, or does not finish replying within `timeout` seconds.
    """
    try:
        # One deadline for the whole reply, so a listener that trickles bytes
        # cannot stretch the exchange past `timeout`.
        deadline = time.monotonic() + timeout
        sock.settimeout(timeout)
        sock.sendall(json.dumps(payload).encode("utf-8"))
        data = b""
        while len(data) < 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            sock.settimeout(remaining)
            chunk = sock.recv(4096)
            if not chunk:
                return None
            data += chunk
            try:
                return json.loads(data.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
    except OSError:
        pass
    return None


def send_request(host, port, payload, timeout):
    """Connect to host:port, send one JSON request and return the parsed reply.

    Returns None if the connection fails or no valid reply arrives in time.
    """
    try:
        sock = socket.create_connection((host, port), timeout=0.5)
    except OSError:
        return None
    try:
        return _exchange(sock, payload, timeout)
    finally:
        sock.close()


def probe_listener(host, port, timeout=2.0):
    """Identify what is listening on host:port.

    Returns "none" if nothing accepts connections, "mcp" if the listener
    answers check_server like this plug-in, and "other" for anything else
    (another program, or a listener that does not reply in time).
    """
    try:
        sock = socket.create_connection((host, port), timeout=0.5)
    except OSError:
        return "none"
    try:
        reply = _exchange(sock, {"type": "check_server", "params": {}}, timeout)
    finally:
        sock.close()
    results = reply.get("results") if isinstance(reply, dict) else None
    if isinstance(results, dict) and results.get("running") is True:
        return "mcp"
    return "other"


class _NullOut:
    """A stream that discards what is written to it."""

    def write(self, s):
        return len(s)

    def writelines(self, lines):
        for _line in lines:
            pass

    def flush(self):
        pass


class _ThreadStdout:
    """sys.stdout that sends a capturing thread's output to its own buffer.

    exec_and_get_results() returns what a command prints. Swapping sys.stdout
    for a StringIO captured every thread's prints, so log lines from other
    connections ("Connected to client: ...") ended up in a command's results.
    Other threads write to the real stdout.
    """

    def __init__(self, default):
        # Under pythonw (GIMP on Windows) sys.stdout is None and print() does
        # nothing; writing to None would raise in every thread.
        self.default = default if default is not None else _NullOut()
        self._buffers = {}

    def _target(self):
        return self._buffers.get(threading.get_ident(), self.default)

    def capture(self, buffer):
        self._buffers[threading.get_ident()] = buffer

    def release(self):
        self._buffers.pop(threading.get_ident(), None)

    def write(self, s):
        return self._target().write(s)

    def writelines(self, lines):
        return self._target().writelines(lines)

    def flush(self):
        return self._target().flush()

    def __getattr__(self, name):
        return getattr(self.default, name)


def exec_and_get_results(command, context):
    """Run command in context and return what it printed."""
    if not isinstance(sys.stdout, _ThreadStdout):
        sys.stdout = _ThreadStdout(sys.stdout)
    router = sys.stdout
    buffer = io.StringIO()
    router.capture(buffer)
    try:
        exec(command, context)
    finally:
        # Even when the command raises: before, an exception left sys.stdout
        # pointing at the StringIO, and every later log line was lost.
        router.release()
    return buffer.getvalue()


# A client that connects and sends nothing, or stops halfway through a
# request, must not hold its handler thread forever.
CLIENT_IDLE_TIMEOUT = 300      # seconds with no request started
CLIENT_PARTIAL_TIMEOUT = 30    # seconds to finish a request once it has started
CLIENT_REPLY_TIMEOUT = 300     # seconds to send a reply (the client must read it)
KEEP_ALIVE_REQUEST = "disable_auto_disconnect"
_KEEP_ALIVE_BYTES = KEEP_ALIVE_REQUEST.encode()
_JSON_SPACE = b" \t\r\n"


def _malformed(reason):
    return {"status": "error",
            "error": f"Malformed request: {reason}. Send one JSON object per request, "
                     f"e.g. {{\"type\": \"get_gimp_info\", \"params\": {{}}}}, ending "
                     f"with a newline."}


def next_request(buf, eof=False):
    """Split the first request off the bytes a client has sent.

    Returns (request, error, rest): request is the text of one complete JSON
    document or the keep-alive request; error is a reply for bytes that can't
    become a request; both are None when buf holds only part of a request
    (or nothing). rest is what follows. With eof (the client has finished
    sending), a partial request is an error too.

    A request may end with a newline but doesn't have to (older clients
    send bare JSON). Something that isn't JSON is told apart from a request
    still arriving by a newline after the point where parsing failed.
    """
    buf = buf.lstrip(_JSON_SPACE)
    if not buf:
        return None, None, b""
    sentinel = _KEEP_ALIVE_BYTES
    if buf.startswith(sentinel) and (len(buf) == len(sentinel)
                                     or buf[len(sentinel):len(sentinel) + 1] in
                                     (b" ", b"\t", b"\r", b"\n")):
        return KEEP_ALIVE_REQUEST, None, buf[len(sentinel):]

    def skip_line(at):
        """The bytes after the line holding byte offset at (nothing if no newline)."""
        nl = buf.find(b"\n", at)
        return buf[nl + 1:] if nl >= 0 else b""

    bad_bytes = None
    try:
        text = buf.decode("utf-8")
    except UnicodeDecodeError as e:
        # Parse what comes before the error: a character cut by the read is
        # completed by the next one; other bad bytes are an error, but only
        # once the requests before them are served.
        text = buf[:e.start].decode("utf-8")
        if e.reason != "unexpected end of data" or eof:
            bad_bytes = e
    try:
        obj, end = json.JSONDecoder().raw_decode(text)
    except RecursionError:
        return None, _malformed("nested too deeply"), b""
    except json.JSONDecodeError as e:
        if bad_bytes is not None:
            return None, _malformed(f"not UTF-8 ({bad_bytes.reason} at byte "
                                    f"{bad_bytes.start})"), skip_line(bad_bytes.start)
        if eof or "\n" in text[e.pos:]:
            return None, _malformed(f"not JSON ({e.msg} at character {e.pos})"), \
                skip_line(len(text[:e.pos].encode("utf-8")))
        return None, None, buf
    rest = buf[len(text[:end].encode("utf-8")):]
    if not isinstance(obj, dict):
        return None, _malformed(f"a JSON {type(obj).__name__}, not an object"), rest
    # raw_decode stops after the object; anything else on its line makes the
    # line malformed, and the object must not run.
    if rest.split(b"\n", 1)[0].strip(_JSON_SPACE):
        return None, _malformed("unexpected text after the JSON object on its line"), \
            skip_line(len(buf) - len(rest))
    return text[:end], None, rest


# CSS Color Module Level 4 color names (all 148), from Pillow's
# ImageColor.colormap. Gegl.Color.new() knows only a few basic names; for any
# other string it returns cyan (0, 1, 1, 0.67) instead of failing (#44), so
# every color is turned into hex before Gegl sees it. Table from #54 by
# @floraschouw.
CSS_COLORS = {
    "aliceblue": "#f0f8ff", "antiquewhite": "#faebd7", "aqua": "#00ffff", "aquamarine": "#7fffd4",
    "azure": "#f0ffff", "beige": "#f5f5dc", "bisque": "#ffe4c4", "black": "#000000",
    "blanchedalmond": "#ffebcd", "blue": "#0000ff", "blueviolet": "#8a2be2", "brown": "#a52a2a",
    "burlywood": "#deb887", "cadetblue": "#5f9ea0", "chartreuse": "#7fff00", "chocolate": "#d2691e",
    "coral": "#ff7f50", "cornflowerblue": "#6495ed", "cornsilk": "#fff8dc", "crimson": "#dc143c",
    "cyan": "#00ffff", "darkblue": "#00008b", "darkcyan": "#008b8b", "darkgoldenrod": "#b8860b",
    "darkgray": "#a9a9a9", "darkgreen": "#006400", "darkgrey": "#a9a9a9", "darkkhaki": "#bdb76b",
    "darkmagenta": "#8b008b", "darkolivegreen": "#556b2f", "darkorange": "#ff8c00", "darkorchid": "#9932cc",
    "darkred": "#8b0000", "darksalmon": "#e9967a", "darkseagreen": "#8fbc8f", "darkslateblue": "#483d8b",
    "darkslategray": "#2f4f4f", "darkslategrey": "#2f4f4f", "darkturquoise": "#00ced1", "darkviolet": "#9400d3",
    "deeppink": "#ff1493", "deepskyblue": "#00bfff", "dimgray": "#696969", "dimgrey": "#696969",
    "dodgerblue": "#1e90ff", "firebrick": "#b22222", "floralwhite": "#fffaf0", "forestgreen": "#228b22",
    "fuchsia": "#ff00ff", "gainsboro": "#dcdcdc", "ghostwhite": "#f8f8ff", "gold": "#ffd700",
    "goldenrod": "#daa520", "gray": "#808080", "green": "#008000", "greenyellow": "#adff2f",
    "grey": "#808080", "honeydew": "#f0fff0", "hotpink": "#ff69b4", "indianred": "#cd5c5c",
    "indigo": "#4b0082", "ivory": "#fffff0", "khaki": "#f0e68c", "lavender": "#e6e6fa",
    "lavenderblush": "#fff0f5", "lawngreen": "#7cfc00", "lemonchiffon": "#fffacd", "lightblue": "#add8e6",
    "lightcoral": "#f08080", "lightcyan": "#e0ffff", "lightgoldenrodyellow": "#fafad2", "lightgray": "#d3d3d3",
    "lightgreen": "#90ee90", "lightgrey": "#d3d3d3", "lightpink": "#ffb6c1", "lightsalmon": "#ffa07a",
    "lightseagreen": "#20b2aa", "lightskyblue": "#87cefa", "lightslategray": "#778899", "lightslategrey": "#778899",
    "lightsteelblue": "#b0c4de", "lightyellow": "#ffffe0", "lime": "#00ff00", "limegreen": "#32cd32",
    "linen": "#faf0e6", "magenta": "#ff00ff", "maroon": "#800000", "mediumaquamarine": "#66cdaa",
    "mediumblue": "#0000cd", "mediumorchid": "#ba55d3", "mediumpurple": "#9370db", "mediumseagreen": "#3cb371",
    "mediumslateblue": "#7b68ee", "mediumspringgreen": "#00fa9a", "mediumturquoise": "#48d1cc", "mediumvioletred": "#c71585",
    "midnightblue": "#191970", "mintcream": "#f5fffa", "mistyrose": "#ffe4e1", "moccasin": "#ffe4b5",
    "navajowhite": "#ffdead", "navy": "#000080", "oldlace": "#fdf5e6", "olive": "#808000",
    "olivedrab": "#6b8e23", "orange": "#ffa500", "orangered": "#ff4500", "orchid": "#da70d6",
    "palegoldenrod": "#eee8aa", "palegreen": "#98fb98", "paleturquoise": "#afeeee", "palevioletred": "#db7093",
    "papayawhip": "#ffefd5", "peachpuff": "#ffdab9", "peru": "#cd853f", "pink": "#ffc0cb",
    "plum": "#dda0dd", "powderblue": "#b0e0e6", "purple": "#800080", "rebeccapurple": "#663399",
    "red": "#ff0000", "rosybrown": "#bc8f8f", "royalblue": "#4169e1", "saddlebrown": "#8b4513",
    "salmon": "#fa8072", "sandybrown": "#f4a460", "seagreen": "#2e8b57", "seashell": "#fff5ee",
    "sienna": "#a0522d", "silver": "#c0c0c0", "skyblue": "#87ceeb", "slateblue": "#6a5acd",
    "slategray": "#708090", "slategrey": "#708090", "snow": "#fffafa", "springgreen": "#00ff7f",
    "steelblue": "#4682b4", "tan": "#d2b48c", "teal": "#008080", "thistle": "#d8bfd8",
    "tomato": "#ff6347", "turquoise": "#40e0d0", "violet": "#ee82ee", "wheat": "#f5deb3",
    "white": "#ffffff", "whitesmoke": "#f5f5f5", "yellow": "#ffff00", "yellowgreen": "#9acd32",
}

_HEX_DIGITS = set("0123456789abcdef")


def _is_hex(text):
    return bool(text) and set(text) <= _HEX_DIGITS


def _components_to_hex(parts, spec):
    """rgb()/rgba() values, or an [r, g, b(, a)] list, as "#rrggbb(aa)".

    RGB values are read as 0-255 when any of them is above 1, else as 0-1.
    Percentages ("50%") must be used for all three RGB values or none. Alpha
    is read as 0-1 when it is at most 1, else as 0-255; "50%" also works.
    """
    if len(parts) not in (3, 4):
        raise ValueError(f"Invalid color {spec!r}: rgb() and rgba() take 3 or 4 values, "
                         f"got {len(parts)}")

    def number(part):
        text = str(part).strip()
        percent = text.endswith("%")
        if percent:
            text = text[:-1]
        try:
            value = float(text)
        except ValueError:
            raise ValueError(f"Invalid color {spec!r}: {str(part).strip()!r} is not a number") from None
        if not math.isfinite(value):
            raise ValueError(f"Invalid color {spec!r}: {str(part).strip()!r} is not a number")
        return value, percent

    rgb = [number(p) for p in parts[:3]]
    percents = {percent for _, percent in rgb}
    if percents == {True, False}:
        raise ValueError(f"Invalid color {spec!r}: use percentages for all of r, g and b, "
                         f"or for none of them")
    if True in percents:
        values = [max(0.0, min(100.0, v)) * 255.0 / 100.0 for v, _ in rgb]
    else:
        values = [v for v, _ in rgb]
        if not any(v > 1.0 for v in values):
            values = [v * 255.0 for v in values]
    out = "#" + "".join(f"{max(0, min(255, round(v))):02x}" for v in values)

    if len(parts) == 4:
        alpha, percent = number(parts[3])
        if percent:
            alpha = max(0.0, min(100.0, alpha)) * 255.0 / 100.0
        elif alpha <= 1.0:
            alpha = alpha * 255.0
        out += f"{max(0, min(255, round(alpha))):02x}"
    return out


def _split_rgb(inside, spec):
    """The values inside rgb(...): "r, g, b[, a]", "r g b[ / a]" or "r g b a"."""
    if "," in inside:
        parts = [p.strip() for p in inside.split(",")]
        if any(not p for p in parts):
            raise ValueError(f"Invalid color {spec!r}: a value is empty (check for a doubled "
                             f"or trailing comma)")
        if any("/" in p or any(ch.isspace() for ch in p) for p in parts):
            raise ValueError(f"Invalid color {spec!r}: separate the values with commas only, "
                             f"as in rgb(255, 128, 0)")
        return parts
    rgb, slash, alpha = inside.partition("/")
    parts = rgb.split()
    if slash:
        if len(parts) != 3 or len(alpha.split()) != 1:
            raise ValueError(f"Invalid color {spec!r}: put one alpha value after the '/', "
                             f"as in rgb(255 128 0 / 0.5)")
        parts.append(alpha.strip())
    return parts


def is_transparent(spec):
    """True for "transparent" or "none" (Gegl reads "none" as transparent too).

    Tools that fill with a color check this first, so these get a real
    transparent fill instead of a fill with a fully transparent color.
    """
    return isinstance(spec, str) and spec.strip().lower() in ("transparent", "none")


def color_to_hex(spec):
    """Turn a color spec into "#rrggbb" or "#rrggbbaa" for Gegl.Color.new().

    Accepts hex ("#rgb", "#rgba", "#rrggbb", "#rrggbbaa"), "rgb(r,g,b)" and
    "rgba(r,g,b,a)" (see _components_to_hex for the scales; "rgb(r g b / a)"
    works too), any CSS color name, "transparent" or "none", or an
    [r, g, b(, a)] list or tuple. Hex is the only form Gegl reads as sRGB:
    it reads rgb() strings as linear values.

    Raises ValueError for anything else (TypeError for a value that is not a
    string, list or tuple), so an unknown color is reported instead of
    painted as cyan.
    """
    if isinstance(spec, (list, tuple)):
        return _components_to_hex(list(spec), spec)
    if not isinstance(spec, str):
        raise TypeError(f"Invalid color {spec!r}: expected a string such as '#ff8000'")

    text = spec.strip().lower()
    if text.startswith("#"):
        digits = text[1:]
        if len(digits) not in (3, 4, 6, 8) or not _is_hex(digits):
            raise ValueError(f"Invalid hex color {spec!r}: use #rgb, #rgba, #rrggbb or #rrggbbaa")
        if len(digits) in (3, 4):
            digits = "".join(ch * 2 for ch in digits)
        return "#" + digits
    name, paren, rest = text.partition("(")
    if paren and name.rstrip() in ("rgb", "rgba") and rest.endswith(")"):
        return _components_to_hex(_split_rgb(rest[:-1], spec), spec)
    if text in CSS_COLORS:
        return CSS_COLORS[text]
    if is_transparent(text):
        return "#00000000"

    hint = f" Did you mean '#{text}'?" if len(text) in (3, 4, 6, 8) and _is_hex(text) else ""
    raise ValueError(f"Unknown color {spec!r}: use hex ('#ff8000'), rgb()/rgba(), "
                     f"'transparent', or a CSS color name such as 'orange'.{hint}")


def split_alpha(spec):
    """Split a color spec into its opaque "#rrggbb" and its alpha (0-1).

    GIMP's fills and strokes paint the foreground fully opaque, whatever its
    alpha (#145), so the tools paint the opaque color at the alpha as opacity.
    Raises like color_to_hex.
    """
    hex_color = color_to_hex(spec)
    alpha = int(hex_color[7:9], 16) / 255 if len(hex_color) == 9 else 1.0
    return hex_color[:7], alpha


# Gegl stores colour in linear light, so Gegl.Color.get_rgba() returns linear
# floats; scaling those by 255 yields linear values wearing an sRGB label, and
# #ff5733 reads back as (255, 24, 8).
#
# babl would convert this for us, but Babl.format() cannot be reached safely
# from here: if babl is not yet initialised it calls babl_fatal() -- "you must
# call babl_init first" -- which aborts the process at the C level and cannot
# be caught from Python. GIMP imports this file during its plug-in scan,
# before that initialisation, so touching babl here makes the whole plug-in
# vanish from the menu. The sRGB transfer function is exact for 8-bit output
# anyway: it round-trips all 256 levels and matches babl on every colour
# tested.


def _linear_to_srgb(value):
    """One linear-light channel (0..1 float) -> sRGB-encoded 0..1 float."""
    if value <= 0.0:
        return 0.0
    if value <= 0.0031308:
        return value * 12.92
    return min(1.0, 1.055 * (value ** (1.0 / 2.4)) - 0.055)


def _srgb_to_linear(value):
    """One sRGB-encoded channel (0..1 float) -> linear-light 0..1 float."""
    if value <= 0.04045:
        return value / 12.92
    return ((value + 0.055) / 1.055) ** 2.4


def _linear_to_srgb_u8(value):
    """One linear-light channel (0..1 float) -> 0-255 sRGB byte."""
    return max(0, min(255, round(_linear_to_srgb(value) * 255)))


def srgb_bytes_from_color(color):
    """Gegl.Color -> (r, g, b, a) as 0-255 sRGB values."""
    red, green, blue, alpha = color.get_rgba()
    return (
        _linear_to_srgb_u8(red),
        _linear_to_srgb_u8(green),
        _linear_to_srgb_u8(blue),
        # Alpha is stored linearly; it takes no transfer function.
        max(0, min(255, round(alpha * 255))),
    )


class MCPPlugin(Gimp.PlugIn):
    def __init__(self, host='localhost', port=DEFAULT_PORT):
        super().__init__()
        self.host = host
        self.port = port
        self.running = False
        self.socket = None
        self.server_thread = None
        self.context = {}
        # "python-fu-eval" used to evaluate in this module, so expressions could
        # use its imports (platform.system(), GLib.MAXINT). Both modes now run
        # in this context, so it starts with the same modules.
        exec("from gi.repository import Gimp, GLib, GObject\n"
             "import base64, io, json, math, os, platform, selectors, signal, socket, sys, "
             "tempfile, threading, time, traceback", self.context)
        # One client thread per connection; a retry after a client-side timeout
        # would otherwise drive the libgimp wire protocol concurrently and crash
        self.command_lock = threading.Lock()
        # A restart_server request asks the accept thread to re-bind the
        # listening socket, so the socket is only ever replaced by the thread
        # that calls accept() on it.
        self._restart_requested = threading.Event()
        self._restart_done = threading.Event()
        self._restart_result = None
        # Displays opened by _create_display, keyed by image id; values are
        # always Gimp.Display objects. GIMP 3.2 exposes no Gimp.get_displays()
        # or Display.get_image(), so close_image and set_active_image cannot
        # find an image's window any other way.
        self._displays = {}

    def do_set_i18n(self, procname):
        # Plugin has no translations; tell GIMP so it stops logging
        # "catalog directory does not exist" for every registered procedure.
        return False

    def do_query_procedures(self):
        """Register the plugin procedures.

        GIMP sorts plug-in menu items alphabetically by label (registration
        order is ignored), so the Tools > MCP labels are numbered to keep
        them in Start, Check, Restart, Settings order.
        """
        return ["plug-in-mcp-server", "plug-in-mcp-check", "plug-in-mcp-restart",
                "plug-in-mcp-settings", "plug-in-mcp-autostart"]

    def do_create_procedure(self, name):
        """Define the procedure properties."""
        if name == "plug-in-mcp-autostart":
            # GIMP runs every PERSISTENT procedure that takes no arguments once
            # at startup. It stays hidden (no menu path) and only starts the
            # server when autostart is enabled in the settings dialog.
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PERSISTENT,
                                           self._run_autostart, None)
            procedure.set_documentation(_("Starts the MCP server when GIMP launches, if enabled"),
                                        _("Run automatically by GIMP at startup. Enable it in "
                                          "Tools > MCP > MCP Server Settings."),
                                        name)
            procedure.set_attribution("Viesar Lab", "Viesar Lab", "2026")
            return procedure

        if name == "plug-in-mcp-settings":
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self._run_settings, None)
            procedure.set_menu_label(_("4. MCP Server Settings..."))
            procedure.set_documentation(_("Configure the MCP server"),
                                        _("Choose whether the MCP server starts when GIMP launches, "
                                          "and which port it listens on. Changes apply the next "
                                          "time the server starts."),
                                        name)
            procedure.set_attribution("Viesar Lab", "Viesar Lab", "2026")
            procedure.add_enum_argument("run-mode", _("Run mode"), _("The run mode"),
                                        Gimp.RunMode, Gimp.RunMode.INTERACTIVE,
                                        GObject.ParamFlags.READWRITE)
            procedure.add_boolean_argument("autostart", _("_Start MCP server when GIMP launches"),
                                           _("Start the MCP server automatically when GIMP launches"),
                                           DEFAULT_SETTINGS["autostart"], GObject.ParamFlags.READWRITE)
            procedure.add_int_argument("port", _("_Port"),
                                       _("TCP port the MCP server listens on (localhost only). "
                                         "Set GIMP_MCP_PORT for the MCP client to match."),
                                       1, 65535, DEFAULT_PORT, GObject.ParamFlags.READWRITE)
            procedure.add_menu_path('<Image>/Tools/MCP')
            return procedure

        if name == "plug-in-mcp-check":
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self._run_check, None)
            procedure.set_menu_label(_("2. Check MCP Server"))
            procedure.set_documentation(_("Check whether the MCP server is running"),
                                        _("Reports whether an MCP server is listening on the "
                                          "port saved in MCP Server Settings"),
                                        name)
            procedure.set_attribution("Viesar Lab", "Viesar Lab", "2026")
            procedure.add_enum_argument("run-mode", _("Run mode"), _("The run mode"),
                                        Gimp.RunMode, Gimp.RunMode.INTERACTIVE,
                                        GObject.ParamFlags.READWRITE)
            procedure.add_menu_path('<Image>/Tools/MCP')
            return procedure

        if name == "plug-in-mcp-restart":
            procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self._run_restart, None)
            procedure.set_menu_label(_("3. Restart MCP Server"))
            procedure.set_documentation(_("Restart the MCP server socket"),
                                        _("Asks the running MCP server to drop and re-bind its "
                                          "listening socket"),
                                        name)
            procedure.set_attribution("Viesar Lab", "Viesar Lab", "2026")
            procedure.add_enum_argument("run-mode", _("Run mode"), _("The run mode"),
                                        Gimp.RunMode, Gimp.RunMode.INTERACTIVE,
                                        GObject.ParamFlags.READWRITE)
            procedure.add_menu_path('<Image>/Tools/MCP')
            return procedure

        # Default: plug-in-mcp-server
        procedure = Gimp.Procedure.new(self, name, Gimp.PDBProcType.PLUGIN, self.run, None)
        procedure.set_menu_label(_("1. Start MCP Server"))
        procedure.set_documentation(_("Starts an MCP server to control GIMP externally"),
                                    _("Starts an MCP server to control GIMP externally"),
                                    name)
        procedure.set_attribution("Viesar Lab", "Viesar Lab", "2026")
        procedure.add_enum_argument("run-mode", _("Run mode"), _("The run mode"),
                                    Gimp.RunMode, Gimp.RunMode.INTERACTIVE,
                                    GObject.ParamFlags.READWRITE)
        procedure.add_menu_path('<Image>/Tools/MCP')
        return procedure

    @staticmethod
    def _report(config, message):
        """Print a menu-action result, and show it in GIMP when run interactively."""
        print(f"[MCP] {message}")
        if config.get_property("run-mode") == Gimp.RunMode.INTERACTIVE:
            Gimp.message(message)

    # Each menu click runs in a fresh plug-in process, separate from the one
    # running the server (autostart or Start), so the menu actions below talk
    # to the server over its socket instead of reading self.running.

    def _run_check(self, procedure, config, run_data):
        """Menu action: report whether the MCP server is listening."""
        port = load_settings()["port"]
        listener = probe_listener(self.host, port)
        status = {"mcp": "RUNNING", "none": "STOPPED"}.get(listener, "PORT IN USE by another program")
        self._report(config, f"Server status: {status} on {self.host}:{port}")
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

    def _run_restart(self, procedure, config, run_data):
        """Menu action: ask the running MCP server to re-bind its socket."""
        port = load_settings()["port"]
        listener = probe_listener(self.host, port)
        if listener == "mcp":
            reply = send_request(self.host, port, {"type": "restart_server", "params": {}},
                                 DEFAULT_TIMEOUT_SECONDS)
            if isinstance(reply, dict) and reply.get("status") == "success":
                self._report(config, f"MCP server restarted on {self.host}:{port}")
                return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())
            error = reply.get("error") if isinstance(reply, dict) else None
            message = f"Could not restart the MCP server on {self.host}:{port}: {error or 'no reply'}"
        elif listener == "none":
            message = (f"No MCP server is running on {self.host}:{port}. "
                       f"Start it with Tools > MCP > Start MCP Server.")
        else:
            message = (f"Port {port} on {self.host} is in use by another program, not the MCP "
                       f"server. Choose a different port in Tools > MCP > MCP Server Settings.")
        self._report(config, message)
        return procedure.new_return_values(Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error(message))

    def _color(self, spec):
        """Build a Gegl.Color from a color spec; see color_to_hex for the formats.

        Raises ValueError for a color it can't read, and TypeError for a value
        that isn't a string, list or tuple. A Gegl.Color is returned unchanged.
        """
        from gi.repository import Gegl
        if isinstance(spec, Gegl.Color):
            return spec
        return Gegl.Color.new(color_to_hex(spec))

    def _paint_color(self, spec):
        """Parse a color to paint with: (opaque Gegl.Color, opacity 0-100).

        Pass the opacity to _push_paint_context(), so a translucent color
        blends over the pixels (#145). A color with alpha 0 raises ValueError,
        since it would paint nothing.
        """
        from gi.repository import Gegl
        hex_color, alpha = split_alpha(spec)
        if alpha == 0:
            raise ValueError(f"The color {spec!r} is fully transparent, so it would paint "
                             f"nothing. To make pixels transparent, select them and use "
                             f"fill_selection with fill_type 'transparent'.")
        return Gegl.Color.new(hex_color), alpha * 100.0

    def shutdown_server(self, signum=None, frame=None):
        """Gracefully shutdown the server."""
        print(f"Shutdown signal received (signal: {signum}), closing MCP server...")
        self.running = False
        if self.socket:
            try:
                self.socket.close()
            except Exception:
                pass
        if hasattr(self, '_glib_loop') and self._glib_loop:
            self._glib_loop.quit()

    def _start_server_thread(self):
        """Accept loop — runs in a background thread on the socket bound by _serve_forever."""
        try:
            while self.running:
                if self._restart_requested.is_set():
                    self._rebind()
                    if not self.running:
                        break
                    continue
                try:
                    client, address = self.socket.accept()
                    print(f"Connected to client: {address}")
                except socket.timeout:
                    continue
                except OSError:
                    break
                client_thread = threading.Thread(target=self._handle_client, args=(client,))
                client_thread.daemon = True
                client_thread.start()

            print("MCP server shutting down...")
            if self.socket:
                try:
                    self.socket.close()
                except Exception:
                    pass
                self.socket = None
            print("MCP server stopped")
        except Exception as e:
            print(f"Error in MCP server thread: {str(e)}")
            self.running = False

    def _serve_forever(self, announce=False):
        """Bind the server socket, then block in the GLib main loop.

        With announce, show a success message in GIMP once the socket is
        bound (the Start menu action; autostart stays quiet on every launch).
        Returns None once the server has run and stopped, or an
        (already_running, message) tuple if it could not start.
        """
        # Each menu click runs in a fresh plug-in process, so self.running
        # cannot tell whether the autostarted server (another process) is up.
        listener = probe_listener(self.host, self.port)
        if listener == "mcp":
            return (True, f"MCP server is already running on {self.host}:{self.port}")
        if listener == "other":
            return (False, f"Could not start MCP server: port {self.port} on {self.host} is in use "
                           f"by another program. Choose a different port in "
                           f"Tools > MCP > MCP Server Settings.")

        # Bind in the calling thread so a failure is reported instead of
        # leaving the process idling in the main loop with no server.
        print("Creating socket...")
        try:
            self.socket = self._bind_listener()
        except OSError as e:
            return (False, f"Could not start MCP server on {self.host}:{self.port}: {e}")
        self.running = True
        # By default GIMP shows a message for every PDB call that fails in a
        # plug-in. The tools check those failures themselves and return GIMP's
        # reason (_run_pdb, _check_ok), and some calls are expected to fail, so
        # those messages are duplicates or noise. The reason is still available
        # from Gimp.get_pdb().get_last_error().
        self.set_pdb_error_handler(Gimp.PDBErrorHandler.PLUGIN)
        print(f"GimpMCP server started on {self.host}:{self.port}")
        if announce:
            Gimp.message(f"MCP Server started on {self.host}:{self.port}")

        signal.signal(signal.SIGTERM, self.shutdown_server)
        signal.signal(signal.SIGINT, self.shutdown_server)

        # Server socket runs in a background thread
        server_thread = threading.Thread(target=self._start_server_thread, daemon=True)
        server_thread.start()

        # GLib main loop runs in the main thread — required for GIMP API calls
        # (all Gimp.* calls go over the wire protocol which needs GLib to dispatch)
        self._glib_loop = GLib.MainLoop()
        self._glib_loop.run()
        return None

    def run(self, procedure, config, run_data):
        """Menu handler: start the server."""
        if self.running:
            print("MCP Server is already running")
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

        self.port = load_settings()["port"]
        failure = self._serve_forever(announce=True)
        if failure:
            already_running, message = failure
            print(f"[MCP] {message}")
            Gimp.message(message)
            if not already_running:
                return procedure.new_return_values(Gimp.PDBStatusType.EXECUTION_ERROR,
                                                   GLib.Error(message))
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

    def _run_autostart(self, procedure, config, run_data):
        """Run by GIMP at launch: start the server if autostart is enabled."""
        # GIMP holds its startup until a persistent procedure reports ready.
        # persistent_enable() is deliberately not called: it would make the
        # main loop read GIMP's wire channel and race the client threads for
        # their PDB replies.
        procedure.persistent_ready()

        settings = load_settings()
        if not settings["autostart"]:
            return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

        self.port = settings["port"]
        failure = self._serve_forever()
        if failure:
            already_running, message = failure
            print(f"[MCP] Autostart: {message}")
            if not already_running:
                Gimp.message(message)
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

    def _show_settings_dialog(self, settings):
        """Show the settings dialog; return the new settings, or None if cancelled.

        A plain GimpUi.Dialog rather than GimpUi.ProcedureDialog: the latter
        also shows the run-mode argument and GIMP's own Load/Save Settings
        preset buttons, which are separate from gimp-mcp.json and confusing.
        """
        gi.require_version('GimpUi', '3.0')
        gi.require_version('Gtk', '3.0')
        from gi.repository import GimpUi, Gtk
        GimpUi.init("plug-in-mcp-settings")

        use_header_bar = Gtk.Settings.get_default().get_property("gtk-dialogs-use-header")
        dialog = GimpUi.Dialog(use_header_bar=use_header_bar, title=_("MCP Server Settings"),
                               role="plug-in-mcp-settings")
        dialog.add_button(_("_Cancel"), Gtk.ResponseType.CANCEL)
        dialog.add_button(_("_OK"), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_border_width(12)
        dialog.get_content_area().pack_start(box, True, True, 0)

        autostart = Gtk.CheckButton.new_with_mnemonic(_("_Start MCP server when GIMP launches"))
        autostart.set_active(settings["autostart"])
        box.pack_start(autostart, False, False, 0)

        port_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        port_label = Gtk.Label.new_with_mnemonic(_("_Port:"))
        port = Gtk.SpinButton.new_with_range(1, 65535, 1)
        port.set_value(settings["port"])
        port.set_activates_default(True)
        port_label.set_mnemonic_widget(port)
        port_row.pack_start(port_label, False, False, 0)
        port_row.pack_start(port, False, False, 0)
        box.pack_start(port_row, False, False, 0)

        note = Gtk.Label(label=_("Changes apply the next time the MCP server starts.\n"
                                 "If you change the port, set GIMP_MCP_PORT to the same\n"
                                 "value in your MCP client config."))
        note.set_xalign(0.0)
        note.get_style_context().add_class("dim-label")
        box.pack_start(note, False, False, 0)

        dialog.show_all()
        response = dialog.run()
        port.update()  # commit a value typed without leaving the field
        result = {"autostart": autostart.get_active(), "port": port.get_value_as_int()}
        dialog.destroy()
        return result if response == Gtk.ResponseType.OK else None

    def _run_settings(self, procedure, config, run_data):
        """Menu action: edit autostart and port, saved to gimp-mcp.json."""
        if config.get_property("run-mode") == Gimp.RunMode.INTERACTIVE:
            new_settings = self._show_settings_dialog(load_settings())
            if new_settings is None:
                return procedure.new_return_values(Gimp.PDBStatusType.CANCEL, GLib.Error())
        else:
            new_settings = {
                "autostart": bool(config.get_property("autostart")),
                "port": int(config.get_property("port")),
            }
        try:
            save_settings(new_settings)
        except OSError as e:
            message = f"Could not save MCP settings to {_settings_path()}: {e}"
            print(f"[MCP] {message}")
            return procedure.new_return_values(Gimp.PDBStatusType.EXECUTION_ERROR, GLib.Error(message))

        message = (f"MCP settings saved: autostart {'on' if new_settings['autostart'] else 'off'}, "
                   f"port {new_settings['port']}. Takes effect the next time the MCP server starts "
                   f"(restart GIMP for autostart).")
        if new_settings["port"] != DEFAULT_PORT:
            message += (f" Set GIMP_MCP_PORT={new_settings['port']} in your MCP client config "
                        f"so it connects to the same port.")
        print(f"[MCP] {message}")
        if config.get_property("run-mode") == Gimp.RunMode.INTERACTIVE:
            Gimp.message(message)
        return procedure.new_return_values(Gimp.PDBStatusType.SUCCESS, GLib.Error())

    @staticmethod
    def _is_check_server(request):
        try:
            j = json.loads(request)
        except (json.JSONDecodeError, TypeError):
            return False
        return isinstance(j, dict) and j.get("type") == "check_server"

    def _handle_client(self, client):
        """Serve the requests a client sends on one connection.

        After replying, the connection is closed (auto-disconnect) once the
        requests that have already arrived are answered, so several requests
        that arrive together each get a reply. One that arrives after the close
        is lost, so a client sending several should disable auto-disconnect
        first. A client that sends
        "disable_auto_disconnect" keeps its connection open until it closes
        it or stays idle for CLIENT_IDLE_TIMEOUT seconds. Each reply is one
        JSON object followed by a newline. Something that isn't a request gets
        an error reply and closes the connection, so nothing after it runs.
        A request that waits for another connection's command is dropped if
        the client closes the connection meanwhile (see _run_when_free).
        """
        # A bytearray: adding a read to bytes would copy the whole buffer.
        buf = bytearray()
        eof = False
        keep_alive = False
        served = False
        deadline = None  # when the request that has started arriving must be complete
        parse = True     # whether buf may now hold a whole request or a bad line
        close_after_error = False
        try:
            while True:
                if parse:
                    request, error, rest = next_request(buf, eof)
                    buf = bytearray(rest)
                else:
                    request = error = None
                if request is None and error is None:
                    # Without keep-alive, close once nothing more has arrived;
                    # a request that has started arriving is still read.
                    if eof or (served and not keep_alive and not buf
                               and not self._readable(client)):
                        break
                    if buf:
                        # One deadline per request: a client sending a byte
                        # now and then must not keep it open for good.
                        if deadline is None:
                            deadline = time.monotonic() + CLIENT_PARTIAL_TIMEOUT
                        timeout = deadline - time.monotonic()
                    else:
                        deadline, timeout = None, CLIENT_IDLE_TIMEOUT
                    try:
                        if timeout <= 0:
                            raise socket.timeout()
                        client.settimeout(timeout)
                        data = client.recv(65536)
                    except socket.timeout:
                        if buf:
                            self._reply(client, _malformed(
                                f"the request was not complete after "
                                f"{CLIENT_PARTIAL_TIMEOUT} s"))
                            close_after_error = True
                        break
                    if data:
                        buf += data
                        # Parsing the whole buffer after every read is
                        # quadratic for a large request. A request ends with
                        # "}" (or a newline after it), a bad line with a
                        # newline, and the keep-alive request with its name,
                        # so only those can complete something.
                        end = len(buf) - (len(data) - len(data.rstrip(_JSON_SPACE)))
                        parse = (b"\n" in data or data.rstrip(_JSON_SPACE).endswith(b"}")
                                 or buf[max(0, end - len(_KEEP_ALIVE_BYTES)):end]
                                 == _KEEP_ALIVE_BYTES)
                    else:
                        eof = parse = True
                    continue
                served = True
                deadline = None
                parse = True
                if error is not None:
                    # Stop at the first thing that isn't a request. Reading on
                    # would run JSON that follows other text: a web page can
                    # POST to this port, and the body of an HTTP request, after
                    # its header lines, would be executed.
                    self._reply(client, error)
                    close_after_error = True
                    break
                if request == KEEP_ALIVE_REQUEST:
                    keep_alive = True
                    response = {"status": "success", "results": "OK"}
                elif self._is_check_server(request):
                    # check_server is handled only here, without the lock (it
                    # makes no GIMP calls), so a probe from another plug-in
                    # process gets a reply even mid-command.
                    response = {"status": "success",
                                "results": {"running": True, "port": self.port}}
                else:
                    response, arrived = self._run_when_free(client, request)
                    if response is None:
                        print("[MCP] Dropped a request that waited for another command: "
                              "its client closed the connection meanwhile")
                        break
                    buf += arrived
                self._reply(client, response)
        except OSError as e:
            print(f"[MCP] Client connection error: {e}")
        except Exception as e:
            print(f"[MCP] Client handler error: {e}")
            traceback.print_exc()
        finally:
            if close_after_error:
                self._discard_input(client)
            try:
                client.close()
            except OSError:
                pass

    def _run_when_free(self, client, request):
        """Run a request once no other command is running.

        Returns its reply and the bytes the client sent while it waited, which
        the caller keeps for the next request. A request that had to wait for
        another command is not run, and its reply is None, if its client closed
        the connection while it waited (#164): a caller that timed out has
        given up on it, and retrying would apply the change twice. A client
        that only shut down its sending side looks the same, so it gets no
        reply in that case either.
        """
        arrived = b""
        lock = self.command_lock  # release the lock that was acquired
        waited = not lock.acquire(blocking=False)
        if waited:
            lock.acquire()
        try:
            if waited:
                arrived, closed = self._read_waiting(client)
                if closed:
                    return None, b""
            return self.execute_command(request), arrived
        finally:
            lock.release()

    @classmethod
    def _read_waiting(cls, client, limit=1 << 20):
        """Read what the client has already sent, without blocking.

        Returns the bytes and whether the client has closed its end. Reading
        them, not just peeking, finds an end of stream that comes after them
        (a request's newline sent on its own, then the close). Stops after
        `limit` bytes, counting the client as open.
        """
        data = bytearray()
        while len(data) < limit and cls._readable(client):
            try:
                chunk = client.recv(65536)
            except (BlockingIOError, socket.timeout):
                break
            except OSError:  # reset by the client
                return bytes(data), True
            if not chunk:
                return bytes(data), True
            data += chunk
        return bytes(data), False

    @staticmethod
    def _discard_input(client, seconds=2.0):
        """Read and drop what the client is still sending, for a little while.

        Closing a socket with unread input makes the system reset the
        connection, and the client may then lose the error reply it was sent.
        """
        try:
            client.shutdown(socket.SHUT_WR)
            end = time.monotonic() + seconds
            while (left := end - time.monotonic()) > 0:
                client.settimeout(left)
                if not client.recv(65536):
                    break
        except OSError:
            pass

    @staticmethod
    def _readable(client):
        """True if more bytes (or the client's end of stream) are already waiting."""
        try:
            with selectors.DefaultSelector() as sel:
                sel.register(client, selectors.EVENT_READ)
                return bool(sel.select(0))
        except (OSError, ValueError):
            return False

    @staticmethod
    def _reply(client, response):
        """Send one reply, followed by a newline."""
        try:
            text = json.dumps(response) if isinstance(response, dict) else str(response)
        except (TypeError, ValueError) as e:
            # A value json can't encode must not leave the client waiting for
            # a reply that never comes.
            text = json.dumps({"status": "error",
                               "error": f"The reply could not be encoded as JSON: {e}"})
        # Not whatever was left of the request's read deadline.
        client.settimeout(CLIENT_REPLY_TIMEOUT)
        client.sendall(text.encode("utf-8") + b"\n")

    def execute_command(self, request):
        """Run one command. Called from client threads; command_lock keeps commands from overlapping."""
        try:
            j = json.loads(request)
            if "type" in j and j["type"] == "get_image_bitmap":
                params = j.get("params", {})
                return self._get_current_image_bitmap(params)
            elif "type" in j and j["type"] == "get_image_metadata":
                return self._get_current_image_metadata(j.get("params", {}))
            elif "type" in j and j["type"] == "get_gimp_info":
                return self._get_gimp_info()
            elif "type" in j and j["type"] == "get_context_state":
                return self._get_context_state()
            elif "type" in j and j["type"] == "restart_server":
                return self._restart_server()
            elif "type" in j and j["type"] == "new_canvas":
                params = j.get("params", {})
                return self._new_canvas(params)
            # ── Category 1: File Operations ──────────────────────────────────
            elif "type" in j and j["type"] == "open_image":
                return self._open_image(j.get("params", {}))
            elif "type" in j and j["type"] == "open_image_as_layer":
                return self._open_image_as_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "save_xcf":
                return self._save_xcf(j.get("params", {}))
            elif "type" in j and j["type"] == "export_image":
                return self._export_image(j.get("params", {}))
            elif "type" in j and j["type"] == "batch_export":
                return self._batch_export(j.get("params", {}))
            # ── Category 2: Image Adjustments ────────────────────────────────
            elif "type" in j and j["type"] == "auto_levels":
                return self._auto_levels(j.get("params", {}))
            elif "type" in j and j["type"] == "adjust_curves":
                return self._adjust_curves(j.get("params", {}))
            elif "type" in j and j["type"] == "adjust_brightness_contrast":
                return self._adjust_brightness_contrast(j.get("params", {}))
            elif "type" in j and j["type"] == "adjust_hue_saturation":
                return self._adjust_hue_saturation(j.get("params", {}))
            elif "type" in j and j["type"] == "adjust_color_balance":
                return self._adjust_color_balance(j.get("params", {}))
            elif "type" in j and j["type"] == "sharpen":
                return self._sharpen(j.get("params", {}))
            elif "type" in j and j["type"] == "blur":
                return self._blur(j.get("params", {}))
            elif "type" in j and j["type"] == "denoise":
                return self._denoise(j.get("params", {}))
            elif "type" in j and j["type"] == "desaturate":
                return self._desaturate(j.get("params", {}))
            elif "type" in j and j["type"] == "invert_colors":
                return self._invert_colors(j.get("params", {}))
            # ── Category 3: Resize & Transform ───────────────────────────────
            elif "type" in j and j["type"] == "scale_image":
                return self._scale_image(j.get("params", {}))
            elif "type" in j and j["type"] == "scale_to_fit":
                return self._scale_to_fit(j.get("params", {}))
            elif "type" in j and j["type"] == "crop_to_selection":
                return self._crop_to_selection(j.get("params", {}))
            elif "type" in j and j["type"] == "crop_to_rect":
                return self._crop_to_rect(j.get("params", {}))
            elif "type" in j and j["type"] == "rotate_image":
                return self._rotate_image(j.get("params", {}))
            elif "type" in j and j["type"] == "flip_image":
                return self._flip_image(j.get("params", {}))
            elif "type" in j and j["type"] == "resize_canvas":
                return self._resize_canvas(j.get("params", {}))
            # ── Category 4: Selections ────────────────────────────────────────
            elif "type" in j and j["type"] == "select_rectangle":
                return self._select_rectangle(j.get("params", {}))
            elif "type" in j and j["type"] == "select_ellipse":
                return self._select_ellipse(j.get("params", {}))
            elif "type" in j and j["type"] == "select_by_color":
                return self._select_by_color(j.get("params", {}))
            elif "type" in j and j["type"] == "select_all":
                return self._select_all(j.get("params", {}))
            elif "type" in j and j["type"] == "select_none":
                return self._select_none(j.get("params", {}))
            elif "type" in j and j["type"] == "invert_selection":
                return self._invert_selection(j.get("params", {}))
            elif "type" in j and j["type"] == "modify_selection":
                return self._modify_selection(j.get("params", {}))
            # ── Category 5: Layer Operations ──────────────────────────────────
            elif "type" in j and j["type"] == "create_layer":
                return self._create_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "duplicate_layer":
                return self._duplicate_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "delete_layer":
                return self._delete_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "rename_layer":
                return self._rename_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "set_layer_properties":
                return self._set_layer_properties(j.get("params", {}))
            elif "type" in j and j["type"] == "reorder_layer":
                return self._reorder_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "flatten_image":
                return self._flatten_image(j.get("params", {}))
            elif "type" in j and j["type"] == "merge_visible_layers":
                return self._merge_visible_layers(j.get("params", {}))
            elif "type" in j and j["type"] == "list_layers":
                return self._list_layers(j.get("params", {}))
            # ── Category 6: Color & Paint ─────────────────────────────────────
            elif "type" in j and j["type"] == "fill_layer":
                return self._fill_layer(j.get("params", {}))
            elif "type" in j and j["type"] == "fill_selection":
                return self._fill_selection(j.get("params", {}))
            elif "type" in j and j["type"] == "set_colors":
                return self._set_colors(j.get("params", {}))
            elif "type" in j and j["type"] == "draw_line":
                return self._draw_line(j.get("params", {}))
            elif "type" in j and j["type"] == "draw_rectangle":
                return self._draw_rectangle(j.get("params", {}))
            elif "type" in j and j["type"] == "draw_ellipse":
                return self._draw_ellipse(j.get("params", {}))
            elif "type" in j and j["type"] == "fill_rectangle":
                return self._fill_rectangle(j.get("params", {}))
            elif "type" in j and j["type"] == "fill_ellipse":
                return self._fill_ellipse(j.get("params", {}))
            elif "type" in j and j["type"] == "gradient_fill":
                return self._gradient_fill(j.get("params", {}))
            # ── Category 7: Text ──────────────────────────────────────────────
            elif "type" in j and j["type"] == "add_text":
                return self._add_text(j.get("params", {}))
            elif "type" in j and j["type"] == "edit_text":
                return self._edit_text(j.get("params", {}))
            elif "type" in j and j["type"] == "list_fonts":
                return self._list_fonts(j.get("params", {}))
            # ── Category 8: Filters & Effects ────────────────────────────────
            elif "type" in j and j["type"] == "apply_drop_shadow":
                return self._apply_drop_shadow(j.get("params", {}))
            elif "type" in j and j["type"] == "apply_gaussian_blur":
                return self._apply_gaussian_blur(j.get("params", {}))
            elif "type" in j and j["type"] == "apply_pixelate":
                return self._apply_pixelate(j.get("params", {}))
            elif "type" in j and j["type"] == "apply_emboss":
                return self._apply_emboss(j.get("params", {}))
            elif "type" in j and j["type"] == "apply_vignette":
                return self._apply_vignette(j.get("params", {}))
            elif "type" in j and j["type"] == "apply_noise":
                return self._apply_noise(j.get("params", {}))
            elif "type" in j and j["type"] == "add_filter":
                return self._add_filter(j.get("params", {}))
            elif "type" in j and j["type"] == "list_filters":
                return self._list_filters(j.get("params", {}))
            elif "type" in j and j["type"] == "edit_filter":
                return self._edit_filter(j.get("params", {}))
            elif "type" in j and j["type"] == "remove_filter":
                return self._remove_filter(j.get("params", {}))
            elif "type" in j and j["type"] == "merge_filters":
                return self._merge_filters(j.get("params", {}))
            elif "type" in j and j["type"] == "describe_filter":
                return self._describe_filter(j.get("params", {}))
            # ── Category 9: Export Pipelines ──────────────────────────────────
            elif "type" in j and j["type"] == "export_icon_sizes":
                return self._export_icon_sizes(j.get("params", {}))
            elif "type" in j and j["type"] == "export_web_optimized":
                return self._export_web_optimized(j.get("params", {}))
            elif "type" in j and j["type"] == "batch_resize":
                return self._batch_resize(j.get("params", {}))
            elif "type" in j and j["type"] == "export_sprite_sheet":
                return self._export_sprite_sheet(j.get("params", {}))
            elif "type" in j and j["type"] == "export_social_media_kit":
                return self._export_social_media_kit(j.get("params", {}))
            # ── Category 10: Utility ──────────────────────────────────────────
            elif "type" in j and j["type"] == "list_images":
                return self._list_images(j.get("params", {}))
            elif "type" in j and j["type"] == "set_active_image":
                return self._set_active_image(j.get("params", {}))
            elif "type" in j and j["type"] == "undo":
                return self._undo(j.get("params", {}))
            elif "type" in j and j["type"] == "redo":
                return self._redo(j.get("params", {}))
            elif "type" in j and j["type"] == "convert_color_mode":
                return self._convert_color_mode(j.get("params", {}))
            elif "type" in j and j["type"] == "close_image":
                return self._close_image(j.get("params", {}))
            elif "type" in j and j["type"] == "get_selection_bounds":
                return self._get_selection_bounds(j.get("params", {}))
            elif "type" in j and j["type"] == "get_pixel_color":
                return self._get_pixel_color(j.get("params", {}))
            elif "type" in j and j["type"] == "get_histogram":
                return self._get_histogram(j.get("params", {}))
            elif "type" in j and j["type"] == "warp_region":
                return self._warp_region(j.get("params", {}))
            elif "cmds" in j:
                a = ['python-fu-exec', j["cmds"]]
            else:
                params = j.get("params")
                # Clients send code under other type names too (run_tests.py
                # uses "exec"), so any request with args runs as call_api.
                if j.get("type", "call_api") != "call_api" and not (
                        isinstance(params, dict) and "args" in params):
                    # This used to fail with just "'args'".
                    return {"status": "error",
                            "error": f"Unknown command type {j['type']!r}"}
                a = params.get("args") if isinstance(params, dict) else None
            return self._call_api(a)

        except Exception as e:
            error_msg = f"Error executing command: {str(e)}\n{traceback.format_exc()}"
            print(error_msg)
            return {
                "status": "error",
                "error": str(e),
                "traceback": traceback.format_exc()
            }

    # call_api modes that evaluate expressions and return their values; any
    # other mode runs the strings as code and returns what they print.
    EVAL_MODES = ("pyGObject-eval", "python-fu-eval")

    def _call_api(self, args):
        """Run call_api's args: [mode, [code, ...]].

        Both kinds run in the persistent context, so an expression can read a
        variable an earlier command set. The docs named the eval mode
        "pyGObject-eval" but the plugin only knew "python-fu-eval", so the
        documented spelling ran the expression as a statement and returned "".
        """
        if (not isinstance(args, list) or len(args) != 2 or not isinstance(args[0], str)
                or not isinstance(args[1], list)
                or not all(isinstance(c, str) for c in args[1])):
            # A string instead of a list used to run each of its characters.
            return {"status": "error",
                    "error": "args must be [mode, [code, ...]], e.g. "
                             "[\"pyGObject-console\", [\"print(1)\"]] or "
                             f"[\"pyGObject-eval\", [\"1 + 1\"]]; got {args!r:.200}"}
        mode, code = args
        if mode in self.EVAL_MODES:
            print(f"evaluating exprs: {code!r:.500}")
            return {"status": "success", "results": [str(eval(e, self.context)) for e in code]}
        print(f"Executing commands: {code!r:.500}")
        result = {"status": "success",
                  "results": [exec_and_get_results(c, self.context) for c in code]}
        print(f"Command result: {result!r:.500}")
        return result

    def _get_current_image_bitmap(self, params=None):
        """Get the current image as a base64-encoded bitmap with optional scaling and region selection."""
        try:
            if params is None:
                params = {}
                
            print(f"Getting current image bitmap with params: {params}")

            # Extract parameters
            max_width = params.get("max_width")
            max_height = params.get("max_height")
            image_index = params.get("image_index", 0)

            # Scaling bounds below 1 would divide by zero or scale to nothing
            for key, value in [("max_width", max_width), ("max_height", max_height)]:
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int):
                    return {
                        "status": "error",
                        "error": f"'{key}' must be of type int, got {type(value).__name__}"
                    }
                if value < 1:
                    return {
                        "status": "error",
                        "error": f"'{key}' must be at least 1, got {value}"
                    }

            # Extract region parameters if provided
            region = params.get("region")
            # Any region given, even {} or one with only scaling bounds, asks for a
            # region and must name its rectangle; it never means the full image
            region_requested = region is not None
            if region is None:
                region = {}
            if not isinstance(region, dict):
                return {
                    "status": "error",
                    "error": f"'region' must be an object, got {type(region).__name__}"
                }

            # Region values are integers: the origin at least 0, sizes and
            # scaling bounds at least 1 (an empty region can't be rendered)
            for key, minimum in [("origin_x", 0), ("origin_y", 0), ("width", 1), ("height", 1),
                                 ("max_width", 1), ("max_height", 1)]:
                value = region.get(key)
                if value is None:
                    continue
                if isinstance(value, bool) or not isinstance(value, int):
                    return {
                        "status": "error",
                        "error": f"Region parameter '{key}' must be of type int, got {type(value).__name__}"
                    }
                if value < minimum:
                    return {
                        "status": "error",
                        "error": f"Region parameter '{key}' must be at least {minimum}, got {value}"
                    }
            
            origin_x = region.get("origin_x")
            origin_y = region.get("origin_y")
            region_width = region.get("width")
            region_height = region.get("height")
            scaled_to_width = region.get("max_width")  # Region scaling uses max_width/max_height
            scaled_to_height = region.get("max_height")

            # Select the requested image (default 0 = most recently active)
            try:
                original_image = self._get_image(self._index(image_index, "image_index"))
            except (RuntimeError, ValueError) as e:
                return {
                    "status": "error",
                    "error": str(e)
                }

            # Get original image dimensions
            orig_img_width = original_image.get_width()
            orig_img_height = original_image.get_height()

            # With nothing visible the snapshot would be blank (or, with every layer
            # hidden, show a hidden layer's pixels), so report an error instead. A layer
            # counts only if it is visible with opacity above 0 and touches the canvas;
            # a group counts only when it does and contains such a layer. The test is
            # on the layers, not on a group's box, which can span the canvas while
            # every child lies outside it (#141). A visible filter, such as a drop
            # shadow, can draw a layer's or group's pixels onto the canvas from
            # outside it, so below one, position doesn't matter
            def on_canvas(item):
                _, x, y = item.get_offsets()
                return (x < orig_img_width and y < orig_img_height and
                        x + item.get_width() > 0 and y + item.get_height() > 0)

            def has_filter(item):
                return any(f.get_visible() for f in item.get_filters())

            def has_visible(items, anywhere=False):
                for item in items:
                    if not item.get_visible() or item.get_opacity() <= 0:
                        continue
                    if item.is_group():
                        if has_visible(item.get_children(), anywhere or has_filter(item)):
                            return True
                    # The position first: get_filters() is a call into GIMP
                    elif anywhere or on_canvas(item) or has_filter(item):
                        return True
                return False

            if not has_visible(original_image.get_layers()):
                return {
                    "status": "error",
                    "error": "No visible layers in the image (all layers are hidden, at 0% opacity "
                             "or outside the canvas, or the image has no layers)"
                }

            # Validate region before creating any temporary image
            if region_requested:
                # Validate region parameters
                missing = [key for key, value in [("origin_x", origin_x), ("origin_y", origin_y),
                                                  ("width", region_width), ("height", region_height)]
                           if value is None]
                if missing:
                    return {
                        "status": "error",
                        "error": "For region selection, all parameters are required: origin_x, origin_y, width, height"
                                 f" (missing: {', '.join(missing)})"
                    }

                # Validate region bounds
                if (origin_x < 0 or origin_y < 0 or
                    origin_x + region_width > orig_img_width or
                    origin_y + region_height > orig_img_height):
                    return {
                        "status": "error",
                        "error": f"Region bounds invalid. Image size: {orig_img_width}x{orig_img_height}, "
                               f"requested region: ({origin_x},{origin_y}) {region_width}x{region_height}"
                    }

            # Render the visible composite of the region or the full image into a
            # temporary image, deleted in finally. Filters crossing the region edge
            # apply before the cut, so a region equals the same rectangle of the full
            # bitmap; only one layer is copied, and the user's selection and
            # clipboard stay untouched
            final_image = None
            temp_path = None

            try:
                if region_requested:
                    print("Processing region extraction...")
                    final_image = self._render_visible(original_image, origin_x, origin_y,
                                                       region_width, region_height)
                else:
                    print("Processing full image...")
                    final_image = self._render_visible(original_image, 0, 0,
                                                       orig_img_width, orig_img_height)

                # Calculate target dimensions
                current_width = final_image.get_width()
                current_height = final_image.get_height()
                target_width = current_width
                target_height = current_height
                
                # Determine scaling target: a region's own bounds, or else the
                # top-level ones. Either bound may be given alone and limits
                # only its own dimension
                if scaled_to_width is not None or scaled_to_height is not None:
                    max_w, max_h = scaled_to_width, scaled_to_height
                else:
                    max_w, max_h = max_width, max_height

                # Apply center inside scaling if target dimensions provided
                if max_w is not None or max_h is not None:
                    # Bounds only shrink: a missing bound, or one above the current
                    # size, is the current size. Otherwise a lone max_width=100 would
                    # blow a 1x1000 image up to 100x100000
                    max_w = current_width if max_w is None else min(max_w, current_width)
                    max_h = current_height if max_h is None else min(max_h, current_height)

                    # Calculate center inside scaling in integers: float division can
                    # come out a pixel short (51x43 with max_width=51 gave 51x42)
                    if current_width * max_h > max_w * current_height:
                        # Width is the limiting factor
                        target_width = max_w
                        target_height = max(1, max_w * current_height // current_width)
                    else:
                        # Height is the limiting factor
                        target_height = max_h
                        target_width = max(1, max_h * current_width // current_height)
                    
                    print(f"Scaling from {current_width}x{current_height} to {target_width}x{target_height}")

                    # Scale the image if dimensions changed
                    if target_width != current_width or target_height != current_height:
                        try:
                            self._check_ok(final_image.scale(target_width, target_height),
                                           "Scaling the preview copy")
                        except (RuntimeError) as scale_error:
                            raise RuntimeError(f"Failed to scale image from {current_width}x{current_height} to {target_width}x{target_height}: {scale_error}")

                # Create a temporary file for export
                temp_fd, temp_path = tempfile.mkstemp(suffix='.png')
                os.close(temp_fd)  # Close the file descriptor as GIMP will handle the file
            
                # Export the final image as PNG (_render_visible always gives it a layer)
                # Export the image to PNG
                try:
                    # In GIMP 3.0, use the simplified export approach
                    from gi.repository import Gio
                    file_obj = Gio.File.new_for_path(temp_path)
                    
                    # Use file-png-export with the correct parameters for GIMP 3.0
                    export_proc = Gimp.get_pdb().lookup_procedure('file-png-export')
                    if not export_proc:
                        return {
                            "status": "error",
                            "error": "PNG export procedure not found"
                        }
                    
                    export_config = export_proc.create_config()
                    export_config.set_property('image', final_image)
                    export_config.set_property('file', file_obj)

                    result = self._run_pdb(export_proc, export_config)
                    print(f"Export result: {result}")
                    
                except Exception as export_error:
                    print(f"Export error: {export_error}")
                    # Fallback: try using the PDB directly with correct arguments
                    try:
                        from gi.repository import Gio
                        file_obj = Gio.File.new_for_path(temp_path)
                        
                        # Gimp.file_save(run_mode, image, file, options) returns False
                        # instead of raising when the save fails.
                        self._check_ok(
                            Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, final_image, file_obj, None),
                            "Gimp.file_save",
                        )
                        print("Fallback export successful")
                    except Exception as fallback_error:
                        print(f"Fallback export error: {fallback_error}")
                        # Try another fallback using gimp-file-save PDB procedure
                        try:
                            pdb = Gimp.get_pdb()
                            save_proc = pdb.lookup_procedure('gimp-file-save')
                            if save_proc:
                                save_config = save_proc.create_config()
                                # gimp-file-save defaults to interactive, which
                                # could open the export dialog and wait for it.
                                save_config.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)
                                save_config.set_property('image', final_image)
                                save_config.set_property('file', file_obj)
                                save_result = self._run_pdb(save_proc, save_config)
                                print(f"PDB save result: {save_result}")
                            else:
                                return {
                                    "status": "error",
                                    "error": f"All export methods failed: {export_error}, fallback: {fallback_error}"
                                }
                        except Exception as pdb_error:
                            return {
                                "status": "error",
                                "error": f"All export methods failed: {export_error}, fallback: {fallback_error}, PDB: {pdb_error}"
                            }
                
                # Read the exported file and encode as base64
                with open(temp_path, 'rb') as f:
                    image_data = f.read()
                    encoded_image = base64.b64encode(image_data).decode('utf-8')
                
                # Get final image metadata
                final_width = final_image.get_width()
                final_height = final_image.get_height()
                
                return {
                    "status": "success",
                    "results": {
                        "image_data": encoded_image,
                        "format": "png",
                        "width": final_width,
                        "height": final_height,
                        "original_width": orig_img_width,
                        "original_height": orig_img_height,
                        "encoding": "base64",
                        "processing_applied": {
                            "region_extracted": region_requested,
                            "scaled": target_width != current_width or target_height != current_height,
                            "region_coords": {"x": origin_x, "y": origin_y, "w": region_width, "h": region_height} if origin_x is not None else None
                        }
                    }
                }
                
            finally:
                # Clean up the temporary image
                if final_image is not None:
                    try:
                        final_image.delete()
                    except (AttributeError, RuntimeError) as e:
                        print(f"Warning: Failed to delete temporary image: {e}")
                        
                # Clean up the temporary file
                if temp_path and os.path.exists(temp_path):
                    os.unlink(temp_path)

        except (RuntimeError, AttributeError, OSError, ValueError) as e:
            return {
                "status": "error",
                "error": f"Processing error: {str(e)}",
                "traceback": traceback.format_exc()
            }

    def _get_current_image_metadata(self, params=None):
        """Get comprehensive metadata about an image without bitmap data."""
        try:
            print("Getting current image metadata...")
            params = params or {}
            image = self._get_image(params.get("image_index", 0))
            
            # Basic image properties
            width = image.get_width()
            height = image.get_height()
            
            # Get image type and base type
            base_type = image.get_base_type()
            base_type_str = self._base_type_to_string(base_type)
            
            # Get precision and color profile info
            precision = image.get_precision()
            precision_str = self._precision_to_string(precision)
            
            # Get layers information
            layers = image.get_layers()
            layers_info = []
            for i, layer in enumerate(layers):
                try:
                    layer_info = {
                        "name": layer.get_name(),
                        "visible": layer.get_visible(),
                        "opacity": layer.get_opacity(),
                        "width": layer.get_width(),
                        "height": layer.get_height(),
                        "has_alpha": layer.has_alpha(),
                        "is_group": layer.is_group_layer(),
                        "layer_type": self._get_layer_type_string(layer)
                    }
                    # Try to get layer mode if available
                    try:
                        layer_info["blend_mode"] = self._blend_mode_to_string(layer.get_mode())
                    except Exception:
                        layer_info["blend_mode"] = "unknown"
                    
                    layers_info.append(layer_info)
                except Exception as layer_error:
                    print(f"Error getting layer {i} info: {layer_error}")
                    layers_info.append({
                        "name": f"Layer {i}",
                        "error": str(layer_error)
                    })
            
            # Get channels information
            channels = image.get_channels()
            channels_info = []
            for i, channel in enumerate(channels):
                try:
                    channel_info = {
                        "name": channel.get_name(),
                        "visible": channel.get_visible(),
                        "opacity": channel.get_opacity(),
                        "color": "#{:02x}{:02x}{:02x}".format(*srgb_bytes_from_color(channel.get_color())[:3]),
                    }
                    channels_info.append(channel_info)
                except Exception as channel_error:
                    print(f"Error getting channel {i} info: {channel_error}")
                    channels_info.append({
                        "name": f"Channel {i}",
                        "error": str(channel_error)
                    })
            
            # Get paths/vectors information
            paths = []
            try:
                image_paths = image.get_paths()
                for i, path in enumerate(image_paths):
                    try:
                        path_info = {
                            "name": path.get_name(),
                            "visible": path.get_visible(),
                            "num_strokes": len(path.get_strokes()) if hasattr(path, 'get_strokes') else 0
                        }
                        paths.append(path_info)
                    except Exception as path_error:
                        print(f"Error getting path {i} info: {path_error}")
                        paths.append({
                            "name": f"Path {i}",
                            "error": str(path_error)
                        })
            except Exception as paths_error:
                print(f"Error getting paths: {paths_error}")
            
            # Get file information if available
            file_info = {}
            try:
                image_file = image.get_file()
                if image_file:
                    file_info = {
                        "path": image_file.get_path() if hasattr(image_file, 'get_path') else None,
                        "uri": image_file.get_uri() if hasattr(image_file, 'get_uri') else None,
                        "basename": image_file.get_basename() if hasattr(image_file, 'get_basename') else None
                    }
            except Exception as file_error:
                print(f"Error getting file info: {file_error}")
                file_info = {"error": str(file_error)}
            
            # Get resolution information
            resolution_x = resolution_y = None
            try:
                # get_resolution() returns (ok, x, y); unpacking it into two
                # names raised, which left both values None.
                ok, res_x, res_y = image.get_resolution()
                if ok:
                    resolution_x, resolution_y = res_x, res_y
            except Exception as res_error:
                print(f"Error getting resolution: {res_error}")
            
            # Check if image has unsaved changes
            is_dirty = False
            try:
                is_dirty = image.is_dirty()
            except Exception as dirty_error:
                print(f"Error getting dirty status: {dirty_error}")
            
            metadata = {
                "basic": {
                    "width": width,
                    "height": height,
                    "base_type": base_type_str,
                    "precision": precision_str,
                    "resolution_x": resolution_x,
                    "resolution_y": resolution_y,
                    "is_dirty": is_dirty
                },
                "structure": {
                    "num_layers": len(layers),
                    "num_channels": len(channels),
                    "num_paths": len(paths),
                    "layers": layers_info,
                    "channels": channels_info,
                    "paths": paths
                },
                "file": file_info
            }
            
            return {
                "status": "success",
                "results": metadata
            }
            
        except Exception as e:
            error_msg = f"Error getting image metadata: {str(e)}\n{traceback.format_exc()}"
            print(error_msg)
            return {
                "status": "error",
                "error": str(e),
                "traceback": traceback.format_exc()
            }

    def _base_type_to_string(self, base_type):
        """Convert GIMP base type enum to string."""
        try:
            base_type_map = {
                Gimp.ImageBaseType.RGB: "RGB",
                Gimp.ImageBaseType.GRAY: "Grayscale",
                Gimp.ImageBaseType.INDEXED: "Indexed"
            }
            return base_type_map.get(base_type, f"Unknown ({base_type})")
        except Exception:
            return str(base_type)

    # Gimp.Precision values -> GIMP 3 enum names (the *_GAMMA names of GIMP 2.10 are
    # *_NON_LINEAR now, and every component type also has a *_PERCEPTUAL variant).
    _PRECISION_NAMES = {
        100: "U8_LINEAR", 150: "U8_NON_LINEAR", 175: "U8_PERCEPTUAL",
        200: "U16_LINEAR", 250: "U16_NON_LINEAR", 275: "U16_PERCEPTUAL",
        300: "U32_LINEAR", 350: "U32_NON_LINEAR", 375: "U32_PERCEPTUAL",
        500: "HALF_LINEAR", 550: "HALF_NON_LINEAR", 575: "HALF_PERCEPTUAL",
        600: "FLOAT_LINEAR", 650: "FLOAT_NON_LINEAR", 675: "FLOAT_PERCEPTUAL",
        700: "DOUBLE_LINEAR", 750: "DOUBLE_NON_LINEAR", 775: "DOUBLE_PERCEPTUAL",
    }

    def _precision_to_string(self, precision):
        """Convert GIMP precision enum to its GIMP 3 name, e.g. U8_NON_LINEAR."""
        try:
            return self._PRECISION_NAMES.get(int(precision), f"precision-{precision}")
        except Exception:
            return str(precision)

    def _get_layer_type_string(self, layer):
        """Return the layer's pixel type: RGB, RGBA, GRAY, GRAYA, INDEXED or INDEXEDA.

        Gimp.Drawable.type() is a method; reading `layer.type` used to report
        the bound method's repr instead.
        """
        try:
            names = {
                Gimp.ImageType.RGB_IMAGE:      "RGB",
                Gimp.ImageType.RGBA_IMAGE:     "RGBA",
                Gimp.ImageType.GRAY_IMAGE:     "GRAY",
                Gimp.ImageType.GRAYA_IMAGE:    "GRAYA",
                Gimp.ImageType.INDEXED_IMAGE:  "INDEXED",
                Gimp.ImageType.INDEXEDA_IMAGE: "INDEXEDA",
            }
            image_type = layer.type()
            return names.get(image_type, str(image_type))
        except Exception as e:
            print(f"Warning: Could not determine layer type: {e}")
            return "unknown"

    def _get_gimp_info(self):
        """Get comprehensive information about GIMP installation and environment."""
        try:
            print("Getting GIMP environment information...")
            
            gimp_info = {"mcp_plugin_version": PLUGIN_VERSION}

            # Basic GIMP version and build information
            try:
                version_info = {}
                
                # Try different methods to get version info
                try:
                    # Try the version() method if it exists
                    if hasattr(Gimp, 'version'):
                        version_info["version_method"] = str(Gimp.version())
                except Exception as v_error:
                    version_info["version_method_error"] = str(v_error)
                
                # Try to get version from constants if they exist
                for attr in ['MAJOR_VERSION', 'MINOR_VERSION', 'MICRO_VERSION']:
                    try:
                        if hasattr(Gimp, attr):
                            version_info[attr.lower()] = getattr(Gimp, attr)
                    except Exception as attr_error:
                        version_info[f"{attr.lower()}_error"] = str(attr_error)
                
                # Get available version-related attributes
                version_attrs = [attr for attr in dir(Gimp) if 'version' in attr.lower()]
                if version_attrs:
                    version_info["available_version_attributes"] = version_attrs
                
                # Try to get version string from any available source
                version_string = "Unknown"
                try:
                    # Check if there's a version string constant
                    if hasattr(Gimp, 'VERSION'):
                        version_string = str(Gimp.VERSION)
                    elif hasattr(Gimp, 'version_string'):
                        version_string = str(Gimp.version_string())
                    elif hasattr(Gimp, 'get_version'):
                        version_string = str(Gimp.get_version())
                except Exception:
                    pass
                
                version_info["detected_version"] = version_string
                version_info["gimp_module_type"] = str(type(Gimp))
                
                gimp_info["version"] = version_info
                
            except Exception as version_error:
                print(f"Error getting version info: {version_error}")
                gimp_info["version"] = {"error": str(version_error)}
            
            # Installation and directory information
            try:
                directories = {}
                
                # Safely try each directory method
                directory_methods = [
                    ('user_directory', 'directory'),
                    ('system_data_directory', 'data_directory'), 
                    ('locale_directory', 'locale_directory'),
                    ('plugin_directory', 'plug_in_directory'),
                    ('sysconf_directory', 'sysconf_directory')
                ]
                
                for dir_name, method_name in directory_methods:
                    try:
                        if hasattr(Gimp, method_name):
                            method = getattr(Gimp, method_name)
                            if callable(method):
                                directories[dir_name] = str(method())
                            else:
                                directories[dir_name] = str(method)
                        else:
                            directories[f"{dir_name}_not_available"] = True
                    except Exception as method_error:
                        directories[f"{dir_name}_error"] = str(method_error)
                
                # List available directory-related methods
                dir_attrs = [attr for attr in dir(Gimp) if 'dir' in attr.lower()]
                directories["available_directory_methods"] = dir_attrs
                
                gimp_info["directories"] = directories
                
            except Exception as dir_error:
                print(f"Error getting directory info: {dir_error}")
                gimp_info["directories"] = {"error": str(dir_error)}
            
            # Current session information
            try:
                images = Gimp.get_images()
                gimp_info["session"] = {
                    "num_open_images": len(images),
                    "has_open_images": len(images) > 0,
                    "open_image_files": []
                }
                
                # Get file information for open images
                for i, image in enumerate(images):
                    try:
                        image_file = image.get_file()
                        file_info = {
                            "index": i,
                            "width": image.get_width(),
                            "height": image.get_height(),
                            "base_type": self._base_type_to_string(image.get_base_type()),
                            "is_dirty": image.is_dirty() if hasattr(image, 'is_dirty') else None
                        }
                        
                        if image_file:
                            file_info.update({
                                "path": image_file.get_path() if hasattr(image_file, 'get_path') else None,
                                "basename": image_file.get_basename() if hasattr(image_file, 'get_basename') else None
                            })
                        else:
                            file_info["path"] = "Untitled"
                            
                        gimp_info["session"]["open_image_files"].append(file_info)
                    except Exception as image_error:
                        print(f"Error getting image {i} info: {image_error}")
                        gimp_info["session"]["open_image_files"].append({
                            "index": i,
                            "error": str(image_error)
                        })
                        
            except Exception as session_error:
                print(f"Error getting session info: {session_error}")
                gimp_info["session"] = {"error": str(session_error)}
            
            # PDB (Procedure Database) information
            try:
                pdb = Gimp.get_pdb()
                pdb_info = {
                    "available": pdb is not None,
                    "type": str(type(pdb)) if pdb else None
                }
                
                # Try to get some example procedures
                if pdb:
                    sample_procedures = []
                    try:
                        # Test some common procedures
                        test_procs = ['file-png-export', 'gimp-file-save', 'gimp-image-new', 'python-fu-console']
                        for proc_name in test_procs:
                            try:
                                proc = pdb.lookup_procedure(proc_name)
                                sample_procedures.append({
                                    "name": proc_name,
                                    "available": proc is not None,
                                    "type": str(type(proc)) if proc else None
                                })
                            except Exception:
                                sample_procedures.append({
                                    "name": proc_name,
                                    "available": False,
                                    "error": "lookup_failed"
                                })
                    except Exception as proc_error:
                        print(f"Error testing procedures: {proc_error}")
                    
                    pdb_info["sample_procedures"] = sample_procedures
                
                gimp_info["pdb"] = pdb_info
                
            except Exception as pdb_error:
                print(f"Error getting PDB info: {pdb_error}")
                gimp_info["pdb"] = {"error": str(pdb_error)}
            
            # Context and environment information
            try:
                context_info = {}
                
                # Try to get current context information
                # The same sRGB colors as get_context_state: str() of a
                # Gegl.Color is only its Python repr.
                context_info["foreground_color"] = self._context_color(Gimp.context_get_foreground)
                context_info["background_color"] = self._context_color(Gimp.context_get_background)
                
                try:
                    brush_size = Gimp.context_get_brush_size()
                    context_info["brush_size"] = brush_size if brush_size else None
                except Exception:
                    context_info["brush_size"] = "unavailable"
                
                gimp_info["context"] = context_info
                
            except Exception as context_error:
                print(f"Error getting context info: {context_error}")
                gimp_info["context"] = {"error": str(context_error)}
            
            # Capabilities and features
            try:
                capabilities = {
                    "has_python_console": True,  # We're running Python
                    "mcp_server_running": True,  # We're responding to MCP requests
                    "supports_image_export": True,  # We have the bitmap export function
                    "supports_metadata_export": True,  # We have the metadata function
                    "supports_gimp_info": True,  # We have the gimp info function
                    "api_version": "3.0+",
                    "python_version": sys.version,
                    "available_modules": [],
                    "gimp_module_attributes": len(dir(Gimp)),
                    "gimp_methods": [attr for attr in dir(Gimp) if callable(getattr(Gimp, attr, None))][:20]  # First 20 methods
                }
                
                # Test for available Python modules
                test_modules = ['gi.repository.Gimp', 'gi.repository.Gegl', 'gi.repository.Gio', 'json', 'base64', 'tempfile']
                for module_name in test_modules:
                    try:
                        if module_name == 'gi.repository.Gimp':
                            # Already imported
                            capabilities["available_modules"].append({"name": module_name, "available": True})
                        elif module_name == 'gi.repository.Gegl':
                            from gi.repository import Gegl  # noqa: F401
                            capabilities["available_modules"].append({"name": module_name, "available": True})
                        elif module_name == 'gi.repository.Gio':
                            from gi.repository import Gio  # noqa: F401
                            capabilities["available_modules"].append({"name": module_name, "available": True})
                        else:
                            __import__(module_name)
                            capabilities["available_modules"].append({"name": module_name, "available": True})
                    except ImportError:
                        capabilities["available_modules"].append({"name": module_name, "available": False})
                    except Exception as mod_error:
                        capabilities["available_modules"].append({"name": module_name, "available": False, "error": str(mod_error)})
                
                gimp_info["capabilities"] = capabilities
                
            except Exception as cap_error:
                print(f"Error getting capabilities: {cap_error}")
                gimp_info["capabilities"] = {"error": str(cap_error)}
            
            # System and platform information
            try:
                
                system_info = {
                    "platform": platform.platform(),
                    "system": platform.system(),
                    "machine": platform.machine(),
                    "python_version": platform.python_version(),
                    "environment_vars": {
                        "HOME": os.environ.get("HOME"),
                        "USER": os.environ.get("USER"), 
                        "GIMP_PLUG_IN_DIR": os.environ.get("GIMP_PLUG_IN_DIR"),
                        "GIMP_DATA_DIR": os.environ.get("GIMP_DATA_DIR")
                    }
                }
                
                gimp_info["system"] = system_info
                
            except Exception as sys_error:
                print(f"Error getting system info: {sys_error}")
                gimp_info["system"] = {"error": str(sys_error)}
            
            return {
                "status": "success",
                "results": gimp_info
            }
            
        except Exception as e:
            error_msg = f"Error getting GIMP info: {str(e)}\n{traceback.format_exc()}"
            return {
                "status": "error",
                "error": error_msg,
                "traceback": traceback.format_exc()
            }

    @staticmethod
    def _context_color(getter):
        """A context color (getter: Gimp.context_get_foreground or _background) as sRGB,
        like get_pixel_color (#85): color_hex, color_rgb (0-255) and alpha (0-255), or
        {"error": ...}. Gegl.Color.get_rgba() gives linear-light values, which read as
        much darker colors (#808080 -> 0.216 per channel)."""
        try:
            red, green, blue, alpha = srgb_bytes_from_color(getter())
        except Exception as color_err:
            return {"error": str(color_err)}
        return {
            "color_hex": f"#{red:02x}{green:02x}{blue:02x}",
            "color_rgb": [red, green, blue],
            "alpha": alpha,
        }

    def _get_context_state(self):
        """Get current GIMP context state (colors, brush, tool settings)."""
        try:
            print("Getting GIMP context state...")

            context_state = {}

            for key, getter, description in (
                ("foreground_color", Gimp.context_get_foreground, "Current foreground color"),
                ("background_color", Gimp.context_get_background, "Current background color"),
            ):
                context_state[key] = {**self._context_color(getter), "description": description}

            # Get brush information
            try:
                brush = Gimp.context_get_brush()
                if brush:
                    context_state["brush"] = {
                        "name": brush.get_name() if hasattr(brush, 'get_name') else str(brush),
                        "description": "Current brush"
                    }
            except Exception as brush_err:
                context_state["brush_error"] = str(brush_err)

            # Get opacity
            try:
                opacity = Gimp.context_get_opacity()
                context_state["opacity"] = {
                    "value": opacity,  # Already in percentage (0-100)
                    "description": "Current opacity percentage (0-100)"
                }
            except Exception as opacity_err:
                context_state["opacity_error"] = str(opacity_err)

            # Get paint mode
            try:
                paint_mode = Gimp.context_get_paint_mode()
                context_state["paint_mode"] = {
                    "value": str(paint_mode),
                    "description": "Current paint/blend mode"
                }
            except Exception as mode_err:
                context_state["paint_mode_error"] = str(mode_err)

            # Get feather setting (if available)
            try:
                feather = Gimp.context_get_feather()
                feather_radius = Gimp.context_get_feather_radius()
                context_state["feather"] = {
                    "enabled": feather,
                    "radius": feather_radius,
                    "description": "Selection feathering state"
                }
            except Exception:
                context_state["feather_note"] = "Feather settings not available in context"

            # Get antialias setting
            try:
                antialias = Gimp.context_get_antialias()
                context_state["antialias"] = {
                    "enabled": antialias,
                    "description": "Antialiasing state for selections"
                }
            except Exception:
                context_state["antialias_note"] = "Antialias setting not available"

            return {
                "status": "success",
                "results": context_state
            }

        except Exception as e:
            error_msg = f"Error getting context state: {str(e)}\n{traceback.format_exc()}"
            return {
                "status": "error",
                "error": error_msg,
                "traceback": traceback.format_exc()
            }

    def _bind_listener(self):
        """Create, bind and listen on the server socket. Raises OSError on failure."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.settimeout(1.0)
            sock.bind((self.host, self.port))
            # Room for several clients connecting at once (the MCP server opens
            # a connection per call); with 1, extra connects wait for a retry.
            sock.listen(16)
        except OSError:
            sock.close()
            raise
        return sock

    def _rebind(self):
        """Replace the listening socket. Runs only on the accept thread.

        Clients already connected keep their own sockets. If the port can't
        be bound again the server stops, and the main loop is quit so the
        plug-in process exits instead of idling without a server.
        """
        print("Restarting MCP server socket...")
        if self.socket:
            try:
                self.socket.close()
            except OSError:
                pass
            self.socket = None
        try:
            self.socket = self._bind_listener()
            print(f"MCP server restarted on {self.host}:{self.port}")
            self._restart_result = {
                "status": "success",
                "results": {"restarted": True, "host": self.host, "port": self.port}
            }
        except OSError as e:
            print(f"MCP server restart failed, server stopped: {e}")
            self.running = False
            self._restart_result = {
                "status": "error",
                "error": f"Restart failed, the MCP server has stopped: {e}"
            }
            if getattr(self, "_glib_loop", None):
                self._glib_loop.quit()
        self._restart_requested.clear()
        self._restart_done.set()

    def _restart_server(self):
        """Re-bind the listening socket of the server running in this process.

        The accept thread does the re-bind (see _rebind) so the socket is never
        replaced under a running accept(). Called from a client thread.
        """
        if not self.running or self.socket is None:
            return {"status": "error", "error": "The MCP server is not running in this process"}
        self._restart_done.clear()
        self._restart_requested.set()
        # The accept loop checks for a restart at least once a second
        # (the listening socket's accept timeout).
        if not self._restart_done.wait(timeout=5.0):
            return {"status": "error", "error": "Restart timed out waiting for the server thread"}
        return self._restart_result

    def _new_canvas(self, params):
        """Create a new blank canvas and open it in a GIMP display window."""
        try:
            width  = int(params.get("width", 1024))
            height = int(params.get("height", 1024))
            name   = str(params.get("name", "Untitled"))
            color_mode = str(params.get("color_mode", "RGB")).upper()
            # A null fill means "not given", not the string "None" (which is
            # transparent).
            fill   = params.get("fill")
            fill   = "white" if fill is None else str(fill)
            resolution = int(params.get("resolution", 72))
            # GIMP's limits; outside them set_resolution() fails and the image
            # keeps the default resolution.
            if not 1 <= resolution <= 1048576:
                raise ValueError(f"resolution must be between 1 and 1048576, got {resolution}")

            mode_map = {
                "RGB":   Gimp.ImageBaseType.RGB,
                "RGBA":  Gimp.ImageBaseType.RGB,
                "GRAY":  Gimp.ImageBaseType.GRAY,
                "GRAYA": Gimp.ImageBaseType.GRAY,
            }
            layer_type_map = {
                "RGB":   Gimp.ImageType.RGB_IMAGE,
                "RGBA":  Gimp.ImageType.RGBA_IMAGE,
                "GRAY":  Gimp.ImageType.GRAY_IMAGE,
                "GRAYA": Gimp.ImageType.GRAYA_IMAGE,
            }
            base_type  = self._option("color_mode", params.get("color_mode", "RGB"), mode_map)
            color_mode = color_mode.strip()
            layer_type = layer_type_map[color_mode]

            image = Gimp.Image.new(width, height, base_type)
            try:
                self._check_ok(image.set_resolution(resolution, resolution),
                               f"Setting the resolution to {resolution}")
            except Exception:
                image.delete()
                raise

            layer = Gimp.Layer.new(image, name, width, height, layer_type, 100, Gimp.LayerMode.NORMAL)

            # Drawable.fill ignores the context's opacity and paint mode, which
            # an earlier call may have changed; edit_fill would blend with them.
            try:
                try:
                    self._check_ok(image.insert_layer(layer, None, 0), "Adding the layer to the new canvas")
                except Exception:
                    # Never in the image, so deleting the image won't free it.
                    layer.delete()
                    raise
                if is_transparent(fill):
                    layer.add_alpha()
                    self._check_ok(layer.fill(Gimp.FillType.TRANSPARENT), "Filling the new canvas")
                else:
                    bg_color = self._color(fill)
                    Gimp.context_push()
                    try:
                        Gimp.context_set_background(bg_color)
                        self._check_ok(layer.fill(Gimp.FillType.BACKGROUND), "Filling the new canvas")
                    finally:
                        Gimp.context_pop()
            except Exception:
                # Don't leave a half-made image behind with no display.
                image.delete()
                raise

            display_fields = self._display_result(image)

            print(f"New canvas created: {width}x{height} {color_mode} fill={fill}")
            return {
                "status": "success",
                "results": {
                    "image_id": image.get_id(),
                    "width": width,
                    "height": height,
                    "color_mode": color_mode,
                    "fill": fill,
                    "resolution": resolution,
                    **display_fields,
                }
            }
        except Exception as e:
            return {
                "status": "error",
                "error": f"new_canvas failed: {str(e)}",
                "traceback": traceback.format_exc()
            }


    # =========================================================================
    # SHARED HELPERS
    # =========================================================================

    def _display_result(self, image):
        """Open a display for image; return the result fields that report it.

        Always has display_opened. A failure to open a window in GUI mode
        adds a warning instead of failing the call: the image already exists,
        and an error would leave it open without the caller knowing its id.
        """
        try:
            return {"display_opened": self._create_display(image)}
        except Exception as display_err:
            print(f"[MCP] Display creation failed: {display_err}")
            return {
                "display_opened": False,
                "warning": (f"No GIMP window could be opened for the image ({display_err}); "
                            "the image itself was created and other tools can use it."),
            }

    def _create_display(self, image):
        """Open a display for image; return True if one was created.

        Returns False without trying when GIMP has no GUI (gimp -i or a
        console build), where Gimp.Display.name() is None and
        Gimp.Display.new() would raise "constructor returned NULL". In GUI
        mode a failure from Gimp.Display.new() is raised to the caller.

        The display is recorded in self._displays (image id -> Gimp.Display):
        GIMP 3.2 can't list an image's displays, so close_image and
        set_active_image can only reach windows the plugin opened.
        """
        if Gimp.Display.name() is None:
            return False
        # Forget windows that were closed by hand, so they don't pile up (#145).
        for image_id, old in list(self._displays.items()):
            if not old.is_valid():
                del self._displays[image_id]
        display = Gimp.Display.new(image)
        self._displays[image.get_id()] = display
        # The display exists at this point; a failed refresh must not make the
        # caller report that no display was opened.
        try:
            Gimp.displays_flush()
        except Exception as flush_err:
            print(f"[MCP] displays_flush failed after opening display: {flush_err}")
        return True

    def _render_visible(self, image, x, y, width, height):
        """Return a temporary image holding the visible composite of a rectangle of image.

        The caller deletes it. Commands run one at a time under command_lock, so
        no other command sees the temporary image in Gimp.get_images().
        """
        # Render at 8 bits for an 8-bit source and at 16 bits for anything
        # deeper: PNG holds at most 16 bits, so deeper sources give the same PNG
        # at 16 bits, in half the memory for 32-bit and float and a quarter for
        # double.
        # The image is non-linear sRGB: new_from_visible converts into it, so
        # the PNG's pixels are sRGB as PNG readers assume. Copying the source's
        # profile instead would leave e.g. Adobe RGB values in a PNG tagged
        # sRGB, since file-png-export doesn't embed profiles by default.
        # Precision values are 100 * component type (1 = U8, 2 = U16, higher =
        # deeper) plus 0 (linear), 50 (non-linear) or 75 (perceptual).
        component_type = int(image.get_precision()) // 100
        precision = Gimp.Precision(min(component_type, 2) * 100 + 50)
        temp = self._check_item(
            Gimp.Image.new_with_precision(width, height, Gimp.ImageBaseType.RGB, precision),
            "Creating the snapshot image")
        layer, inserted = None, False
        try:
            # No undo history: it would keep the full-size render alive after
            # the crop and scale below
            temp.undo_disable()
            # new_from_visible renders the whole canvas, and the rectangle is cut
            # out afterwards, so a small region of a large image still costs a
            # full-size composite (8000x8000 RGBA is about 256 MB at 8 bits)
            layer = self._check_item(Gimp.Layer.new_from_visible(image, temp, "visible"),
                                     "Rendering the visible layers")
            self._check_ok(temp.insert_layer(layer, None, 0), "Adding the visible layer")
            inserted = True
            self._check_ok(layer.set_offsets(-x, -y), "Positioning the visible layer")
            self._check_ok(layer.resize_to_image_size(), "Cropping the visible layer")
        except Exception:
            # Deleting the image frees only the layers it holds. Report the
            # original error, not one from the cleanup.
            cleanup = [temp.delete]
            if layer is not None and not inserted:
                cleanup.insert(0, layer.delete)
            for delete in cleanup:
                try:
                    delete()
                except Exception:
                    pass
            raise
        return temp

    def _get_image(self, image_index):
        """Return the image at image_index from Gimp.get_images(), raise if none open."""
        image_index = self._index(image_index, "image_index")
        images = Gimp.get_images()
        if not images:
            raise RuntimeError("No images are currently open in GIMP")
        if image_index >= len(images):
            raise RuntimeError(f"image_index {image_index} out of range (only {len(images)} images open)")
        return images[image_index]

    def _lookup_pdb(self, name):
        """Return the PDB procedure `name`, raise if GIMP doesn't have it.

        For call sites with no alternative. Where a missing procedure has a
        fallback (another API, a GEGL op), use lookup_procedure() directly.
        """
        proc = Gimp.get_pdb().lookup_procedure(name)
        if proc is None:
            raise RuntimeError(f"PDB procedure '{name}' not found")
        return proc

    def _run_pdb(self, proc, cfg):
        """Run a PDB procedure, raise if it returns a non-SUCCESS status.

        Gimp.Procedure.run() does not raise when GIMP rejects a call (locked
        layer, layer group, invalid argument); it returns a Gimp.ValueArray whose
        first value is the status. Without this check a handler would report
        success while the image stays unchanged (issue #90).
        """
        result = proc.run(cfg)
        status = result.index(0)
        if status != Gimp.PDBStatusType.SUCCESS:
            # On failure GIMP puts the error message, if any, in the second value.
            msg = None
            try:
                if result.length() > 1:
                    msg = result.index(1)
            except Exception:
                pass
            nick = getattr(status, "value_nick", None) or str(status)
            detail = f": {msg}" if isinstance(msg, str) and msg else ""
            raise RuntimeError(f"{proc.get_name()} failed ({nick}){detail}")
        return result

    def _check_ok(self, ok, what):
        """Raise if a direct libgimp call returned False.

        Methods such as drawable.curves_spline() wrap a PDB procedure and, like
        Procedure.run(), don't raise when GIMP rejects the call: they return
        False. GIMP's reason is then available from the PDB's last error.
        """
        if ok is False:
            msg = None
            try:
                msg = Gimp.get_pdb().get_last_error()
            except Exception:
                pass
            raise RuntimeError(f"{what} failed" + (f": {msg}" if msg else ""))

    def _check_item(self, item, what):
        """Return item, raise if a libgimp call that returns an item gave None.

        image.flatten() and image.merge_visible_layers() return the resulting
        layer rather than a success flag; when GIMP rejects the call they
        return None, which _check_ok() would let through.
        """
        if item is None:
            self._check_ok(False, what)
        return item

    def _resolve_layer(self, image, layer_name, layer_index):
        """Resolve a layer by name, index, or fall back to the selected layer."""
        # Checked even when a name is given, which wins: a bad index is a
        # mistake to report, not to ignore.
        if layer_index is not None:
            layer_index = self._index(layer_index, "layer_index")
        if layer_name is not None:
            # The whole tree, so layers inside groups are found too. GIMP keeps
            # item names unique within an image, so at most one layer matches.
            for layer in self._walk_layers(image.get_layers()):
                if layer.get_name() == layer_name:
                    return layer
            raise RuntimeError(f"Layer '{layer_name}' not found")
        if layer_index is not None:
            layers = image.get_layers()
            if layer_index >= len(layers):
                raise RuntimeError(f"layer_index {layer_index} out of range")
            return layers[layer_index]
        layer = (image.get_selected_layers() or image.get_layers() or [None])[0]
        if layer is None:
            layers = image.get_layers()
            if not layers:
                raise RuntimeError("No layers in image")
            return layers[0]
        return layer

    @staticmethod
    def _number(value, name, lo=None, hi=None, scale=1.0):
        """Return value as a float; raise unless it is a finite number within range.

        lo and hi bound value * scale, the number GIMP is given, and may be
        None for no bound; the error quotes them on the tool's scale, leaving
        out an end GIMP marks as unbounded (G_MAXDOUBLE, G_MAXINT) unless the
        value is past it. Checked
        before any undo group opens or any edit is made, since GIMP takes these
        numbers without an error: it replaces one outside an argument's range,
        NaN included, with the argument's default (#152), and NaN passes every
        comparison in the tools' own checks (#160).
        """
        if isinstance(value, bool):
            raise ValueError(f"{name} must be a number, got {value!r}")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{name} must be a number, got {value!r}") from None
        if not math.isfinite(number):
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        low  = lo is not None and number * scale < lo
        high = hi is not None and number * scale > hi
        if low or high:
            def shown(bound):
                # Whole numbers in full (2147483647, not 2.14748e+09); :g
                # rounds away float noise such as 300 / 0.01 = 29999.999999999996.
                bound /= scale
                return str(int(bound)) if float(bound).is_integer() else f"{bound:g}"
            show_lo = lo is not None and (low or abs(lo) < 2 ** 31 - 1)
            show_hi = hi is not None and (high or abs(hi) < 2 ** 31 - 1)
            if show_lo and show_hi:
                limits = f"between {shown(lo)} and {shown(hi)}"
            elif show_lo:
                limits = f"at least {shown(lo)}"
            else:
                limits = f"at most {shown(hi)}"
            raise ValueError(f"{name} must be {limits}, got {value!r}")
        return number

    def _pdb_number(self, proc, arg, value, name, scale=1.0):
        """Check a tool parameter against the range of the PDB argument it is sent as.

        A config doesn't refuse a number outside the argument's range: it keeps
        the argument's default, often its minimum, and the procedure then runs
        with that and returns SUCCESS (#152). So the range is read from GIMP.
        """
        pspec = proc.find_argument(arg)
        if pspec is None:
            raise RuntimeError(f"{proc.get_name()} has no argument {arg!r}")
        return self._number(value, name, pspec.minimum, pspec.maximum, scale)

    def _gegl_number(self, op_name, key, value, name, scale=1.0):
        """Check a tool parameter against the range of the GEGL property it is sent as.

        _apply_gegl_filter() checks the property too, but only inside the tool's
        undo group, so a bad value left the image marked as changed, and the
        error named the GEGL property instead of the tool's parameter (#160).
        """
        pspecs = Gimp.DrawableFilter.operation_get_pspecs(op_name)
        for i in range(pspecs.length()):
            pspec = pspecs.index(i)
            if pspec.name == key:
                return self._number(value, name, pspec.minimum, pspec.maximum, scale)
        raise RuntimeError(f"{op_name} has no property {key!r}")

    @staticmethod
    def _whole(value, name):
        """Return value as an int; raise unless it is a whole number.

        Takes what _index() takes (whole-number floats, digit strings), and
        negative numbers too. int() used to truncate 1.9 to 1 and -0.5 to 0.
        """
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            return int(value)
        raise ValueError(f"{name} must be a whole number, got {value!r}")

    @staticmethod
    def _index(value, name):
        """Return value as a list index; raise unless it is a whole number, 0 or more.

        Indexes used to go through int() and Python's indexing, so a bad one
        silently picked a valid one: -1 the last image or bottom layer, -0.5
        and True a nearby index, 1.9 index 1. A string of digits is accepted,
        as int() accepted it.
        """
        index = None
        if isinstance(value, int) and not isinstance(value, bool):
            index = value
        elif isinstance(value, float) and value.is_integer():
            index = int(value)
        elif isinstance(value, str) and re.fullmatch(r"\s*-?\d+\s*", value):
            index = int(value)
        if index is None or index < 0:
            raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
        return index

    @staticmethod
    def _option(name, value, options):
        """Look up a named option (case-insensitive); an unknown name is an error.

        options maps names, as the docs spell them, to values; value matches
        one ignoring case and surrounding spaces. These lookups used to fall
        back to a default, so a typo did something else than asked:
        operation="bogus" replaced the selection, an unknown channel read the
        value channel. Callers look options up before changing anything.
        """
        by_key = {k.lower(): v for k, v in options.items()}
        key = value.strip().lower() if isinstance(value, str) else None
        if key not in by_key:
            raise ValueError(f"Unknown {name} {value!r}: use one of "
                             f"{', '.join(repr(k) for k in options)}")
        return by_key[key]

    def _channel_ops_from_string(self, op):
        """Map operation string to Gimp.ChannelOps enum value."""
        return self._option("operation", op, {
            "replace":   Gimp.ChannelOps.REPLACE,
            "add":       Gimp.ChannelOps.ADD,
            "subtract":  Gimp.ChannelOps.SUBTRACT,
            "intersect": Gimp.ChannelOps.INTERSECT,
        })

    def _interp_from_string(self, interp):
        """Map interpolation string to Gimp.InterpolationType."""
        return self._option("interpolation", interp, {
            "cubic":  Gimp.InterpolationType.CUBIC,
            "linear": Gimp.InterpolationType.LINEAR,
            "none":   Gimp.InterpolationType.NONE,
        })

    def _scale_with(self, image, width, height, interpolation):
        """Scale the image with the given Gimp.InterpolationType.

        Image.scale() uses the context's interpolation; the tools used to look
        theirs up and drop it, so every scale used GIMP's current default.
        """
        Gimp.context_push()
        try:
            Gimp.context_set_interpolation(interpolation)
            image.undo_group_start()
            try:
                self._check_ok(image.scale(width, height), "Scaling the image")
            finally:
                image.undo_group_end()
        finally:
            Gimp.context_pop()

    # GIMP 3 export procedures. The GIMP 2 file-*-save names don't exist in 3.x.
    EXPORT_PROCS = {
        "png":  "file-png-export",
        "jpeg": "file-jpeg-export",
        "jpg":  "file-jpeg-export",
        "webp": "file-webp-export",
        "tiff": "file-tiff-export",
        "tif":  "file-tiff-export",
        "bmp":  "file-bmp-export",
    }
    # Formats whose flattened export copy keeps transparent pixels (issue #16).
    # JPEG has no alpha; JPEG and BMP are flattened as before, so flatten()
    # fills them with the background color.
    ALPHA_EXPORT_FORMATS = ("png", "webp", "tiff", "tif")

    def _merge_for_export(self, image):
        """Merge the visible layers of image, an export copy, into one canvas-size layer.

        image.flatten() drops the alpha channel and fills transparent pixels
        with the background color, so a cutout exported as PNG came out
        opaque. This keeps them, and only flattens a result with no
        transparent pixels, which then exports without alpha, as before.
        """
        # When the bottom visible layer of an indexed image has no alpha, GIMP
        # merges onto the background color, filling the canvas between layers.
        for layer in image.get_layers():
            if layer.get_visible() and not layer.has_alpha():
                # The copy keeps "Lock pixels", which add_alpha() refuses;
                # the image's own layer stays locked.
                if layer.get_lock_content():
                    self._check_ok(layer.set_lock_content(False), "Unlocking the export copy's pixels")
                self._check_ok(layer.add_alpha(), "Adding alpha to the export copy")
        layers_before = {layer.get_id() for layer in image.get_layers()}
        merged = image.merge_visible_layers(Gimp.MergeType.CLIP_TO_IMAGE)
        if merged is None or merged.get_id() in layers_before or not merged.get_visible():
            # Merging failed. GIMP gives no reason (e.g. for an image without
            # visible layers), and when the visible layers are all off the
            # canvas it returns the selected layer instead, maybe a hidden one.
            # flatten() gives a reason, or the image it always exported.
            self._check_item(image.flatten(), "Flattening the export copy")
            return
        # Merging keeps hidden layers; flatten() drops them, and TIFF would
        # write each one as a page.
        for layer in image.get_layers():
            if layer.get_id() != merged.get_id():
                self._check_ok(image.remove_layer(layer), "Removing a hidden layer from the export copy")
        # A lone visible layer or group keeps its own size and position.
        self._check_ok(merged.resize_to_image_size(), "Resizing the export copy to the canvas")
        # Count the pixels below full opacity. The histogram has 256 bins for
        # 8-bit images and 1024 for higher precisions; the range ends below the
        # top bin, so alpha above about 0.9995 counts as opaque there.
        bins = 256 if int(image.get_precision()) // 100 == 1 else 1024
        Gimp.Selection.none(image)  # the histogram counts only selected pixels
        found, _mean, _std_dev, _median, _pixels, translucent, _percentile = merged.histogram(
            Gimp.HistogramChannel.ALPHA, 0.0, (bins - 2) / (bins - 1))
        self._check_ok(found, "Checking the export copy for transparency")
        if not translucent:
            self._check_item(image.flatten(), "Flattening the export copy")

    def _check_export_args(self, fmt, quality):
        """Validate an export format and quality; return (format, procedure name).

        Export tools call this before doing any work, so a bad format fails the
        whole call instead of each image, and before writing any files.
        """
        fmt_lower = str(fmt).lower()
        proc_name = self.EXPORT_PROCS.get(fmt_lower)
        if proc_name is None:
            supported = ", ".join(sorted(self.EXPORT_PROCS))
            raise RuntimeError(f"Unsupported export format '{fmt}' (supported: {supported})")
        if fmt_lower in ("jpeg", "jpg", "webp") and not 0 <= quality <= 100:
            # GLib only warns about an out-of-range value and keeps the default.
            raise RuntimeError(f"quality must be between 0 and 100, got {quality}")
        return fmt_lower, proc_name

    def _export_to_path(self, image, file_path, fmt, quality, flatten):
        """Export image to file_path in the given format. Returns file size in bytes.

        An unknown format or a missing export procedure raises, instead of
        writing PNG data under the requested name (issue #64, item 5).
        """
        from gi.repository import Gio
        fmt_lower, proc_name = self._check_export_args(fmt, quality)
        if not image.get_layers():
            # Exporting an image without layers crashes GIMP's file plug-ins
            # (reported in #63), and flatten() on it fails, so check first.
            raise RuntimeError("Cannot export an image that has no layers")
        should_delete = False
        try:
            if flatten:
                image = image.duplicate()
                should_delete = True
                if fmt_lower in self.ALPHA_EXPORT_FORMATS:
                    self._merge_for_export(image)
                else:
                    self._check_item(image.flatten(), "Flattening the export copy")
            proc = self._lookup_pdb(proc_name)
            cfg = proc.create_config()
            cfg.set_property("run-mode", Gimp.RunMode.NONINTERACTIVE)
            cfg.set_property("image", image)
            cfg.set_property("file", Gio.File.new_for_path(file_path))
            # Quality ranges differ: file-jpeg-export takes 0-1, file-webp-export 0-100.
            if fmt_lower in ("jpeg", "jpg"):
                cfg.set_property("quality", quality / 100.0)
            elif fmt_lower == "webp":
                cfg.set_property("quality", float(quality))
            self._run_pdb(proc, cfg)
            return os.path.getsize(file_path)
        finally:
            if should_delete:
                try:
                    image.delete()
                except Exception:
                    pass

    def _push_paint_context(self, opacity=100.0):
        """Push the context and reset the settings that change how paint lands.

        context_push() starts from a copy of the current context, so an
        opacity or paint mode left by an earlier call (e.g. via call_api)
        would otherwise blend every fill and stroke. Pair with context_pop().
        `opacity` (0-100) is the paint color's alpha, from _paint_color().
        """
        Gimp.context_push()
        Gimp.context_set_opacity(opacity)
        Gimp.context_set_paint_mode(Gimp.LayerMode.NORMAL)

    @staticmethod
    def _select_shape(image, shape, operation, x, y, width, height):
        """Select a rectangle or ellipse with the context's feather off and antialias on.

        The selection tools feather by their own `feather` argument only, but
        GIMP also applies the context's feather setting, which call_api code can
        leave on between calls (#166). Antialias is set on for the same reason:
        call_api code may have turned it off, which leaves jagged ellipse edges.
        `shape` is "rectangle" or "ellipse".
        """
        select = image.select_rectangle if shape == "rectangle" else image.select_ellipse
        Gimp.context_push()
        try:
            Gimp.context_set_feather(False)
            Gimp.context_set_antialias(True)
            select(operation, x, y, width, height)
        finally:
            Gimp.context_pop()

    @staticmethod
    def _pixel_lock(layer):
        """Why layer's pixels are locked, or None: its own lock or a group's.

        A group's "Lock pixels" covers the layers inside it, though their own
        flag stays off.
        """
        item = layer
        while item is not None:
            if item.get_lock_content():
                return (f"layer {layer.get_name()!r} has locked pixels; unlock them first"
                        if item is layer else
                        f"layer {layer.get_name()!r} is in group {item.get_name()!r}, which "
                        f"has locked pixels; unlock the group first")
            item = item.get_parent()
        return None

    @classmethod
    def _check_writable(cls, drawable):
        """Raise unless drawable's pixels can be changed.

        GIMP refuses to change a layer group's pixels or locked ones, but the
        PDB procedures refuse only once called, inside the caller's undo
        group, which leaves the image marked as changed; merge_filter()
        ignores the lock and writes through it, and on a group merges
        nothing. Callers check before changing anything.
        """
        if drawable.is_group():
            raise ValueError(f"{drawable.get_name()!r} is a layer group, whose pixels can't "
                             f"be changed; use a layer inside it")
        reason = cls._pixel_lock(drawable)
        if reason:
            raise ValueError(reason)

    def _apply_gegl_filter(self, image, drawable, op_name, props):
        """Apply a GEGL operation to a drawable and merge it destructively.

        GEGL properties are set on the filter's config, not on the filter
        itself. Unknown property names and out-of-range values raise instead
        of being skipped, since GLib only warns about them and keeps the old
        value, which would let a filter silently do the wrong thing.
        """
        filtr = Gimp.DrawableFilter.new(drawable, op_name, op_name)
        if filtr is None:
            raise RuntimeError(f"Could not create GEGL filter {op_name!r}")
        try:
            config = filtr.get_config()
            for key, value in self._filter_values(op_name, config, props):
                config.set_property(key, value)
            filtr.update()
            # Only ever on a filter that was never appended: merge_filter() on
            # one in the layer's filter stack leaves GIMP 3.2.8 in a state
            # where a later merge_filters() crashes it.
            drawable.merge_filter(filtr)
        except Exception:
            # GIMP keeps an unmerged filter alive until it is deleted.
            if filtr.is_valid():
                filtr.delete()
            raise

    # =========================================================================
    # Live (non-destructive) layer filters — issue #109
    # =========================================================================

    # GIMP's operations that work as layer filters. Its list of available
    # operations also has its blend modes (gimp:normal, gimp:replace, ...),
    # which append_filter() silently ignores, and internal operations
    # (gimp:fill-source, ...), which log CRITICAL warnings, so only these
    # gimp: operations are offered, besides the gegl: ones.
    LAYER_FILTER_GIMP_OPS = frozenset({
        "gimp:brightness-contrast", "gimp:color-balance", "gimp:colorize",
        "gimp:curves", "gimp:desaturate", "gimp:hue-saturation", "gimp:levels",
        "gimp:offset", "gimp:posterize", "gimp:threshold",
    })

    # GEGL operations that need a second input image (an aux buffer), which
    # these tools can't give them: append_filter() silently ignores them.
    AUX_INPUT_OPS = frozenset({
        "gegl:bump-map", "gegl:displace", "gegl:gaussian-blur-selective", "gegl:lens-blur",
        "gegl:negative-darkroom", "gegl:oilify", "gegl:variable-blur",
    })

    def _filter_operations(self):
        """Names of the operations a layer filter can use, sorted."""
        return sorted(op for op in Gimp.DrawableFilter.operation_get_available()
                      if (op.startswith("gegl:") and op not in self.AUX_INPUT_OPS)
                      or op in self.LAYER_FILTER_GIMP_OPS)

    def _filter_operation(self, name):
        """Return the full operation name for name; raise unless it works as a layer filter.

        "gaussian-blur" means "gegl:gaussian-blur". GIMP refuses gegl:gegl and
        the compositors (gegl:over, ...) with only "constructor returned NULL",
        and silently ignores its blend modes as filters (#110).
        """
        if not isinstance(name, str) or not name.strip():
            raise ValueError("operation must be a GEGL operation name such as "
                             "'gegl:gaussian-blur'")
        op = name.strip().lower()
        if ":" not in op:
            op = "gegl:" + op
        if op not in self._filter_operations():
            raise ValueError(f"{name!r} can't be used as a layer filter; describe_filter "
                             f"with no operation lists the operations that can")
        return op

    @staticmethod
    def _enum_class(pspec):
        """GIMP's Python class for an enum property (Gimp.HueRange, ...), or None.

        Never pspec.enum_class: for an enum whose class isn't loaded yet,
        PyGObject makes a class there and registers it for the enum's GType,
        then frees it while the registry still points to it. The next use of
        that enum (Gimp.HueRange in adjust_hue_saturation, a property value)
        then reads freed memory: a wrong type, or a crash of the plug-in.
        Loading GIMP's own class first registers that one, which stays alive.
        """
        name = pspec.value_type.name
        if not name.startswith("Gimp"):
            return None
        cls = getattr(Gimp, name[len("Gimp"):], None)
        gtype = getattr(cls, "__gtype__", None)
        return cls if gtype is not None and gtype.name == name else None

    @staticmethod
    def _enum_members(cls):
        """Every value of a PyGObject enum class (Gimp.LayerMode, Gimp.HueRange, ...).

        PyGObject 3.51-3.52 made enums standard Python enums without __enum_values__
        (3.53 brought it back); there __members__ lists them, aliases included.
        """
        values = getattr(cls, "__enum_values__", None)
        if isinstance(values, dict):
            return list(values.values())
        members = getattr(cls, "__members__", None)
        return list(dict.fromkeys(members.values())) if isinstance(members, Mapping) else []

    @staticmethod
    def _pspec_kind(pspec):
        """What kind of value a filter property takes, or None if the tools can't set it.

        "number", "integer", "boolean", "choice" (a name from a list), "color"
        or "text". Curves, buffers, drawables and the like are left to call_api.
        """
        gtype = pspec.__gtype__.name
        if gtype == "GParamEnum":
            return "choice" if MCPPlugin._enum_class(pspec) is not None else None
        if gtype in ("GParamDouble", "GParamFloat"):
            return "number"
        if gtype in ("GParamInt", "GParamUInt", "GParamInt64", "GParamUInt64",
                     "GParamLong", "GParamULong"):
            return "integer"
        if gtype == "GParamBoolean":
            return "boolean"
        if gtype == "GimpParamChoice":
            return "choice"
        if gtype == "GimpParamColor" or pspec.value_type.name == "GeglColor":
            return "color"
        if gtype == "GParamString":
            return "text"
        return None

    @staticmethod
    def _pspec_choices(pspec):
        """The names a choice property takes, or None if they can't be read.

        GIMP 3.2 exposes GEGL enums as GimpParamChoice (string nicks); GIMP's
        own operations use GObject enums. Older PyGObject releases may not pass
        a GimpParamChoice pspec to libgimp; then there is no list to check.
        """
        if pspec.__gtype__.name == "GParamEnum":
            cls = MCPPlugin._enum_class(pspec)
            return [member.value_nick for member in MCPPlugin._enum_members(cls)] if cls else None
        try:
            return list(Gimp.param_spec_choice_get_choice(pspec).list_nicks())
        except (TypeError, AttributeError):
            return None

    def _filter_value(self, op_name, key, pspec, value):
        """Check one property value and convert it to what the config takes.

        GLib only warns about a value of the wrong type or out of range, or an
        unknown choice, and keeps the old value, which would let a filter
        silently do the wrong thing, so all of those raise here.
        """
        where = f"{op_name} {key}"
        kind = self._pspec_kind(pspec)
        if kind == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{where} must be true or false, got {value!r}")
            return value
        if kind in ("number", "integer"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{where} must be a number, got {value!r}")
            if isinstance(value, int) and abs(value) > 2 ** 64:
                raise ValueError(f"{where}={value} is out of range")
            if not math.isfinite(value):
                raise ValueError(f"{where} must be a finite number, got {value!r}")
            value = self._whole(value, where) if kind == "integer" else float(value)
            lo, hi = pspec.minimum, pspec.maximum
            if not lo <= value <= hi:
                raise ValueError(f"{where}={value} is outside [{lo}, {hi}]")
            return value
        if kind == "choice":
            choices = self._pspec_choices(pspec)
            if not isinstance(value, str) or (choices is not None and value not in choices):
                raise ValueError(f"{where}={value!r} is not one of: {', '.join(choices or [])}")
            if pspec.__gtype__.name == "GParamEnum":
                return next(member for member in self._enum_members(self._enum_class(pspec))
                            if member.value_nick == value)
            return value
        if kind == "color":
            return self._color(value)
        if kind == "text":
            if not isinstance(value, str):
                raise ValueError(f"{where} must be a string, got {value!r}")
            return value
        raise ValueError(f"{where} is a {pspec.value_type.name} property, which the filter "
                         f"tools can't set; use call_api")

    def _filter_values(self, op_name, config, props):
        """Check props against a filter's config; return [(name, value)] to set.

        Changes nothing, so a bad property is reported before the filter is:
        properties set on a config before the error would otherwise be sent to
        GIMP by the filter's next update().
        """
        if props is None:
            return []
        if not isinstance(props, dict):
            raise ValueError("properties must be an object mapping property names to values")
        values = []
        given = {}
        for key, value in props.items():
            pspec = config.find_property(key)
            if pspec is None:
                raise ValueError(f"{op_name} has no property {key!r}; describe_filter "
                                 f"lists its properties")
            # GObject also finds "std_dev_x" for "std-dev-x"; settings are read
            # back under the property's own name.
            if pspec.name in given:
                raise ValueError(f"{key!r} and {given[pspec.name]!r} are the same property "
                                 f"of {op_name}; give it once")
            given[pspec.name] = key
            values.append((pspec.name, self._filter_value(op_name, pspec.name, pspec, value)))
        return values

    def _linked_values(self, op_name, values, current):
        """values plus the properties GIMP derives from them, so update() sends no stale ones.

        update() sends every property, and gimp:colorize's color, which GIMP
        derives from hue, saturation and lightness (and the other way round),
        overrides them: setting only hue sent the old color and left the hue
        unchanged. So a change to one side also sets the other. current maps
        property names to the filter's current values.
        """
        if op_name != "gimp:colorize":
            return values
        given = dict(values)
        hsl = ("hue", "saturation", "lightness")
        if "color" in given and not any(k in given for k in hsl):
            red, green, blue, _alpha = given["color"].get_rgba()
            hue, light, sat = colorsys.rgb_to_hls(*(_linear_to_srgb(c) for c in (red, green, blue)))
            derived = {"saturation": sat, "lightness": light * 2 - 1}
            if sat > 0:
                derived["hue"] = hue  # A gray has no hue; keep the current one.
            return values + list(derived.items())
        if any(k in given for k in hsl) and "color" not in given:
            hue, sat, light = (given.get(k, current.get(k)) for k in hsl)
            red, green, blue = colorsys.hls_to_rgb(hue, (light + 1) / 2, sat)
            # Linear floats, exact: a hex color would round to 8 bits, and GIMP
            # would derive slightly different hue/saturation/lightness from it.
            from gi.repository import Gegl
            color = Gegl.Color.new("rgb({!r}, {!r}, {!r})".format(
                *(_srgb_to_linear(c) for c in (red, green, blue))))
            return values + [("color", color)]
        return values

    def _not_applied(self, values, settings):
        """["name: asked X, GIMP has Y"] for values GIMP didn't keep, from _current_settings()."""
        problems = []
        for key, value in values:
            raw = settings.get(key)
            asked, got = self._filter_json(value), self._filter_json(raw)
            if isinstance(asked, float) and isinstance(raw, (int, float)) \
                    and not isinstance(raw, bool):
                # The unrounded values: GIMP can hand back float32 noise
                # (gimp:colorize's 0.3 comes back as 0.30000001192...), and
                # rounding first could put two such values a step apart.
                same = math.isclose(value, raw, rel_tol=1e-6, abs_tol=1e-6)
            else:
                same = asked == got
            if not same:
                problems.append(f"{key}: asked {asked!r}, GIMP has {got!r}")
        return problems

    def _mode_opacity_not_kept(self, filtr, mode, opacity):
        """Like _not_applied, for a filter's blend mode and opacity (0-1).

        The getters ask GIMP, unlike the setters, which only change what this
        process's next update() sends.
        """
        problems = []
        got_mode, got_opacity = filtr.get_blend_mode(), filtr.get_opacity()
        if got_mode != mode:
            problems.append(f"blend_mode: asked {self._blend_mode_to_string(mode)}, "
                            f"GIMP has {self._blend_mode_to_string(got_mode)}")
        if not math.isclose(got_opacity, opacity, rel_tol=1e-6, abs_tol=1e-6):
            problems.append(f"opacity: asked {round(opacity * 100, 4)}, "
                            f"GIMP has {round(got_opacity * 100, 4)}")
        return problems

    @staticmethod
    def _color_hex(color):
        """Gegl.Color -> "#rrggbb", or "#rrggbbaa" when not fully opaque."""
        red, green, blue, alpha = srgb_bytes_from_color(color)
        return f"#{red:02x}{green:02x}{blue:02x}" + (f"{alpha:02x}" if alpha != 255 else "")

    def _filter_json(self, value):
        """A filter property value as JSON: enums by name, colors as sRGB hex."""
        from gi.repository import Gegl
        nick = getattr(value, "value_nick", None)
        if nick is not None:
            return nick
        if isinstance(value, Gegl.Color):
            return self._color_hex(value)
        if isinstance(value, float):
            return round(value, 6)
        if isinstance(value, (bool, int, str)) or value is None:
            return value
        return None

    @staticmethod
    def _current_settings(layer):
        """{filter id: {property: value}} for layer's filters, as GIMP has them now.

        libgimp reads a filter's config from GIMP once per plug-in process and
        then keeps it: a change made since in GIMP, or by another plug-in, is
        missing from filter.get_config(), and update() would send the old
        values back. A copy of the layer gets new filters, whose configs are
        read fresh.

        The copy goes into a scratch image with undo off, deleted at the end.
        Deleted outside any image, a copy leaks two GeglBuffers in GIMP for
        each filter on it or on a layer inside it, and deleting its filters
        first would add undo steps to the layer's image and mark it dirty.
        """
        filters = layer.get_filters()
        if not filters:
            return {}
        unread = f"Could not read the filters of {layer.get_name()!r}"
        image = layer.get_image()
        base = image.get_base_type()
        if base == Gimp.ImageBaseType.INDEXED:
            # A group's copy is RGB, and an indexed image refuses it.
            base = Gimp.ImageBaseType.RGB
        scratch = Gimp.Image.new_with_precision(image.get_width(), image.get_height(),
                                                base, image.get_precision())
        if scratch is None:
            raise RuntimeError(unread)
        try:
            scratch.undo_disable()
            profile = image.get_color_profile()
            if profile is not None:
                # The same profile, so the copy's pixels aren't converted.
                scratch.set_color_profile(profile)
            copy = Gimp.Layer.new_from_drawable(layer, scratch)
            if copy is None:
                raise RuntimeError(unread)
            if not scratch.insert_layer(copy, None, 0):
                copy.delete()
                raise RuntimeError(unread)
            copies = copy.get_filters()
            if len(copies) != len(filters):
                raise RuntimeError(unread)
            # Filters and copies are paired by position: a change to the stack in
            # GIMP between get_filters() and the copy would pair them wrongly.
            if [f.get_id() for f in layer.get_filters()] != [f.get_id() for f in filters]:
                raise RuntimeError(f"The filters of {layer.get_name()!r} changed while they "
                                   f"were read; try again")
            settings = {}
            for filtr, fresh in zip(filters, copies):
                config = fresh.get_config()
                # An enum value is read only once GIMP's class for it is
                # loaded; see _enum_class.
                settings[filtr.get_id()] = {
                    pspec.name: config.get_property(pspec.name)
                    for pspec in config.list_properties()
                    if pspec.__gtype__.name != "GParamEnum"
                    or MCPPlugin._enum_class(pspec) is not None}
            return settings
        finally:
            scratch.delete()

    def _filter_info(self, filtr, settings):
        """A live filter as list_filters reports it; settings from _current_settings()."""
        config = filtr.get_config()
        properties = {}
        for pspec in config.list_properties():
            if self._pspec_kind(pspec) is not None and pspec.name in settings:
                properties[pspec.name] = self._filter_json(settings[pspec.name])
        return {
            "id":         filtr.get_id(),
            "name":       filtr.get_name(),
            "operation":  filtr.get_operation_name(),
            "blend_mode": self._blend_mode_to_string(filtr.get_blend_mode()),
            "opacity":    round(filtr.get_opacity() * 100, 1),
            "visible":    filtr.get_visible(),
            "properties": properties,
        }

    def _filter_blend_mode(self, mode_str):
        """A filter's blend mode: REPLACE (the default) or a layer blend mode."""
        if isinstance(mode_str, str) and mode_str.strip().upper() == "REPLACE":
            return Gimp.LayerMode.REPLACE
        if not isinstance(mode_str, str):
            raise ValueError(f"blend_mode must be a string, got {mode_str!r}")
        try:
            return self._blend_mode_from_string(mode_str)
        except ValueError as e:
            raise ValueError(f"{e}, or REPLACE") from None

    @staticmethod
    def _filter_opacity(value):
        """Opacity 0-100 as GIMP's 0-1."""
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not math.isfinite(value) or not 0 <= value <= 100:
            raise ValueError(f"opacity must be between 0 and 100, got {value!r}")
        return value / 100.0

    def _find_filter(self, filter_id):
        """Return (image, layer, filter) for a filter id, searching every open image."""
        filter_id = self._index(filter_id, "filter_id")
        for image in Gimp.get_images():
            for layer in self._walk_layers(image.get_layers()):
                for filtr in layer.get_filters():
                    if filtr.get_id() == filter_id:
                        return image, layer, filtr
        raise ValueError(f"No layer filter has filter_id {filter_id}; list_filters shows a "
                         f"layer's filters and their ids")

    def _check_filters_unlocked(self, layer):
        """Raise if layer's pixels are locked; GIMP would let its filters change anyway."""
        reason = self._pixel_lock(layer)
        if reason:
            raise ValueError(reason)

    @staticmethod
    def _position_lock(layer):
        """Why layer's position and size are locked, or None: its own lock or a group's."""
        item = layer
        while item is not None:
            if item.get_lock_position():
                return (f"layer {layer.get_name()!r} has its position and size locked"
                        if item is layer else
                        f"layer {layer.get_name()!r} is in group {item.get_name()!r}, whose "
                        f"position and size are locked")
            item = item.get_parent()
        return None

    @staticmethod
    def _grow_to_image(layer, image):
        """Enlarge layer to cover the canvas too, so a filter isn't cut off at its edges.

        Only grows: a layer reaching past the canvas keeps those parts. Not for
        text layers: GIMP then ignores changes to their text (callers refuse).
        """
        _ok, off_x, off_y = layer.get_offsets()
        width, height = layer.get_width(), layer.get_height()
        left, top = min(0, off_x), min(0, off_y)
        right = max(image.get_width(), off_x + width)
        bottom = max(image.get_height(), off_y + height)
        if (left, top, right, bottom) == (off_x, off_y, off_x + width, off_y + height):
            return False
        if max(right - left, bottom - top) > Gimp.MAX_IMAGE_SIZE:
            raise ValueError(f"grow_layer can't enlarge {layer.get_name()!r} to "
                             f"{right - left}x{bottom - top}: GIMP's limit is "
                             f"{Gimp.MAX_IMAGE_SIZE} pixels per side")
        # Without alpha, GIMP fills the added area with an opaque color, which
        # would hide the layers below.
        if not layer.has_alpha() and not layer.add_alpha():
            raise RuntimeError(f"Could not add an alpha channel to {layer.get_name()!r}")
        # Gimp.Layer's resize: a text layer's own resize() sets its text box.
        if not Gimp.Layer.resize(layer, right - left, bottom - top, off_x - left, off_y - top):
            raise RuntimeError(f"Could not enlarge layer {layer.get_name()!r}")
        return True

    def _add_filter(self, params):
        """Add a live (non-destructive) filter on top of a layer's filters."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            op_name     = self._filter_operation(params.get("operation"))
            name        = params.get("name") or op_name
            mode        = self._filter_blend_mode(params.get("blend_mode") or "REPLACE")
            # None (null in a request) means "not given", as for the other tools.
            opacity     = self._filter_opacity(100 if params.get("opacity") is None
                                               else params["opacity"])
            visible     = True if params.get("visible") is None else params["visible"]
            grow_layer  = False if params.get("grow_layer") is None \
                else params["grow_layer"]
            if not isinstance(name, str):
                raise ValueError(f"name must be a string, got {name!r}")
            if not isinstance(visible, bool) or not isinstance(grow_layer, bool):
                raise ValueError("visible and grow_layer must be true or false")
            image = self._get_image(image_index)
            layer = self._resolve_layer(image, layer_name, None)
            self._check_filters_unlocked(layer)
            if grow_layer and layer.is_group():
                raise ValueError(f"{layer.get_name()!r} is a layer group, which takes its size "
                                 f"from its layers; grow_layer works on a layer")
            if grow_layer and layer.is_text_layer():
                # A resized text layer keeps its text, but GIMP then ignores
                # changes to it (edit_text reported success and changed nothing).
                raise ValueError(
                    f"grow_layer can't enlarge text layer {layer.get_name()!r}: GIMP would "
                    f"ignore later changes to its text. To keep the text editable, put it "
                    f"in a layer group with a transparent layer the size of the canvas, "
                    f"and add the filter to the group (see the gimp_best_practices prompt)")
            if grow_layer and layer.get_mask() is not None and layer.get_apply_mask():
                # GIMP grows the mask too and fills its new area with black,
                # which would hide the effect there.
                raise ValueError(
                    f"grow_layer can't enlarge layer {layer.get_name()!r}: it has a layer "
                    f"mask, and GIMP would fill the mask's new area with black, which hides "
                    f"the effect there. Put the layer in a layer group with a transparent "
                    f"layer the size of the canvas, and add the filter to the group (see "
                    f"the gimp_best_practices prompt)")
            if grow_layer:
                reason = self._position_lock(layer)
                if reason:
                    raise ValueError(f"grow_layer can't enlarge it: {reason}")
            filtr = Gimp.DrawableFilter.new(layer, op_name, name)
            if filtr is None:
                raise RuntimeError(f"Could not create filter {op_name!r}")
            appended = False
            try:
                config = filtr.get_config()
                values = self._filter_values(op_name, config, params.get("properties"))
                defaults = {pspec.name: config.get_property(pspec.name)
                            for pspec in config.list_properties()
                            if self._pspec_kind(pspec) in ("number", "integer", "color")}
                values = self._linked_values(op_name, values, defaults)
                for key, value in values:
                    config.set_property(key, value)
                filtr.set_blend_mode(mode)
                filtr.set_opacity(opacity)
                filtr.update()
                image.undo_group_start()
                try:
                    layer.append_filter(filtr)
                    appended = any(f.get_id() == filtr.get_id() for f in layer.get_filters())
                    if not appended:
                        raise RuntimeError(f"GIMP did not add {op_name!r} as a filter on "
                                           f"{layer.get_name()!r}")
                    if not visible:
                        filtr.set_visible(False)
                    settings = self._current_settings(layer)[filtr.get_id()]
                    problems = self._not_applied(values, settings)
                    problems += self._mode_opacity_not_kept(filtr, mode, opacity)
                    if problems:
                        raise ValueError(f"GIMP didn't keep the requested settings of "
                                         f"{op_name}, so the filter wasn't added: "
                                         f"{'; '.join(problems)}")
                    # Grown last, so a failed add leaves the layer as it was.
                    grown = self._grow_to_image(layer, image) if grow_layer else False
                except Exception:
                    # Inside the undo group, so Undo doesn't bring it back.
                    # Only once: GIMP's undo keeps the removed filter (is_valid()
                    # stays True), and deleting it again crashes GIMP later.
                    if appended:
                        filtr.delete()
                    raise
                finally:
                    image.undo_group_end()
            except Exception:
                # A filter that isn't in a layer's stack stays alive until deleted.
                if not appended and filtr.is_valid():
                    filtr.delete()
                raise
            Gimp.displays_flush()
            info = self._filter_info(filtr, settings)
            info.update({"status": "success", "layer_name": layer.get_name(),
                         "layer_grown": grown})
            return {"status": "success", "results": info}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _list_filters(self, params):
        """List a layer's live filters, top (applied last) first."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            layer = self._resolve_layer(image, params.get("layer_name", None), None)
            settings = self._current_settings(layer)
            filters = [self._filter_info(f, settings[f.get_id()]) for f in layer.get_filters()]
            return {"status": "success", "results": {
                "layer_name": layer.get_name(), "filters": filters, "count": len(filters)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _edit_filter(self, params):
        """Change a live filter's properties, blend mode, opacity or visibility."""
        try:
            image, layer, filtr = self._find_filter(params.get("filter_id"))
            op_name = filtr.get_operation_name()
            blend_mode = params.get("blend_mode")
            opacity = params.get("opacity")
            visible = params.get("visible")
            # Everything is checked before anything changes.
            mode = self._filter_blend_mode(blend_mode) if blend_mode not in (None, "") else None
            opacity = self._filter_opacity(opacity) if opacity is not None else None
            if visible is not None and not isinstance(visible, bool):
                raise ValueError(f"visible must be true or false, got {visible!r}")
            config = filtr.get_config()
            values = self._filter_values(op_name, config, params.get("properties"))
            if not values and mode is None and opacity is None and visible is None:
                current = self._current_settings(layer)[filtr.get_id()]
                return {"status": "success", "results": dict(self._filter_info(filtr, current),
                                                             status="success")}
            self._check_filters_unlocked(layer)
            # Read before the undo group, so a failure leaves the image unchanged.
            current = self._current_settings(layer)[filtr.get_id()]
            values = self._linked_values(op_name, values, current)
            old_mode, old_opacity = filtr.get_blend_mode(), filtr.get_opacity()
            # The settings to report: the check's read after a change, else these
            # (visibility doesn't change them). No read follows the edit, so none can
            # fail once the edit is made and checked.
            after = current
            image.undo_group_start()
            try:
                if values or mode is not None or opacity is not None:
                    # update() sends every property this process holds, which
                    # can be out of date (see _current_settings): bring them
                    # all up to date, then apply the changes.
                    for key, value in current.items():
                        config.set_property(key, value)
                    for key, value in values:
                        config.set_property(key, value)
                    # update() sends the blend mode and opacity this process
                    # holds for the filter, and for a filter it didn't create
                    # (loaded from a file, added in GIMP) those are Replace and
                    # 100%, so a property change alone would reset them. Set
                    # them to GIMP's current values unless they change.
                    filtr.set_blend_mode(mode if mode is not None else old_mode)
                    filtr.set_opacity(opacity if opacity is not None else old_opacity)
                    filtr.update()
                    try:
                        after = self._current_settings(layer)[filtr.get_id()]
                        problems = self._not_applied(values, after)
                        colorize = bool(problems) and op_name == "gimp:colorize"
                        problems += self._mode_opacity_not_kept(
                            filtr, mode if mode is not None else old_mode,
                            opacity if opacity is not None else old_opacity)
                        reason = f"GIMP didn't keep the requested settings: {'; '.join(problems)}"
                        if colorize:
                            # GIMP 3.2.8 reports colorize's color from sRGB, but once
                            # the filter is drawn it sets it in the image's color space.
                            reason += (" (on an image whose color profile isn't sRGB, GIMP "
                                       "changes a drawn colorize filter's hue, saturation "
                                       "and lightness this way; remove the filter and add "
                                       "it again with all its settings, blend mode, "
                                       "opacity and visibility, which list_filters shows "
                                       "(pass visible=false if it was hidden). The new one goes "
                                       "on top of the layer's other filters)")
                    except Exception as e:
                        problems = [e]
                        reason = f"Could not read the new settings back: {e}"
                    if problems:
                        # Put the settings, blend mode and opacity back, and read them
                        # back: GIMP can change values without an error. Blending
                        # Options can't be put back: update() has already reset them
                        # to Auto.
                        try:
                            for key, value in current.items():
                                config.set_property(key, value)
                            filtr.set_blend_mode(old_mode)
                            filtr.set_opacity(old_opacity)
                            filtr.update()
                            off = self._not_applied(
                                current.items(), self._current_settings(layer)[filtr.get_id()])
                            off += self._mode_opacity_not_kept(filtr, old_mode, old_opacity)
                        except Exception as e:
                            raise RuntimeError(f"{reason}. Restoring the previous settings "
                                               f"failed too ({e}), so the filter may have "
                                               f"changed") from e
                        if off:
                            raise RuntimeError(f"{reason}. Restoring the previous settings "
                                               f"didn't work either ({'; '.join(off)}), so "
                                               f"the filter may have changed")
                        raise ValueError(
                            f"{reason}. The filter's settings, blend mode and opacity are "
                            f"back as they were: read back and compared as list_filters "
                            f"reports them (numbers to within a millionth, colors as 8-bit "
                            f"hex; properties the tools can't set, such as a curve, aren't "
                            f"compared). Blending Options set in GIMP's filter dialog are "
                            f"reset to Auto, as by every edit")
                if visible is not None:
                    filtr.set_visible(visible)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": dict(self._filter_info(filtr, after),
                                                         status="success")}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _remove_filter(self, params):
        """Remove a live filter from its layer."""
        try:
            image, layer, filtr = self._find_filter(params.get("filter_id"))
            self._check_filters_unlocked(layer)
            name = filtr.get_name()
            image.undo_group_start()
            try:
                self._check_ok(filtr.delete(), f"Removing filter {name!r}")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {
                "status": "success", "layer_name": layer.get_name(),
                "remaining": len(layer.get_filters())}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _merge_filters(self, params):
        """Apply all of a layer's live filters to its pixels and remove them."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            layer = self._resolve_layer(image, params.get("layer_name", None), None)
            self._check_writable(layer)
            filters = layer.get_filters()
            if not filters:
                raise ValueError(f"Layer {layer.get_name()!r} has no filters to merge")
            # GIMP merges only the visible ones and keeps the hidden ones live.
            count = sum(1 for f in filters if f.get_visible())
            if not count:
                raise ValueError(f"All filters of {layer.get_name()!r} are hidden, and GIMP "
                                 f"merges only visible ones; show them with edit_filter "
                                 f"(visible=true) or remove them")
            image.undo_group_start()
            try:
                # All of them: merge_filter() on one filter in the stack leaves
                # GIMP 3.2.8 in a state where a later merge_filters() crashes it.
                self._check_ok(layer.merge_filters(), f"Merging the filters of "
                                                      f"{layer.get_name()!r}")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {
                "status": "success", "layer_name": layer.get_name(), "merged": count,
                "hidden_kept": len(layer.get_filters())}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _describe_filter(self, params):
        """List the operations a layer filter can use, or describe one's properties."""
        try:
            operation = params.get("operation")
            if operation in (None, ""):
                operations = []
                for op in self._filter_operations():
                    title = self._operation_details(op).get("title")
                    operations.append({"operation": op, "title": title})
                return {"status": "success", "results": {
                    "operations": operations, "count": len(operations)}}
            op_name = self._filter_operation(operation)
            details = self._operation_details(op_name)
            pspecs = Gimp.DrawableFilter.operation_get_pspecs(op_name)
            color_defaults = self._filter_color_defaults(op_name, pspecs)
            properties = []
            for i in range(pspecs.length()):
                pspec = pspecs.index(i)
                if pspec.__gtype__.name == "GParamParam":
                    continue  # GIMP's placeholder for an argument it can't send
                kind = self._pspec_kind(pspec)
                if kind is None:
                    # GIMP passes types it can't send to plug-ins as placeholders.
                    properties.append({"name": pspec.name, "type": pspec.value_type.name,
                                       "settable": False})
                    continue
                default = (color_defaults.get(pspec.name) if kind == "color"
                           else self._filter_json(pspec.get_default_value()))
                prop = {"name": pspec.name, "type": kind, "default": default,
                        "description": pspec.get_blurb() or pspec.get_nick()}
                if kind in ("number", "integer"):
                    # Unbounded ends are G_MAXDOUBLE / G_MAXINT; leave them out.
                    if abs(pspec.minimum) < 2 ** 31 - 1:
                        prop["minimum"] = pspec.minimum
                    if abs(pspec.maximum) < 2 ** 31 - 1:
                        prop["maximum"] = pspec.maximum
                if kind == "choice":
                    prop["choices"] = self._pspec_choices(pspec)
                properties.append(prop)
            return {"status": "success", "results": {
                "operation": op_name, "title": details.get("title"),
                "description": details.get("description"), "properties": properties}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _filter_color_defaults(self, op_name, pspecs):
        """{name: hex} for op_name's color properties, read from a new filter.

        GIMP doesn't pass color defaults to plug-ins: every color pspec says
        transparent black. A new filter's config has the real ones, and a
        filter needs a drawable, so this makes one in a hidden 1x1 image.
        """
        names = [pspecs.index(i).name for i in range(pspecs.length())
                 if self._pspec_kind(pspecs.index(i)) == "color"]
        if not names:
            return {}
        image = Gimp.Image.new(1, 1, Gimp.ImageBaseType.RGB)
        try:
            layer = Gimp.Layer.new(image, "defaults", 1, 1, Gimp.ImageType.RGBA_IMAGE,
                                   100, Gimp.LayerMode.NORMAL)
            try:
                self._check_ok(image.insert_layer(layer, None, 0), "Adding the layer")
            except Exception:
                # Never in the image, so deleting the image won't free it.
                layer.delete()
                raise
            filtr = Gimp.DrawableFilter.new(layer, op_name, op_name)
            try:
                config = filtr.get_config()
                return {name: self._color_hex(config.get_property(name)) for name in names}
            finally:
                filtr.delete()
        except Exception:
            return {}
        finally:
            image.delete()

    @staticmethod
    def _operation_details(op_name):
        """GEGL's title, description, categories and license for an operation."""
        try:
            _ok, names, values = Gimp.DrawableFilter.operation_get_details(op_name)
            return {name: values.index(i) for i, name in enumerate(names)}
        except Exception:
            return {}

    # =========================================================================
    # CATEGORY 1 — File Operations
    # =========================================================================

    def _open_image(self, params):
        """Open an image file, create a display, return metadata."""
        try:
            from gi.repository import Gio
            file_path = params.get("file_path", "")
            gio_file = Gio.File.new_for_path(file_path)
            image = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, gio_file)
            if image is None:
                return {"status": "error", "error": f"Could not open file: {file_path}"}
            display_fields = self._display_result(image)
            base_type = image.get_base_type()
            mode_map = {
                Gimp.ImageBaseType.RGB:     "RGB",
                Gimp.ImageBaseType.GRAY:    "Grayscale",
                Gimp.ImageBaseType.INDEXED: "Indexed",
            }
            return {
                "status": "success",
                "results": {
                    "image_id":      image.get_id(),
                    "width":         image.get_width(),
                    "height":        image.get_height(),
                    "color_mode":    mode_map.get(base_type, str(base_type)),
                    "num_layers":    len(image.get_layers()),
                    **display_fields,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _open_image_as_layer(self, params):
        """Import an image file as one new layer in an open image.

        The file is loaded into a temporary image with no display, and
        Gimp.Layer.new_from_visible() turns its visible composite into a layer
        of the target image. That keeps transparency, converts to the target's
        color mode, and keeps content where it sits on the source canvas.
        """
        try:
            from gi.repository import Gio
            file_path = params.get("file_path", "")
            if not file_path:
                return {"status": "error", "error": "file_path is required"}
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name = (params.get("layer_name")
                          or os.path.splitext(os.path.basename(file_path))[0])
            position = int(params.get("position", 0))
            if position < 0:
                return {"status": "error",
                        "error": f"position must be >= 0 (0 = top), got {position}"}
            scale = str(params.get("scale") or "none").lower()
            if scale not in ("none", "fit", "canvas"):
                return {"status": "error",
                        "error": f"Invalid scale '{scale}' (use 'none', 'fit' or 'canvas')"}
            offset_x = params.get("offset_x")
            offset_y = params.get("offset_y")

            # A relative path would resolve against GIMP's working directory, which
            # the client can't know. (The MCP server expands "~": GIMP's own home
            # can differ, e.g. a Snap GIMP's.)
            if not os.path.isabs(file_path):
                return {"status": "error",
                        "error": f"file_path must be an absolute path, got '{file_path}'"}
            if os.path.isdir(file_path):
                return {"status": "error",
                        "error": f"{file_path} is a directory, not an image file"}
            # GIMP's own error for a missing file is cryptic ("... out of range").
            if not os.path.isfile(file_path):
                return {"status": "error", "error": f"File not found: {file_path}"}
            # Resolve the target before loading: Gimp.get_images() lists the
            # newest image first, so the temporary image would shift the indices.
            target = self._get_image(image_index)
            canvas_w, canvas_h = target.get_width(), target.get_height()
            loaded = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, Gio.File.new_for_path(file_path))
            # GIMP returns None for a missing file and for one it can't read;
            # _check_item adds GIMP's own error message, which tells them apart.
            self._check_item(loaded, f"Opening {file_path}")
            # Everything up to insert_layer() works on the temporary image or on a
            # layer that isn't in the target yet, so a failure leaves the target
            # untouched: no layer, no undo step, not marked dirty.
            layer = None
            inserted = False
            try:
                try:
                    src_w, src_h = loaded.get_width(), loaded.get_height()
                    if scale != "none" and loaded.get_base_type() == Gimp.ImageBaseType.INDEXED:
                        # GIMP never interpolates indexed images, so scaling one as
                        # it is gives hard, blocky edges.
                        self._check_ok(loaded.convert_rgb(), "Converting the image to RGB")
                    if scale == "fit":
                        factor = min(canvas_w / src_w, canvas_h / src_h)
                        self._check_ok(loaded.scale(max(1, round(src_w * factor)),
                                                    max(1, round(src_h * factor))),
                                       "Scaling the image")
                    elif scale == "canvas":
                        self._check_ok(loaded.scale(canvas_w, canvas_h), "Scaling the image")
                    layer = self._check_item(Gimp.Layer.new_from_visible(loaded, target, layer_name),
                                             "Creating a layer from the file")
                finally:
                    # The temporary image never had a display, so delete() removes it.
                    loaded.delete()
                w, h = layer.get_width(), layer.get_height()
                x = int(offset_x) if offset_x is not None else (canvas_w - w) // 2
                y = int(offset_y) if offset_y is not None else (canvas_h - h) // 2
                self._check_ok(layer.set_offsets(x, y), "Moving the layer")
                self._check_ok(target.insert_layer(layer, None, position), "Inserting the layer")
                inserted = True
            except Exception:
                # A layer that never made it into the target must be freed here.
                # (Its get_image() is already the target, so it can't tell us.)
                if layer is not None and not inserted:
                    try:
                        layer.delete()
                    except Exception:
                        pass
                raise
            Gimp.displays_flush()
            _, actual_x, actual_y = layer.get_offsets()
            return {
                "status": "success",
                "results": {
                    "layer_name":    layer.get_name(),
                    "layer_id":      layer.get_id(),
                    "width":         layer.get_width(),
                    "height":        layer.get_height(),
                    "offset_x":      actual_x,
                    "offset_y":      actual_y,
                    "position":      target.get_item_position(layer),
                    "source_width":  src_w,
                    "source_height": src_h,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _save_xcf(self, params):
        """Save image as XCF."""
        try:
            from gi.repository import Gio
            image_index = self._index(params.get("image_index", 0), "image_index")
            file_path = params.get("file_path", "")
            image = self._get_image(image_index)
            gio_file = Gio.File.new_for_path(file_path)
            proc = self._lookup_pdb("gimp-xcf-save")
            cfg = proc.create_config()
            # Its run-mode defaults to interactive, like gimp-file-save's.
            cfg.set_property("run-mode", Gimp.RunMode.NONINTERACTIVE)
            cfg.set_property("image", image)
            cfg.set_property("file", gio_file)
            self._run_pdb(proc, cfg)
            return {"status": "success", "results": {"status": "success", "file_path": file_path}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _export_image(self, params):
        """Export image to raster format."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            file_path   = params.get("file_path", "")
            fmt         = params.get("format", "png")
            quality     = int(params.get("quality", 90))
            flatten     = bool(params.get("flatten", True))
            image = self._get_image(image_index)
            file_size = self._export_to_path(image, file_path, fmt, quality, flatten)
            Gimp.displays_flush()
            return {
                "status": "success",
                "results": {
                    "status": "success",
                    "file_path": file_path,
                    "format": fmt,
                    "file_size_bytes": file_size,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    @staticmethod
    def _check_name_pattern(pattern):
        """Raise unless pattern's fields are only {name} and {index}.

        Checked once, before anything is written: a bad pattern used to fail
        for every image with a bare "'bogus'" and report success. A trial
        format() isn't enough: "{name[3]}" and "{name.upper}" pass it but fail
        or misname some images, so every field name, also inside a format
        spec ("{index:{name}}"), must be exactly name or index.
        """
        from string import Formatter
        usage = "use {name} and {index}, e.g. '{name}_{index:03d}'"

        def fields(text):
            for _literal, field, spec, _conversion in Formatter().parse(text):
                if field is not None:
                    yield field
                    if spec:
                        yield from fields(spec)
        try:
            bad = [f for f in fields(pattern) if f not in ("name", "index")]
            if not bad:
                pattern.format(name="name", index=0)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError) as ex:
            raise ValueError(
                f"Bad name_pattern {pattern!r} ({type(ex).__name__}: {ex}): {usage}") from None
        if bad:
            raise ValueError(f"Bad name_pattern {pattern!r} (unknown field {bad[0]!r}): {usage}")

    def _batch_export(self, params):
        """Export all (or one) open images to output_dir."""
        try:
            output_dir   = params.get("output_dir", "")
            fmt          = params.get("format", "png")
            quality      = int(params.get("quality", 90))
            name_pattern = params.get("name_pattern", "{name}")
            image_index  = params.get("image_index", None)
            self._check_export_args(fmt, quality)
            self._check_name_pattern(name_pattern)

            images = Gimp.get_images()
            if not images:
                return {"status": "error", "error": "No images open"}

            targets = [(i, img) for i, img in enumerate(images)]
            if image_index is not None:
                image_index = self._index(image_index, "image_index")
                targets = [(image_index, self._get_image(image_index))]

            planned = []
            destinations: dict[str, tuple[int, str]] = {}
            errors = []

            for idx, image in targets:
                try:
                    gio_file = image.get_file()
                    raw_name = gio_file.get_basename().rsplit(".", 1)[0] if gio_file else f"image_{idx}"
                    filename = name_pattern.format(name=raw_name, index=idx) + f".{fmt}"
                    out_path = os.path.join(output_dir, filename)
                    # Collapse dot components as Gio.File.new_for_path does.
                    absolute_path = os.path.abspath(out_path)
                    directory, basename = os.path.split(absolute_path)
                    # Leave filename aliases for the check immediately before writing.
                    destination = os.path.join(os.path.realpath(directory), basename)
                except Exception as ex:
                    errors.append({"index": idx, "error": str(ex)})
                    continue

                source = (idx, raw_name)
                if destination in destinations:
                    return self._batch_export_collision(out_path, destinations[destination], source)
                destinations[destination] = source
                planned.append((idx, image, raw_name, out_path, absolute_path))

            os.makedirs(output_dir, exist_ok=True)
            exported = []
            written_paths: dict[str, str] = {}
            for idx, image, raw_name, out_path, absolute_path in planned:
                try:
                    previous_path = self._previous_export_path(absolute_path, written_paths)
                    if previous_path is not None:
                        errors.append({
                            "index": idx,
                            "error": f"Output path {out_path!r} refers to the same file as "
                                     f"{previous_path!r}, already written by this batch.",
                        })
                        continue
                    self._export_to_path(image, absolute_path, fmt, quality, True)
                    written_paths[absolute_path] = out_path
                    exported.append({
                        "file_path": out_path,
                        "name": raw_name,
                        "width": image.get_width(),
                        "height": image.get_height(),
                    })
                except Exception as ex:
                    errors.append({"index": idx, "error": str(ex)})

            errors.sort(key=lambda error: error["index"])
            # Some images exported is a success that lists the others in
            # errors; none at all is an error (it used to be a success too).
            if not exported:
                return {"status": "error", "error": "Nothing was exported: " + "; ".join(
                    f"image {e['index']}: {e['error']}" for e in errors)}
            return {
                "status": "success",
                "results": {"exported": exported, "count": len(exported), "errors": errors}
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    @staticmethod
    def _batch_export_collision(
        path: str, first: tuple[int, str], second: tuple[int, str],
    ) -> dict[str, str]:
        """Reports the images that share an export destination."""
        first_idx, first_name = first
        second_idx, second_name = second
        return {
            "status": "error",
            "error": f"Output path {path!r} is shared by image {first_idx} ({first_name!r}) "
                     f"and image {second_idx} ({second_name!r}). "
                     "Choose distinct destinations, for example with {index} in name_pattern.",
        }

    @staticmethod
    def _previous_export_path(path: str, written_paths: dict[str, str]) -> str | None:
        """Finds the reported path of an earlier export that shares this file."""
        if not os.path.exists(path):
            return None
        for written_path, reported_path in written_paths.items():
            try:
                if os.path.samefile(path, written_path):
                    return reported_path
            except (FileNotFoundError, NotADirectoryError):
                continue
        return None

    # =========================================================================
    # CATEGORY 2 — Image Adjustments
    # =========================================================================

    def _auto_levels(self, params):
        """Auto-stretch levels on a drawable."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                # No fallback: levels with fixed parameters can't auto-stretch,
                # so a missing procedure must be an error, not a no-op (#113).
                proc = self._lookup_pdb("gimp-drawable-levels-stretch")
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # gimp-drawable-curves-spline takes 2-1024 points.
    CURVE_MAX_POINTS = 1024

    @classmethod
    def _curve_points(cls, points):
        """Check curve control points; return them flat: [in, out, in, out, ...].

        points is a list of [input, output] pairs or a flat list of numbers,
        each 0-255. GIMP clamps values outside 0-1 without a word (so 300 was
        a no-op "success"), crashes on NaN, keeps only the last of two points
        with the same input, and rejects an odd or too small count with a bare
        "execution error" after the undo group has marked the image changed.
        """
        usage = ("points must be a list of [input, output] pairs, e.g. "
                 "[[0, 0], [128, 180], [255, 255]], or a flat list [0, 0, 128, 180, 255, 255]")
        if not isinstance(points, (list, tuple)):
            raise ValueError(f"{usage}; got {points!r}")
        if points and all(isinstance(p, (list, tuple)) for p in points):
            bad = next((p for p in points if len(p) != 2), None)
            if bad is not None:
                raise ValueError(f"{usage}; {list(bad)!r} is not an [input, output] pair")
            flat = [v for p in points for v in p]
        elif any(isinstance(p, (list, tuple)) for p in points):
            raise ValueError(f"{usage}, not a mix of both")
        else:
            flat = list(points)
            if len(flat) % 2:
                raise ValueError(f"{usage}; a flat list needs an even number of values, "
                                 f"got {len(flat)}")
        for v in flat:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"curve point values must be numbers 0-255, got {v!r}")
            if not 0 <= v <= 255:
                raise ValueError(f"curve point values must be 0-255, got {v:g}")
        pairs = len(flat) // 2
        if not 2 <= pairs <= cls.CURVE_MAX_POINTS:
            raise ValueError(f"a curve needs 2-{cls.CURVE_MAX_POINTS} points, got {pairs}")
        inputs = flat[0::2]
        dup = next((x for i, x in enumerate(inputs) if x in inputs[:i]), None)
        if dup is not None:
            raise ValueError(f"two points have the same input {dup:g}; "
                             f"each input needs one output")
        return flat

    @staticmethod
    def _check_channel(drawable, name, channel):
        """Raise unless drawable has channel (a Gimp.HistogramChannel named name).

        GIMP refuses alpha on a layer without an alpha channel, and red,
        green, blue or luminance on a grayscale one, only once called, with
        a bare "execution error", inside the caller's undo group, which
        leaves the image marked as changed.
        """
        if channel == Gimp.HistogramChannel.ALPHA and not drawable.has_alpha():
            raise ValueError(f"layer {drawable.get_name()!r} has no alpha channel; add one "
                             f"first (convert_color_mode RGBA or GRAYA) or use another channel")
        if drawable.is_gray() and channel in (
                Gimp.HistogramChannel.RED, Gimp.HistogramChannel.GREEN,
                Gimp.HistogramChannel.BLUE, Gimp.HistogramChannel.LUMINANCE):
            raise ValueError(f"layer {drawable.get_name()!r} is grayscale and has no "
                             f"{name!r} channel; use 'value'")

    def _adjust_curves(self, params):
        """Adjust tonal curves."""
        try:
            PRESETS = {
                "s_curve":  [0, 0, 64, 50, 192, 210, 255, 255],
                "lighten":  [0, 0, 128, 180, 255, 255],
                "darken":   [0, 0, 128, 75, 255, 255],
                "contrast": [0, 0, 64, 40, 192, 215, 255, 255],
            }
            CHANNEL_MAP = {
                "value": Gimp.HistogramChannel.VALUE,
                "red":   Gimp.HistogramChannel.RED,
                "green": Gimp.HistogramChannel.GREEN,
                "blue":  Gimp.HistogramChannel.BLUE,
                "alpha": Gimp.HistogramChannel.ALPHA,
            }
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            preset      = params.get("preset", "s_curve")
            custom_pts  = params.get("points", None)
            channel_str = params.get("channel", "value")

            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            channel  = self._option("channel", channel_str, CHANNEL_MAP)

            # Checked even when points replace it: a typo is still an error.
            control_pts = self._option("preset", preset, PRESETS)
            if custom_pts is not None:
                control_pts = self._curve_points(custom_pts)
            self._check_channel(drawable, channel_str.strip().lower(), channel)
            if drawable.is_indexed():
                # GIMP reports success but changes nothing.
                raise ValueError(f"layer {drawable.get_name()!r} is indexed, which curves "
                                 f"can't change; convert the image first "
                                 f"(convert_color_mode RGB or GRAY)")

            image.undo_group_start()
            try:
                pts_normalized = [p / 255.0 for p in control_pts]
                # set_property can't auto-convert Python list to GimpDoubleArray.
                # Try calling curves_spline as a direct method on the drawable
                # (GI exposes gimp-drawable-curves-spline as drawable.curves_spline).
                try:
                    ok = drawable.curves_spline(channel, pts_normalized)
                except Exception:
                    ok = None  # the binding rejected the list; use the PDB below
                if ok is not None:
                    self._check_ok(ok, "curves_spline")
                else:
                    # Fallback: use array.array typed buffer which GI may accept
                    import array as _arr
                    typed = _arr.array('d', pts_normalized)
                    proc = self._lookup_pdb("gimp-drawable-curves-spline")
                    cfg = proc.create_config()
                    cfg.set_property("drawable", drawable)
                    cfg.set_property("channel",  channel)
                    cfg.set_property("points",   typed)
                    self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _adjust_brightness_contrast(self, params):
        """Adjust brightness and contrast."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            brightness  = float(params.get("brightness", 0))
            contrast    = float(params.get("contrast", 0))
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # gimp-drawable-brightness-contrast works in linear light on GIMP 3,
            # so even +8/+12 crushes everything below ~56/255 to black. Apply the
            # same formula as a perceptual-space LUT through curves instead.
            import math
            b = max(-1.0, min(1.0, brightness / 127.0)) / 2.0
            slant = math.tan((max(-1.0, min(1.0, contrast / 127.0)) + 1.0) * math.pi / 4.0)
            lut = []
            for i in range(256):
                v = i / 255.0
                v = v * (1.0 + b) if b < 0.0 else v + (1.0 - v) * b
                v = (v - 0.5) * slant + 0.5
                lut.append(min(1.0, max(0.0, v)))
            image.undo_group_start()
            try:
                if not drawable.curves_explicit(Gimp.HistogramChannel.VALUE, lut):
                    raise Exception("gimp-drawable-curves-explicit failed")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _adjust_hue_saturation(self, params):
        """Adjust hue, saturation, lightness."""
        try:
            HUE_RANGE_MAP = {
                "all":     Gimp.HueRange.ALL,
                "red":     Gimp.HueRange.RED,
                "yellow":  Gimp.HueRange.YELLOW,
                "green":   Gimp.HueRange.GREEN,
                "cyan":    Gimp.HueRange.CYAN,
                "blue":    Gimp.HueRange.BLUE,
                "magenta": Gimp.HueRange.MAGENTA,
            }
            image_index  = self._index(params.get("image_index", 0), "image_index")
            layer_name   = params.get("layer_name", None)
            color_range  = params.get("color_range", "all")
            hue_range = self._option("color_range", color_range, HUE_RANGE_MAP)
            proc = self._lookup_pdb("gimp-drawable-hue-saturation")
            hue        = self._pdb_number(proc, "hue-offset", params.get("hue", 0), "hue")
            saturation = self._pdb_number(proc, "saturation", params.get("saturation", 0),
                                          "saturation")
            lightness  = self._pdb_number(proc, "lightness", params.get("lightness", 0),
                                          "lightness")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                cfg.set_property("hue-range", hue_range)
                cfg.set_property("hue-offset", hue)
                cfg.set_property("lightness",  lightness)
                cfg.set_property("saturation", saturation)
                cfg.set_property("overlap", 0.0)
                self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _adjust_color_balance(self, params):
        """Adjust color balance for shadows/midtones/highlights."""
        try:
            # GIMP 3.2 uses integer constants for color-range (0=shadows,1=midtones,2=highlights)
            RANGE_MAP = {
                "shadows":    0,
                "midtones":   1,
                "highlights": 2,
            }
            image_index    = self._index(params.get("image_index", 0), "image_index")
            layer_name     = params.get("layer_name", None)
            range_str      = params.get("range", "midtones")
            color_range = self._option("range", range_str, RANGE_MAP)
            proc = self._lookup_pdb("gimp-drawable-color-balance")
            cyan_red, magenta_green, yellow_blue = (
                self._pdb_number(proc, name.replace("_", "-"), params.get(name, 0), name)
                for name in ("cyan_red", "magenta_green", "yellow_blue"))
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                cfg = proc.create_config()
                cfg.set_property("drawable",      drawable)
                cfg.set_property("transfer-mode", color_range)
                cfg.set_property("cyan-red",      cyan_red)
                cfg.set_property("magenta-green", magenta_green)
                cfg.set_property("yellow-blue",   yellow_blue)
                cfg.set_property("preserve-lum",  True)
                self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _sharpen(self, params):
        """Sharpen using unsharp mask."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            # Checked against the GEGL filter's ranges, also used when the
            # plug-in-unsharp-mask procedure exists (it doesn't in GIMP 3.2).
            amount      = self._gegl_number("gegl:unsharp-mask", "scale",
                                            params.get("amount", 50.0), "amount", scale=0.01)
            radius      = self._gegl_number("gegl:unsharp-mask", "std-dev",
                                            params.get("radius", 3.0), "radius")
            raw_threshold = params.get("threshold", 0)
            # Checked before the undo group: the GEGL range check failed inside
            # it (image marked as changed, threshold quoted on GEGL's 0-1
            # scale), and int() truncated 1.9 to 1.
            threshold   = self._whole(raw_threshold, "threshold")
            if not 0 <= threshold <= 255:
                raise ValueError(f"threshold must be between 0 and 255, got {raw_threshold!r}")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                pdb = Gimp.get_pdb()
                proc = pdb.lookup_procedure("plug-in-unsharp-mask")
                if proc:
                    cfg = proc.create_config()
                    cfg.set_property("image",     image)
                    cfg.set_property("drawable",  drawable)
                    cfg.set_property("radius",    radius)
                    cfg.set_property("amount",    amount / 100.0)
                    cfg.set_property("threshold", threshold)
                    self._run_pdb(proc, cfg)
                else:
                    self._apply_gegl_filter(image, drawable, "gegl:unsharp-mask", {
                        "std-dev": radius,
                        "scale":   amount / 100.0,
                        "threshold": threshold / 255.0,
                    })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _blur(self, params):
        """Gaussian blur."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            # Checked against the GEGL filter's ranges, also used when the
            # plug-in-gauss procedure exists (it doesn't in GIMP 3.2).
            radius_x, radius_y = (
                self._gegl_number("gegl:gaussian-blur", key, params.get(name, 5.0), name)
                for name, key in (("radius_x", "std-dev-x"), ("radius_y", "std-dev-y")))
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                pdb = Gimp.get_pdb()
                proc = pdb.lookup_procedure("plug-in-gauss")
                if proc:
                    cfg = proc.create_config()
                    cfg.set_property("image",    image)
                    cfg.set_property("drawable", drawable)
                    cfg.set_property("horizontal", int(radius_x * 2 + 1))
                    cfg.set_property("vertical",   int(radius_y * 2 + 1))
                    cfg.set_property("method",     0)
                    self._run_pdb(proc, cfg)
                else:
                    self._apply_gegl_filter(image, drawable, "gegl:gaussian-blur", {
                        "std-dev-x": radius_x,
                        "std-dev-y": radius_y,
                    })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _denoise(self, params):
        """Noise reduction."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            strength    = self._whole(params.get("strength", 50), "strength")
            self._number(strength, "strength", 0, 100)
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:noise-reduction", {
                    "iterations": max(1, strength // 20),
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _desaturate(self, params):
        """Desaturate a layer."""
        try:
            # GIMP 3.2: LUMINOSITY was renamed to LUMINANCE
            MODE_MAP = {
                "luminosity": Gimp.DesaturateMode.LUMINANCE,
                "luminance":  Gimp.DesaturateMode.LUMINANCE,
                "luma":       Gimp.DesaturateMode.LUMA,
                "average":    Gimp.DesaturateMode.AVERAGE,
                "lightness":  Gimp.DesaturateMode.LIGHTNESS,
            }
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            mode_str    = params.get("mode", "luminosity")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            mode = self._option("mode", mode_str, MODE_MAP)
            # gimp-drawable-desaturate only takes RGB layers; anything else
            # failed with a bare "execution-error" inside the undo group, which
            # marked the image changed (#162). Checked here, before the group.
            if drawable.is_gray():
                return {"status": "success", "results": {"status": "success"}}  # already gray
            if drawable.is_indexed():
                raise ValueError(f"layer {drawable.get_name()!r} is indexed; desaturate needs "
                                 f"an RGB image, convert it first (convert_color_mode RGB)")
            image.undo_group_start()
            try:
                proc = self._lookup_pdb("gimp-drawable-desaturate")
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                cfg.set_property("desaturate-mode", mode)
                self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _invert_colors(self, params):
        """Invert all colors in a layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                proc = self._lookup_pdb("gimp-drawable-invert")
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                cfg.set_property("linear", False)
                self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 3 — Resize & Transform
    # =========================================================================

    def _scale_image(self, params):
        """Scale image to exact dimensions."""
        try:
            image_index   = self._index(params.get("image_index", 0), "image_index")
            width         = int(params.get("width"))
            height        = int(params.get("height"))
            interpolation = params.get("interpolation", "cubic")
            image  = self._get_image(image_index)
            interp = self._interp_from_string(interpolation)
            self._scale_with(image, width, height, interp)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "width": width, "height": height}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _scale_to_fit(self, params):
        """Scale image to fit within a bounding box preserving aspect ratio."""
        try:
            image_index   = self._index(params.get("image_index", 0), "image_index")
            max_width     = int(params.get("max_width"))
            max_height    = int(params.get("max_height"))
            interpolation = params.get("interpolation", "cubic")
            image  = self._get_image(image_index)
            interp = self._interp_from_string(interpolation)
            src_w  = image.get_width()
            src_h  = image.get_height()
            aspect = src_w / src_h
            max_aspect = max_width / max_height
            if aspect > max_aspect:
                new_w = max_width
                new_h = max(1, int(max_width / aspect))
            else:
                new_h = max_height
                new_w = max(1, int(max_height * aspect))
            self._scale_with(image, new_w, new_h, interp)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "width": new_w, "height": new_h}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _crop_to_selection(self, params):
        """Crop image to selection bounds."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            autocrop    = bool(params.get("autocrop", False))
            image = self._get_image(image_index)
            if not autocrop:
                # Checked before the undo group, so a refused call leaves the
                # image unchanged and not marked dirty.
                _ok, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(image)
                if not non_empty:
                    raise ValueError("There is no selection to crop to. Make a selection "
                                     "first, or pass autocrop=true.")
            if autocrop and not self._autocrop_would_shrink(image):
                # gimp-image-autocrop marks the image as changed even when
                # nothing is trimmed, so leave the image alone (#163).
                return {"status": "success", "results": {
                    "status": "success", "cropped": False,
                    "width": image.get_width(), "height": image.get_height()}}
            image.undo_group_start()
            try:
                if autocrop:
                    self._run_autocrop(image)
                else:
                    self._check_ok(image.crop(x2 - x1, y2 - y1, x1, y1), "Cropping the image")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            result = {"status": "success",
                      "width": image.get_width(), "height": image.get_height()}
            if autocrop:
                result["cropped"] = True
            else:
                result.update(x=x1, y=y1)
            return {"status": "success", "results": result}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _run_autocrop(self, image):
        proc = self._lookup_pdb("gimp-image-autocrop")
        cfg = proc.create_config()
        cfg.set_property("image", image)
        self._run_pdb(proc, cfg)

    def _autocrop_would_shrink(self, image):
        """Autocrop a copy of the image and report whether its size changed."""
        probe = image.duplicate()
        try:
            self._run_autocrop(probe)
            return (probe.get_width(), probe.get_height()) != (
                image.get_width(), image.get_height())
        finally:
            if probe.is_valid():
                probe.delete()

    def _crop_to_rect(self, params):
        """Crop image to explicit rectangle."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            x      = int(params.get("x", 0))
            y      = int(params.get("y", 0))
            width  = int(params.get("width"))
            height = int(params.get("height"))
            image = self._get_image(image_index)
            image.undo_group_start()
            try:
                self._check_ok(image.crop(width, height, x, y), "Cropping the image")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "x": x, "y": y, "width": width, "height": height}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _rotate_image(self, params):
        """Rotate image by angle."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            angle       = float(params.get("angle", 90))
            if not math.isfinite(angle):
                raise ValueError(f"angle must be a finite number, got {angle!r}")
            image = self._get_image(image_index)
            # Positive angles turn clockwise, as Gimp.RotationType.DEGREES90 does.
            turn = angle % 360.0
            rot_map = {
                90.0:  Gimp.RotationType.DEGREES90,
                180.0: Gimp.RotationType.DEGREES180,
                270.0: Gimp.RotationType.DEGREES270,
            }
            if turn != 0.0:
                if turn not in rot_map:
                    # Before the undo group: an empty one would mark the image dirty.
                    self._check_rotatable(image)
                image.undo_group_start()
                try:
                    if turn in rot_map:
                        self._check_ok(image.rotate(rot_map[turn]), "Rotating the image")
                    else:
                        self._rotate_image_arbitrary(image, angle)
                finally:
                    image.undo_group_end()
                Gimp.displays_flush()
            return {"status": "success", "results": {
                "status": "success", "angle": angle,
                "width": image.get_width(), "height": image.get_height(),
            }}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _rotate_image_arbitrary(self, image, angle):
        """Rotate the whole image by a non-right angle, keeping its layers.

        GIMP has no image-level arbitrary rotation, so: enlarge the canvas to
        hold both the image and its rotated bounding box, rotate every layer,
        channel and path and the selection about the image centre, then trim
        the canvas to the rotated bounding box. Layers get an alpha channel so
        the uncovered corners are transparent.

        Channels (and the selection) are always canvas-sized, so the canvas
        must not shrink before they are rotated: that would cut them off.

        A drawable transform with an active selection rotates only the selected
        pixels, into a floating selection. So a copy of the selection mask is
        kept and the selection cleared while the layers, channels and paths
        turn; then the copy is put back and the selection mask itself rotated.
        The copy is never added to the image: an added channel becomes the
        selected item, and once removed it left no layer selected, so a later
        stroke failed with "There is no selection to stroke". combine_masks()
        puts the mask back exactly (select_item() would apply the context's
        feather). If the rotation fails, the unrotated selection is put back.
        The image's selected layers, channels and paths are reselected at the
        end either way.
        """
        items = list(image.get_layers()) + list(image.get_channels()) + list(image.get_paths())
        w, h = image.get_width(), image.get_height()
        rad = math.radians(angle)
        cos_a, sin_a = abs(math.cos(rad)), abs(math.sin(rad))
        new_w = max(1, math.ceil(w * cos_a + h * sin_a - 1e-6))
        new_h = max(1, math.ceil(w * sin_a + h * cos_a - 1e-6))
        off_x, off_y = (new_w - w) // 2, (new_h - h) // 2
        # The working canvas holds the image and the rotated image.
        big_w, big_h = max(w, new_w), max(h, new_h)
        big_x, big_y = (big_w - w) // 2, (big_h - h) // 2
        cx, cy = big_x + w / 2.0, big_y + h / 2.0

        selected = (image.get_selected_layers(), image.get_selected_channels(),
                    image.get_selected_paths())
        saved_sel = None
        if not Gimp.Selection.is_empty(image):
            saved_sel = self._check_item(image.get_selection().copy(), "Copying the selection")
        grown = sel_rotated = False
        try:
            if saved_sel is not None:
                self._check_ok(Gimp.Selection.none(image), "Clearing the selection")
            self._check_ok(image.resize(big_w, big_h, big_x, big_y), "Growing the canvas")
            grown = True
            Gimp.context_push()
            try:
                # Let rotated layers grow instead of clipping them to their old
                # size, and turn clockwise whatever an earlier call_api set.
                Gimp.context_set_transform_resize(Gimp.TransformResize.ADJUST)
                Gimp.context_set_transform_direction(Gimp.TransformDirection.FORWARD)
                for item in items:
                    if isinstance(item, Gimp.Layer) and not item.has_alpha():
                        self._check_ok(item.add_alpha(), f"Adding alpha to layer {item.get_name()!r}")
                    self._check_item(item.transform_rotate(rad, False, cx, cy),
                                     f"Rotating {item.get_name()!r}")
                if saved_sel is not None:
                    # The mask is canvas-sized: put the copy back where the
                    # grown canvas moved the image, then turn the mask itself
                    # (GIMP transforms the mask rather than floating it).
                    mask = image.get_selection()
                    self._check_ok(mask.combine_masks(saved_sel, Gimp.ChannelOps.REPLACE, big_x, big_y),
                                   "Restoring the selection")
                    self._check_item(mask.transform_rotate(rad, False, cx, cy),
                                     "Rotating the selection")
                    sel_rotated = True
            finally:
                Gimp.context_pop()
            if (big_w, big_h) != (new_w, new_h):
                self._check_ok(image.resize(new_w, new_h, off_x - big_x, off_y - big_y),
                               "Trimming the canvas")
        except Exception:
            # Best effort: the original error is the one to report.
            if saved_sel is not None and not sel_rotated:
                try:
                    off = (big_x, big_y) if grown else (0, 0)
                    image.get_selection().combine_masks(saved_sel, Gimp.ChannelOps.REPLACE, *off)
                except Exception:
                    pass
            try:
                self._reselect_items(image, *selected)
            except Exception:
                pass
            raise
        else:
            self._reselect_items(image, *selected)
        finally:
            if saved_sel is not None:
                saved_sel.delete()

    def _reselect_items(self, image, layers, channels, paths):
        """Select these layers, channels and paths again, where that changed.

        GIMP refuses an empty list (it can't select nothing), so an empty one
        is skipped. Selecting layers deselects the channels and vice versa,
        so the channels go second.
        """
        def ids(items):
            return [item.get_id() for item in items]

        if layers and ids(image.get_selected_layers()) != ids(layers):
            self._check_ok(image.set_selected_layers(layers), "Reselecting the layers")
        if channels and ids(image.get_selected_channels()) != ids(channels):
            self._check_ok(image.set_selected_channels(channels), "Reselecting the channels")
        if paths and ids(image.get_selected_paths()) != ids(paths):
            self._check_ok(image.set_selected_paths(paths), "Reselecting the paths")

    def _check_rotatable(self, image):
        """Raise if an item is locked against the arbitrary rotation.

        GIMP refuses to transform an item with locked contents or position, or
        a group with such a layer inside. Checking first means a lock can't
        leave the image half rotated.
        """
        items = (list(self._walk_layers(image.get_layers()))
                 + list(image.get_channels()) + list(image.get_paths()))
        for item in items:
            if item.get_lock_content() or item.get_lock_position():
                raise RuntimeError(
                    f"Cannot rotate the image: {item.get_name()!r} has its "
                    f"{'contents' if item.get_lock_content() else 'position and size'} "
                    f"locked. Unlock it first.")

    @staticmethod
    def _walk_layers(layers):
        """Yield each layer, and each group's layers after the group, depth first."""
        for layer in layers:
            yield layer
            if layer.is_group_layer():
                yield from MCPPlugin._walk_layers(layer.get_children())

    def _flip_image(self, params):
        """Flip image horizontally or vertically."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            direction   = params.get("direction", "horizontal")
            orient = self._option("direction", direction, {
                "horizontal": Gimp.OrientationType.HORIZONTAL,
                "vertical":   Gimp.OrientationType.VERTICAL,
            })
            direction = direction.strip().lower()
            image = self._get_image(image_index)
            image.undo_group_start()
            try:
                self._check_ok(image.flip(orient), "Flipping the image")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "direction": direction}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _resize_canvas(self, params):
        """Resize canvas without scaling content."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            new_w  = int(params.get("width"))
            new_h  = int(params.get("height"))
            anchor = params.get("anchor", "center")
            fill   = params.get("fill", "transparent")
            # Parse the fill color before changing anything, so a bad color
            # can't leave the canvas resized but unfilled.
            bg = None if is_transparent(fill) else self._color(fill)
            image  = self._get_image(image_index)
            src_w  = image.get_width()
            src_h  = image.get_height()
            # Compute offset based on anchor
            dx = (new_w - src_w) // 2
            dy = (new_h - src_h) // 2
            anchor_offsets = {
                "center":       (dx,         dy),
                "top-left":     (0,          0),
                "top":          (dx,         0),
                "top-right":    (new_w - src_w, 0),
                "left":         (0,          dy),
                "right":        (new_w - src_w, dy),
                "bottom-left":  (0,          new_h - src_h),
                "bottom":       (dx,         new_h - src_h),
                "bottom-right": (new_w - src_w, new_h - src_h),
            }
            off_x, off_y = self._option("anchor", anchor, anchor_offsets)
            image.undo_group_start()
            try:
                self._check_ok(image.resize(new_w, new_h, off_x, off_y), "Resizing the canvas")
                if bg is not None:
                    Gimp.context_push()
                    try:
                        Gimp.context_set_background(bg)
                        self._check_item(image.flatten(), "Flattening the resized canvas")
                    finally:
                        Gimp.context_pop()
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "width": new_w, "height": new_h, "offset_x": off_x, "offset_y": off_y}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 4 — Selections
    # =========================================================================

    def _select_rectangle(self, params):
        """Create a rectangular selection."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            x       = int(params.get("x", 0))
            y       = int(params.get("y", 0))
            width   = int(params.get("width"))
            height  = int(params.get("height"))
            operation = params.get("operation", "replace")
            feather   = self._number(params.get("feather", 0), "feather", lo=0)
            image = self._get_image(image_index)
            op = self._channel_ops_from_string(operation)
            self._select_shape(image, "rectangle", op, x, y, width, height)
            if feather > 0:
                Gimp.Selection.feather(image, feather)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _select_ellipse(self, params):
        """Create an elliptical selection."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            x       = int(params.get("x", 0))
            y       = int(params.get("y", 0))
            width   = int(params.get("width"))
            height  = int(params.get("height"))
            operation = params.get("operation", "replace")
            feather   = self._number(params.get("feather", 0), "feather", lo=0)
            image = self._get_image(image_index)
            op = self._channel_ops_from_string(operation)
            self._select_shape(image, "ellipse", op, x, y, width, height)
            if feather > 0:
                Gimp.Selection.feather(image, feather)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _select_by_color(self, params):
        """Select by color similarity."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            color_str   = params.get("color", "white")
            raw_threshold = params.get("threshold", 15)
            # GIMP ignores a threshold outside 0-255 (the context keeps its
            # own), and int() truncated 1.9 to 1.
            threshold   = self._whole(raw_threshold, "threshold")
            if not 0 <= threshold <= 255:
                raise ValueError(f"threshold must be between 0 and 255, got {raw_threshold!r}")
            operation   = params.get("operation", "replace")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            op = self._channel_ops_from_string(operation)
            color = self._color(color_str)
            pdb = Gimp.get_pdb()
            proc = pdb.lookup_procedure("gimp-image-select-color")
            if proc is None:
                raise RuntimeError(
                    "PDB procedure 'gimp-image-select-color' not found"
                )

            def select(img, drw, operation):
                cfg = proc.create_config()
                cfg.set_property("image",     img)
                cfg.set_property("drawable",  drw)
                cfg.set_property("color",     color)
                cfg.set_property("operation", operation)
                self._run_pdb(proc, cfg)

            Gimp.context_push()
            try:
                Gimp.context_set_antialias(True)
                Gimp.context_set_feather(False)
                self._check_ok(Gimp.context_set_sample_threshold_int(threshold),
                               "Setting the threshold")
                Gimp.context_set_sample_merged(False)
                Gimp.context_set_sample_transparent(False)
                # Compare whole colors: a criterion left by call_api (say
                # RGB_RED) would match white when selecting red.
                Gimp.context_set_sample_criterion(Gimp.SelectCriterion.COMPOSITE)
                # Try the match on a copy first: if nothing matches, a replace
                # would already have dropped the user's selection, and the image
                # would be marked as changed.
                if not self._color_matches_any(image, drawable, select):
                    raise RuntimeError(
                        f"No pixels in layer '{drawable.get_name()}' matched "
                        f"'{color_str}' at threshold {threshold}; the selection is "
                        f"unchanged. Raise the threshold or pick a color that is "
                        f"in the layer (get_pixel_color reads one)."
                    )
                select(image, drawable, op)
            finally:
                Gimp.context_pop()
            Gimp.displays_flush()
            _ok, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(image)
            # Subtract or intersect can leave nothing selected even though the
            # color matched; that's the result asked for, so it isn't an error.
            results = {"status": "success", "has_selection": bool(non_empty)}
            if non_empty:
                results.update(x=x1, y=y1, width=x2 - x1, height=y2 - y1)
            return {"status": "success", "results": results}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    @staticmethod
    def _color_matches_any(image, drawable, select):
        """Whether select(img, drw, REPLACE) selects anything, run on a copy.

        The copy keeps the original's selection, undo history and dirty flag
        untouched. The drawable is found in the copy by its position in the
        layer tree (duplicate() doesn't keep tattoos).
        """
        path, item = [], drawable
        while item is not None:
            parent = item.get_parent()
            siblings = parent.get_children() if parent else image.get_layers()
            path.append([s.get_id() for s in siblings].index(item.get_id()))
            item = parent
        dup = image.duplicate()
        try:
            target, siblings = None, dup.get_layers()
            for i in reversed(path):
                target = siblings[i]
                siblings = target.get_children() if target.is_group() else []
            select(dup, target, Gimp.ChannelOps.REPLACE)
            return bool(Gimp.Selection.bounds(dup)[1])
        finally:
            dup.delete()

    def _select_all(self, params):
        """Select entire canvas."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            Gimp.Selection.all(image)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _select_none(self, params):
        """Remove all selections."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            Gimp.Selection.none(image)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _invert_selection(self, params):
        """Invert selection."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            Gimp.Selection.invert(image)
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # GIMP's limit for the grow/shrink/border steps and the feather radius.
    MODIFY_SELECTION_MAX = 2147483647

    def _modify_selection(self, params):
        """Grow/shrink/feather/border/sharpen selection."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            name        = self._option("operation", params.get("operation", "grow"), {
                n: n for n in ("grow", "shrink", "feather", "border", "sharpen")})
            operation   = getattr(Gimp.Selection, name)
            image = self._get_image(image_index)
            if name == "sharpen":
                ok = operation(image)
            else:
                # Checked before anything changes: GIMP refused a negative amount
                # without an error (the tool reported success), and the int()
                # behind grow/shrink/border truncated 2.7 to 2.
                raw = params.get("amount", 0)
                if name == "feather":
                    # The feather radius may be fractional; NaN and infinity are
                    # refused here (NaN crashed GIMP in another tool).
                    try:
                        amount = None if isinstance(raw, bool) else float(raw)
                    except (TypeError, ValueError):
                        amount = None
                    if amount is None or not math.isfinite(amount):
                        raise ValueError(f"amount must be a number, got {raw!r}")
                else:
                    amount = self._whole(raw, "amount")
                if not 0 <= amount <= self.MODIFY_SELECTION_MAX:
                    raise ValueError(
                        f"amount must be between 0 and {self.MODIFY_SELECTION_MAX}, got {raw!r}")
                ok = operation(image, amount)
            self._check_ok(ok, f"modify_selection {name!r}")
            Gimp.displays_flush()
            # A shrink or a border can leave nothing selected (as can any
            # operation on an empty selection); that is reported, not an error.
            _ok, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(image)
            results = {"status": "success", "has_selection": bool(non_empty)}
            if non_empty:
                results.update(x=x1, y=y1, width=x2 - x1, height=y2 - y1)
            return {"status": "success", "results": results}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 5 — Layer Operations
    # =========================================================================

    def _blend_modes(self):
        """Blend mode names the tools take, mapped to Gimp.LayerMode."""
        return {
            "NORMAL":      Gimp.LayerMode.NORMAL,
            "MULTIPLY":    Gimp.LayerMode.MULTIPLY,
            "SCREEN":      Gimp.LayerMode.SCREEN,
            "OVERLAY":     Gimp.LayerMode.OVERLAY,
            "DARKEN":      Gimp.LayerMode.DARKEN_ONLY,
            "LIGHTEN":     Gimp.LayerMode.LIGHTEN_ONLY,
            "DODGE":       Gimp.LayerMode.DODGE,
            "BURN":        Gimp.LayerMode.BURN,
            "HARD_LIGHT":  Gimp.LayerMode.HARDLIGHT,
            "SOFT_LIGHT":  Gimp.LayerMode.SOFTLIGHT,
            "DIFFERENCE":  Gimp.LayerMode.DIFFERENCE,
            "HUE":         Gimp.LayerMode.HSV_HUE,
            "SATURATION":  Gimp.LayerMode.HSV_SATURATION,
            "COLOR":       Gimp.LayerMode.HSL_COLOR,
            "LUMINOSITY":  Gimp.LayerMode.HSV_VALUE,
            "DISSOLVE":    Gimp.LayerMode.DISSOLVE,
        }

    # Gimp.LayerMode values GIMP refuses on a layer: set_mode() returns False, and
    # Gimp.Layer.new() quietly makes a NORMAL layer. PASS_THROUGH is left out: groups take it.
    # OVERLAY_LEGACY is in it because GIMP 3.2 treats it as SOFTLIGHT_LEGACY.
    LAYER_REFUSED_MODES = ("BEHIND", "BEHIND_LEGACY", "COLOR_ERASE_LEGACY", "OVERLAY_LEGACY",
                           "REPLACE", "OVERWRITE")

    def _blend_mode_from_string(self, mode_str, for_layer=False):
        """Map blend mode name string to Gimp.LayerMode.

        for_layer is True for create_layer and set_layer_properties, which can't take
        the modes in LAYER_REFUSED_MODES. The filter tools can.
        """
        MODE_MAP = self._blend_modes()
        name = "_".join(mode_str.upper().replace("-", " ").split())
        if for_layer and name == "OVERLAY_LEGACY":
            raise ValueError(
                f"blend_mode {mode_str!r} can't be used on a layer: GIMP treats "
                "OVERLAY_LEGACY as SOFTLIGHT_LEGACY. Use SOFTLIGHT_LEGACY. "
                "GIMP_MCP_PROTOCOL.md lists the names a layer takes (under "
                "\"Blend mode names\")"
            )
        if for_layer and name in self.LAYER_REFUSED_MODES:
            raise ValueError(
                f"blend_mode {mode_str!r} can't be used on a layer: GIMP refuses it. "
                "GIMP_MCP_PROTOCOL.md lists the names a layer takes (under "
                "\"Blend mode names\")"
            )
        if name in MODE_MAP:
            return MODE_MAP[name]
        # The other Gimp.LayerMode values (ADDITION, SUBTRACT, NORMAL_LEGACY, ...) go by their
        # nick, the name _blend_mode_to_string reports for them.
        for value in self._layer_mode_values():
            nick = getattr(value, "value_nick", None)
            if nick and nick.upper().replace("-", "_") == name:
                return value
        raise ValueError(
            f"Unknown blend_mode {mode_str!r}. Supported modes: {', '.join(MODE_MAP)}, "
            "or any other Gimp.LayerMode name (ADDITION, SUBTRACT, DIVIDE, NORMAL_LEGACY, ...); "
            "GIMP_MCP_PROTOCOL.md lists them (under \"Blend mode names\")"
        )

    @staticmethod
    def _layer_mode_values():
        """Every Gimp.LayerMode value GIMP defines."""
        return MCPPlugin._enum_members(Gimp.LayerMode)

    def _blend_mode_to_string(self, mode):
        """Name of a Gimp.LayerMode, as create_layer/set_layer_properties take it.

        A mode they don't take (ADDITION, a legacy mode, ...) is named after GIMP's
        own nick: "addition" -> "ADDITION", "normal-legacy" -> "NORMAL_LEGACY".
        """
        for name, value in self._blend_modes().items():
            if value == mode:
                return name
        nick = getattr(mode, "value_nick", None)
        return nick.upper().replace("-", "_") if nick else str(mode)

    def _create_layer(self, params):
        """Create and insert a new layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            name        = params.get("name", "New Layer")
            # NaN made Gimp.Layer.new fail with "constructor returned NULL".
            opacity     = self._number(params.get("opacity", 100), "opacity", 0, 100)
            blend_mode  = params.get("blend_mode", "NORMAL")
            position    = int(params.get("position", -1))
            fill        = params.get("fill", "transparent")
            # GIMP treats any value below -1 as "above the selected layer, but never
            # inside a group", which no client would guess, so allow only -1.
            if position < -1:
                return {"status": "error",
                        "error": f"position must be -1 (above the selected layer) "
                                 f"or >= 0 (0 = top), got {position}"}
            image = self._get_image(image_index)
            width  = params.get("width")
            height = params.get("height")
            width  = int(image.get_width() if width is None else width)
            height = int(image.get_height() if height is None else height)
            for dimension, value in (("width", width), ("height", height)):
                if not 1 <= value <= Gimp.MAX_IMAGE_SIZE:
                    return {"status": "error",
                            "error": f"{dimension} must be between 1 and "
                                     f"{Gimp.MAX_IMAGE_SIZE}, got {value}"}
            mode   = self._blend_mode_from_string(blend_mode, for_layer=True)
            # The layer type must match the image's base type, or GIMP refuses the insert.
            layer_type = {
                Gimp.ImageBaseType.RGB:     Gimp.ImageType.RGBA_IMAGE,
                Gimp.ImageBaseType.GRAY:    Gimp.ImageType.GRAYA_IMAGE,
                Gimp.ImageBaseType.INDEXED: Gimp.ImageType.INDEXEDA_IMAGE,
            }[image.get_base_type()]
            # The layer is filled before it is inserted, so insert_layer() is the only
            # change to the image: a failure leaves it untouched (no undo step, not
            # marked dirty). Drawable.fill works on a layer not yet in an image, fills
            # all of it whatever the selection, and ignores the context's opacity and
            # paint mode.
            layer = Gimp.Layer.new(image, name, width, height, layer_type, opacity, mode)
            try:
                # Gimp.Layer.new doesn't fail for a mode it can't give a new layer: it makes
                # a NORMAL layer (PASS_THROUGH).
                got_mode = layer.get_mode()
                if got_mode != mode:
                    raise ValueError(
                        f"GIMP created the layer with blend_mode "
                        f"{self._blend_mode_to_string(got_mode)} instead of "
                        f"{self._blend_mode_to_string(mode)}, so {blend_mode!r} can't be used "
                        "in create_layer.")
                if is_transparent(fill):
                    self._check_ok(layer.fill(Gimp.FillType.TRANSPARENT), "Filling the new layer")
                else:
                    bg = self._color(fill)
                    Gimp.context_push()
                    try:
                        Gimp.context_set_background(bg)
                        self._check_ok(layer.fill(Gimp.FillType.BACKGROUND),
                                       "Filling the new layer")
                    finally:
                        Gimp.context_pop()
                self._check_ok(image.insert_layer(layer, None, position), "Inserting the layer")
            except Exception:
                # A layer that never made it into the image belongs to none; free it.
                try:
                    layer.delete()
                except Exception:
                    pass
                raise
            Gimp.displays_flush()
            parent = layer.get_parent()
            return {
                "status": "success",
                "results": {
                    "layer_name": layer.get_name(),
                    "layer_id":   layer.get_id(),
                    "width":      width,
                    "height":     height,
                    # Where the layer landed, which can differ from the request: -1
                    # depends on the selection, and a floating selection stays on top.
                    "position":   image.get_item_position(layer),
                    # -1 can put the layer inside a group; then position is its index
                    # in that group. GIMP keeps item names unique within an image.
                    "parent":     parent.get_name() if parent else None,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _duplicate_layer(self, params):
        """Duplicate a layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            image    = self._get_image(image_index)
            layer    = self._resolve_layer(image, layer_name, None)
            # The copy goes directly above the source, in the source's group.
            parent   = layer.get_parent()
            position = image.get_item_position(layer)
            image.undo_group_start()
            try:
                new_layer = layer.copy()
                try:
                    self._check_ok(image.insert_layer(new_layer, parent, position),
                                   "Inserting the copy")
                except Exception:
                    # Never in the image, so free it here (after _check_ok has
                    # read GIMP's error: delete() is a PDB call too).
                    new_layer.delete()
                    raise
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"layer_name": new_layer.get_name(), "layer_id": new_layer.get_id()}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _delete_layer(self, params):
        """Delete a layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            layer_index = params.get("layer_index", None)
            if layer_index is not None:
                layer_index = self._index(layer_index, "layer_index")
            image = self._get_image(image_index)
            layer = self._resolve_layer(image, layer_name, layer_index)
            image.undo_group_start()
            try:
                image.remove_layer(layer)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _rename_layer(self, params):
        """Rename a layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            old_name    = params.get("old_name", None)
            layer_index = params.get("layer_index", None)
            new_name    = params.get("new_name", "")
            if layer_index is not None:
                layer_index = self._index(layer_index, "layer_index")
            image = self._get_image(image_index)
            layer = self._resolve_layer(image, old_name, layer_index)
            prev_name = layer.get_name()
            layer.set_name(new_name)
            Gimp.displays_flush()
            return {"status": "success", "results": {"old_name": prev_name, "new_name": new_name}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _set_layer_properties(self, params):
        """Set layer opacity, blend mode, and/or visibility."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            layer_index = params.get("layer_index", None)
            opacity     = params.get("opacity", None)
            blend_mode  = params.get("blend_mode", None)
            visible     = params.get("visible", None)
            mode = (self._blend_mode_from_string(blend_mode, for_layer=True)
                    if blend_mode not in (None, "") else None)
            if layer_index is not None:
                layer_index = self._index(layer_index, "layer_index")
            image = self._get_image(image_index)
            layer = self._resolve_layer(image, layer_name, layer_index)
            if opacity is None and mode is None and visible is None:
                return {"status": "success", "results": {"status": "success"}}
            if opacity is not None:
                opacity = float(opacity)
                if not 0 <= opacity <= 100:
                    raise ValueError(f"opacity must be between 0 and 100, got {opacity}")
            image.undo_group_start()
            try:
                if mode is not None:
                    # GIMP returns False for a mode this layer can't take (PASS_THROUGH
                    # on a layer that isn't a group). The mode goes first, so a refusal
                    # leaves the opacity and visibility unchanged.
                    self._check_ok(layer.set_mode(mode), "Setting the blend mode")
                if opacity is not None:
                    layer.set_opacity(opacity)
                if visible is not None:
                    layer.set_visible(bool(visible))
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _reorder_layer(self, params):
        """Move a layer to a new stack position."""
        try:
            image_index  = self._index(params.get("image_index", 0), "image_index")
            layer_name   = params.get("layer_name", None)
            layer_index  = params.get("layer_index", None)
            new_position = int(params.get("new_position", 0))
            if layer_index is not None:
                layer_index = self._index(layer_index, "layer_index")
            image = self._get_image(image_index)
            layer = self._resolve_layer(image, layer_name, layer_index)
            # The layer stays in its own group, and new_position is its index there.
            parent = layer.get_parent()
            siblings = parent.get_children() if parent else image.get_layers()
            # GIMP clamps new_position to the stack (negative = top, past the
            # end = bottom) and marks the image dirty even when the layer stays
            # where it is (#136), so a move that changes nothing isn't made.
            if max(0, min(new_position, len(siblings) - 1)) == image.get_item_position(layer):
                return {"status": "success", "results": {"status": "success"}}
            # One call, so one undo step without an undo group; an empty group
            # would mark the image dirty when GIMP refuses the move.
            self._check_ok(image.reorder_item(layer, parent, new_position),
                           "Moving the layer")
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _flatten_image(self, params):
        """Flatten all layers."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            image.undo_group_start()
            try:
                self._check_item(image.flatten(), "Flattening the image")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _merge_visible_layers(self, params):
        """Merge visible layers."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            image.undo_group_start()
            try:
                merged = self._check_item(image.merge_visible_layers(Gimp.MergeType.CLIP_TO_IMAGE),
                                          "Merging the visible layers")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"layer_name": merged.get_name(), "layer_id": merged.get_id()}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _list_layers(self, params):
        """List all layers with properties."""
        try:
            image  = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            layers = image.get_layers()
            layer_list = []
            for i, layer in enumerate(layers):
                try:
                    _ok, off_x, off_y = layer.get_offsets()
                    layer_list.append({
                        "index":      i,
                        "name":       layer.get_name(),
                        "id":         layer.get_id(),
                        "visible":    layer.get_visible(),
                        "opacity":    layer.get_opacity(),
                        "blend_mode": self._blend_mode_to_string(layer.get_mode()),
                        "width":      layer.get_width(),
                        "height":     layer.get_height(),
                        "has_alpha":  layer.has_alpha(),
                        "offsets":    [off_x, off_y],
                    })
                except Exception as ex:
                    layer_list.append({"index": i, "error": str(ex)})
            return {"status": "success", "results": {"layers": layer_list, "count": len(layer_list)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 6 — Color & Paint
    # =========================================================================

    def _fill_layer(self, params):
        """Fill entire layer with color."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            color_str   = params.get("color", "white")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color first, so a bad color fails before the selection
            # is touched.
            fg, opacity = self._paint_color(color_str)
            image.undo_group_start()
            self._push_paint_context(opacity)
            saved = None
            try:
                # edit_fill() fills only the selection, and with none the
                # whole layer, also any part outside the canvas (select all
                # stops at the canvas edge). So clear the selection for the
                # fill and put the caller's back afterwards (it used to be
                # cleared). Drawable.fill() would ignore the selection, but
                # also the layer's alpha lock.
                if not Gimp.Selection.is_empty(image):
                    # A copy that isn't added to the image: an added channel
                    # becomes the selected item, and once removed it leaves no
                    # layer selected (a later stroke in a displayed image then
                    # failed with "There is no selection to stroke").
                    saved = self._check_item(image.get_selection().copy(),
                                             "Copying the selection")
                    self._check_ok(Gimp.Selection.none(image), "Clearing the selection")
                Gimp.context_set_foreground(fg)
                self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND),
                               "Filling the layer")
            finally:
                # Also when the fill failed. combine_masks() copies the mask
                # exactly (select_item() would apply the context's feather).
                # The context and undo group close even if that fails.
                try:
                    if saved is not None:
                        try:
                            self._check_ok(image.get_selection().combine_masks(
                                saved, Gimp.ChannelOps.REPLACE, 0, 0), "Restoring the selection")
                        finally:
                            saved.delete()
                finally:
                    Gimp.context_pop()
                    image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _fill_selection(self, params):
        """Fill current selection with color or transparency."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            fill_type   = (params.get("fill_type") or "foreground").lower()
            if fill_type not in ("foreground", "background", "pattern", "transparent"):
                return {
                    "status": "error",
                    "error": (f"Unknown fill_type {params.get('fill_type')!r}: use "
                              "'foreground', 'background', 'pattern' or 'transparent'."),
                }
            color_str   = params.get("color")
            image    = self._get_image(image_index)
            # With no active selection GIMP applies edit_clear()/edit_fill() to
            # the ENTIRE layer. That silently destroys image content, so refuse
            # it: whole-layer fills are what the fill_layer tool is for.
            _ok, non_empty, _x1, _y1, _x2, _y2 = Gimp.Selection.bounds(image)
            if not non_empty:
                return {
                    "status": "error",
                    "error": ("No active selection on this image: with no selection GIMP applies "
                              "the fill to the entire layer. Create a selection first, or use the "
                              "fill_layer tool for a whole-layer fill."),
                }
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color before the undo group opens: starting a group
            # clears GIMP's redo history, even if nothing is painted.
            # With no color ("" or None: the MCP server sends None when it's
            # omitted), fill with the current foreground color.
            # Only a given color's alpha counts: GIMP's own foreground fill
            # paints the current foreground opaque.
            fg, opacity = None, 100.0
            if fill_type not in ("transparent", "background", "pattern") and color_str not in (None, ""):
                fg, opacity = self._paint_color(color_str)
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                if fill_type == "transparent":
                    # Ensure layer has alpha channel before deleting pixels
                    if not drawable.has_alpha():
                        drawable.add_alpha()
                    self._check_ok(Gimp.Drawable.edit_clear(drawable), "Clearing the selection")
                elif fill_type == "background":
                    self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.BACKGROUND),
                                   "Filling the selection")
                elif fill_type == "pattern":
                    self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.PATTERN),
                                   "Filling the selection")
                else:
                    # foreground (default) or explicit color
                    if fg is not None:
                        Gimp.context_set_foreground(fg)
                    self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND),
                                   "Filling the selection")
            finally:
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _set_colors(self, params):
        """Set foreground and/or background color."""
        try:
            # "" counts as omitted: clients often send it for optional arguments.
            fg_str = params.get("foreground", None)
            bg_str = params.get("background", None)
            fg_str = None if fg_str == "" else fg_str
            bg_str = None if bg_str == "" else bg_str
            # Parse both before setting either, so a bad background can't
            # leave only the foreground changed.
            fg = self._color(fg_str) if fg_str is not None else None
            bg = self._color(bg_str) if bg_str is not None else None
            if fg is not None:
                Gimp.context_set_foreground(fg)
            if bg is not None:
                Gimp.context_set_background(bg)
            return {"status": "success", "results": {"foreground": fg_str, "background": bg_str}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _draw_line(self, params):
        """Draw a straight line."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            # NaN or inf drew nothing and reported success.
            x1, y1, x2, y2 = (self._number(params.get(k, 0), k) for k in ("x1", "y1", "x2", "y2"))
            color_str  = params.get("color", None)
            line_width = float(params.get("width", 2.0))
            tool       = self._option("tool", params.get("tool", "pencil"),
                                      {"pencil": "pencil", "paintbrush": "paintbrush"})
            # GIMP's brush size limits; outside them the old size would be kept.
            if not 1 <= line_width <= 10000:
                raise ValueError(f"width must be between 1 and 10000, got {line_width}")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color before the undo group opens: starting a group
            # clears GIMP's redo history, even if nothing is painted.
            # "" counts as omitted: clients often send it for optional arguments.
            fg, opacity = (self._paint_color(color_str) if color_str not in (None, "")
                           else (None, 100.0))
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                if fg is not None:
                    Gimp.context_set_foreground(fg)
                self._check_ok(Gimp.context_set_brush_size(line_width), "Setting the brush size")
                coords = [x1, y1, x2, y2]
                if tool == "paintbrush":
                    self._check_ok(Gimp.paintbrush_default(drawable, coords), "Drawing the line")
                else:
                    self._check_ok(Gimp.pencil(drawable, coords), "Drawing the line")
            finally:
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _draw_rectangle(self, params):
        """Draw a rectangle outline."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            x          = int(params.get("x", 0))
            y          = int(params.get("y", 0))
            width      = int(params.get("width"))
            height     = int(params.get("height"))
            color_str  = params.get("color", None)
            line_width = float(params.get("line_width", 2.0))
            # GIMP's line width limit; outside it the old width would be kept,
            # and a width of 0 strokes nothing.
            if not 0 < line_width <= 2000:
                raise ValueError(f"line_width must be more than 0 and at most 2000, got {line_width}")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color first, so a bad color fails before the selection
            # is touched (the cleanup below clears it).
            # "" counts as omitted: clients often send it for optional arguments.
            fg, opacity = (self._paint_color(color_str) if color_str not in (None, "")
                           else (None, 100.0))
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                if fg is not None:
                    Gimp.context_set_foreground(fg)
                Gimp.context_set_stroke_method(Gimp.StrokeMethod.LINE)
                self._check_ok(Gimp.context_set_line_width(line_width), "Setting the line width")
                self._select_shape(image, "rectangle", Gimp.ChannelOps.REPLACE, x, y, width, height)
                proc = self._lookup_pdb("gimp-drawable-edit-stroke-selection")
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                self._run_pdb(proc, cfg)
            finally:
                # Clear the temporary selection even if stroking failed, so it
                # doesn't restrict later edits.
                Gimp.Selection.none(image)
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _draw_ellipse(self, params):
        """Draw an ellipse outline."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            x          = int(params.get("x", 0))
            y          = int(params.get("y", 0))
            width      = int(params.get("width"))
            height     = int(params.get("height"))
            color_str  = params.get("color", None)
            line_width = float(params.get("line_width", 2.0))
            # GIMP's line width limit; outside it the old width would be kept,
            # and a width of 0 strokes nothing.
            if not 0 < line_width <= 2000:
                raise ValueError(f"line_width must be more than 0 and at most 2000, got {line_width}")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color first, so a bad color fails before the selection
            # is touched (the cleanup below clears it).
            # "" counts as omitted: clients often send it for optional arguments.
            fg, opacity = (self._paint_color(color_str) if color_str not in (None, "")
                           else (None, 100.0))
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                if fg is not None:
                    Gimp.context_set_foreground(fg)
                Gimp.context_set_stroke_method(Gimp.StrokeMethod.LINE)
                self._check_ok(Gimp.context_set_line_width(line_width), "Setting the line width")
                self._select_shape(image, "ellipse", Gimp.ChannelOps.REPLACE, x, y, width, height)
                proc = self._lookup_pdb("gimp-drawable-edit-stroke-selection")
                cfg = proc.create_config()
                cfg.set_property("drawable", drawable)
                self._run_pdb(proc, cfg)
            finally:
                # Clear the temporary selection even if stroking failed, so it
                # doesn't restrict later edits.
                Gimp.Selection.none(image)
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _fill_rectangle(self, params):
        """Fill a rectangular region with color."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            x       = int(params.get("x", 0))
            y       = int(params.get("y", 0))
            width   = int(params.get("width"))
            height  = int(params.get("height"))
            color_str = params.get("color", "white")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color first, so a bad color fails before the selection
            # is touched (the cleanup below clears it).
            fg, opacity = self._paint_color(color_str)
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                self._select_shape(image, "rectangle", Gimp.ChannelOps.REPLACE, x, y, width, height)
                Gimp.context_set_foreground(fg)
                self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND),
                               "Filling the region")
            finally:
                # Clear the temporary selection even if the fill failed, so it
                # doesn't restrict later edits.
                Gimp.Selection.none(image)
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _fill_ellipse(self, params):
        """Fill an elliptical region with color."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            x       = int(params.get("x", 0))
            y       = int(params.get("y", 0))
            width   = int(params.get("width"))
            height  = int(params.get("height"))
            color_str = params.get("color", "white")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            # Parse the color first, so a bad color fails before the selection
            # is touched (the cleanup below clears it).
            fg, opacity = self._paint_color(color_str)
            image.undo_group_start()
            self._push_paint_context(opacity)
            try:
                self._select_shape(image, "ellipse", Gimp.ChannelOps.REPLACE, x, y, width, height)
                Gimp.context_set_foreground(fg)
                self._check_ok(Gimp.Drawable.edit_fill(drawable, Gimp.FillType.FOREGROUND),
                               "Filling the region")
            finally:
                # Clear the temporary selection even if the fill failed, so it
                # doesn't restrict later edits.
                Gimp.Selection.none(image)
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _gradient_fill(self, params):
        """Fill the selection (or whole layer) with an FG->BG gradient.

        Uses Gimp.Drawable.edit_gradient_fill (GIMP 3.2). This honours the active
        selection and writes correct sRGB pixels. The previous GEGL-graph approach
        rendered to a shadow buffer with normalized (0..1) coordinates and never
        produced visible output.
        """
        try:
            image_index   = self._index(params.get("image_index", 0), "image_index")
            layer_name    = params.get("layer_name", None)
            color1        = params.get("color1", "black")
            color2        = params.get("color2", "white")
            gtype = self._option("gradient_type", params.get("gradient_type", "linear"), {
                "linear": Gimp.GradientType.LINEAR,
                "radial": Gimp.GradientType.RADIAL,
            })
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            w = image.get_width()
            h = image.get_height()

            def _coord(*keys, default):
                for k in keys:
                    v = params.get(k, None)
                    if v is not None:
                        # GIMP refused NaN only after the undo group opened.
                        return self._number(v, k)
                return float(default)

            x1 = _coord("x1", "start_x", default=0)
            y1 = _coord("y1", "start_y", default=0)
            x2 = _coord("x2", "end_x", default=w)
            y2 = _coord("y2", "end_y", default=h)

            # Parse the colors before the undo group opens: starting a group
            # clears GIMP's redo history, even if nothing is painted.
            fg = self._color(color1)
            bg = self._color(color2)
            # The points are image coordinates, but edit_gradient_fill takes
            # them relative to the layer (#145).
            _ok, off_x, off_y = drawable.get_offsets()
            x1, x2 = x1 - off_x, x2 - off_x
            y1, y2 = y1 - off_y, y2 - off_y
            image.undo_group_start()
            self._push_paint_context()
            try:
                Gimp.context_set_foreground(fg)
                Gimp.context_set_background(bg)
                Gimp.context_set_gradient_fg_bg_rgb()
                # The gradient fill also uses these context settings, which an
                # earlier call may have changed.
                Gimp.context_set_gradient_reverse(False)
                Gimp.context_set_gradient_repeat_mode(Gimp.RepeatMode.NONE)
                Gimp.context_set_gradient_blend_color_space(
                    Gimp.GradientBlendColorSpace.RGB_PERCEPTUAL)
                # (gradient_type, offset, supersample, supersample_max_depth,
                #  supersample_threshold, dither, x1, y1, x2, y2)
                # Returns False when GIMP rejects the fill (e.g. on a layer group).
                self._check_ok(drawable.edit_gradient_fill(
                    gtype, 0.0, False, 3, 0.2, True, x1, y1, x2, y2
                ), "Filling the gradient")
            finally:
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 7 — Text
    # =========================================================================

    def _default_font(self):
        """Return the first available default or installed Gimp.Font, or None."""
        for fallback in ("Sans-serif", "Serif", "Monospace"):
            font_obj = Gimp.Font.get_by_name(fallback)
            if font_obj is not None:
                return font_obj

        raw = Gimp.fonts_get_list("")
        if isinstance(raw, tuple):
            flist = list(raw[1]) if len(raw) > 1 else []
        else:
            flist = list(raw)
        return flist[0] if flist else None

    def _resolve_font(self, name):
        """Resolve a font name to (Gimp.Font, substituted), or (None, False).

        Surrounding whitespace is stripped, and an empty name selects the
        default font without reporting a substitution. Exact and GIMP 2.x alias
        matches return substituted=False; falling back to a default or the first
        installed font for an unknown name returns substituted=True.
        """
        if not isinstance(name, str):
            raise TypeError(f"font must be a string, got {type(name).__name__}")
        if not (hasattr(Gimp, "Font") and hasattr(Gimp.Font, "get_by_name")):
            return None, False

        name = name.strip()
        if not name:
            return self._default_font(), False

        font_obj = Gimp.Font.get_by_name(name)
        if font_obj is not None:
            return font_obj, False

        # GIMP 3.2 dropped GIMP 2.x aliases; e.g. "Sans" no longer resolves,
        # the 3.2 equivalent is "Sans-serif".
        for alias in (name + "-serif", name + " Regular",
                      name.replace(" ", "-")):
            if alias == name:
                continue
            font_obj = Gimp.Font.get_by_name(alias)
            if font_obj is not None:
                return font_obj, False

        font_obj = self._default_font()
        return (font_obj, True) if font_obj is not None else (None, False)

    def _font_result_fields(self, requested, font_obj, substituted):
        """Build the font result fields for add_text and edit_text."""
        applied = font_obj.get_name()
        fields = {"font": applied}
        clean_requested = requested.strip()
        if clean_requested and clean_requested != applied:
            fields["requested_font"] = clean_requested
        if substituted:
            fields["warning"] = (
                f"Font {clean_requested!r} not found; used {applied!r}. "
                "See list_fonts for installed fonts."
            )
        return fields

    def _create_text_layer_native(self, image, text, font_obj, size, x, y):
        """Create a text layer via Gimp.TextLayer.new."""
        if not hasattr(Gimp, "TextLayer"):
            return None

        try:
            tl = Gimp.TextLayer.new(image, text, font_obj, float(size), Gimp.Unit.pixel())
        except Exception:
            return None
        if tl is None:
            return None

        # Inserting selects the new layer, and removing it selects another
        # one, so a failure below must select these again: else a later call
        # without layer_name edits a layer the caller never chose.
        selected = (image.get_selected_layers(), image.get_selected_channels(),
                    image.get_selected_paths())
        try:
            self._check_ok(image.insert_layer(tl, None, 0), "Inserting the text layer")
        except Exception:
            # GIMP refused the layer, so it is in no image: free it and report
            # GIMP's error. Returning None would make the caller try
            # gimp-text-font, which would most likely fail for the same reason.
            try:
                tl.delete()
            except Exception:
                pass
            raise

        # The layer is now in the image, so a failure here must not return
        # None: the caller would fall back to gimp-text-font and insert a
        # second layer. Remove this one and raise instead. The text color is
        # the context foreground, which add_text set before this call.
        try:
            self._check_ok(tl.set_offsets(x, y), "Positioning the text layer")
        except Exception:
            # Best effort: the original error is the one to report.
            try:
                image.remove_layer(tl)
                self._reselect_items(image, *selected)
            except Exception:
                pass
            raise
        return tl

    def _create_text_layer_pdb(self, image, text, font_obj, size, x, y):
        """Create a text layer via the gimp-text-font PDB procedure."""
        proc = Gimp.get_pdb().lookup_procedure("gimp-text-font")
        if proc is None:
            return
        cfg = proc.create_config()
        cfg.set_property("image",     image)
        cfg.set_property("drawable",  None)
        cfg.set_property("x",         float(x))
        cfg.set_property("y",         float(y))
        cfg.set_property("text",      text)
        cfg.set_property("border",    0)
        cfg.set_property("antialias", True)
        cfg.set_property("size",      float(size))
        cfg.set_property("font",      font_obj)
        self._run_pdb(proc, cfg)

    def _find_new_layer(self, image, before_ids):
        """Return the first layer whose id is not in before_ids."""
        for lyr in image.get_layers():
            if lyr.get_id() not in before_ids:
                return lyr
        return None

    def _add_text(self, params):
        """Add a text layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            text_str    = params.get("text", "")
            x           = int(params.get("x", 0))
            y           = int(params.get("y", 0))
            font        = params.get("font")
            if font is None:
                font = "Sans-serif"
            size        = self._number(params.get("size", 24), "size")
            if not 0 < size <= 8192:
                raise ValueError(f"size must be greater than 0 and at most 8192, "
                                 f"got {params.get('size')!r}")
            color_str   = params.get("color", "black")

            image      = self._get_image(image_index)
            font_obj, substituted = self._resolve_font(font)
            if font_obj is None:
                return {
                    "status": "error",
                    "error":  f"add_text: no font found for {font!r}",
                }

            before_ids = {lyr.get_id() for lyr in image.get_layers()}
            text_layer = None

            # Parse the color before the undo group opens: starting a group
            # clears GIMP's redo history, even if nothing is painted.
            fg = self._color(color_str)
            image.undo_group_start()
            Gimp.context_push()
            try:
                Gimp.context_set_foreground(fg)
                text_layer = self._create_text_layer_native(
                    image, text_str, font_obj, size, x, y)
                if text_layer is None:
                    self._create_text_layer_pdb(
                        image, text_str, font_obj, size, x, y)
            finally:
                Gimp.context_pop()
                image.undo_group_end()
            Gimp.displays_flush()

            if text_layer is None:
                text_layer = self._find_new_layer(image, before_ids)
            if text_layer is None:
                # Issue #15: return an explicit error instead of a placeholder
                # success so clients never chain ops on a fake handle.
                return {
                    "status": "error",
                    "error":  "add_text: no text layer was created (no PDB procedure succeeded)",
                }

            results = {
                "layer_name":  text_layer.get_name(),
                "layer_id":    text_layer.get_id(),
                "text_width":  text_layer.get_width(),
                "text_height": text_layer.get_height(),
                "position":    [x, y],
            }
            results.update(self._font_result_fields(font, font_obj, substituted))
            return {"status": "success", "results": results}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _edit_text(self, params):
        """Edit an existing text layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", "")
            new_text    = params.get("text", None)
            new_font    = params.get("font", None)
            # A blank font leaves the font unchanged, as if it were omitted:
            # clients often send "" for optional arguments.
            if isinstance(new_font, str) and not new_font.strip():
                new_font = None
            new_size    = params.get("size", None)
            # A blank color, like a blank font, leaves it unchanged.
            new_color   = params.get("color", None)
            if new_color == "":
                new_color = None
            # Parse the color before any edit, so a bad color can't leave the
            # text, font or size changed.
            color_obj = self._color(new_color) if new_color is not None else None
            if new_size is not None:
                new_size = float(new_size)
                if not 0 < new_size <= 8192:
                    raise ValueError(f"size must be greater than 0 and at most 8192, got {new_size}")
            image    = self._get_image(image_index)
            layer    = self._resolve_layer(image, layer_name, None)
            # Checked before the undo group: GIMP's own refusal ("could not
            # convert ... to type 'GimpTextLayer'") came after it, so the image
            # was marked changed.
            if not layer.is_text_layer():
                raise ValueError(f"'{layer.get_name()}' is not a text layer")
            if new_text is None and new_font is None and new_size is None and color_obj is None:
                return {"status": "success",
                        "results": {"status": "success", "layer_name": layer.get_name()}}
            # gimp-text-layer-set-font takes a Gimp.Font, not a name. Resolve it
            # before any edit. _resolve_font falls back to an alias or a default
            # font, so this only fails if GIMP has no fonts at all.
            font_obj = None
            substituted = False
            if new_font is not None:
                font_obj, substituted = self._resolve_font(new_font)
                if font_obj is None:
                    return {"status": "error",
                            "error": f"edit_text: no font found for {new_font!r}"}
            image.undo_group_start()
            try:
                if new_text is not None:
                    proc = self._lookup_pdb("gimp-text-layer-set-text")
                    cfg = proc.create_config()
                    cfg.set_property("layer", layer)
                    cfg.set_property("text",  new_text)
                    self._run_pdb(proc, cfg)
                if new_font is not None:
                    proc = self._lookup_pdb("gimp-text-layer-set-font")
                    cfg = proc.create_config()
                    cfg.set_property("layer", layer)
                    cfg.set_property("font",  font_obj)
                    self._run_pdb(proc, cfg)
                if new_size is not None:
                    proc = self._lookup_pdb("gimp-text-layer-set-font-size")
                    cfg = proc.create_config()
                    cfg.set_property("layer",     layer)
                    cfg.set_property("font-size", new_size)
                    cfg.set_property("unit",      Gimp.Unit.pixel())
                    self._run_pdb(proc, cfg)
                if color_obj is not None:
                    proc = self._lookup_pdb("gimp-text-layer-set-color")
                    cfg = proc.create_config()
                    cfg.set_property("layer", layer)
                    cfg.set_property("color", color_obj)
                    self._run_pdb(proc, cfg)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            # New text renames a layer that still has GIMP's automatic name
            # (its text); report the name the layer has now.
            results = {"status": "success", "layer_name": layer.get_name()}
            if font_obj is not None:
                results.update(self._font_result_fields(new_font, font_obj, substituted))
            return {"status": "success", "results": results}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # gegl:warp's "size" (the brush diameter) is 1-10000; GLib ignores a value
    # outside that and keeps the default of 40.
    WARP_MIN_RADIUS = 0.5
    WARP_MAX_RADIUS = 5000

    def _warp_region(self, params):
        """Warp / liquify a region of pixels to deform facial features.

        Does what GIMP's Warp Transform tool does in "Move pixels" mode: each
        vector is a gegl:warp stroke from (x, y) to (x + dx, y + dy), which builds
        a displacement map, and gegl:map-relative moves the layer's pixels by it.
        (gegl:warp's output is that map, not an image.) Pixels pulled in from
        beyond the layer's edge repeat the edge. An active selection limits the
        change, as it does for other filters.

        params:
          image_index  — which image
          layer_name   — optional layer
          vectors      — list of warp vectors: [{x, y, dx, dy, radius, amount}]
                         x/y: image coords of warp center
                         dx/dy: push direction in pixels (positive y = down)
                         radius: influence radius in pixels (default 40)
                         amount: deform strength 0-1 (default 0.3); at 1 the
                                 center moves about the full dx/dy
        """
        try:
            from gi.repository import Gegl
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            vectors     = params.get("vectors", None)
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            if not isinstance(vectors, list) or not vectors:
                raise ValueError("vectors must be a non-empty list of {x, y, dx, dy, ...}")

            _ok, off_x, off_y = drawable.get_offsets()
            width, height = drawable.get_width(), drawable.get_height()
            strokes = []
            for i, v in enumerate(vectors):
                if not isinstance(v, dict):
                    raise ValueError(f"vector {i} must be an object with x, y, dx, dy")
                missing = [k for k in ("x", "y", "dx", "dy") if v.get(k) is None]
                if missing:
                    raise ValueError(f"vector {i} is missing {', '.join(missing)}")
                try:
                    x, y, dx, dy = (float(v[k]) for k in ("x", "y", "dx", "dy"))
                    radius = float(v["radius"] if v.get("radius") is not None else 40)
                    amount = float(v["amount"] if v.get("amount") is not None else 0.3)
                except (TypeError, ValueError):
                    raise ValueError(f"vector {i}: x, y, dx, dy, radius and amount "
                                     f"must be numbers") from None
                if not all(math.isfinite(n) for n in (x, y, dx, dy, radius, amount)):
                    raise ValueError(f"vector {i}: values must be finite numbers")
                if dx == 0 and dy == 0:
                    raise ValueError(f"vector {i}: dx and dy are both 0, nothing to push")
                if not self.WARP_MIN_RADIUS <= radius <= self.WARP_MAX_RADIUS:
                    raise ValueError(f"vector {i}: radius must be "
                                     f"{self.WARP_MIN_RADIUS:g}-{self.WARP_MAX_RADIUS}, "
                                     f"got {radius:g}")
                # gegl:warp stamps the brush all along the stroke, so its time
                # grows with the length (dx=1e9 takes seconds, holding the
                # command lock). A longer push can't do more than this one.
                max_push = math.hypot(width, height) + radius
                if math.hypot(dx, dy) > max_push:
                    raise ValueError(f"vector {i}: the push ({dx:g}, {dy:g}) is longer than "
                                     f"the layer's diagonal plus the radius ({max_push:.0f})")
                if not 0 < amount <= 1:
                    raise ValueError(f"vector {i}: amount must be above 0 and at most 1, "
                                     f"got {amount:g}")
                # Layer coordinates: the buffers start at the layer's corner.
                lx, ly = x - off_x, y - off_y
                if (max(lx, lx + dx) + radius <= 0 or min(lx, lx + dx) - radius >= width
                        or max(ly, ly + dy) + radius <= 0
                        or min(ly, ly + dy) - radius >= height):
                    raise ValueError(
                        f"vector {i} at ({x:g}, {y:g}) doesn't reach layer "
                        f"'{drawable.get_name()}' ({width}x{height} at {off_x}, {off_y})"
                    )
                strokes.append((lx, ly, dx, dy, radius, amount))

            Gegl.init(None)
            graph = Gegl.Node()
            src = graph.create_child("gegl:buffer-source")
            src.set_property("buffer", drawable.get_buffer())
            # The displacement map starts at zero; each stroke adds to it.
            coords = graph.create_child("gegl:buffer-source")
            coords.set_property("buffer", Gegl.Buffer.new("YA float", 0, 0, width, height))
            last = coords
            for lx, ly, dx, dy, radius, amount in strokes:
                path = Gegl.Path()
                path.parse_string(f"M {lx!r} {ly!r} L {lx + dx!r} {ly + dy!r}")
                warp = graph.create_child("gegl:warp")
                warp.set_property("behavior", 0)  # GEGL_WARP_BEHAVIOR_MOVE
                warp.set_property("strength", amount * 100.0)
                warp.set_property("size",     radius * 2.0)
                warp.set_property("hardness", 0.5)
                warp.set_property("stroke",   path)
                if warp.get_property("stroke") is None:
                    raise RuntimeError("gegl:warp did not take the stroke path")
                last.link(warp)
                last = warp
            move = graph.create_child("gegl:map-relative")
            move.set_property("abyss-policy", Gegl.AbyssPolicy.CLAMP)
            src.link(move)
            last.connect_to("output", move, "aux")
            shadow = drawable.get_shadow_buffer()
            try:
                out = graph.create_child("gegl:write-buffer")
                out.set_property("buffer", shadow)
                move.link(out)
                out.process()
                shadow.flush()
                # One undo step; the selection, if any, masks the change.
                self._check_ok(drawable.merge_shadow(True), "Applying the warp")
            finally:
                # GIMP keeps a drawable's shadow buffer until the plug-in's
                # procedure ends, which for this server is when it stops: free
                # it, also when the warp failed, so each warp doesn't keep a
                # layer-sized buffer alive.
                drawable.free_shadow()
            drawable.update(0, 0, width, height)

            Gimp.displays_flush()
            return {"status": "success",
                    "results": {"warped_vectors": len(strokes),
                                "layer": drawable.get_name()}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _list_fonts(self, params):
        """List available fonts."""
        try:
            filt  = params.get("filter", None) or ""
            limit = int(params.get("limit", 100))
            raw = Gimp.fonts_get_list(filt)
            # GIMP 3.2 returns (n, [Gimp.Font, ...]) or just [Gimp.Font, ...]
            if isinstance(raw, tuple):
                font_objs = list(raw[1]) if len(raw) > 1 else []
            else:
                font_objs = list(raw)
            names = []
            for f in font_objs[:limit]:
                if hasattr(f, "get_name"):
                    names.append(f.get_name())
                elif hasattr(f, "name"):
                    names.append(f.name)
                else:
                    names.append(str(f))
            return {"status": "success", "results": {"fonts": names, "count": len(names)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 8 — Filters & Effects
    # =========================================================================

    def _apply_drop_shadow(self, params):
        """Apply drop shadow via manual layer compositing (GIMP 3.2 compatible).

        gegl:drop-shadow and plug-in-drop-shadow are not reliably available in
        GIMP 3.2, so we build the shadow manually:
          1. Duplicate source layer → shadow_layer
          2. Fill it with shadow color (alpha-locked so shape is preserved)
          3. Set opacity and offset
          4. Gaussian-blur (plug-in-gauss, GEGL gaussian-blur fallback)
        """
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            offset_x    = int(params.get("offset_x", 5))
            offset_y    = int(params.get("offset_y", 5))
            blur_radius = float(params.get("blur_radius", 10))
            color_str   = params.get("color", "black")
            opacity     = float(params.get("opacity", 60))
            # Check the arguments before adding the shadow layer, so a bad
            # value can't leave a stray layer in the image.
            # 1500 is gegl:gaussian-blur's maximum. Checking it here also
            # avoids padding the layer for a radius the blur then refuses.
            if not math.isfinite(blur_radius) or not 0 <= blur_radius <= 1500:
                raise ValueError(f"blur_radius must be between 0 and 1500, got {params.get('blur_radius')!r}")
            if not math.isfinite(opacity) or not 0 <= opacity <= 100:
                raise ValueError(f"opacity must be between 0 and 100, got {params.get('opacity')!r}")
            # The fill stays opaque (painting translucent over the alpha-locked
            # copy would mix in the source's colors), so the color's alpha
            # scales the shadow layer's opacity instead (#145).
            shadow_hex, shadow_alpha = split_alpha(color_str)
            shadow_color = self._color(shadow_hex)
            opacity *= shadow_alpha
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            if drawable.is_group():
                # Duplicating a group gives a group, whose pixels can't be filled.
                raise ValueError(f"{drawable.get_name()!r} is a layer group; use a layer "
                                 f"inside it, or merge the group first")
            image.undo_group_start()
            try:

                # 1. Duplicate source layer to use as shadow base
                # Directly below the source, in the source's group: the
                # position is an index within that group.
                parent  = drawable.get_parent()
                src_pos = image.get_item_position(drawable)
                # Inserting the shadow selects it, and removing it on failure
                # selects another layer. Select these again either way, so a
                # later call without layer_name edits the source, not the
                # shadow.
                selected = (image.get_selected_layers(), image.get_selected_channels(),
                            image.get_selected_paths())
                shadow_layer = drawable.copy()
                try:
                    self._check_ok(image.insert_layer(shadow_layer, parent, src_pos + 1),
                                   "Inserting the shadow layer")
                except Exception:
                    # Never in the image, so free it here (after _check_ok has
                    # read GIMP's error: delete() is a PDB call too).
                    shadow_layer.delete()
                    raise
                # The fill and the blur only touch the selected pixels, which
                # would leave the rest of the shadow as an unblurred copy of
                # the source (#156). Build it with no selection, then put the
                # caller's back (combine_masks() copies the mask exactly;
                # select_item() would apply the context's feather).
                try:
                    saved_sel = None
                    try:
                        if not Gimp.Selection.is_empty(image):
                            saved_sel = self._check_item(image.get_selection().copy(),
                                                         "Copying the selection")
                            self._check_ok(Gimp.Selection.none(image), "Clearing the selection")
                        self._build_drop_shadow(image, shadow_layer, shadow_color,
                                                offset_x, offset_y, blur_radius, opacity)
                    finally:
                        if saved_sel is not None:
                            try:
                                self._check_ok(image.get_selection().combine_masks(
                                    saved_sel, Gimp.ChannelOps.REPLACE, 0, 0),
                                    "Restoring the selection")
                            finally:
                                saved_sel.delete()
                except Exception:
                    # A step GIMP refuses (e.g. a radius outside the blur's
                    # range, or a selection that can't be copied or cleared)
                    # must not leave a half-made shadow layer behind.
                    if shadow_layer.is_valid():
                        image.remove_layer(shadow_layer)
                        # Best effort: the original error is the one to report.
                        try:
                            self._reselect_items(image, *selected)
                        except Exception:
                            pass
                    raise
                self._reselect_items(image, *selected)
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _build_drop_shadow(self, image, shadow_layer, shadow_color,
                           offset_x, offset_y, blur_radius, opacity):
        """Turn an inserted copy of the source layer into its drop shadow."""
        # The copy keeps the source's locks, which would block the fill, the
        # offset and the padding below. The source keeps its own.
        shadow_layer.set_lock_content(False)
        shadow_layer.set_lock_position(False)

        # 2. Fill shadow layer with shadow color, preserving alpha shape.
        # The pushed context keeps the user's foreground color unchanged.
        self._push_paint_context()
        shadow_layer.set_lock_alpha(True)
        try:
            Gimp.context_set_foreground(shadow_color)
            self._check_ok(Gimp.Drawable.edit_fill(shadow_layer, Gimp.FillType.FOREGROUND),
                           "Filling the shadow layer")
        finally:
            shadow_layer.set_lock_alpha(False)
            Gimp.context_pop()

        # 3. Set opacity and offset
        shadow_layer.set_opacity(opacity)
        offs = shadow_layer.get_offsets()
        self._check_ok(shadow_layer.set_offsets(offs.offset_x + offset_x, offs.offset_y + offset_y),
                       "Moving the shadow layer")

        # 4. Blur the shadow layer. plug-in-gauss is missing from some
        # GIMP 3.2 builds, so fall back to a GEGL gaussian blur.
        if blur_radius > 0:
            # An enabled mask copied from the source would be black in the
            # padding below and hide the blur there, so make it part of the
            # shadow's alpha first. A disabled mask doesn't show and can stay.
            if shadow_layer.get_mask() is not None and shadow_layer.get_apply_mask():
                self._check_ok(shadow_layer.remove_mask(Gimp.MaskApplyMode.APPLY),
                               "Applying the shadow layer's mask")
            if not shadow_layer.has_alpha():
                shadow_layer.add_alpha()
            # Pad the layer first: a blur can't spread past the layer's
            # edges, so a shadow that fills its layer gets a hard edge.
            # 3 radii hold almost all of the blur. Each side is padded only up
            # to the canvas edge, since the soft edge isn't visible past it,
            # and a big radius would otherwise make a huge layer.
            pad = math.ceil(blur_radius * 3) + 1
            offs = shadow_layer.get_offsets()
            x, y = offs.offset_x, offs.offset_y
            width, height = shadow_layer.get_width(), shadow_layer.get_height()
            left = min(pad, max(0, x))
            right = min(pad, max(0, image.get_width() - (x + width)))
            top = min(pad, max(0, y))
            bottom = min(pad, max(0, image.get_height() - (y + height)))
            # Stay within GIMP's maximum layer size.
            left = min(left, max(0, Gimp.MAX_IMAGE_SIZE - width))
            right = min(right, max(0, Gimp.MAX_IMAGE_SIZE - width - left))
            top = min(top, max(0, Gimp.MAX_IMAGE_SIZE - height))
            bottom = min(bottom, max(0, Gimp.MAX_IMAGE_SIZE - height - top))
            if left or right or top or bottom:
                # Gimp.Layer.resize explicitly: a copied text layer's own
                # resize() is the 2-argument text-box resize.
                self._check_ok(Gimp.Layer.resize(shadow_layer, width + left + right,
                                                 height + top + bottom, left, top),
                               "Padding the shadow layer")
            size = max(3, int(blur_radius * 2) | 1)  # must be odd, ≥ 3
            blur_proc = Gimp.get_pdb().lookup_procedure("plug-in-gauss")
            if blur_proc:
                cfg = blur_proc.create_config()
                cfg.set_property("image",      image)
                cfg.set_property("drawable",   shadow_layer)
                cfg.set_property("horizontal", size)
                cfg.set_property("vertical",   size)
                cfg.set_property("method",     0)
                self._run_pdb(blur_proc, cfg)
            else:
                # The GEGL filter takes the radius directly, the way
                # blur and apply_gaussian_blur pass it. Outside the layer
                # counts as transparent: the default ("clamp") repeats the
                # edge pixels, which keeps an unpadded edge hard.
                self._apply_gegl_filter(image, shadow_layer, "gegl:gaussian-blur", {
                    "std-dev-x": blur_radius,
                    "std-dev-y": blur_radius,
                    "abyss-policy": "none",
                })

        shadow_layer.set_name("Drop Shadow")

    def _apply_gaussian_blur(self, params):
        """Apply Gaussian blur."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            radius      = self._gegl_number("gegl:gaussian-blur", "std-dev-x",
                                            params.get("radius", 5.0), "radius")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:gaussian-blur", {
                    "std-dev-x": radius,
                    "std-dev-y": radius,
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _apply_pixelate(self, params):
        """Apply pixelate effect."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            block_size  = self._whole(params.get("block_size", 10), "block_size")
            self._gegl_number("gegl:pixelize", "size-x", block_size, "block_size")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:pixelize", {
                    "size-x": block_size,
                    "size-y": block_size,
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _apply_emboss(self, params):
        """Apply emboss effect."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            azimuth     = self._gegl_number("gegl:emboss", "azimuth",
                                            params.get("azimuth", 315), "azimuth")
            elevation   = self._gegl_number("gegl:emboss", "elevation",
                                            params.get("elevation", 45), "elevation")
            # A whole number for GEGL; round() raised for NaN ("cannot convert
            # float NaN to integer").
            depth       = round(self._gegl_number("gegl:emboss", "depth",
                                                  params.get("depth", 2), "depth"))
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:emboss", {
                    "azimuth":   azimuth,
                    "elevation": elevation,
                    "depth":     depth,
                    "type":      "emboss",
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _apply_vignette(self, params):
        """Apply vignette effect."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            softness    = self._gegl_number("gegl:vignette", "softness",
                                            params.get("softness", 0.8), "softness")
            shape       = str(params.get("shape", "circle")).lower()
            if shape not in VIGNETTE_SHAPES:
                return {"status": "error", "error": f"shape must be one of {', '.join(VIGNETTE_SHAPES)}"}
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:vignette", {
                    "softness": softness,
                    "shape":    shape,
                    "radius":   1.0,
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _apply_noise(self, params):
        """Add noise to a layer."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            amount      = self._gegl_number("gegl:noise-hsv", "value-distance",
                                            params.get("amount", 0.2), "amount")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            self._check_writable(drawable)
            image.undo_group_start()
            try:
                self._apply_gegl_filter(image, drawable, "gegl:noise-hsv", {
                    "value-distance":      amount,
                    "saturation-distance": 0.0,
                    "hue-distance":        0.0,
                })
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success"}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 9 — Export Pipelines
    # =========================================================================

    def _export_icon_sizes(self, params):
        """Export icon size sets for Android or iOS."""
        try:
            output_dir   = params.get("output_dir", "")
            platform_str = self._option("platform", params.get("platform", "android"),
                                        {"android": "android", "ios": "ios"})
            src_index    = self._index(params.get("source_image_index", 0), "source_image_index")
            fmt          = params.get("format", "png")
            self._check_export_args(fmt, 95)

            ANDROID_SIZES = [
                (48,  "mdpi"), (72, "hdpi"), (96, "xhdpi"),
                (144, "xxhdpi"), (192, "xxxhdpi"), (512, "playstore"),
            ]
            IOS_SIZES = [
                (20, 1), (20, 2), (20, 3),
                (29, 1), (29, 2), (29, 3),
                (40, 2), (40, 3),
                (60, 2), (60, 3),
                (76, 1), (76, 2),
                (83.5, 2),
                (1024, 1),
            ]

            source_image = self._get_image(src_index)
            if platform_str == "android":
                icons = [(px, f"icon_{density}_{px}.{fmt}") for px, density in ANDROID_SIZES]
            else:
                icons = [(int(pt * scale), f"icon_{pt}@{scale}x.{fmt}") for pt, scale in IOS_SIZES]

            # Use the same absolute paths for checks and Gio, even when PWD is a symlink.
            absolute_dir = os.path.abspath(output_dir) if output_dir else output_dir
            destinations = [(px, os.path.join(absolute_dir, name)) for px, name in icons]
            source_file = source_image.get_file()
            source_path = source_file.get_path() if source_file else None
            if source_path:
                source = os.path.normcase(os.path.realpath(source_path))
                for _, path in destinations:
                    if (os.path.normcase(os.path.realpath(path)) == source
                            or self._previous_export_path(path, {source_path: source_path})):
                        raise ValueError(f"Icon {path!r} would overwrite the source image. Choose another output directory.")

            os.makedirs(absolute_dir, exist_ok=True)
            exported = []
            for px, out_path in destinations:
                dup = source_image.duplicate()
                try:
                    src_w = dup.get_width()
                    src_h = dup.get_height()
                    aspect = src_w / src_h
                    if aspect >= 1.0:
                        new_w = px
                        new_h = max(1, int(px / aspect))
                    else:
                        new_h = px
                        new_w = max(1, int(px * aspect))
                    self._check_ok(dup.scale(new_w, new_h), "Scaling the icon copy")
                    self._export_to_path(dup, out_path, fmt, 95, True)
                    reported_path = os.path.normpath(os.path.join(output_dir, os.path.basename(out_path)))
                    exported.append({"size": px, "file_path": reported_path})
                finally:
                    dup.delete()

            return {"status": "success", "results": {"exported": exported, "count": len(exported), "platform": platform_str}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _export_web_optimized(self, params):
        """Export as both JPEG and PNG, return comparison."""
        try:
            output_dir    = params.get("output_dir", "")
            jpeg_quality  = int(params.get("jpeg_quality", 85))
            image_index   = self._index(params.get("image_index", 0), "image_index")
            max_width     = params.get("max_width", None)
            max_height    = params.get("max_height", None)
            self._check_export_args("jpeg", jpeg_quality)
            image = self._get_image(image_index)
            os.makedirs(output_dir, exist_ok=True)

            dup = image.duplicate()
            try:
                if max_width or max_height:
                    src_w = dup.get_width()
                    src_h = dup.get_height()
                    mw = int(max_width  or src_w)
                    mh = int(max_height or src_h)
                    aspect = src_w / src_h
                    if src_w / mw > src_h / mh:
                        new_w, new_h = mw, max(1, int(mw / aspect))
                    else:
                        new_h, new_w = mh, max(1, int(mh * aspect))
                    self._check_ok(dup.scale(new_w, new_h), "Scaling the export copy")

                # Name the files after the source image: the duplicate has no
                # file, which sent every export to image.jpg / image.png.
                gio_file = image.get_file()
                source_path = gio_file.get_path() if gio_file else None
                raw_name = gio_file.get_basename().rsplit(".", 1)[0] if gio_file else f"image_{image_index}"
                if source_path:
                    # Never overwrite the source file itself (e.g. photo.png
                    # exported back into its own folder), also when the folder
                    # is reached through a symlink.
                    def is_source(path):
                        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(source_path)):
                            return True
                        try:
                            return os.path.exists(path) and os.path.samefile(path, source_path)
                        except OSError:
                            return False
                    while any(is_source(os.path.join(output_dir, f"{raw_name}.{ext}"))
                              for ext in ("jpg", "png")):
                        raw_name += "_web"
                jpeg_path = os.path.join(output_dir, f"{raw_name}.jpg")
                png_path  = os.path.join(output_dir, f"{raw_name}.png")
                jpeg_size = self._export_to_path(dup, jpeg_path, "jpeg", jpeg_quality, True)
                png_size  = self._export_to_path(dup, png_path,  "png",  95,           True)
            finally:
                dup.delete()

            recommendation = "jpeg" if jpeg_size < png_size else "png"
            return {
                "status": "success",
                "results": {
                    "jpeg_path": jpeg_path, "jpeg_size": jpeg_size,
                    "png_path":  png_path,  "png_size":  png_size,
                    "recommendation": recommendation,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _batch_resize(self, params):
        """Resize all open images.

        Every target size is worked out and checked before any image is
        scaled, so bad input or a size GIMP can't make leaves all images as
        they were. An image already at its target size isn't touched (scaling
        it would still mark it as changed).
        """
        try:
            def number(name, integer):
                value = params.get(name)
                if value is None:
                    return None
                if isinstance(value, bool):
                    raise ValueError(f"{name} must be a number, got {value!r}")
                try:
                    num = float(value)
                except (TypeError, ValueError):
                    raise ValueError(f"{name} must be a number, got {value!r}") from None
                if not math.isfinite(num) or num <= 0:
                    raise ValueError(f"{name} must be above 0, got {value!r}")
                if integer:
                    if num != int(num):
                        raise ValueError(f"{name} must be a whole number of pixels, "
                                         f"got {value!r}")
                    return int(num)
                return num

            width           = number("width", True)
            height          = number("height", True)
            scale_factor    = number("scale_factor", False)
            maintain_aspect = bool(params.get("maintain_aspect", True))
            if width is None and height is None and scale_factor is None:
                # Without this every image was "resized" to its own size and
                # the tool reported success.
                raise ValueError("batch_resize needs width, height or scale_factor")
            images = Gimp.get_images()
            if not images:
                raise ValueError("no images are open")

            plan = []
            for img in images:
                src_w = img.get_width()
                src_h = img.get_height()
                if scale_factor is not None:
                    new_w = max(1, int(src_w * scale_factor))
                    new_h = max(1, int(src_h * scale_factor))
                else:
                    tw = width  or src_w
                    th = height or src_h
                    if maintain_aspect:
                        if width and not height:
                            new_w = tw
                            new_h = max(1, int(src_h * tw / src_w))
                        elif height and not width:
                            new_h = th
                            new_w = max(1, int(src_w * th / src_h))
                        else:
                            aspect = src_w / src_h
                            if tw / th > aspect:
                                new_h = th
                                new_w = max(1, int(th * aspect))
                            else:
                                new_w = tw
                                new_h = max(1, int(tw / aspect))
                    else:
                        new_w, new_h = tw, th
                if new_w > Gimp.MAX_IMAGE_SIZE or new_h > Gimp.MAX_IMAGE_SIZE:
                    raise ValueError(
                        f"image {img.get_id()} would be {new_w}x{new_h}, above GIMP's "
                        f"limit of {Gimp.MAX_IMAGE_SIZE}; no image was resized"
                    )
                plan.append((img, src_w, src_h, new_w, new_h))

            results = []
            for img, src_w, src_h, new_w, new_h in plan:
                scaled = (new_w, new_h) != (src_w, src_h)
                if scaled and not img.scale(new_w, new_h):
                    done = [r["image_id"] for r in results if r["scaled"]]
                    raise RuntimeError(
                        f"Scaling image {img.get_id()} failed: "
                        f"{Gimp.get_pdb().get_last_error()}; "
                        + (f"images {done} were already resized" if done
                           else "no image was resized")
                    )
                results.append({"image_id": img.get_id(), "old_width": src_w,
                                "old_height": src_h, "new_width": new_w,
                                "new_height": new_h, "scaled": scaled})
            Gimp.displays_flush()
            return {"status": "success", "results": {"results": results, "count": len(results)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _render_frame(self, src, width, height, keep_position, dest_image, what):
        """Render a drawable as GIMP shows it into a new layer of dest_image.

        Used for sprite sheet frames. The source is copied into a scratch image
        of the frame's size, and the copy's visible result becomes the frame
        (Gimp.Layer.new_from_visible). GIMP's own rendering then applies the
        mask, live filters and group children, and the scratch canvas crops
        the frame to its cell, so effects can't spill into the padding.

        new_from_drawable() also copies settings that only control how a layer
        is composited, and some would change or hide the frame. Checked against
        every setter Gimp.Layer has in GIMP 3.2, the copy is made visible, 100%
        opacity, NORMAL mode, AUTO composite mode, blend and composite spaces,
        with no locks. Masks shown for editing are hidden on the copy and on
        every layer inside it. Whether the mask is applied is kept, as GIMP
        shows it. Settings that don't affect pixels (name, color tag, tattoo,
        expanded, edit mask) are left alone.

        With keep_position the copy keeps its offsets (its place on its own
        canvas); otherwise its top-left corner goes to the frame's origin.
        Returns the new layer, not yet inserted into dest_image.
        """
        scratch = Gimp.Image.new(width, height, Gimp.ImageBaseType.RGB)
        try:
            scratch.undo_disable()
            layer = self._check_item(Gimp.Layer.new_from_drawable(src, scratch),
                                     f"Copying {what}")
            self._check_ok(scratch.insert_layer(layer, None, 0), f"Adding {what}")
            # Unlock first: a locked visibility makes set_visible() a silent
            # no-op, and the other locks would block the move and alpha below.
            # A group can't move while a child is locked, so go through the
            # whole copied tree. Only the copy changes; the source keeps its
            # locks and mask settings.
            items = [layer]
            for item in items:
                items.extend(item.get_children() if isinstance(item, Gimp.GroupLayer) else [])
                for unlock in (item.set_lock_visibility, item.set_lock_position,
                               item.set_lock_content, item.set_lock_alpha):
                    self._check_ok(unlock(False), f"Unlocking {what}")
                # A mask shown for editing (Alt-click), on the frame or a layer
                # in it, would render as the mask itself.
                if item.get_mask():
                    self._check_ok(item.set_show_mask(False), f"Hiding the mask of {what}")
            if not keep_position:
                self._check_ok(layer.set_offsets(0, 0), f"Placing {what}")
            if not layer.has_alpha():
                # Without alpha the scratch image would render opaque.
                self._check_ok(layer.add_alpha(), f"Adding alpha to {what}")
            self._check_ok(layer.set_visible(True), f"Showing {what}")
            self._check_ok(layer.set_opacity(100.0), f"Setting the opacity of {what}")
            self._check_ok(layer.set_mode(Gimp.LayerMode.NORMAL), f"Setting the mode of {what}")
            # set_mode() keeps the composite mode when the mode was already
            # NORMAL; CLIP_TO_BACKDROP would hide the frame on the empty canvas.
            self._check_ok(layer.set_composite_mode(Gimp.LayerCompositeMode.AUTO),
                           f"Setting the composite mode of {what}")
            self._check_ok(layer.set_blend_space(Gimp.LayerColorSpace.AUTO),
                           f"Setting the blend space of {what}")
            self._check_ok(layer.set_composite_space(Gimp.LayerColorSpace.AUTO),
                           f"Setting the composite space of {what}")
            return self._check_item(Gimp.Layer.new_from_visible(scratch, dest_image, what),
                                    f"Rendering {what}")
        finally:
            scratch.delete()

    def _export_sprite_sheet(self, params):
        """Combine frames into a sprite sheet."""
        try:
            output_path = params.get("output_path", "")
            columns     = params.get("columns", None)
            padding     = int(params.get("padding", 0))
            source      = self._option("source", params.get("source", "layers"),
                                       {"layers": "layers", "images": "images"})
            image_index = self._index(params.get("image_index", 0), "image_index")
            import math

            if source == "images":
                frames = Gimp.get_images()
            else:
                src_image = self._get_image(image_index)
                frames = src_image.get_layers()

            if not frames:
                return {"status": "error", "error": "No frames found"}

            # Use first frame dimensions as the cell size
            frame_w = frames[0].get_width()
            frame_h = frames[0].get_height()
            n = len(frames)
            cols = int(columns) if columns else max(1, math.ceil(math.sqrt(n)))
            rows = math.ceil(n / cols)

            sheet_w = cols * frame_w + (cols - 1) * padding
            sheet_h = rows * frame_h + (rows - 1) * padding

            # ImageBaseType has no RGBA; alpha comes from the RGBA_IMAGE layer below.
            sheet = Gimp.Image.new(sheet_w, sheet_h, Gimp.ImageBaseType.RGB)
            try:
                # A scratch image: don't keep undo history for its edits.
                sheet.undo_disable()
                bg_layer = Gimp.Layer.new(sheet, "Background", sheet_w, sheet_h, Gimp.ImageType.RGBA_IMAGE, 100, Gimp.LayerMode.NORMAL)
                self._check_ok(sheet.insert_layer(bg_layer, None, 0),
                               "Adding the sprite sheet background")
                # TRANSPARENT fill doesn't use the context background color.
                self._check_ok(Gimp.Drawable.edit_fill(bg_layer, Gimp.FillType.TRANSPARENT),
                               "Clearing the sprite sheet")

                # Render each frame into a layer of the sheet. Unlike copy/paste,
                # this leaves the user's selection and clipboard alone.
                for i, frame in enumerate(frames):
                    col = i % cols
                    row = i // cols
                    dest_x = col * (frame_w + padding)
                    dest_y = row * (frame_h + padding)
                    if source == "images":
                        src_layers = frame.get_layers()
                        if not src_layers:
                            continue
                        # Keep the layer where it sits in its image.
                        src_drawable, keep_position = src_layers[0], True
                    else:
                        src_drawable, keep_position = frame, False
                    frame_layer = self._render_frame(src_drawable, frame_w, frame_h,
                                                     keep_position, sheet, f"frame {i}")
                    self._check_ok(sheet.insert_layer(frame_layer, None, 0), f"Adding frame {i}")
                    self._check_ok(frame_layer.set_offsets(dest_x, dest_y),
                                   f"Placing frame {i}")

                # flatten=False keeps the transparent background between frames;
                # the PNG export merges the visible layers.
                self._export_to_path(sheet, output_path, "png", 95, False)
            finally:
                sheet.delete()
            return {
                "status": "success",
                "results": {
                    "file_path":    output_path,
                    "columns":      cols,
                    "rows":         rows,
                    "frame_width":  frame_w,
                    "frame_height": frame_h,
                    "count":        n,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _export_social_media_kit(self, params):
        """Export for multiple social media platforms."""
        try:
            output_dir  = params.get("output_dir", "")
            platforms   = params.get("platforms", None)
            image_index = self._index(params.get("image_index", 0), "image_index")

            PLATFORM_SIZES = {
                "instagram_square":   (1080, 1080),
                "instagram_story":    (1080, 1920),
                "twitter_header":     (1500, 500),
                "facebook_cover":     (820,  312),
                "youtube_thumbnail":  (1280, 720),
            }

            if platforms:
                # Unknown names used to be skipped silently.
                target_platforms = [self._option("platform", name, {k: k for k in PLATFORM_SIZES})
                                    for name in platforms]
            else:
                target_platforms = list(PLATFORM_SIZES.keys())
            source_image = self._get_image(image_index)
            os.makedirs(output_dir, exist_ok=True)
            exported = []

            for platform_name in target_platforms:
                if platform_name not in PLATFORM_SIZES:
                    continue
                target_w, target_h = PLATFORM_SIZES[platform_name]
                dup = source_image.duplicate()
                try:
                    src_w = dup.get_width()
                    src_h = dup.get_height()
                    # Scale to cover target (crop to exact size)
                    scale = max(target_w / src_w, target_h / src_h)
                    scaled_w = max(1, int(src_w * scale))
                    scaled_h = max(1, int(src_h * scale))
                    self._check_ok(dup.scale(scaled_w, scaled_h), "Scaling the export copy")
                    # Crop to exact target
                    crop_x = (scaled_w - target_w) // 2
                    crop_y = (scaled_h - target_h) // 2
                    self._check_ok(dup.crop(target_w, target_h, crop_x, crop_y), "Cropping the export copy")
                    out_path = os.path.join(output_dir, f"{platform_name}.png")
                    self._export_to_path(dup, out_path, "png", 95, True)
                    exported.append({"platform": platform_name, "file_path": out_path, "width": target_w, "height": target_h})
                finally:
                    dup.delete()

            return {"status": "success", "results": {"exported": exported, "count": len(exported)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # =========================================================================
    # CATEGORY 10 — Utility
    # =========================================================================

    def _list_images(self, params):
        """List all open images."""
        try:
            images = Gimp.get_images()
            image_list = []
            base_type_map = {
                Gimp.ImageBaseType.RGB:     "RGB",
                Gimp.ImageBaseType.GRAY:    "Grayscale",
                Gimp.ImageBaseType.INDEXED: "Indexed",
            }
            for i, img in enumerate(images):
                try:
                    gio_file = img.get_file()
                    file_path = gio_file.get_path() if gio_file else "Untitled"
                    image_list.append({
                        "index":      i,
                        "image_id":   img.get_id(),
                        "name":       gio_file.get_basename() if gio_file else f"Untitled_{i}",
                        "width":      img.get_width(),
                        "height":     img.get_height(),
                        "color_mode": base_type_map.get(img.get_base_type(), "Unknown"),
                        "num_layers": len(img.get_layers()),
                        "file_path":  file_path,
                        "is_dirty":   img.is_dirty() if hasattr(img, "is_dirty") else None,
                    })
                except Exception as ex:
                    image_list.append({"index": i, "error": str(ex)})
            return {"status": "success", "results": {"images": image_list, "count": len(image_list)}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _set_active_image(self, params):
        """Raise a specific image to the front."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            image = self._get_image(image_index)
            image_id = image.get_id()
            # GIMP 3.2 has no Gimp.get_displays(), so only a window the plugin
            # opened (see _create_display) can be raised.
            display = self._displays.get(image_id)
            if display is not None and not display.is_valid():
                # Its window was closed by hand.
                del self._displays[image_id]
                display = None
            if display is None:
                return {"status": "error", "error": (
                    f"Image {image_id} has no window opened by the plugin (it was opened "
                    "in GIMP directly or by call_api code, its window was closed, or GIMP "
                    "runs without a display), so it can't be raised from here. Use GIMP's "
                    "Windows menu to switch to it."
                )}
            self._check_ok(display.present(), "Raising the image window")
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "image_id": image_id}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    # GIMP 3.x libgimp exposes only undo *grouping* (undo_group_start/end,
    # undo_freeze/thaw) — there is no scriptable API to step the undo history,
    # so undo/redo cannot be implemented. Report that clearly instead of
    # crashing with AttributeError: 'Image' object has no attribute 'undo'.
    _UNDO_UNSUPPORTED = (
        "GIMP 3.x does not expose a scriptable undo/redo. libgimp offers undo "
        "grouping only (undo_group_start/end); there is no API to step the undo "
        "history. Use Edit > Undo/Redo (Ctrl+Z / Ctrl+Y) in GIMP, or re-open the "
        "source file to revert."
    )

    def _undo(self, params):
        """Not supported: GIMP 3.x has no scriptable undo."""
        return {"status": "error", "error": self._UNDO_UNSUPPORTED}

    def _redo(self, params):
        """Not supported: GIMP 3.x has no scriptable redo."""
        return {"status": "error", "error": self._UNDO_UNSUPPORTED}

    def _convert_color_mode(self, params):
        """Convert image color mode."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            mode = self._option("mode", params.get("mode", "RGB"),
                                {m: m for m in ("RGB", "RGBA", "GRAY", "GRAYA", "INDEXED")})
            num_colors  = int(params.get("num_colors", 256))
            if mode == "INDEXED" and not 1 <= num_colors <= 256:
                return {"status": "error",
                        "error": f"num_colors must be between 1 and 256, got {num_colors}"}
            image = self._get_image(image_index)
            target = {
                "RGB": Gimp.ImageBaseType.RGB, "RGBA": Gimp.ImageBaseType.RGB,
                "GRAY": Gimp.ImageBaseType.GRAY, "GRAYA": Gimp.ImageBaseType.GRAY,
                "INDEXED": Gimp.ImageBaseType.INDEXED,
            }[mode]
            # GIMP refuses (returns False) to convert an image to the mode it
            # already has; that's a no-op here, not an error.
            convert = image.get_base_type() != target
            # Including the layers inside groups (a group itself always has alpha).
            no_alpha = [layer for layer in self._walk_layers(image.get_layers())
                        if mode in ("RGBA", "GRAYA") and not layer.has_alpha()]
            if convert and mode == "INDEXED" and any(
                    layer.is_group_layer() for layer in image.get_layers()):
                # gimp-image-convert-indexed refuses layer groups with a bare
                # "execution error" (GIMP's own menu command doesn't).
                return {"status": "error",
                        "error": "GIMP can't convert an image with layer groups to INDEXED "
                                 "from a script. Merge the groups or flatten the image first."}
            if (convert and mode == "INDEXED"
                    and image.get_precision() != Gimp.Precision.U8_NON_LINEAR):
                # Checked here: GIMP's refusal inside the undo group below would
                # leave the image marked as changed.
                return {"status": "error",
                        "error": f"INDEXED needs an 8-bit non-linear image; this one is "
                                 f"{self._precision_to_string(image.get_precision())}. "
                                 "Convert it first "
                                 f"(call_api: image.convert_precision("
                                 f"Gimp.Precision.U8_NON_LINEAR))."}
            for layer in no_alpha:
                # GIMP refuses alpha for locked pixels only inside the undo
                # group below, after converting, leaving the image changed.
                reason = self._pixel_lock(layer)
                if reason:
                    return {"status": "error",
                            "error": f"{mode} needs alpha on every layer, but {reason}"}
            if not convert and not no_alpha:
                # Nothing to do; an empty undo group would still mark the image dirty.
                return {"status": "success", "results": {"status": "success", "mode": mode}}
            image.undo_group_start()
            try:
                if convert and target == Gimp.ImageBaseType.RGB:
                    self._check_ok(image.convert_rgb(), "Converting to RGB")
                elif convert and target == Gimp.ImageBaseType.GRAY:
                    self._check_ok(image.convert_grayscale(), "Converting to grayscale")
                elif convert:
                    self._check_ok(image.convert_indexed(
                        Gimp.ConvertDitherType.NONE,
                        Gimp.ConvertPaletteType.GENERATE,
                        num_colors, False, False, ""
                    ), "Converting to indexed")
                for layer in no_alpha:
                    self._check_ok(layer.add_alpha(),
                                   f"Adding alpha to layer {layer.get_name()!r}")
            finally:
                image.undo_group_end()
            Gimp.displays_flush()
            return {"status": "success", "results": {"status": "success", "mode": mode}}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _close_image(self, params):
        """Close an image, optionally saving first."""
        try:
            from gi.repository import Gio
            image_index = self._index(params.get("image_index", 0), "image_index")
            save_first  = bool(params.get("save_first", False))
            image = self._get_image(image_index)
            saved_path = None
            if save_first:
                img_file = image.get_file()
                own_path = img_file.get_path() if img_file else None
                if own_path:
                    xcf_path = os.path.splitext(own_path)[0] + ".xcf"
                else:
                    import tempfile
                    xcf_path = os.path.join(tempfile.gettempdir(), f"gimp_backup_{image.get_id()}.xcf")
                # Saving over the image's own .xcf is what save_first is for;
                # any other existing file next to it is somebody else's work (#145).
                # The temp backup of an image without a file is ours to replace.
                # samefile also sees through hard links and case-insensitive
                # file systems, where photo.XCF and photo.xcf are one file.
                is_own_file = (bool(own_path) and os.path.exists(own_path)
                               and os.path.exists(xcf_path)
                               and os.path.samefile(own_path, xcf_path))
                if own_path and os.path.exists(xcf_path) and not is_own_file:
                    return {"status": "error", "error": (
                        f"{xcf_path} already exists and isn't this image's own file, so "
                        "save_first would overwrite it. The image was not saved or closed. "
                        "Save it under another name with save_xcf, then call close_image "
                        "without save_first.")}
                gio_file = Gio.File.new_for_path(xcf_path)
                proc = self._lookup_pdb("gimp-xcf-save")
                cfg = proc.create_config()
                cfg.set_property("run-mode", Gimp.RunMode.NONINTERACTIVE)
                cfg.set_property("image", image)
                cfg.set_property("file", gio_file)
                self._run_pdb(proc, cfg)
                saved_path = xcf_path
            # Once the image is saved, a failure to close it still says where
            # the file went: nothing else tells the caller, least of all for the
            # temp backup of an image that had no file.
            saved_note = f" The image was saved to {saved_path} first." if saved_path else ""
            # image.delete() leaves an image that still has a display open, so
            # close the window the plugin opened first (see _create_display).
            # Deleting an image's last display deletes the image too, so the
            # image is only deleted here if it is still valid afterwards;
            # deleting it again would make GIMP log an "invalid ID" error.
            # The window stays tracked until it is gone, so a failed delete()
            # is reported as such and a retry can still close it (#145).
            image_id = image.get_id()
            display = self._displays.get(image_id)
            if display is not None and display.is_valid():
                try:
                    display.delete()
                except Exception as e:
                    return {"status": "error",
                            "error": f"Could not close the image's window: {e}.{saved_note}",
                            "traceback": traceback.format_exc()}
            self._displays.pop(image_id, None)
            if image.is_valid():
                image.delete()
            Gimp.displays_flush()
            # Never report success while the image is still open.
            if image.is_valid():
                return {"status": "error", "error": (
                    "Could not close image: it still has an open display not tracked "
                    "by the plugin (e.g. opened in GIMP directly, by call_api code, or "
                    "before this session started). Close the window manually with Ctrl+W."
                    + saved_note
                )}
            results = {"status": "success"}
            if saved_path:
                results["saved_path"] = saved_path
            return {"status": "success", "results": results}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _get_selection_bounds(self, params):
        """Get selection bounding rectangle."""
        try:
            image = self._get_image(self._index(params.get("image_index", 0), "image_index"))
            _ok, non_empty, x1, y1, x2, y2 = Gimp.Selection.bounds(image)
            return {
                "status": "success",
                "results": {
                    "has_selection": bool(non_empty),
                    "x":      x1,
                    "y":      y1,
                    "width":  x2 - x1,
                    "height": y2 - y1,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _get_pixel_color(self, params):
        """Get color of a single pixel."""
        try:
            image_index = self._index(params.get("image_index", 0), "image_index")
            layer_name  = params.get("layer_name", None)
            x           = self._whole(params.get("x", 0), "x")
            y           = self._whole(params.get("y", 0), "y")
            image    = self._get_image(image_index)
            drawable = self._resolve_layer(image, layer_name, None)
            # get_pixel() returns None outside the layer, which used to fail
            # with "'NoneType' object is not subscriptable".
            width, height = drawable.get_width(), drawable.get_height()
            if not (0 <= x < width and 0 <= y < height):
                _ok, off_x, off_y = drawable.get_offsets()
                raise ValueError(
                    f"({x}, {y}) is outside layer '{drawable.get_name()}' ({width}x{height}): "
                    f"x and y are relative to the layer, whose top-left corner is at "
                    f"({off_x}, {off_y}) in the image"
                )
            pixel    = drawable.get_pixel(x, y)
            if pixel is None:
                raise RuntimeError(f"GIMP could not read the pixel at ({x}, {y})")
            # GIMP 3.2: get_pixel returns a Gegl.Color object
            if hasattr(pixel, 'get_rgba'):
                r, g, b, a = srgb_bytes_from_color(pixel)
            else:
                # Fallback: old tuple format (num_channels, bytes_array)
                channels = list(pixel[1]) if hasattr(pixel[1], '__iter__') else []
                r = channels[0] if len(channels) > 0 else 0
                g = channels[1] if len(channels) > 1 else 0
                b = channels[2] if len(channels) > 2 else 0
                a = channels[3] if len(channels) > 3 else 255
            color_hex = f"#{r:02x}{g:02x}{b:02x}"
            return {
                "status": "success",
                "results": {
                    "color_hex": color_hex,
                    "color_rgb": [r, g, b],
                    "alpha":     a,
                }
            }
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}

    def _get_histogram(self, params):
        """Get histogram statistics for a layer channel."""
        try:
            CHANNEL_MAP = {
                "value": Gimp.HistogramChannel.VALUE,
                "red":   Gimp.HistogramChannel.RED,
                "green": Gimp.HistogramChannel.GREEN,
                "blue":  Gimp.HistogramChannel.BLUE,
                "alpha": Gimp.HistogramChannel.ALPHA,
                "luminance": Gimp.HistogramChannel.LUMINANCE,
            }
            image_index = self._index(params.get("image_index", 0), "image_index")
            channel_str = params.get("channel", "value")
            image    = self._get_image(image_index)
            drawable = (image.get_selected_layers() or image.get_layers() or [None])[0]
            channel  = self._option("channel", channel_str, CHANNEL_MAP)
            if drawable is not None:
                # GIMP gives only "did not succeed" for a channel the layer lacks.
                self._check_channel(drawable, channel_str.strip().lower(), channel)
            pdb = Gimp.get_pdb()
            proc = pdb.lookup_procedure("gimp-drawable-histogram")
            if proc:
                cfg = proc.create_config()
                cfg.set_property("drawable",    drawable)
                cfg.set_property("channel",     channel)
                cfg.set_property("start-range", 0.0)
                cfg.set_property("end-range",   1.0)
                result = proc.run(cfg)
                # Index 0 holds the PDB status; the return values documented as
                # mean, std-dev, median, pixels, count, percentile start at 1.
                if result.index(0) != Gimp.PDBStatusType.SUCCESS:
                    return {"status": "error", "error": "gimp-drawable-histogram did not succeed"}

                def _safe(idx):
                    try:
                        return result.index(idx)
                    except Exception:
                        return 0
                # GIMP gives mean, std-dev and median on a 0-255 scale for 8-bit
                # images and on 0-1 for every other precision (live: a white
                # layer's mean is 255 at u8, 1.0 at u16 and float). Report
                # 0-255 whatever the precision.
                scale = 1.0 if image.get_precision() in (
                    Gimp.Precision.U8_LINEAR, Gimp.Precision.U8_NON_LINEAR,
                    Gimp.Precision.U8_PERCEPTUAL) else 255.0
                return {
                    "status": "success",
                    "results": {
                        "mean":    _safe(1) * scale,
                        "std_dev": _safe(2) * scale,
                        "median":  _safe(3) * scale,
                        "pixels":  _safe(4),
                        "count":   _safe(5),
                    }
                }
            else:
                return {"status": "error", "error": "gimp-drawable-histogram not available"}
        except Exception as e:
            return {"status": "error", "error": str(e), "traceback": traceback.format_exc()}


Gimp.main(MCPPlugin.__gtype__, sys.argv)
