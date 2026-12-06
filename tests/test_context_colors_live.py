#!/usr/bin/env python3
"""Live test: get_context_state and get_gimp_info report the colors set_colors set,
as sRGB (#85).

It used to return GIMP's linear-light floats, so a foreground of #808080 read
back as about 0.216 per channel, and get_gimp_info returned the Gegl.Color's
Python repr. Sets known hex colors with set_colors and checks that both tools
return exactly them, then restores the user's
colors (the Gegl.Color objects, so colors finer than 8 bits are kept).

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT
overrides the port). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))

# (foreground, background) pairs; #808080 is the most sensitive to gamma.
PAIRS = [
    ('#808080', '#ff5733'),
    ('#123456', '#6495ed'),
    ('#000000', '#ffffff'),
    ('#010203', '#fefdfc'),
]


def send(msg, timeout=60):
    """Send one JSON message to the plugin socket and return the decoded reply."""
    with socket.create_connection((HOST, PORT), timeout=timeout) as s:
        s.sendall(json.dumps(msg).encode() + b'\n')
        buf = b''
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            try:
                return json.loads(buf.decode())
            except json.JSONDecodeError:
                continue
    return {'status': 'error', 'error': 'parse: ' + buf.decode()[:200]}


def cmd(t, params=None):
    """Send a {type, params} tool command; fail unless it succeeds."""
    r = send({'type': t, 'params': params or {}})
    if r.get('status') != 'success':
        print(f"FAIL: {t} failed: {r.get('error', r)}", file=sys.stderr)
        sys.exit(1)
    return r['results']


def py(*lines):
    """Run Python lines in the plugin's persistent context; fail unless it succeeds."""
    r = send({'cmds': list(lines)})
    if r.get('status') != 'success':
        print(f"FAIL: exec failed: {r.get('error', r)}", file=sys.stderr)
        sys.exit(1)


def colors(tool):
    state = cmd(tool)
    if tool == 'get_gimp_info':
        state = state['context']
    return state['foreground_color'], state['background_color']


def main():
    py("_ctx85_saved = (Gimp.context_get_foreground(), Gimp.context_get_background())")
    failures = []
    try:
        for want_fg, want_bg in PAIRS:
            cmd('set_colors', {'foreground': want_fg, 'background': want_bg})
            for tool in ('get_context_state', 'get_gimp_info'):
                fg, bg = colors(tool)
                for name, want, got in (('foreground', want_fg, fg), ('background', want_bg, bg)):
                    rgb = [int(want[i:i + 2], 16) for i in (1, 3, 5)]
                    if (got.get('color_hex'), got.get('color_rgb'), got.get('alpha')) != (want, rgb, 255):
                        failures.append(f"{tool} {name} {want}: got {got}")
    finally:
        py("Gimp.context_set_foreground(_ctx85_saved[0])",
           "Gimp.context_set_background(_ctx85_saved[1])",
           "del _ctx85_saved")
    for f in failures:
        print(f"FAIL: {f}", file=sys.stderr)
    if failures:
        return 1
    print(f"PASS: {len(PAIRS) * 2} colors read back exactly by both tools")
    return 0


if __name__ == '__main__':
    sys.exit(main())
