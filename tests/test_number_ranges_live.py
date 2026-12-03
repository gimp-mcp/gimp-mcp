#!/usr/bin/env python3
"""Live test for #152 and #160: bad numbers are errors and leave the image clean.

GIMP replaces a number outside a PDB argument's range, NaN included, with
the argument's default (adjust_hue_saturation(hue=500) rotated the hue by
-180 and reported success). NaN and inf also slipped past several tools' own
checks, and the GEGL filter tools failed only inside their undo group, which
marked the image as changed. Checks that:
- NaN, inf and an out-of-range value are an error naming the tool's own
  parameter, for each tool, and leave the image clean, its pixels, layers
  and selection unchanged;
- values at the ends of each range still work.

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT
overrides the port). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))
NAN, INF = float('nan'), float('inf')

# (tool, params every call needs, [(bad params, parameter the error must name)])
CASES = [
    ('adjust_hue_saturation', {}, [({'hue': 500}, 'hue'), ({'hue': NAN}, 'hue'),
                                   ({'saturation': -101}, 'saturation'),
                                   ({'lightness': INF}, 'lightness')]),
    ('adjust_color_balance', {}, [({'cyan_red': 101}, 'cyan_red'),
                                  ({'magenta_green': NAN}, 'magenta_green'),
                                  ({'yellow_blue': -INF}, 'yellow_blue')]),
    ('sharpen', {}, [({'amount': NAN}, 'amount'), ({'amount': 30001}, 'amount'),
                     ({'radius': -1}, 'radius')]),
    ('blur', {}, [({'radius_x': 2000}, 'radius_x'), ({'radius_y': NAN}, 'radius_y')]),
    ('denoise', {}, [({'strength': 101}, 'strength'), ({'strength': NAN}, 'strength')]),
    ('apply_gaussian_blur', {}, [({'radius': INF}, 'radius'), ({'radius': 1501}, 'radius')]),
    ('apply_pixelate', {}, [({'block_size': 0}, 'block_size'),
                            ({'block_size': NAN}, 'block_size'),
                            ({'block_size': 2 ** 31}, 'block_size')]),
    ('apply_emboss', {}, [({'depth': NAN}, 'depth'), ({'depth': 0}, 'depth'),
                          ({'azimuth': 361}, 'azimuth'), ({'elevation': INF}, 'elevation')]),
    ('apply_vignette', {}, [({'softness': NAN}, 'softness'), ({'softness': 1.5}, 'softness')]),
    ('apply_noise', {}, [({'amount': NAN}, 'amount'), ({'amount': 2}, 'amount')]),
    ('select_rectangle', {'x': 2, 'y': 2, 'width': 10, 'height': 10},
     [({'feather': NAN}, 'feather'), ({'feather': -1}, 'feather')]),
    ('select_ellipse', {'x': 2, 'y': 2, 'width': 10, 'height': 10},
     [({'feather': INF}, 'feather'), ({'feather': -1}, 'feather')]),
    ('draw_line', {'x1': 0, 'y1': 0, 'x2': 30, 'y2': 30},
     [({'x1': NAN}, 'x1'), ({'y2': INF}, 'y2')]),
    ('gradient_fill', {}, [({'x1': NAN}, 'x1'), ({'y2': -INF}, 'y2')]),
    ('create_layer', {}, [({'opacity': NAN}, 'opacity'), ({'opacity': 101}, 'opacity')]),
    ('add_text', {'text': 'X'}, [({'size': NAN}, 'size'), ({'size': -5}, 'size'),
                                 ({'size': 0}, 'size'), ({'size': 9000}, 'size')]),
]

# Values at the ends of each range, which must still work.
GOOD = [
    ('adjust_hue_saturation', {'hue': 180, 'saturation': -100, 'lightness': 100}),
    ('adjust_color_balance', {'cyan_red': -100, 'magenta_green': 100, 'yellow_blue': 0}),
    ('sharpen', {'amount': 30000, 'radius': 0}),
    ('blur', {'radius_x': 0, 'radius_y': 1}),
    ('denoise', {'strength': 100}),
    ('apply_gaussian_blur', {'radius': 0}),
    ('apply_pixelate', {'block_size': 1}),
    ('apply_emboss', {'azimuth': 360, 'elevation': 0, 'depth': 1}),
    ('apply_vignette', {'softness': 1}),
    ('apply_noise', {'amount': 0}),
    ('select_rectangle', {'x': 2, 'y': 2, 'width': 10, 'height': 10, 'feather': 0}),
    ('select_ellipse', {'x': 2, 'y': 2, 'width': 10, 'height': 10, 'feather': 3}),
    ('draw_line', {'x1': 0, 'y1': 0, 'x2': 30, 'y2': 30}),
    ('gradient_fill', {'x1': 0, 'y1': 0, 'x2': 40, 'y2': 40}),
    ('create_layer', {'opacity': 0}),
    ('add_text', {'text': 'X', 'size': 8192}),
]


def send(msg, timeout=120):
    """Send one JSON message to the plugin socket and return the decoded reply."""
    with socket.create_connection((HOST, PORT), timeout=timeout) as s:
        # json.dumps writes NaN and Infinity, which the plugin's json.loads reads.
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
    """Send a {type, params} tool command."""
    return send({'type': t, 'params': params or {}})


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


def image_index():
    """Index of the test image in Gimp.get_images(), as the tools count it."""
    return int(py("print(next(i for i, im in enumerate(Gimp.get_images()) "
                  "if im.get_id() == _nr_img.get_id()))"))


def state():
    """Dirty flag, layer count, selection and a digest of the pixels."""
    return py("_l = _nr_img.get_layers()[-1]",
              "_b = _l.get_buffer()",
              "print(_nr_img.is_dirty(), len(_nr_img.get_layers()),"
              " Gimp.Selection.is_empty(_nr_img),"
              " hash(bytes(_b.get(_b.get_extent(), 1.0, 'R\\'G\\'B\\' u8',"
              " Gegl.AbyssPolicy.NONE))))")


def main():
    made_image = False
    try:
        py("from gi.repository import Gegl", "_nr_img = None")
        # Owned from here on, so cleanup also runs if the setup fails part way.
        made_image = True
        # 40x40 gray with a white square: edges, so every filter changes pixels.
        py("_nr_img = Gimp.Image.new(40, 40, Gimp.ImageBaseType.RGB)",
           "_l = Gimp.Layer.new(_nr_img, 'bg', 40, 40, Gimp.ImageType.RGBA_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL)",
           "_nr_img.insert_layer(_l, None, 0)",
           # One block, so the context is popped even if a fill fails. Earlier
           # call_api code may have changed opacity, paint mode or feathering.
           "Gimp.context_push()\n"
           "try:\n"
           "    Gimp.context_set_opacity(100.0)\n"
           "    Gimp.context_set_paint_mode(Gimp.LayerMode.NORMAL)\n"
           "    Gimp.context_set_feather(False)\n"
           "    Gimp.context_set_foreground(Gegl.Color.new('#808080'))\n"
           "    _l.edit_fill(Gimp.FillType.FOREGROUND)\n"
           "    _nr_img.select_rectangle(Gimp.ChannelOps.REPLACE, 10, 10, 20, 20)\n"
           "    Gimp.context_set_foreground(Gegl.Color.new('#ffffff'))\n"
           "    _l.edit_fill(Gimp.FillType.FOREGROUND)\n"
           "finally:\n"
           "    Gimp.context_pop()",
           "Gimp.Selection.none(_nr_img)",
           "_nr_img.clean_all()")
        before = state()
        check(before.startswith('False 1 True'), "the test image is not clean", before)

        index = image_index()
        for tool, base, cases in CASES:
            for bad, name in cases:
                r = cmd(tool, {'image_index': index, **base, **bad})
                err = r.get('error', '')
                check(r.get('status') == 'error' and err.startswith(f"{name} must be"),
                      f"{tool}({bad}) did not fail with an error naming {name}", r)
                after = state()
                check(after == before, f"{tool}({bad}) changed the image", f"{before} -> {after}")
        print(f"PASS: NaN, inf and out-of-range values are errors for {len(CASES)} tools; "
              f"image unchanged")

        for tool, params in GOOD:
            r = cmd(tool, {'image_index': image_index(), **params})
            check(r.get('status') == 'success', f"{tool}({params}) failed", r)
        print("PASS: values at the ends of the ranges work")
        return 0
    finally:
        if made_image:
            try:
                py("if _nr_img is not None and _nr_img.is_valid(): _nr_img.delete()")
            except (SystemExit, OSError):
                print("  (cleanup) could not delete the test image", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
