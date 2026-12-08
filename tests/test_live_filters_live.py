#!/usr/bin/env python3
"""Live test for the live (non-destructive) filter tools (#109).

Checks that:
- describe_filter lists the operations a layer filter can use, without GEGL's
  compositors or GIMP's blend modes and internal operations, and describes one
  operation's properties;
- add_filter adds a live filter with its properties, blend mode and opacity, leaves
  the layer's pixels alone, and list_filters reports it;
- edit_filter changes a property and keeps the blend mode and opacity, also for a
  filter loaded from an XCF (whose update() would otherwise reset them to Replace
  and 100%);
- bad operations, properties, values and blend modes are errors that change nothing;
- GIMP enum properties take names and colors take the tools' color formats;
- locked layers refuse filters, groups take them but can't be merged into;
- list_filters leaves the image clean and adds no image, also for a group whose
  child has a filter and for a group in an indexed image;
- gimp:colorize keeps hue/saturation/lightness and its color in step;
- grow_layer enlarges a layer (adding alpha, so the new area is transparent), leaves
  it alone when the add fails, refuses text layers, active layer masks and locked
  positions, and the
  documented group recipe keeps text editable with an uncut shadow;
- a property's underscore spelling (std_dev_x) works;
- merge_filters merges visible filters and keeps hidden ones;
- remove_filter and merge_filters work, and apply_gaussian_blur still works on a
  layer with live filters.

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT overrides
the port). With a Snap GIMP, set TMPDIR to a directory under your home (the XCF
round trip goes through it). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys
import tempfile

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))


def send(msg, timeout=120):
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


def cmd(t, params=None, image=True):
    """Send a {type, params} tool command, for the test image unless image is False."""
    params = dict(params or {})
    if image:
        params['image_index'] = image_index()
    return send({'type': t, 'params': params})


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


def ok(r, what):
    check(r.get('status') == 'success', f"{what} failed", r)
    return r['results']


def err(r, text, what):
    check(r.get('status') == 'error' and text in r.get('error', ''),
          f"{what} was not an error mentioning {text!r}", r)


def image_index():
    """Return the current index of the test image in Gimp.get_images()."""
    return int(py("print(next(i for i, im in enumerate(Gimp.get_images()) "
                  "if im.get_id() == _lf_img.get_id()))"))


def filters(layer):
    return ok(cmd('list_filters', {'layer_name': layer}), f"list_filters {layer}")['filters']


def main():
    made_image = False
    xcf = os.path.join(tempfile.gettempdir(), f"gimp_mcp_live_filters_{os.getpid()}.xcf")
    try:
        py("import json",
           "from gi.repository import Gegl",
           "_lf_loaded = None",
           "_lf_img = Gimp.Image.new(120, 80, Gimp.ImageBaseType.RGB)")
        made_image = True
        py("def _lf_layer(name, parent=None, w=120, h=80):\n"
           "    _l = Gimp.Layer.new(_lf_img, name, w, h, Gimp.ImageType.RGBA_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL)\n"
           "    _lf_img.insert_layer(_l, parent, 0)\n"
           "    return _l",
           "_lf_bg = _lf_layer('bg')",
           "_lf_bg.fill(Gimp.FillType.WHITE)",
           "_lf_red = _lf_layer('red')",
           "Gimp.context_push()",
           # A pushed context keeps whatever opacity and mode were set before.
           "Gimp.context_set_opacity(100.0)",
           "Gimp.context_set_paint_mode(Gimp.LayerMode.NORMAL)",
           "Gimp.context_set_foreground(Gegl.Color.new('#ff0000'))",
           "_lf_img.select_rectangle(Gimp.ChannelOps.REPLACE, 40, 20, 40, 40)",
           "_lf_red.edit_fill(Gimp.FillType.FOREGROUND)",
           "Gimp.Selection.none(_lf_img)",
           "Gimp.context_pop()")

        # describe_filter
        ops = {o['operation'] for o in ok(cmd('describe_filter', image=False),
                                          "describe_filter")['operations']}
        for op in ('gegl:gaussian-blur', 'gegl:dropshadow', 'gimp:levels'):
            check(op in ops, f"describe_filter does not list {op}")
        for op in ('gegl:over', 'gegl:gegl', 'gimp:normal', 'gimp:replace', 'gimp:fill-source'):
            check(op not in ops, f"describe_filter lists {op}, which can't be a layer filter")
        d = ok(cmd('describe_filter', {'operation': 'dropshadow'}, image=False),
               "describe_filter dropshadow")
        props = {p['name']: p for p in d['properties']}
        check(d['operation'] == 'gegl:dropshadow' and d['title'], "describe_filter details", d)
        check(props['color']['type'] == 'color' and props['color']['default'] == '#000000',
              "dropshadow color", props.get('color'))
        check(props['grow-shape']['type'] == 'choice'
              and 'circle' in props['grow-shape']['choices'], "dropshadow grow-shape",
              props.get('grow-shape'))
        check(props['opacity'] == {**props['opacity'], 'type': 'number', 'minimum': 0.0,
                                   'maximum': 1.0}, "dropshadow opacity", props.get('opacity'))
        check('minimum' not in props['x'], "an unbounded minimum was reported", props['x'])
        err(cmd('describe_filter', {'operation': 'gegl:over'}, image=False),
            "can't be used as a layer filter", "describe_filter gegl:over")
        print("PASS: describe_filter lists and describes the operations layer filters can use")

        # add_filter + list_filters
        before = py("print(json.dumps(list(_lf_red.get_pixel(41, 21).get_rgba())))")
        f = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:gaussian-blur',
                                  'properties': {'std-dev-x': 6, 'std-dev-y': 6},
                                  'name': 'soft', 'blend_mode': 'screen', 'opacity': 60}),
               "add_filter")
        check(f['name'] == 'soft' and f['operation'] == 'gegl:gaussian-blur'
              and f['blend_mode'] == 'SCREEN' and f['opacity'] == 60.0 and f['visible']
              and f['properties']['std-dev-x'] == 6.0 and f['layer_grown'] is False,
              "add_filter result", f)
        blur_id = f['id']
        check(py("print(json.dumps(list(_lf_red.get_pixel(41, 21).get_rgba())))") == before,
              "add_filter changed the layer's pixels")
        listed = filters('red')
        check(len(listed) == 1 and listed[0]['id'] == blur_id
              and listed[0]['properties']['std-dev-y'] == 6.0, "list_filters", listed)
        print("PASS: add_filter adds a live filter, list_filters reports it")

        # edit_filter keeps the blend mode and opacity
        e = ok(cmd('edit_filter', {'filter_id': blur_id, 'properties': {'std-dev-x': 12}},
                   image=False), "edit_filter")
        check(e['properties']['std-dev-x'] == 12.0 and e['blend_mode'] == 'SCREEN'
              and e['opacity'] == 60.0, "edit_filter changed more than asked", e)
        e = ok(cmd('edit_filter', {'filter_id': blur_id, 'visible': False, 'opacity': 30},
                   image=False), "edit_filter visible/opacity")
        check(not e['visible'] and e['opacity'] == 30.0 and e['blend_mode'] == 'SCREEN',
              "edit_filter visible/opacity", e)
        ok(cmd('edit_filter', {'filter_id': blur_id, 'visible': True}, image=False),
           "edit_filter visible")
        print("PASS: edit_filter changes only what it is given")

        # The same for a filter this plug-in process didn't create.
        py("from gi.repository import Gio",
           f"Gimp.file_save(Gimp.RunMode.NONINTERACTIVE, _lf_img, "
           f"Gio.File.new_for_path({xcf!r}), None)",
           f"_lf_loaded = Gimp.file_load(Gimp.RunMode.NONINTERACTIVE, "
           f"Gio.File.new_for_path({xcf!r}))")
        loaded_id = int(py("print([l for l in _lf_loaded.get_layers() if l.get_name() == 'red']"
                           "[0].get_filters()[0].get_id())"))
        e = ok(cmd('edit_filter', {'filter_id': loaded_id, 'properties': {'std-dev-x': 3}},
                   image=False), "edit_filter on a filter loaded from XCF")
        check(e['properties']['std-dev-x'] == 3.0 and e['blend_mode'] == 'SCREEN'
              and e['opacity'] == 30.0, "edit_filter reset a loaded filter's blend mode", e)
        py("_lf_loaded.delete()", "_lf_loaded = None")
        print("PASS: edit_filter keeps a loaded filter's blend mode and opacity")

        # A change made outside this plug-in process (in GIMP, or here by another
        # plug-in) is reported, and kept by an edit of another property.
        script = ("import gi\ngi.require_version('Gimp', '3.0')\nfrom gi.repository import Gimp\n"
                  f"f = Gimp.DrawableFilter.get_by_id({blur_id})\n"
                  "f.set_blend_mode(f.get_blend_mode()); f.set_opacity(f.get_opacity())\n"
                  "f.get_config().set_property('std-dev-y', 20.0); f.update()\n")
        check(py("_lf_p = Gimp.get_pdb().lookup_procedure('python-fu-eval')",
                 "_lf_c = _lf_p.create_config()",
                 "_lf_c.set_property('run-mode', Gimp.RunMode.NONINTERACTIVE)",
                 f"_lf_c.set_property('script', {script!r})",
                 "print(_lf_p.run(_lf_c).index(0) == Gimp.PDBStatusType.SUCCESS)") == "True",
              "python-fu-eval could not change the filter")
        check(filters('red')[0]['properties']['std-dev-y'] == 20.0,
              "list_filters reported a filter's old settings", filters('red'))
        e = ok(cmd('edit_filter', {'filter_id': blur_id, 'properties': {'std-dev-x': 12}},
                   image=False), "edit_filter after an outside change")
        check(e['properties']['std-dev-y'] == 20.0 and e['properties']['std-dev-x'] == 12.0,
              "edit_filter undid a change made outside this process", e)
        print("PASS: changes made outside this process are reported and kept")

        # Errors change nothing.
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:over'}),
            "can't be used as a layer filter", "add_filter gegl:over")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gimp:normal'}),
            "can't be used as a layer filter", "add_filter gimp:normal")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:gaussian-blur',
                               'properties': {'nope': 1}}), "has no property 'nope'",
            "add_filter with an unknown property")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:pixelize',
                               'properties': {'size-x': 2.5}}), "whole number",
            "add_filter with a fractional integer")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:dropshadow',
                               'properties': {'opacity': 3}}), "outside",
            "add_filter with an out-of-range value")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:dropshadow',
                               'properties': {'grow-shape': 'blob'}}), "not one of",
            "add_filter with an unknown choice")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:gaussian-blur',
                               'blend_mode': 'sideways'}), "or REPLACE",
            "add_filter with an unknown blend mode")
        err(cmd('edit_filter', {'filter_id': blur_id,
                                'properties': {'std-dev-x': 20, 'std-dev-y': -1}},
                image=False), "outside", "edit_filter with one bad value")
        listed = filters('red')
        check(len(listed) == 1 and listed[0]['properties']['std-dev-x'] == 12.0,
              "a failed add_filter or edit_filter changed the filters", listed)
        err(cmd('edit_filter', {'filter_id': 999999}, image=False), "No layer filter",
            "edit_filter with an unknown id")
        print("PASS: bad operations, properties and values are errors and change nothing")

        # GIMP enums by name, colors in the tools' formats.
        h = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gimp:hue-saturation',
                                  'properties': {'range': 'red'}}), "add_filter hue-saturation")
        check(h['properties']['range'] == 'red', "enum property", h['properties'])
        s = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:dropshadow',
                                  'properties': {'color': 'orange', 'grow-shape': 'square'}}),
               "add_filter dropshadow")
        check(s['properties']['color'] == '#ffa500' and s['properties']['grow-shape'] == 'square',
              "color/choice property", s['properties'])
        check([x['id'] for x in filters('red')] == [s['id'], h['id'], blur_id],
              "list_filters order (top first)", filters('red'))
        print("PASS: enum properties take names, colors take the tools' formats")

        # gimp:colorize derives its color from hue/saturation/lightness and back.
        z = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gimp:colorize',
                                  'properties': {'hue': 0.0, 'saturation': 0.9}}),
               "add_filter colorize")
        check(z['properties']['hue'] == 0.0 and z['properties']['saturation'] == 0.9,
              "colorize ignored hue/saturation", z['properties'])
        z = ok(cmd('edit_filter', {'filter_id': z['id'], 'properties': {'lightness': -0.5}},
                   image=False), "edit_filter colorize lightness")
        check(z['properties']['lightness'] == -0.5 and z['properties']['saturation'] == 0.9,
              "colorize edit", z['properties'])
        z = ok(cmd('edit_filter', {'filter_id': z['id'], 'properties': {'color': '#0000ff'}},
                   image=False), "edit_filter colorize color")
        check(abs(z['properties']['hue'] - 2 / 3) < 1e-6 and z['properties']['color'] == '#0000ff',
              "colorize color did not set the hue", z['properties'])
        ok(cmd('remove_filter', {'filter_id': z['id']}, image=False), "remove colorize")
        print("PASS: gimp:colorize keeps hue/saturation/lightness and color in step")

        # A filter with a property the tools can't set (the curve) can still be edited.
        c = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gimp:curves'}),
               "add_filter gimp:curves")
        check('curve' not in c['properties'], "list_filters reported the curve", c)
        c = ok(cmd('edit_filter', {'filter_id': c['id'], 'properties': {'channel': 'red'}},
                   image=False), "edit_filter gimp:curves")
        check(c['properties']['channel'] == 'red', "edit_filter gimp:curves", c)
        err(cmd('edit_filter', {'filter_id': c['id'], 'properties': {'curve': 'x'}},
                image=False), "call_api", "setting the curve")
        ok(cmd('remove_filter', {'filter_id': c['id']}, image=False), "remove_filter curves")

        # remove_filter
        r = ok(cmd('remove_filter', {'filter_id': h['id']}, image=False), "remove_filter")
        check(r['remaining'] == 2 and [x['id'] for x in filters('red')] == [s['id'], blur_id],
              "remove_filter", r)
        print("PASS: remove_filter")

        # Locked pixels and groups.
        py("_lf_red.set_lock_content(True)")
        err(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:gaussian-blur'}),
            "locked", "add_filter on a locked layer")
        err(cmd('edit_filter', {'filter_id': blur_id, 'opacity': 10}, image=False),
            "locked", "edit_filter on a locked layer")
        err(cmd('remove_filter', {'filter_id': blur_id}, image=False), "locked",
            "remove_filter on a locked layer")
        err(cmd('merge_filters', {'layer_name': 'red'}), "locked",
            "merge_filters on a locked layer")
        py("_lf_red.set_lock_content(False)")
        check(len(filters('red')) == 2, "a refused call changed a locked layer's filters")
        py("_lf_grp = Gimp.GroupLayer.new(_lf_img, 'grp')",
           "_lf_img.insert_layer(_lf_grp, None, 0)",
           "_lf_layer('inner', _lf_grp, 20, 20)")
        ok(cmd('add_filter', {'layer_name': 'grp', 'operation': 'gegl:gaussian-blur'}),
           "add_filter on a group")
        err(cmd('add_filter', {'layer_name': 'grp', 'operation': 'gegl:gaussian-blur',
                               'grow_layer': True}), "layer group", "grow_layer on a group")
        err(cmd('merge_filters', {'layer_name': 'grp'}), "layer group",
            "merge_filters on a group")
        print("PASS: locked layers refuse filters; groups take them but can't be merged into")

        # Reading filters leaves the image alone (#145 item 4): the layer copy they
        # are read from goes into a scratch image, not this image's undo history.
        ok(cmd('add_filter', {'layer_name': 'inner', 'operation': 'gegl:gaussian-blur'}),
           "add_filter in a group")
        py("_lf_img.clean_all()", "_lf_count = len(Gimp.get_images())")
        for layer in ('red', 'grp', 'inner'):
            check(filters(layer), f"list_filters {layer} found no filters")
        check(py("print(_lf_img.is_dirty(), len(Gimp.get_images()) - _lf_count)")
              == "False 0", "list_filters marked the image dirty or left an image behind")
        # A group's copy is RGB, which an indexed image would refuse.
        py("_lf_idx = Gimp.Image.new(20, 20, Gimp.ImageBaseType.INDEXED)",
           "_lf_ig = Gimp.GroupLayer.new(_lf_idx, 'igrp')",
           "_lf_idx.insert_layer(_lf_ig, None, 0)",
           "_lf_idx.insert_layer(Gimp.Layer.new(_lf_idx, 'i', 20, 20, "
           "Gimp.ImageType.INDEXEDA_IMAGE, 100, Gimp.LayerMode.NORMAL), _lf_ig, 0)",
           "_lf_if = Gimp.DrawableFilter.new(_lf_ig, 'gegl:gaussian-blur', 'b')",
           "_lf_if.update()", "_lf_ig.append_filter(_lf_if)",
           "_lf_idx.clean_all()", "_lf_count = len(Gimp.get_images())")
        try:
            idx = int(py("print(next(i for i, im in enumerate(Gimp.get_images()) "
                         "if im.get_id() == _lf_idx.get_id()))"))
            r = send({'type': 'list_filters', 'params': {'image_index': idx, 'layer_name': 'igrp'}})
            check(ok(r, "list_filters on a group in an indexed image")['filters'],
                  "list_filters on a group in an indexed image found no filters")
            check(py("print(_lf_idx.is_dirty(), len(Gimp.get_images()) - _lf_count)")
                  == "False 0", "list_filters marked an indexed image dirty")
        finally:
            py("_lf_idx.delete()")
        print("PASS: list_filters leaves the image clean, also for groups and indexed images")

        # grow_layer enlarges a layer, but not a text layer or a locked position.
        py("_lf_small = _lf_layer('small', None, 20, 20)", "_lf_small.set_offsets(30, 25)")
        g = ok(cmd('add_filter', {'layer_name': 'small', 'operation': 'gegl:dropshadow',
                                  'grow_layer': True}), "add_filter grow_layer")
        check(g['layer_grown'] and py("print(_lf_small.get_offsets()[1:], _lf_small.get_width(),"
                                      " _lf_small.get_height())") == "(0, 0) 120 80",
              "grow_layer did not enlarge the layer to the canvas")
        # A layer without alpha gets it, so the added area is transparent and the
        # shadow (40 px right and down) is drawn past the old edges.
        py("_lf_opaque = Gimp.Layer.new(_lf_img, 'opaque', 20, 20, Gimp.ImageType.RGB_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL)",
           "_lf_img.insert_layer(_lf_opaque, None, 0)", "_lf_opaque.set_offsets(5, 5)",
           "_lf_opaque.fill(Gimp.FillType.WHITE)")
        ok(cmd('add_filter', {'layer_name': 'opaque', 'operation': 'gegl:dropshadow',
                              'properties': {'x': 40, 'y': 40, 'radius': 0, 'opacity': 1.0},
                              'grow_layer': True}), "grow_layer on a layer without alpha")
        check(py("print(_lf_opaque.has_alpha(), _lf_opaque.get_pixel(110, 70).get_rgba()[3])")
              == "True 0.0", "grow_layer made the added area of a layer without alpha opaque")
        check(py("_f = _lf_img.duplicate(); _fl = _f.flatten()",
                 "print(_fl.get_pixel(55, 55).get_rgba()[0] < 0.5)", "_f.delete()") == "True",
              "grow_layer's shadow was cut off at the old edges")
        # An active layer mask is refused (GIMP would fill its new area with black and
        # hide the effect there); a turned-off one is grown with the layer.
        py("_lf_masked = _lf_layer('masked', None, 20, 20)", "_lf_masked.set_offsets(30, 25)",
           "_lf_masked.add_mask(_lf_masked.create_mask(Gimp.AddMaskType.WHITE))")
        err(cmd('add_filter', {'layer_name': 'masked', 'operation': 'gegl:dropshadow',
                               'grow_layer': True}), "layer mask", "grow_layer on a masked layer")
        check(py("print(_lf_masked.get_width(), len(_lf_masked.get_filters()))") == "20 0",
              "a refused grow_layer changed the masked layer")
        py("_lf_masked.set_apply_mask(False)")
        ok(cmd('add_filter', {'layer_name': 'masked', 'operation': 'gegl:dropshadow',
                              'grow_layer': True}), "grow_layer with the mask turned off")
        check(py("print(_lf_masked.get_width(), _lf_masked.get_mask().get_width())")
              == "120 120", "grow_layer did not grow a layer whose mask is turned off")
        # A failed add leaves the layer's size alone.
        py("_lf_keep = _lf_layer('keep', None, 20, 20)", "_lf_keep.set_offsets(30, 25)")
        err(cmd('add_filter', {'layer_name': 'keep', 'operation': 'gimp:colorize',
                               'properties': {'hue': 0.5, 'color': '#ff0000'},
                               'grow_layer': True}), "didn't keep",
            "colorize with a hue its color disagrees with")
        check(py("print(_lf_keep.get_width(), _lf_keep.get_offsets()[1:],"
                 " len(_lf_keep.get_filters()))") == "20 (30, 25) 0",
              "a failed add_filter left the layer grown or the filter on it")
        # GObject's underscore spelling of a property works and is reported by its name.
        a = ok(cmd('add_filter', {'layer_name': 'keep', 'operation': 'gegl:gaussian-blur',
                                  'properties': {'std_dev_x': 3}}), "add_filter std_dev_x")
        check(a['properties']['std-dev-x'] == 3.0, "std_dev_x was not applied", a)
        ok(cmd('remove_filter', {'filter_id': a['id']}, image=False), "remove std_dev_x filter")
        py("_lf_pos = _lf_layer('pos', None, 20, 20)", "_lf_pos.set_lock_position(True)")
        err(cmd('add_filter', {'layer_name': 'pos', 'operation': 'gegl:dropshadow',
                               'grow_layer': True}), "position and size locked",
            "grow_layer on a locked position")
        check(py("print(_lf_pos.get_width(), len(_lf_pos.get_filters()))") == "20 0",
              "a refused grow_layer changed the layer")
        py("_lf_txt = Gimp.TextLayer.new(_lf_img, 'Hi', Gimp.context_get_font(), 20,"
           " Gimp.Unit.pixel())",
           "_lf_img.insert_layer(_lf_txt, None, 0)",
           "_lf_txt.set_offsets(30, 25)",
           "_lf_txt.set_name('Title')")
        err(cmd('add_filter', {'layer_name': 'Title', 'operation': 'gegl:dropshadow',
                               'grow_layer': True}), "layer group", "grow_layer on a text layer")
        check(py("print(_lf_txt.get_width() < 120, len(_lf_txt.get_filters()))") == "True 0",
              "a refused grow_layer changed the text layer")
        print("PASS: grow_layer enlarges layers; refuses text layers and locked positions")

        # The text-layer recipe from docs/best_practices.md: the filter goes on a group,
        # draws past the text box, and the text stays editable. It runs in a function,
        # so its names (image, text, ...) don't replace a user's in the shared context.
        py("def _lf_recipe(image):\n"
           "    text = next(l for l in image.get_layers() if l.get_name() == 'Title')\n"
           "    group = Gimp.GroupLayer.new(image, 'Title glow')\n"
           "    image.insert_layer(group, text.get_parent(), image.get_item_position(text))\n"
           "    pad = Gimp.Layer.new(image, 'pad', image.get_width(), image.get_height(),"
           " Gimp.ImageType.RGBA_IMAGE, 100, Gimp.LayerMode.NORMAL)\n"
           "    image.insert_layer(pad, group, 0)\n"
           "    pad.fill(Gimp.FillType.TRANSPARENT)\n"
           "    image.reorder_item(text, group, 0)",
           "_lf_recipe(_lf_img)")
        ok(cmd('add_filter', {'layer_name': 'Title glow', 'operation': 'gegl:dropshadow',
                              'properties': {'x': 40, 'y': 30, 'radius': 0, 'opacity': 1.0}}),
           "add_filter on the recipe's group")
        # The shadow's corner lies outside the text layer's box.
        box = json.loads(py("print(json.dumps([*_lf_txt.get_offsets()[1:],"
                            " _lf_txt.get_width(), _lf_txt.get_height()]))"))
        ok(cmd('edit_text', {'layer_name': 'Title', 'text': 'Hey'}), "edit_text in the group")
        check(py("print(_lf_txt.get_text())") == "Hey", "the recipe's text is not editable")
        # The middle of the shadow (offset 40 px right), outside the text layer's box.
        shadow_x = box[0] + 40 + box[2] // 2
        check(box[0] + box[2] < shadow_x < 120 and py(
            "_f = _lf_img.duplicate(); _fl = _f.flatten()",
            f"print(any(_fl.get_pixel({shadow_x}, y).get_rgba()[0] < 0.5 for y in range(80)))",
            "_f.delete()") == "True", "the group's shadow was cut off at the text box", box)
        print("PASS: the text-layer recipe keeps the text editable and the shadow uncut")

        # merge_filters, and the apply_* tools next to live filters
        ok(cmd('apply_gaussian_blur', {'layer_name': 'red', 'radius': 2}),
           "apply_gaussian_blur on a layer with live filters")
        check(len(filters('red')) == 2, "apply_gaussian_blur changed the live filters")
        hid = ok(cmd('add_filter', {'layer_name': 'red', 'operation': 'gegl:invert-linear',
                                    'visible': False}), "add_filter hidden")
        # Read after apply_gaussian_blur, which changed this pixel itself.
        unmerged = py("print(json.dumps(list(_lf_red.get_pixel(41, 21).get_rgba())))")
        m = ok(cmd('merge_filters', {'layer_name': 'red'}), "merge_filters")
        check(m['merged'] == 2 and m['hidden_kept'] == 1
              and [f['id'] for f in filters('red')] == [hid['id']], "merge_filters", m)
        after = py("print(json.dumps(list(_lf_red.get_pixel(41, 21).get_rgba())))")
        check(after != unmerged, "merge_filters did not change the pixels", after)
        err(cmd('merge_filters', {'layer_name': 'red'}), "hidden",
            "merge_filters with only hidden filters")
        ok(cmd('remove_filter', {'filter_id': hid['id']}, image=False), "remove hidden")
        err(cmd('merge_filters', {'layer_name': 'red'}), "no filters",
            "merge_filters with no filters")
        print("PASS: merge_filters applies the visible filters and keeps hidden ones; "
              "apply_* still works next to them")
        return 0
    finally:
        # Each step on its own, so one failure doesn't skip the others.
        try:
            if os.path.exists(xcf):
                os.remove(xcf)
        except OSError as e:
            print(f"  (cleanup) could not remove {xcf}: {e}", file=sys.stderr)
        if made_image:
            for what, code in (
                    ("the loaded XCF", "if _lf_loaded is not None and _lf_loaded.is_valid():\n"
                                       "    _lf_loaded.delete()"),
                    ("the test image", "_lf_img.delete()")):
                try:
                    py(code)
                except (SystemExit, OSError):
                    print(f"  (cleanup) could not delete {what}", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
