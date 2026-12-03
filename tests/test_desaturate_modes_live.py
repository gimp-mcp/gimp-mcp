#!/usr/bin/env python3
"""Live test for desaturate on grayscale and indexed images (#162).

gimp-drawable-desaturate only takes RGB layers, so desaturate failed on a
GRAY or INDEXED image with a bare "execution-error", after its undo group had
marked the image changed. Checks that:
- on an RGB layer it still turns a color gray;
- on a GRAY layer it succeeds and leaves the pixels and the dirty flag alone;
- on an INDEXED layer it is an error that says to convert to RGB, and leaves
  the pixels and the dirty flag alone;
- a bad mode is still an error on a GRAY layer.

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT
overrides the port). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))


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


def py(*lines):
    """Run Python lines in the plugin's persistent context; return the printed output."""
    r = send({'cmds': list(lines)})
    if r.get('status') != 'success':
        fail(f"exec failed: {r.get('error', r)}")
    return ''.join(r.get('results') or []).strip()


def fail(msg):
    print(f"FAIL: {msg}", file=sys.stderr)
    sys.exit(1)


def check(cond, msg, detail=None):
    if not cond:
        fail(f"{msg}: {detail}" if detail is not None else msg)


HELPERS = r'''
from gi.repository import Gegl

def _ds_state():
    """Pixel (0, 0) as R'G'B' u8, and whether the image is dirty."""
    b = _ds_layer.get_buffer().get(Gegl.Rectangle.new(0, 0, 1, 1), 1.0, "R'G'B' u8",
                                   Gegl.AbyssPolicy.NONE)
    return [list(b[:3]), _ds_img.is_dirty()]
'''


def image_index():
    """Index of the test image in Gimp.get_images(), as the tools count it."""
    return int(py("print(next(i for i, im in enumerate(Gimp.get_images()) "
                  "if im.get_id() == _ds_img.get_id()))"))


def desaturate(**params):
    return send({'type': 'desaturate', 'params': dict(image_index=image_index(), **params)})


def state():
    return json.loads(py("print(__import__('json').dumps(_ds_state()))"))


def convert(conversion):
    """Convert the test image without an undo step, then mark it clean."""
    py("_ds_img.undo_disable()", conversion, "_ds_img.undo_enable()", "_ds_img.clean_all()")


def main():
    made_image = False
    try:
        py(HELPERS, "_ds_img = Gimp.Image.new(4, 4, Gimp.ImageBaseType.RGB)")
        # Owned from here on, so cleanup also runs if the rest of the setup fails.
        made_image = True
        py("_ds_layer = Gimp.Layer.new(_ds_img, 'bg', 4, 4, Gimp.ImageType.RGB_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL)",
           "_ds_img.insert_layer(_ds_layer, None, 0)",
           "_ds_layer.get_buffer().set(Gegl.Rectangle.new(0, 0, 4, 4), \"R'G'B' u8\","
           " bytes([200, 40, 40]) * 16)",
           "_ds_img.clean_all()")
        check(state() == [[200, 40, 40], False], "test setup: the layer is not clean red", state())

        r = desaturate()
        rgb, dirty = state()
        check(r.get('status') == 'success', "desaturate on an RGB layer failed", r)
        check(rgb[0] == rgb[1] == rgb[2] and dirty,
              "desaturate on an RGB layer did not make it gray", (rgb, dirty))
        print("PASS: an RGB layer is desaturated")

        convert("_ds_img.convert_grayscale()")
        before = state()
        check(not before[1], "test setup: the GRAY image is not clean", before)
        r = desaturate()
        check(r.get('status') == 'success', "desaturate on a GRAY layer failed", r)
        check(state() == before, "desaturate on a GRAY layer changed the image", (before, state()))
        r = desaturate(mode='bogus')
        check(r.get('status') == 'error' and 'bogus' in r.get('error', ''),
              "a bad mode on a GRAY layer was not an error", r)
        check(state() == before, "a bad mode on a GRAY layer changed the image", (before, state()))
        print("PASS: a GRAY layer is left as it is, and the call succeeds")

        convert("_ds_img.convert_rgb()")
        convert("_ds_img.convert_indexed(Gimp.ConvertDitherType.NONE, "
                "Gimp.ConvertPaletteType.GENERATE, 16, False, False, '')")
        before = state()
        check(not before[1], "test setup: the INDEXED image is not clean", before)
        r = desaturate()
        check(r.get('status') == 'error' and 'indexed' in r.get('error', '')
              and 'convert_color_mode RGB' in r.get('error', ''),
              "desaturate on an INDEXED layer did not fail with a convert-to-RGB error", r)
        check(state() == before, "desaturate on an INDEXED layer changed the image",
              (before, state()))
        print("PASS: an INDEXED layer is an error that changes nothing")
        return 0
    finally:
        if made_image:
            try:
                py("_ds_img.delete()")
            except (SystemExit, OSError):
                print("  (cleanup) could not delete the test image", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
