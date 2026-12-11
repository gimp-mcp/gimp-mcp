#!/usr/bin/env python3
"""Live test: the paint tools honour the color's alpha (#145 item 3).

GIMP paints the foreground fully opaque whatever its alpha, so the tools
paint the opaque color at the alpha as the context's opacity. Checks that:
- fill_rectangle, fill_ellipse, fill_layer, fill_selection, draw_line,
  draw_rectangle and draw_ellipse paint rgba(255,0,0,0.5) over blue as the
  same pixel GIMP paints with red at 50% opacity, and an opaque color still
  paints opaque red;
- a color with alpha 0 is an error and changes no pixel;
- fill_selection with no color paints the current foreground opaque, even
  one with alpha;
- the caller's context opacity is unchanged afterwards;
- apply_drop_shadow multiplies its opacity by the color's alpha.

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT
overrides the port). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))
HALF_RED = 'rgba(255,0,0,0.5)'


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


def index():
    return int(py("print([i.get_id() for i in Gimp.get_images()].index(_FA.get_id()))"))


def tool(name, **params):
    return send({'type': name, 'params': {'image_index': index(), **params}})


def pixel(layer, x, y):
    r = tool('get_pixel_color', layer_name=layer, x=x, y=y)
    check(r.get('status') == 'success', f"get_pixel_color {layer} ({x}, {y}) failed", r)
    return r['results']['color_rgb'] + [r['results']['alpha']]


def reset(layer):
    """Fill `layer` opaque blue, with no selection and opacity 100."""
    py("Gimp.Selection.none(_FA)",
       "Gimp.context_push()\n"
       "try:\n"
       "    Gimp.context_set_opacity(100.0)\n"
       "    Gimp.context_set_paint_mode(Gimp.LayerMode.NORMAL)\n"
       "    Gimp.context_set_foreground(Gegl.Color.new('#0000ff'))\n"
       f"    _layer({layer!r}).edit_fill(Gimp.FillType.FOREGROUND)\n"
       "finally:\n"
       "    Gimp.context_pop()")


def main():
    made = False
    # The test changes the context's opacity and foreground; a pushed context
    # keeps them from outliving it. Feather off, so the test's own selections
    # are sharp whatever an earlier call left there, and a solid brush with no
    # dynamics, since draw_line paints with the context's brush.
    # GIMP 3 has no "Dynamics Off" resource; context_enable_dynamics turns
    # dynamics off. The setters return False on failure, so check them.
    py("Gimp.context_push()")
    try:
        py("Gimp.context_set_feather(False)",
           "if not Gimp.context_set_brush(Gimp.Brush.get_by_name('2. Hardness 100')):\n"
           "    raise RuntimeError('selecting the brush failed')",
           "if not Gimp.context_enable_dynamics(False):\n"
           "    raise RuntimeError('turning dynamics off failed')")
        py("from gi.repository import Gegl",
           "_FA = Gimp.Image.new(40, 40, Gimp.ImageBaseType.RGB)",
           "_layer = lambda n: [l for l in _FA.get_layers() if l.get_name() == n][0]")
        made = True
        py("for _n in ('ref', 'paint', 'shape'):\n"
           "    _FA.insert_layer(Gimp.Layer.new(_FA, _n, 40, 40, Gimp.ImageType.RGBA_IMAGE, 100,"
           " Gimp.LayerMode.NORMAL), None, 0)")

        # The reference: red at 50.2% opacity (alpha 128/255) over blue,
        # painted by GIMP directly.
        reset('ref')
        py("Gimp.context_push()\n"
           "try:\n"
           "    Gimp.context_set_opacity(128 / 255 * 100)\n"
           "    Gimp.context_set_paint_mode(Gimp.LayerMode.NORMAL)\n"
           "    Gimp.context_set_foreground(Gegl.Color.new('#ff0000'))\n"
           "    _layer('ref').edit_fill(Gimp.FillType.FOREGROUND)\n"
           "finally:\n"
           "    Gimp.context_pop()")
        want = pixel('ref', 20, 20)
        check(want[3] == 255 and want[0] > 0 and want[2] > 0 and want[1] == 0,
              "the reference isn't red blended over blue", want)

        # (tool, params, a pixel the tool paints)
        cases = [
            ('fill_rectangle', {'x': 5, 'y': 5, 'width': 10, 'height': 10}, (10, 10)),
            ('fill_ellipse', {'x': 5, 'y': 5, 'width': 10, 'height': 10}, (10, 10)),
            ('fill_layer', {}, (20, 20)),
            ('fill_selection', {'fill_type': 'foreground'}, (10, 10)),
            ('draw_line', {'x1': 0, 'y1': 20, 'x2': 39, 'y2': 20, 'width': 4}, (10, 20)),
            ('draw_rectangle', {'x': 5, 'y': 5, 'width': 20, 'height': 20, 'line_width': 4},
             (15, 5)),
            ('draw_ellipse', {'x': 5, 'y': 5, 'width': 20, 'height': 20, 'line_width': 4},
             (15, 5)),
        ]
        py("Gimp.context_set_opacity(37.0)")
        for name, params, (x, y) in cases:
            for color, expected in ((HALF_RED, want), ('#ff0000', [255, 0, 0, 255])):
                reset('paint')
                if name == 'fill_selection':
                    py("_FA.select_rectangle(Gimp.ChannelOps.REPLACE, 5, 5, 10, 10)")
                r = tool(name, layer_name='paint', color=color, **params)
                check(r.get('status') == 'success', f"{name} color={color} failed", r)
                got = pixel('paint', x, y)
                check(got == expected, f"{name} color={color} painted the wrong pixel",
                      {'got': got, 'want': expected})
            for clear in ('transparent', '#ff000000'):
                reset('paint')
                if name == 'fill_selection':
                    py("_FA.select_rectangle(Gimp.ChannelOps.REPLACE, 5, 5, 10, 10)")
                r = tool(name, layer_name='paint', color=clear, **params)
                check(r.get('status') == 'error' and 'fully transparent' in r.get('error', ''),
                      f"{name} color={clear} wasn't rejected", r)
                check(pixel('paint', x, y) == [0, 0, 255, 255],
                      f"{name} color={clear} changed a pixel", pixel('paint', x, y))
            print(f"PASS: {name} paints a translucent color at its alpha, and rejects alpha 0")
        opacity = py("print(Gimp.context_get_opacity())")
        check(abs(float(opacity) - 37.0) < 0.01, "the tools changed the context's opacity",
              opacity)
        print("PASS: the context's opacity is unchanged")

        # With no color, fill_selection paints GIMP's foreground opaque, even
        # one with alpha (as GIMP's own Edit > Fill with FG Color does).
        reset('paint')
        py("Gimp.context_set_opacity(100.0)",
           "Gimp.context_set_foreground(Gegl.Color.new('#ff000080'))",
           "_FA.select_rectangle(Gimp.ChannelOps.REPLACE, 5, 5, 10, 10)")
        r = tool('fill_selection', layer_name='paint')
        check(r.get('status') == 'success', "fill_selection with no color failed", r)
        check(pixel('paint', 10, 10) == [255, 0, 0, 255],
              "fill_selection with no color didn't paint the foreground opaque",
              pixel('paint', 10, 10))
        print("PASS: fill_selection with no color paints the foreground opaque")

        # apply_drop_shadow: opacity 60 x alpha 0.5 (128/255).
        py("Gimp.Selection.none(_FA)",
           "_FA.select_rectangle(Gimp.ChannelOps.REPLACE, 10, 10, 10, 10)",
           "Gimp.context_set_foreground(Gegl.Color.new('#00ff00'))",
           "_layer('shape').edit_fill(Gimp.FillType.FOREGROUND)",
           "Gimp.Selection.none(_FA)")
        before = set(json.loads(py("print([l.get_id() for l in _FA.get_layers()])")))
        r = tool('apply_drop_shadow', layer_name='shape', color=HALF_RED, opacity=60)
        check(r.get('status') == 'success', "apply_drop_shadow failed", r)
        layers = json.loads(py(
            "print(__import__('json').dumps([[l.get_id(), l.get_opacity()]"
            " for l in _FA.get_layers()]))"))
        new = [o for i, o in layers if i not in before]
        check(len(new) == 1 and abs(new[0] - 60 * 128 / 255) < 0.01,
              "apply_drop_shadow didn't multiply its opacity by the color's alpha", new)
        print("PASS: apply_drop_shadow multiplies its opacity by the color's alpha")
        return 0
    finally:
        try:
            if made:
                try:
                    py("_FA.delete() if _FA.is_valid() else None")
                except (SystemExit, OSError):
                    print("  (cleanup) could not delete the test image", file=sys.stderr)
        finally:
            try:
                py("Gimp.context_pop()")
            except (SystemExit, OSError):
                print("  (cleanup) could not restore the context", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
