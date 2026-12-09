#!/usr/bin/env python3
"""Live test: every Gimp.LayerMode on layers, groups and filters (#153, #215, #218).

The plugin hardcodes which modes GIMP refuses or changes on a layer
(LAYER_REFUSED_MODES and the OVERLAY_LEGACY case in _blend_mode_from_string),
so run this after a GIMP upgrade. Checked with GIMP 3.2 (64 modes):

| Mode | set_mode on a plain layer | on a group |
|---|---|---|
| behind, behind-legacy, color-erase-legacy, replace, overwrite | refused, unchanged | same |
| pass-through | refused, unchanged | kept |
| overlay-legacy | accepted, becomes softlight-legacy | same |
| the other 57 | kept | kept |

A filter keeps every mode and its opacity.

Checks that:
1. GIMP itself still behaves as in the table (raw set_mode, no tools);
2. create_layer, and set_layer_properties on a plain layer and on a group,
   succeed exactly for the modes GIMP keeps there, leave the mode set on
   success, and leave the layer (mode, opacity, layer count) unchanged on error;
3. add_filter succeeds for every mode, and the filter has the mode and opacity.

Requires the GIMP MCP plugin running on localhost:9877 (GIMP_MCP_PORT
overrides the port). Exits 0 on pass, 1 on fail.
"""
import json
import os
import socket
import sys

HOST, PORT = '127.0.0.1', int(os.environ.get('GIMP_MCP_PORT', 9877))

REFUSED = {'behind', 'behind-legacy', 'color-erase-legacy', 'replace', 'overwrite'}
CHANGED = {'overlay-legacy': 'softlight-legacy'}
GROUP_ONLY = {'pass-through'}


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


def state(var):
    """[mode nick, opacity 0-100, layer count at every level] of a layer in the test image."""
    return json.loads(py(f"print(json.dumps([{var}.get_mode().value_nick, "
                         f"round({var}.get_opacity()), len(_BM.get_layers())"
                         f" + len(_BMG.get_children())]))"))


def reset(var):
    py(f"{var}.set_mode(Gimp.LayerMode.PASS_THROUGH if {var}.is_group() "
       f"else Gimp.LayerMode.NORMAL)", f"{var}.set_opacity(100)")


def expected(nick, group):
    """The mode GIMP 3.2 leaves after set_mode(nick), or None when it refuses it."""
    if nick in REFUSED or (nick in GROUP_ONLY and not group):
        return None
    return CHANGED.get(nick, nick)


def main():
    made = False
    try:
        py("_BM = Gimp.Image.new(32, 32, Gimp.ImageBaseType.RGB)")
        made = True
        py("_BMP = Gimp.Layer.new(_BM, 'plain', 32, 32, Gimp.ImageType.RGBA_IMAGE, 100,"
           " Gimp.LayerMode.NORMAL)",
           "_BM.insert_layer(_BMP, None, 0)",
           "_BMG = Gimp.GroupLayer.new(_BM, 'grp')",
           "_BM.insert_layer(_BMG, None, 0)",
           "_BM.insert_layer(Gimp.Layer.new(_BM, 'child', 32, 32, Gimp.ImageType.RGBA_IMAGE,"
           " 100, Gimp.LayerMode.NORMAL), _BMG, 0)")
        nicks = json.loads(py("print(json.dumps(sorted(m.value_nick for m in "
                              "Gimp.LayerMode.__enum_values__.values())))"))
        check(len(nicks) == 64, "GIMP no longer has 64 layer modes; check the new ones",
              len(nicks))
        idx = int(py("print([i.get_id() for i in Gimp.get_images()].index(_BM.get_id()))"))
        targets = (('_BMP', 'plain', False), ('_BMG', 'grp', True))

        # 1. GIMP itself, without the tools.
        changed = []
        for nick in nicks:
            for var, _, group in targets:
                reset(var)
                before = state(var)[0]
                ok = py(f"_m = [m for m in Gimp.LayerMode.__enum_values__.values()"
                        f" if m.value_nick == {nick!r}][0]",
                        f"print({var}.set_mode(_m))") == 'True'
                got = state(var)[0]
                want = expected(nick, group)
                if (ok, got) != ((want is not None), want if want is not None else before):
                    changed.append(f"{nick} on {var}: set_mode -> {ok}, mode {got}")
        check(not changed, "GIMP no longer treats these modes as the plugin expects; update "
              "LAYER_REFUSED_MODES / the OVERLAY_LEGACY case in gimp-mcp-plugin.py and this "
              "test's table", changed)
        print("PASS: GIMP refuses and changes the same layer modes as before")

        # 2. The layer tools agree with GIMP.
        problems = []
        for nick in nicks:
            name = nick.upper().replace('-', '_')
            # With the plain layer selected, create_layer adds its layer at the top level.
            py("_BM.set_selected_layers([_BMP])")
            before = state('_BMP')
            r = cmd('create_layer', {'image_index': idx, 'name': 'new', 'width': 8,
                                     'height': 8, 'blend_mode': name})
            if r.get('status') == 'success':
                got = py("_n = [l for l in _BM.get_layers() if l.get_name() == 'new'][0]",
                         "print(_n.get_mode().value_nick)", "_BM.remove_layer(_n)")
                if got != nick or expected(nick, False) != nick:
                    problems.append(f"create_layer {name}: success, layer has {got}")
            elif expected(nick, False) == nick or state('_BMP') != before:
                problems.append(f"create_layer {name}: error {r.get('error', '')[:80]!r}, "
                                f"plain layer and layer count {before} -> {state('_BMP')}")
            for var, layer, group in targets:
                reset(var)
                before = state(var)
                r = cmd('set_layer_properties', {'image_index': idx, 'layer_name': layer,
                                                 'blend_mode': name, 'opacity': 20})
                after = state(var)
                if r.get('status') == 'success':
                    if after[:2] != [nick, 20] or expected(nick, group) != nick:
                        problems.append(f"set_layer_properties {layer} {name}: success, "
                                        f"{after[:2]}")
                elif expected(nick, group) == nick or after != before:
                    problems.append(f"set_layer_properties {layer} {name}: error "
                                    f"{r.get('error', '')[:80]!r}, {before} -> {after}")
        check(not problems, "create_layer / set_layer_properties disagree with GIMP", problems)
        print("PASS: create_layer and set_layer_properties succeed exactly for the modes "
              "GIMP keeps, and change nothing on error")

        # 3. add_filter keeps every mode and the opacity.
        reset('_BMP')
        problems = []
        for nick in nicks:
            name = nick.upper().replace('-', '_')
            py("for _f in list(_BMP.get_filters()): _f.delete()")
            r = cmd('add_filter', {'operation': 'gegl:gaussian-blur', 'blend_mode': name,
                                   'opacity': 37, 'layer_name': 'plain', 'image_index': idx})
            got = json.loads(py("print(json.dumps([[f.get_blend_mode().value_nick,"
                                " round(f.get_opacity() * 100, 3)] for f in"
                                " _BMP.get_filters()]))"))
            if r.get('status') != 'success' or got != [[nick, 37]]:
                problems.append(f"add_filter {name}: {r.get('status')} "
                                f"{r.get('error', '')[:80]!r}, filters {got}")
        py("for _f in list(_BMP.get_filters()): _f.delete()")
        check(not problems, "add_filter doesn't keep every mode and opacity", problems)
        print(f"PASS: add_filter keeps all {len(nicks)} modes and the opacity")
        return 0
    finally:
        if made:
            try:
                py("_BM.delete() if _BM.is_valid() else None")
            except (SystemExit, OSError):
                print("  (cleanup) could not delete the test image", file=sys.stderr)


if __name__ == '__main__':
    sys.exit(main())
