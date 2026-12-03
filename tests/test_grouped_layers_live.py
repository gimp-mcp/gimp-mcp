#!/usr/bin/env python3
"""Live test for layers inside layer groups (#131).

Builds an image with this layer tree (top first):
    top
    grp/        (group)
      a
      b
      sub/      (group)
        deep
    bottom
and checks that:
- layer_name finds grouped layers (set_layer_properties, fill_layer, rename_layer,
  delete_layer), and an unknown name is still an error;
- reorder_layer moves a grouped layer within its group, also two levels deep,
  and leaves the top-level stack alone;
- reorder_layer to the position a layer already has (also after GIMP clamps it)
  leaves the image unchanged and not marked as changed (#136);
- duplicate_layer puts the copy of a grouped layer directly above it, in its group;
- layer_index still counts only top-level layers;
- reorder_layer with no layer given moves the selected grouped layer within its group;
- apply_drop_shadow puts the shadow of a grouped layer directly below it, in its group.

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


def cmd(t, params=None):
    """Send a {type, params} tool command for the test image."""
    params = dict(params or {}, image_index=image_index())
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


def image_index():
    """Return the current index of the test image in Gimp.get_images()."""
    return int(py("print(next(i for i, im in enumerate(Gimp.get_images()) "
                  "if im.get_id() == _grp_img.get_id()))"))


def tree():
    """Return the layer tree as nested lists: a name, or [group name, children]."""
    return json.loads(py(
        "def _grp_tree(ls):\n"
        "    return [[l.get_name(), _grp_tree(l.get_children())] if l.is_group_layer()"
        " else l.get_name() for l in ls]",
        "print(json.dumps(_grp_tree(_grp_img.get_layers())))"))


def layer_by_name(name):
    """A Python expression for the named layer anywhere in the test image's tree."""
    return (f"next(l for l in _grp_img.get_layers() + [c for g in _grp_img.get_layers()"
            f" if g.is_group_layer() for c in g.get_children()] + _grp_sub.get_children()"
            f" if l.get_name() == {name!r})")


def main():
    made_image = False
    try:
        py("import json",
           "_grp_img = Gimp.Image.new(40, 30, Gimp.ImageBaseType.RGB)",
           "def _grp_layer(name, parent, pos):\n"
           "    _l = Gimp.Layer.new(_grp_img, name, 40, 30, Gimp.ImageType.RGBA_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL)\n"
           "    _grp_img.insert_layer(_l, parent, pos)\n"
           "    return _l")
        made_image = True
        py("_grp_layer('bottom', None, 0)",
           "_grp_g = Gimp.GroupLayer.new(_grp_img, 'grp')",
           "_grp_img.insert_layer(_grp_g, None, 0)",
           "_grp_sub = Gimp.GroupLayer.new(_grp_img, 'sub')",
           "_grp_img.insert_layer(_grp_sub, _grp_g, 0)",
           "_grp_layer('deep', _grp_sub, 0)",
           "_grp_layer('b', _grp_g, 0)",
           "_grp_layer('a', _grp_g, 0)",
           "_grp_layer('top', None, 0)",
           "_grp_img.set_selected_layers([_grp_img.get_layers()[0]])")
        start = ['top', ['grp', ['a', 'b', ['sub', ['deep']]]], 'bottom']
        check(tree() == start, "setup failed", tree())

        # layer_name finds grouped layers.
        ok(cmd('set_layer_properties', {'layer_name': 'b', 'opacity': 40}),
           "set_layer_properties on a grouped layer")
        check(py(f"print({layer_by_name('b')}.get_opacity())") == "40.0",
              "set_layer_properties changed the wrong layer")
        ok(cmd('fill_layer', {'layer_name': 'deep', 'color': '#ff0000'}),
           "fill_layer two groups deep")
        rgba = json.loads(py(f"print(json.dumps(list({layer_by_name('deep')}"
                             ".get_pixel(5, 5).get_rgba())))"))
        check(rgba == [1.0, 0.0, 0.0, 1.0], "fill_layer did not fill 'deep'", rgba)
        r = cmd('set_layer_properties', {'layer_name': 'nope', 'opacity': 10})
        check(r.get('status') == 'error' and "Layer 'nope' not found" in r.get('error', ''),
              "an unknown layer_name was not an error", r)
        check(tree() == start, "the lookups changed the tree", tree())
        print("PASS: layer_name finds layers inside groups; unknown names are errors")

        # reorder_layer stays inside the group.
        ok(cmd('reorder_layer', {'layer_name': 'a', 'new_position': 1}), "reorder_layer 'a'")
        check(tree() == ['top', ['grp', ['b', 'a', ['sub', ['deep']]]], 'bottom'],
              "reorder_layer moved 'a' out of its group or misplaced it", tree())
        ok(cmd('reorder_layer', {'layer_name': 'sub', 'new_position': 0}),
           "reorder_layer 'sub'")
        check(tree() == ['top', ['grp', [['sub', ['deep']], 'b', 'a']], 'bottom'],
              "reorder_layer moved 'sub' out of its group or misplaced it", tree())
        ok(cmd('reorder_layer', {'layer_name': 'deep', 'new_position': 5}),
           "reorder_layer 'deep'")
        check(tree() == ['top', ['grp', [['sub', ['deep']], 'b', 'a']], 'bottom'],
              "reorder_layer moved 'deep' out of its group", tree())
        ok(cmd('reorder_layer', {'layer_name': 'top', 'new_position': 2}),
           "reorder_layer 'top'")
        check(tree() == [['grp', [['sub', ['deep']], 'b', 'a']], 'bottom', 'top'],
              "reorder_layer misplaced a top-level layer", tree())
        print("PASS: reorder_layer keeps grouped layers in their group")

        # A move to where the layer already is changes nothing, also when GIMP
        # clamps the position (negative = top, past the end = bottom) (#136).
        before = tree()
        for name, pos in (('a', 2), ('a', 9), ('sub', 0), ('sub', -1), ('deep', 0),
                          ('deep', 5), ('top', 2), ('top', 50), ('grp', 0), ('grp', -3)):
            py("_grp_img.clean_all()")
            ok(cmd('reorder_layer', {'layer_name': name, 'new_position': pos}),
               f"reorder_layer {name!r} to {pos}")
            check(tree() == before, f"reorder_layer {name!r} to {pos} moved a layer", tree())
            check(py("print(_grp_img.is_dirty())") == "False",
                  f"reorder_layer {name!r} to {pos} marked the image as changed")
        print("PASS: reorder_layer to the layer's own position leaves the image unchanged")

        # duplicate_layer puts the copy directly above the source, in its group.
        r = cmd('duplicate_layer', {'layer_name': 'a'})
        ok(r, "duplicate_layer 'a'")
        copy = r['results']['layer_name']
        check(tree() == [['grp', [['sub', ['deep']], 'b', copy, 'a']], 'bottom', 'top'],
              "duplicate_layer put the copy elsewhere", tree())
        print("PASS: duplicate_layer puts the copy above the source, in its group")

        # layer_index counts top-level layers only: 1 is 'bottom', 3 is out of range.
        ok(cmd('set_layer_properties', {'layer_index': 1, 'opacity': 70}),
           "set_layer_properties by layer_index")
        check(py(f"print({layer_by_name('bottom')}.get_opacity())") == "70.0",
              "layer_index 1 did not reach 'bottom'")
        r = cmd('set_layer_properties', {'layer_index': 3, 'opacity': 70})
        check(r.get('status') == 'error' and 'out of range' in r.get('error', ''),
              "layer_index 3 was not out of range", r)
        print("PASS: layer_index counts only top-level layers")

        # reorder_layer with no layer given moves the selected layer, in its group.
        py(f"_grp_img.set_selected_layers([{layer_by_name('a')}])")
        ok(cmd('reorder_layer', {'new_position': 0}), "reorder_layer of the selected layer")
        check(tree() == [['grp', ['a', ['sub', ['deep']], 'b', copy]], 'bottom', 'top'],
              "reorder_layer moved the selected grouped layer out of its group", tree())
        print("PASS: reorder_layer keeps the selected grouped layer in its group")

        # apply_drop_shadow puts the shadow directly below the source, in its group.
        ok(cmd('fill_layer', {'layer_name': 'b', 'color': '#00ff00'}), "fill_layer 'b'")
        ok(cmd('apply_drop_shadow', {'layer_name': 'b', 'blur_radius': 2}),
           "apply_drop_shadow on a grouped layer")
        t = tree()
        kids = t[0][1] if isinstance(t[0], list) else None
        check(kids is not None and len(kids) == 5 and kids[:3] == ['a', ['sub', ['deep']], 'b']
              and kids[4] == copy and isinstance(kids[3], str)
              and t[1:] == ['bottom', 'top'],
              "apply_drop_shadow put the shadow elsewhere", t)
        shadow = kids[3]
        print("PASS: apply_drop_shadow puts the shadow below the source, in its group")

        # rename_layer and delete_layer by name.
        ok(cmd('rename_layer', {'old_name': copy, 'new_name': 'a2'}), "rename_layer")
        ok(cmd('delete_layer', {'layer_name': 'b'}), "delete_layer 'b'")
        check(tree() == [['grp', ['a', ['sub', ['deep']], shadow, 'a2']], 'bottom', 'top'],
              "rename_layer or delete_layer did the wrong thing", tree())
        print("PASS: rename_layer and delete_layer work on grouped layers")
        return 0
    finally:
        if made_image:
            try:
                py("_grp_img.delete()")
            except (SystemExit, OSError):
                print("  (cleanup) could not delete the test image", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
