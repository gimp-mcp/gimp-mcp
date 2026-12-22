#!/usr/bin/env python3
"""Regression test for issue #90: failed PDB calls must not report success.

Gimp.Procedure.run() does not raise when GIMP rejects a call; it returns a
value array whose first value is a Gimp.PDBStatusType. The plug-in's
_run_pdb() must turn a non-SUCCESS status into an exception, and
_lookup_pdb() must raise for a missing procedure, so handlers return
{"status": "error"} instead of a false success. Call sites that have a real
alternative for a missing procedure (_blur's GEGL filter) must still use it. Direct libgimp calls (edit_fill,
image.crop, ...) return False instead of raising, and handlers must report
that as an error too (#115).

Stubs gi.repository so the plugin imports without a running GIMP.
Exits 0 on pass, 1 on fail.
"""
import importlib.util
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.join(HERE, os.pardir, "gimp-mcp-plugin.py")


class Status:
    """Stand-in for a Gimp.PDBStatusType value (a GEnum with value_nick)."""

    def __init__(self, nick):
        self.value_nick = nick


SUCCESS = Status("success")
EXECUTION_ERROR = Status("execution-error")

# Procedures the fake PDB knows, and what running each returns:
# name -> (status, error message or None). Set per scenario.
PDB_PROCS = {}
CALLS = []  # (what, detail) records of side effects, cleared per scenario
CONFIG = {}  # properties set on the most recently created procedure config
# What direct libgimp calls (edit_fill, image.crop, ...) return.
# libgimp returns False instead of raising when GIMP rejects the call (#115).
DIRECT_OK = {"value": True}
# What image.flatten() / merge_visible_layers() return: a layer, or None when
# GIMP rejects the call.
ITEM_RESULT = {"value": "merged-layer"}

# Ranges of number arguments the tools check values against (#152, #160), as
# GIMP 3.2.8 reports them. 2 ** 31 - 1 and G_MAXDOUBLE mean unbounded.
MAX_DOUBLE = 1.7976931348623157e308
PDB_ARG_RANGES = {
    "gimp-drawable-hue-saturation": {
        "hue-offset": (-180.0, 180.0), "lightness": (-100.0, 100.0),
        "saturation": (-100.0, 100.0)},
    "gimp-drawable-color-balance": {
        "cyan-red": (-100.0, 100.0), "magenta-green": (-100.0, 100.0),
        "yellow-blue": (-100.0, 100.0)},
}
GEGL_RANGES = {
    "gegl:gaussian-blur": {"std-dev-x": (0.0, 1500.0), "std-dev-y": (0.0, 1500.0)},
    "gegl:unsharp-mask": {"std-dev": (0.0, 1500.0), "scale": (0.0, 300.0),
                          "threshold": (0.0, 1.0)},
    "gegl:noise-reduction": {"iterations": (0, 32)},
    "gegl:pixelize": {"size-x": (1, 2 ** 31 - 1), "size-y": (1, 2 ** 31 - 1)},
    "gegl:emboss": {"azimuth": (0.0, 360.0), "elevation": (0.0, 180.0), "depth": (1, 100)},
    "gegl:vignette": {"softness": (0.0, 1.0), "radius": (0.0, MAX_DOUBLE)},
    "gegl:noise-hsv": {"value-distance": (0.0, 1.0)},
}


class FakePspec:
    """Stand-in for a number GParamSpec: name, minimum, maximum."""

    def __init__(self, name, bounds):
        self.name = name
        self.minimum, self.maximum = bounds


class FakePspecArray:
    """Stand-in for the array Gimp.DrawableFilter.operation_get_pspecs() returns."""

    def __init__(self, pspecs):
        self._pspecs = pspecs

    def length(self):
        return len(self._pspecs)

    def index(self, i):
        return self._pspecs[i]


class FakeLayer:
    def get_name(self):
        return "merged"

    def get_id(self):
        return 7

    # A visible, opaque layer, as the bitmap preview needs one to render
    def get_visible(self):
        return True

    def get_opacity(self):
        return 100.0

    # Covering the top-left corner of the 100x100 canvas, with no filters
    def get_offsets(self):
        return (True, 0, 0)

    def get_width(self):
        return 10

    def get_height(self):
        return 10

    def get_filters(self):
        return []

    def is_group(self):
        return False

    # An RGB layer: curves may change any of its color channels, and desaturate
    # runs on it.
    def is_gray(self):
        return False

    def is_indexed(self):
        return False

    # Unlocked, at the top level: the tools may change its pixels.
    def get_lock_content(self):
        return False

    def get_parent(self):
        return None

    def set_offsets(self, *a):
        CALLS.append(("layer", "set_offsets", a))
        return True

    def delete(self):
        CALLS.append(("layer", "delete"))

    def resize_to_image_size(self):
        CALLS.append(("layer", "resize_to_image_size"))
        return True

    def has_alpha(self):
        return MERGED_ALPHA["has_alpha"]

    def add_alpha(self):
        CALLS.append(("layer", "add_alpha"))
        return True

    def histogram(self, channel, start, end):
        CALLS.append(("layer", "histogram", channel, start, end))
        return (True, 0.0, 0.0, 0.0, 100.0, MERGED_ALPHA["translucent"], 0.0)


# Whether the visible layer of an export copy has alpha, and how many pixels
# of the layer it is merged into are below full opacity (#16).
MERGED_ALPHA = {"has_alpha": True, "translucent": 0.0}


class HiddenLayer(FakeLayer):
    """A second layer, which merge_visible_layers() leaves in the image."""

    def get_id(self):
        return 8

    def get_visible(self):
        return False


class LockedLayer(FakeLayer):
    """A visible layer with "Lock pixels" on."""

    def get_lock_content(self):
        return True

    def set_lock_content(self, locked):
        CALLS.append(("layer", "set_lock_content", locked))
        return True


class MergedLayer(FakeLayer):
    """The new layer merge_visible_layers() makes from the visible layers."""

    def get_id(self):
        return 9


class FakeValueArray:
    """Stand-in for Gimp.ValueArray as returned by Gimp.Procedure.run()."""

    def __init__(self, *values):
        self._values = values

    def index(self, i):
        return self._values[i]

    def length(self):
        return len(self._values)


class FakeProc:
    """Stand-in for Gimp.Procedure that returns a preset status."""

    def __init__(self, name, status, message=None):
        self._name, self._status, self._message = name, status, message

    def get_name(self):
        return self._name

    def find_argument(self, name):
        bounds = PDB_ARG_RANGES.get(self._name, {}).get(name)
        return FakePspec(name, bounds) if bounds else None

    def create_config(self):
        CONFIG.clear()
        return types.SimpleNamespace(set_property=CONFIG.__setitem__)

    def run(self, cfg):
        CALLS.append(("run", self._name))
        if self._message is None:
            return FakeValueArray(self._status)
        return FakeValueArray(self._status, self._message)


class FakePDB:
    last_error = None

    def get_last_error(self):
        return FakePDB.last_error

    def lookup_procedure(self, name):
        if name not in PDB_PROCS:
            return None
        status, message = PDB_PROCS[name]
        return FakeProc(name, status, message)


class FakeDrawable(FakeLayer):
    """Drawable whose curves_spline() returns a preset result, as libgimp does."""

    def __init__(self, curves_result):
        self.curves_result = curves_result

    def curves_spline(self, channel, points):
        CALLS.append(("curves_spline", self.curves_result))
        return self.curves_result


PRECISIONS = []  # precisions passed to Gimp.Image.new_with_precision
TEMP_IMAGES = []  # images the plug-in creates (new or duplicate), to check cleanup


class FakeImage:
    deleted = False

    def _direct(self, what):
        CALLS.append(("image", what))
        return DIRECT_OK["value"]

    def crop(self, *a):
        return self._direct("crop")

    def scale(self, *a):
        return self._direct("scale")

    def flip(self, *a):
        return self._direct("flip")

    def flatten(self):
        CALLS.append(("image", "flatten"))
        return ITEM_RESULT["value"]

    def merge_visible_layers(self, merge_type):
        CALLS.append(("image", "merge"))
        return FakeLayer() if ITEM_RESULT["value"] is not None else None

    def duplicate(self):
        CALLS.append(("image", "duplicate"))
        dup = FakeImage()
        TEMP_IMAGES.append(dup)
        return dup

    def delete(self):
        CALLS.append(("image", "delete"))
        self.deleted = True

    def get_base_type(self):
        return 0

    def get_precision(self):
        return 150  # U8_NON_LINEAR

    def insert_layer(self, *a):
        pass

    def remove_layer(self, layer):
        CALLS.append(("image", "remove_layer", layer))

    def get_width(self):
        return 100

    def get_height(self):
        return 100

    def get_id(self):
        return 1

    def select_rectangle(self, *a):
        CALLS.append(("select", "rectangle"))

    def select_ellipse(self, *a):
        CALLS.append(("select", "ellipse"))

    def undo_disable(self):
        CALLS.append(("image", "undo_disable"))
        return True

    def undo_group_start(self):
        pass

    def undo_group_end(self):
        pass

    def get_selected_layers(self):
        return [FakeLayer()]

    def get_selected_channels(self):
        return []

    def get_selected_paths(self):
        return []

    def get_layers(self):
        return [FakeLayer()]

    def get_item_position(self, item):
        return 0


class UnnamedImage(FakeImage):
    def get_file(self) -> None:
        return None


class ImageWithHiddenLayer(FakeImage):
    """An image with a visible and a hidden layer.

    merge_visible_layers() replaces the visible layer with a new MergedLayer,
    or, as GIMP does when the visible layers are all off the canvas, returns
    an existing layer (merge_returns "visible" or "hidden") and changes nothing.
    """

    def __init__(self, precision=150, merge_returns="new", locked=False):
        self.precision = precision
        self.merge_returns = merge_returns
        self.locked = locked
        self.merged = False

    def duplicate(self):
        CALLS.append(("image", "duplicate"))
        dup = ImageWithHiddenLayer(self.precision, self.merge_returns, self.locked)
        TEMP_IMAGES.append(dup)
        return dup

    def get_precision(self):
        return self.precision

    def merge_visible_layers(self, merge_type):
        CALLS.append(("image", "merge"))
        if self.merge_returns == "visible":
            return FakeLayer()
        if self.merge_returns == "hidden":
            return HiddenLayer()
        self.merged = True
        return MergedLayer()

    def get_layers(self):
        if self.merged:
            return [MergedLayer(), HiddenLayer()]
        return [LockedLayer() if self.locked else FakeLayer(), HiddenLayer()]


class LayerlessImage(FakeImage):
    """An image without layers. As in GIMP 3.2, flatten() on it returns None."""

    def get_layers(self):
        return []

    def flatten(self):
        CALLS.append(("image", "flatten"))
        return None


OPEN_IMAGE = FakeImage()  # the image the user has open


def install_gi_stub():
    """Install a fake gi.repository with just enough of Gimp to run the handlers."""
    gi = types.ModuleType("gi")
    gi.require_version = lambda *a, **k: None
    repository = types.ModuleType("gi.repository")

    class Gimp:
        MAX_IMAGE_SIZE = 524288

        class PlugIn:
            __gtype__ = "stub-gtype"

        class RunMode:
            INTERACTIVE, NONINTERACTIVE = 0, 1

        class PDBStatusType:
            pass

        class DesaturateMode:
            LUMINANCE, LUMA, AVERAGE, LIGHTNESS = range(4)

        class HistogramChannel:
            VALUE, RED, GREEN, BLUE, ALPHA = range(5)

        class StrokeMethod:
            LINE = 0

        class ChannelOps:
            REPLACE = 2

        class InterpolationType:
            NONE, LINEAR, CUBIC = range(3)

        class OrientationType:
            HORIZONTAL, VERTICAL = range(2)

        class MergeType:
            CLIP_TO_IMAGE = 1

        class FillType:
            FOREGROUND, BACKGROUND, TRANSPARENT, PATTERN = range(4)

        class Selection:
            @staticmethod
            def none(image):
                CALLS.append(("select", "none"))

            @staticmethod
            def all(image):
                CALLS.append(("select", "all"))

            @staticmethod
            def bounds(image):
                # Non-empty selection so _fill_selection proceeds to edit_fill.
                return (True, True, 0, 0, 1, 1)

            @staticmethod
            def is_empty(image):
                # fill_layer: no selection to keep, so it clears its own.
                return True

        class DrawableFilter:
            @staticmethod
            def operation_get_pspecs(op_name):
                return FakePspecArray([FakePspec(name, bounds) for name, bounds
                                       in GEGL_RANGES.get(op_name, {}).items()])

        class Drawable:
            @staticmethod
            def edit_fill(drawable, fill_type):
                CALLS.append(("edit_fill", fill_type))
                return DIRECT_OK["value"]

        @staticmethod
        def pencil(drawable, coords):
            CALLS.append(("pencil", coords))
            return DIRECT_OK["value"]

        @staticmethod
        def context_set_foreground(color):
            pass

        @staticmethod
        def context_set_feather(feather):
            pass

        @staticmethod
        def context_set_antialias(antialias):
            pass

        @staticmethod
        def context_set_brush_size(size):
            pass

        @staticmethod
        def context_set_stroke_method(method):
            pass

        @staticmethod
        def context_set_line_width(width):
            pass

        @staticmethod
        def context_push():
            pass

        @staticmethod
        def context_set_interpolation(interpolation):
            pass

        @staticmethod
        def context_pop():
            pass

        @staticmethod
        def main(gtype, argv):
            pass

        @staticmethod
        def get_pdb():
            return FakePDB()

        @staticmethod
        def get_images():
            return [OPEN_IMAGE]

        class Image:
            @staticmethod
            def new(width, height, base_type):
                img = FakeImage()
                TEMP_IMAGES.append(img)
                return img

            @staticmethod
            def new_with_precision(width, height, base_type, precision):
                PRECISIONS.append(precision)
                return Gimp.Image.new(width, height, base_type)

        @staticmethod
        def Precision(value):
            return value

        class Layer:
            @staticmethod
            def new(*a):
                return "region-layer"

            @staticmethod
            def new_from_visible(image, dest_image, name):
                CALLS.append(("layer", "new_from_visible", image, dest_image))
                return FakeLayer()

            @staticmethod
            def resize(layer, width, height, offx, offy):
                CALLS.append(("layer", "resize", layer, width, height, offx, offy))
                return True

        class LayerMode:
            NORMAL = 28

        class ImageBaseType:
            RGB, GRAY, INDEXED = range(3)

        @staticmethod
        def displays_flush():
            pass

    Gimp.PDBStatusType.SUCCESS = SUCCESS
    Gimp.PDBStatusType.EXECUTION_ERROR = EXECUTION_ERROR

    class GLib:
        class Error(Exception):
            pass

        @staticmethod
        def dgettext(domain, msg):
            return msg

    class GObject:
        class ParamFlags:
            READWRITE = 0

    class Gio:
        class File:
            @staticmethod
            def new_for_path(path):
                return path

    repository.Gimp, repository.GLib, repository.GObject = Gimp, GLib, GObject
    repository.Gio = Gio
    # Gegl.Color is a class, as in GIMP: the plugin checks isinstance(x, Gegl.Color).
    repository.Gegl = types.SimpleNamespace(
        Color=type("Color", (), {"new": staticmethod(lambda s: s)}))
    gi.repository = repository
    sys.modules["gi"] = gi
    sys.modules["gi.repository"] = repository


def load_plugin():
    """Import gimp-mcp-plugin.py as a module (its file name has a hyphen)."""
    spec = importlib.util.spec_from_file_location("gimp_mcp_plugin", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def raises(fn, *needles):
    """Return None if fn() raises RuntimeError mentioning every needle, else a reason."""
    try:
        fn()
    except RuntimeError as e:
        missing = [n for n in needles if n not in str(e)]
        return f"error {str(e)!r} lacks {missing}" if missing else None
    except Exception as e:
        return f"raised {type(e).__name__}: {e}"
    return "did not raise"


def scenario(procs):
    """Reset the fake PDB to `procs` and clear recorded calls."""
    PDB_PROCS.clear()
    PDB_PROCS.update(procs)
    CALLS.clear()


def main():
    install_gi_stub()
    mod = load_plugin()
    plugin = mod.MCPPlugin()
    failures = []

    def check(name, problem):
        print(f"{'FAIL' if problem else 'PASS'}: {name}" + (f" ({problem})" if problem else ""))
        if problem:
            failures.append(name)

    # _run_pdb
    ok = FakeProc("p-ok", SUCCESS)
    result = plugin._run_pdb(ok, ok.create_config())
    check("_run_pdb returns the result on SUCCESS",
          None if result.index(0) is SUCCESS else f"got {result.index(0)}")

    bad = FakeProc("p-bad", EXECUTION_ERROR, "Item 'Background' is locked")
    check("_run_pdb raises with the procedure name, status and GIMP's message",
          raises(lambda: plugin._run_pdb(bad, bad.create_config()),
                 "p-bad", "execution-error", "is locked"))

    bare = FakeProc("p-bare", EXECUTION_ERROR)
    check("_run_pdb raises when GIMP gives no message",
          raises(lambda: plugin._run_pdb(bare, bare.create_config()), "p-bare", "execution-error"))

    # _lookup_pdb
    scenario({})
    check("_lookup_pdb raises for a missing procedure",
          raises(lambda: plugin._lookup_pdb("gimp-nope"), "gimp-nope", "not found"))

    # A handler with no alternative: errors must reach the client.
    scenario({"gimp-drawable-desaturate": (SUCCESS, None)})
    r = plugin._desaturate({})
    check("desaturate reports success when GIMP succeeds",
          None if r["status"] == "success" else r.get("error"))

    scenario({"gimp-drawable-desaturate": (EXECUTION_ERROR, "Item 'Background' is locked")})
    r = plugin._desaturate({})
    check("desaturate reports an error when GIMP rejects the call",
          None if r["status"] == "error" and "is locked" in r["error"] else f"got {r}")

    scenario({})
    r = plugin._desaturate({})
    check("desaturate reports an error when the procedure is missing",
          None if r["status"] == "error" and "not found" in r["error"] else f"got {r}")

    # auto_levels has no fallback: an identity gimp-drawable-levels call would
    # report success without changing the image (#113).
    scenario({"gimp-drawable-levels": (SUCCESS, None)})
    r = plugin._auto_levels({})
    check("auto_levels reports an error when levels-stretch is missing",
          None if r["status"] == "error" and "gimp-drawable-levels-stretch" in r["error"]
          and not CALLS else f"got {r}, calls {CALLS}")

    scenario({"gimp-drawable-levels-stretch": (SUCCESS, None)})
    r = plugin._auto_levels({})
    check("auto_levels runs levels-stretch when GIMP has it",
          None if r["status"] == "success" and ("run", "gimp-drawable-levels-stretch") in CALLS
          else f"got {r}, calls {CALLS}")

    # Handlers with an alternative for a missing procedure must still use it.
    # Direct libgimp methods return False instead of raising (curves_spline).
    real_resolve = plugin._resolve_layer
    plugin._resolve_layer = lambda image, name, index: FakeDrawable(False)
    scenario({})
    FakePDB.last_error = "Item 'Background' (2) cannot be modified because its contents are locked"
    r = plugin._adjust_curves({})
    check("adjust_curves reports an error when curves_spline returns False",
          None if r["status"] == "error" and "contents are locked" in r["error"] else f"got {r}")
    FakePDB.last_error = None

    plugin._resolve_layer = lambda image, name, index: FakeDrawable(True)
    scenario({})
    r = plugin._adjust_curves({})
    check("adjust_curves reports success when curves_spline returns True",
          None if r["status"] == "success" else f"got {r}")
    plugin._resolve_layer = real_resolve

    # A failed stroke must still clear the temporary selection.
    plugin._push_paint_context = lambda opacity=100.0: None
    for handler, shape in (("_draw_rectangle", "rectangle"), ("_draw_ellipse", "ellipse")):
        scenario({"gimp-drawable-edit-stroke-selection": (EXECUTION_ERROR, "locked")})
        r = getattr(plugin, handler)({"width": 10, "height": 10})
        check(f"{handler[1:]} clears its selection when the stroke fails",
              None if r["status"] == "error" and CALLS[-1] == ("select", "none")
              and ("select", shape) in CALLS else f"got {r}, calls {CALLS}")

    scenario({})
    plugin._apply_gegl_filter = lambda image, drawable, op, props: CALLS.append(("gegl", op, props))
    r = plugin._blur({})
    check("blur falls back to the GEGL filter when plug-in-gauss is missing",
          None if r["status"] == "success"
          and any(c[0] == "gegl" and c[1] == "gegl:gaussian-blur" for c in CALLS)
          else f"got {r}, calls {CALLS}")

    scenario({"plug-in-gauss": (EXECUTION_ERROR, None)})
    r = plugin._blur({})
    check("blur reports an error when plug-in-gauss fails",
          None if r["status"] == "error" else f"got {r}")

    # apply_drop_shadow blurs its shadow layer the same way: it must take
    # the GEGL fallback when plug-in-gauss is missing, and report an error
    # when the plug-in runs and fails.
    real_resolve = plugin._resolve_layer
    # A 10x10 shadow at (30, 30) on the fake 100x100 canvas.
    shadow_at = {"x": 30, "y": 30}
    shadow = types.SimpleNamespace(set_lock_alpha=lambda v: None,
                                   set_lock_content=lambda v: None,
                                   set_lock_position=lambda v: None,
                                   get_mask=lambda: None,
                                   set_opacity=lambda v: None,
                                   get_offsets=lambda: types.SimpleNamespace(offset_x=shadow_at["x"],
                                                                             offset_y=shadow_at["y"]),
                                   set_offsets=lambda x, y: shadow_at.update(x=x, y=y) or True,
                                   set_name=lambda n: None,
                                   has_alpha=lambda: True,
                                   get_width=lambda: 10,
                                   get_height=lambda: 10,
                                   is_valid=lambda: True)
    plugin._resolve_layer = lambda image, name, index: types.SimpleNamespace(
        copy=lambda: shadow, is_group=lambda: False, get_parent=lambda: None)
    scenario({})
    r = plugin._apply_drop_shadow({"blur_radius": 7.5})
    check("apply_drop_shadow falls back to the GEGL filter when plug-in-gauss is missing",
          None if r["status"] == "success"
          and any(c[0] == "gegl" and c[1] == "gegl:gaussian-blur"
                  and c[2] == {"std-dev-x": 7.5, "std-dev-y": 7.5, "abyss-policy": "none"}
                  for c in CALLS)
          else f"got {r}, calls {CALLS}")
    # The shadow copy, moved by the default (5, 5) to (35, 35), is padded by
    # 3 radii before the blur, so the blur isn't cut off.
    resize = ("layer", "resize", shadow, 10 + 2 * 24, 10 + 2 * 24, 24, 24)
    blur = next((i for i, c in enumerate(CALLS) if c[0] == "gegl"), None)
    check("apply_drop_shadow pads the shadow layer before blurring",
          None if resize in CALLS and blur is not None and CALLS.index(resize) < blur
          else f"calls {CALLS}")

    # Each side is padded only up to the canvas edge: moved from (95, 0) to
    # (100, 5), the shadow gets no padding on the right and 5px at the top.
    shadow_at.update(x=95, y=0)
    scenario({})
    r = plugin._apply_drop_shadow({"blur_radius": 7.5})
    shadow_at.update(x=30, y=30)
    resize = ("layer", "resize", shadow, 10 + 24, 10 + 5 + 24, 24, 5)
    check("apply_drop_shadow pads each side only up to the canvas edge",
          None if r["status"] == "success" and resize in CALLS else f"got {r}, calls {CALLS}")

    scenario({"plug-in-gauss": (EXECUTION_ERROR, None)})
    r = plugin._apply_drop_shadow({})
    check("apply_drop_shadow reports an error when plug-in-gauss fails",
          None if r["status"] == "error" else f"got {r}")
    removed = ("image", "remove_layer", shadow)
    check("apply_drop_shadow removes the shadow layer when the blur fails",
          None if ("run", "plug-in-gauss") in CALLS and removed in CALLS
          and CALLS.index(("run", "plug-in-gauss")) < CALLS.index(removed)
          else f"calls {CALLS}")
    plugin._resolve_layer = real_resolve

    scenario({})
    r = plugin._save_xcf({"file_path": "/tmp/x.xcf"})
    # GIMP 3.2 has no Gimp.file_overwrite to fall back to (#163).
    check("save_xcf reports an error when gimp-xcf-save is missing",
          None if r["status"] == "error" and "'gimp-xcf-save' not found" in r["error"]
          else f"got {r}")

    scenario({"gimp-xcf-save": (SUCCESS, None)})
    r = plugin._save_xcf({"file_path": "/tmp/x.xcf"})
    check("save_xcf runs gimp-xcf-save non-interactively (its run-mode defaults to interactive)",
          None if r["status"] == "success"
          and CONFIG.get("run-mode") == mod.Gimp.RunMode.NONINTERACTIVE
          else f"got {r}, config {CONFIG}")

    scenario({"gimp-xcf-save": (EXECUTION_ERROR, "Permission denied")})
    r = plugin._save_xcf({"file_path": "/tmp/x.xcf"})
    check("save_xcf reports an error when gimp-xcf-save fails",
          None if r["status"] == "error" and "Permission denied" in r["error"] else f"got {r}")

    # Direct libgimp calls that return False must not report success (#115).
    DIRECT_OK["value"] = False
    FakePDB.last_error = "Item 'Background' (2) cannot be modified because its contents are locked"
    for handler, params in (("_fill_rectangle", {"width": 10, "height": 10}),
                            ("_fill_ellipse", {"width": 10, "height": 10})):
        scenario({})
        r = getattr(plugin, handler)(params)
        check(f"{handler[1:]} reports an error and clears its selection when the fill fails",
              None if r["status"] == "error" and "contents are locked" in r["error"]
              and CALLS[-1] == ("select", "none") else f"got {r}, calls {CALLS}")
    # fill_layer fills with no selection (the whole layer, also outside the
    # canvas), so with none to begin with it never touches the selection.
    scenario({})
    r = plugin._fill_layer({})
    check("fill_layer reports an error when the fill fails, and leaves no selection",
          None if r["status"] == "error" and "contents are locked" in r["error"]
          and not any(c[0] == "select" for c in CALLS) else f"got {r}, calls {CALLS}")

    for handler, params in (("_fill_selection", {}),
                            ("_draw_line", {"x2": 10, "y2": 10}),
                            ("_crop_to_rect", {"width": 10, "height": 10}),
                            ("_scale_image", {"width": 10, "height": 10}),
                            ("_flip_image", {})):
        scenario({})
        r = getattr(plugin, handler)(params)
        check(f"{handler[1:]} reports an error when its libgimp call returns False",
              None if r["status"] == "error" and "contents are locked" in r["error"]
              else f"got {r}, calls {CALLS}")
    FakePDB.last_error = None

    DIRECT_OK["value"] = True
    for handler, params in (("_fill_rectangle", {"width": 10, "height": 10}),
                            ("_crop_to_rect", {"width": 10, "height": 10})):
        scenario({})
        r = getattr(plugin, handler)(params)
        check(f"{handler[1:]} reports success when its libgimp call returns True",
              None if r["status"] == "success" else f"got {r}")

    # Calls that return an item give None when GIMP rejects them (#115).
    FakePDB.last_error = "Item 'Layer' (3) cannot be modified because its contents are locked"
    ITEM_RESULT["value"] = None
    scenario({})
    r = plugin._flatten_image({})
    check("flatten_image reports an error when flatten() returns None",
          None if r["status"] == "error" and "contents are locked" in r["error"] else f"got {r}")

    scenario({})
    r = plugin._merge_visible_layers({})
    check("merge_visible_layers reports an error when merge returns None",
          None if r["status"] == "error" and "contents are locked" in r["error"] else f"got {r}")

    # PNG merges its export copy, JPEG flattens it (#16): both fail the same way.
    for fmt, call in (("png", "merge"), ("jpeg", "flatten")):
        scenario({})
        problem = raises(lambda: plugin._export_to_path(FakeImage(), os.path.join(tempfile.mkdtemp(), f"x.{fmt}"),
                                                       fmt, 95, True),
                         "Flattening", "contents are locked")
        check(f"_export_to_path({fmt!r}) raises and deletes its copy when {call} fails",
              problem or (None if ("image", call) in CALLS and CALLS[-1] == ("image", "delete")
                          else f"calls {CALLS}"))
    ITEM_RESULT["value"] = "merged-layer"

    scenario({})
    r = plugin._merge_visible_layers({})
    check("merge_visible_layers reports success when merge returns a layer",
          None if r["status"] == "success" and r["results"]["layer_id"] == 7 else f"got {r}")

    # Temporary copies must still be deleted when a call on them fails.
    DIRECT_OK["value"] = False
    scenario({})
    r = plugin._export_social_media_kit({"output_dir": tempfile.mkdtemp(),
                                         "platforms": ["instagram_square"]})
    check("export_social_media_kit reports an error and deletes its copy when scaling fails",
          None if r["status"] == "error" and "Scaling the export copy" in r["error"]
          and CALLS[-1] == ("image", "delete") else f"got {r}, calls {CALLS}")

    scenario({})
    r = plugin._batch_resize({"scale_factor": 0.5})
    check("batch_resize reports an error when scaling an open image fails",
          None if r["status"] == "error" and "contents are locked" in r["error"] else f"got {r}")
    # The bitmap preview renders a region into one temporary image and scales
    # it in place; a failed scale must delete it, and never the open image.
    scenario({})
    TEMP_IMAGES.clear()
    r = plugin._get_current_image_bitmap({"region": {"origin_x": 0, "origin_y": 0, "width": 50,
                                                     "height": 50, "max_width": 10, "max_height": 10}})
    check("bitmap preview deletes its temporary image, not the open one, when scaling fails",
          None if r["status"] == "error" and "Scaling the preview copy" in r["error"]
          and len(TEMP_IMAGES) == 1 and all(i.deleted for i in TEMP_IMAGES)
          and not OPEN_IMAGE.deleted
          else f"got {r.get('error', r)}, temp deleted {[i.deleted for i in TEMP_IMAGES]}, "
               f"open deleted {OPEN_IMAGE.deleted}")
    DIRECT_OK["value"] = True
    FakePDB.last_error = None

    # Scaling fits the region inside the bounds, keeps its aspect ratio, never
    # goes below 1 pixel, and never enlarges: a bound above the size is the size. The region's own bounds win over the top-level
    # ones, which scale a region without bounds (get_state_snapshot relies on
    # that). Either bound may be given alone and limits only its own dimension;
    # a region with one bound of its own ignores the top-level ones. The
    # temporary image has the region's (or the full image's) size; expected
    # None means no scaling.
    # A working PNG export, so the success-path cases below can require success.
    png_export = {"file-png-export": (SUCCESS, None)}
    original = FakeImage.get_width, FakeImage.get_height, FakeImage.scale
    for use_region, (w, h), top_bounds, region_bounds, expected in (
            (True, (100, 60), None, (50, 50), (50, 30)),
            (True, (60, 100), None, (50, 50), (30, 50)),
            (True, (1, 100), None, (50, 50), (1, 50)),
            (True, (100, 1), None, (50, 50), (50, 1)),
            (True, (40, 30), None, (100, 100), None),
            (True, (40, 20), (20, 20), None, (20, 10)),
            (True, (40, 20), (20, 20), (8, 8), (8, 4)),
            (True, (40, 20), None, (10, None), (10, 5)),
            (True, (40, 20), None, (None, 5), (10, 5)),
            (True, (40, 20), (8, 8), (None, 5), (10, 5)),
            (True, (40, 20), (10, None), None, (10, 5)),
            (False, (1000, 500), None, None, None),
            (False, (1000, 500), (100, None), None, (100, 50)),
            (False, (1000, 500), (None, 100), None, (200, 100)),
            (False, (1000, 500), (100, 100), None, (100, 50)),
            (False, (500, 1000), (100, None), None, (100, 200)),
            # A bound equal to the image's size leaves it unscaled, and scaled
            # sizes are exact (float maths could come out a pixel short)
            (False, (51, 43), (51, None), None, None),
            (False, (1024, 93), (1024, None), None, None),
            (False, (2, 49), (None, 49), None, None),
            (False, (2, 49), (2, 49), None, None),
            (False, (125, 55), (100, None), None, (100, 44)),
            (False, (175, 75), (70, 70), None, (70, 30)),
            # Bounds never enlarge, so a lone bound can't blow up a thin image,
            # and one bound above the size leaves the other in charge
            (False, (1, 1000), (100, None), None, None),
            (False, (40, 20), (400, None), None, None),
            (False, (40, 30), (100, 100), None, None),
            (False, (40, 20), (400, 10), None, (20, 10)),
            (True, (40, 20), None, (10, 400), (10, 5)),
            (True, (40, 20), (512, 512), None, None)):
        scaled = []
        params = {}
        if use_region:
            params["region"] = {"origin_x": 0, "origin_y": 0, "width": w, "height": h}
        for target, bounds in ((params, top_bounds), (params.get("region"), region_bounds)):
            for key, value in zip(("max_width", "max_height"), bounds or ()):
                if value is not None:
                    target[key] = value
        open_w, open_h = (100, 100) if use_region else (w, h)
        FakeImage.get_width = lambda self, w=w, o=open_w: o if self is OPEN_IMAGE else w
        FakeImage.get_height = lambda self, h=h, o=open_h: o if self is OPEN_IMAGE else h
        FakeImage.scale = lambda self, *size, scaled=scaled: scaled.append(size) or True
        scenario(png_export)
        try:
            r = plugin._get_current_image_bitmap(params)
        finally:
            FakeImage.get_width, FakeImage.get_height, FakeImage.scale = original
        what = "region" if use_region else "full image"
        result = f"{expected[0]}x{expected[1]}" if expected else "unscaled"
        check(f"bitmap preview of a {w}x{h} {what} with bounds {top_bounds} (top level) and "
              f"{region_bounds} (region) is {result}",
              None if r["status"] == "success" and scaled == ([expected] if expected else [])
              else f"got {r.get('error', r['status'])}, scaled to {scaled}")

    # The bitmap preview rejects bad arguments and images with nothing visible
    # before it creates any temporary image.
    region = {"origin_x": 0, "origin_y": 0, "width": 10, "height": 10}
    for params, needle in (
            ({"image_index": -1}, "image_index must be a non-negative integer"),
            ({"image_index": 0.5}, "image_index must be a non-negative integer"),
            ({"image_index": True}, "image_index must be a non-negative integer"),
            ({"image_index": "-1"}, "image_index must be a non-negative integer"),
            ({"image_index": 3}, "out of range"),
            ({"max_width": 0, "max_height": 10}, "'max_width' must be at least 1"),
            ({"max_width": 10, "max_height": -1}, "'max_height' must be at least 1"),
            ({"max_width": 1.5, "max_height": 10}, "'max_width' must be of type int"),
            ({"max_width": True, "max_height": 10}, "'max_width' must be of type int"),
            ({"region": "0,0,10,10"}, "'region' must be an object"),
            ({"region": dict(region, width=0)}, "'width' must be at least 1"),
            ({"region": dict(region, height=True)}, "'height' must be of type int"),
            ({"region": dict(region, origin_x=-1)}, "'origin_x' must be at least 0"),
            ({"region": dict(region, max_width=0, max_height=5)}, "'max_width' must be at least 1"),
            ({"region": dict(region, max_width=5, max_height=-2)}, "'max_height' must be at least 1"),
            ({"region": {"origin_x": 0, "origin_y": 0}}, "(missing: width, height)"),
            # A region without its rectangle is an error, never the full image
            ({"region": {}}, "(missing: origin_x, origin_y, width, height)"),
            ({"region": {"max_width": 10, "max_height": 10}},
             "(missing: origin_x, origin_y, width, height)"),
            ({"max_width": 10, "region": {"max_height": 10}},
             "(missing: origin_x, origin_y, width, height)"),
            ({"region": dict(region, height=None)}, "(missing: height)"),
            ({"region": dict(region, origin_x=95)}, "Region bounds invalid")):
        TEMP_IMAGES.clear()
        r = plugin._get_current_image_bitmap(params)
        check(f"bitmap preview rejects {params}",
              None if r["status"] == "error" and needle in r["error"] and not TEMP_IMAGES
              else f"got {r}, temporary images {len(TEMP_IMAGES)}")

    class Filter:
        def __init__(self, visible=True):
            self.visible = visible

        def get_visible(self):
            return self.visible

    class Layer(FakeLayer):
        # at is the layer's offsets on the 100x100 canvas and size its width and height
        def __init__(self, visible=True, opacity=100.0, children=None, at=(0, 0), filters=(),
                     size=(10, 10)):
            self.visible, self.opacity, self.children = visible, opacity, children
            self.at, self.filters, self.size = at, list(filters), size

        def get_visible(self):
            return self.visible

        def get_opacity(self):
            return self.opacity

        def get_offsets(self):
            return (True, *self.at)

        def get_filters(self):
            return self.filters

        def get_width(self):
            return self.size[0]

        def get_height(self):
            return self.size[1]

        def is_group(self):
            return self.children is not None

        def get_children(self):
            return self.children

    for name, layers in (("no layers", []),
                         ("only hidden layers", [Layer(visible=False), Layer(visible=False)]),
                         ("only a 0%-opacity layer", [Layer(opacity=0.0)]),
                         ("an opaque layer inside a 0%-opacity group", [Layer(opacity=0.0, children=[Layer()])]),
                         ("an opaque layer inside a hidden group", [Layer(visible=False, children=[Layer()])]),
                         ("an empty group", [Layer(children=[])]),
                         # #141: layers entirely outside the canvas, touching only its edge
                         ("a layer beyond the bottom-right corner", [Layer(at=(100, 100))]),
                         ("a layer beyond the right edge", [Layer(at=(100, 0))]),
                         ("a layer just left of the canvas", [Layer(at=(-10, 0))]),
                         ("a layer just above the canvas", [Layer(at=(0, -10))]),
                         ("a layer just below the canvas", [Layer(at=(0, 100))]),
                         # Width and height are not mixed up: 5 wide, 20 high, ending at x=-10
                         ("a tall layer left of the canvas", [Layer(at=(-15, 0), size=(5, 20))]),
                         ("a hidden layer on the canvas and a visible one outside it",
                          [Layer(visible=False), Layer(at=(200, 0))]),
                         # The group's box spans the canvas, but no child touches it
                         ("a group whose children are left and right of the canvas",
                          [Layer(at=(-10, 0), size=(120, 10),
                                 children=[Layer(at=(-10, 0)), Layer(at=(100, 0))])]),
                         ("a layer outside the canvas with only a hidden filter",
                          [Layer(at=(-15, 0), filters=[Filter(visible=False)])])):
        OPEN_IMAGE.get_layers = lambda layers=layers: layers
        TEMP_IMAGES.clear()
        r = plugin._get_current_image_bitmap({})
        check(f"bitmap preview reports an error for an image with {name}",
              None if r["status"] == "error" and "No visible layers" in r["error"] and not TEMP_IMAGES
              else f"got {r}")
    del OPEN_IMAGE.get_layers

    for name, layers in (("a visible layer inside a visible group", [Layer(children=[Layer()])]),
                         ("a visible layer inside nested groups", [Layer(children=[Layer(children=[Layer()])])]),
                         ("a hidden layer above a visible one", [Layer(visible=False), Layer()]),
                         ("a layer partly over the top-left corner", [Layer(at=(-9, -9))]),
                         ("a layer partly over the bottom-right corner", [Layer(at=(99, 99))]),
                         ("a wide layer partly over the left edge", [Layer(at=(-15, 0), size=(20, 5))]),
                         ("a layer outside the canvas above one on it", [Layer(at=(200, 0)), Layer()]),
                         ("a group with one child on the canvas",
                          [Layer(children=[Layer(at=(-50, 0)), Layer(at=(50, 50))])]),
                         # A drop shadow can reach the canvas from outside it
                         ("a layer outside the canvas with a visible filter",
                          [Layer(at=(-15, 0), filters=[Filter(visible=False), Filter()])]),
                         # A group's box is its children's, here outside the canvas too
                         ("a layer outside the canvas inside a group with a visible filter",
                          [Layer(at=(-15, 0), filters=[Filter()],
                                 children=[Layer(at=(-15, 0), children=[Layer(at=(-15, 0))])])])):
        OPEN_IMAGE.get_layers = lambda layers=layers: layers
        TEMP_IMAGES.clear()
        scenario(png_export)
        r = plugin._get_current_image_bitmap({})
        check(f"bitmap preview renders an image with {name}",
              None if r["status"] == "success" and len(TEMP_IMAGES) == 1
              else f"got {r.get('error', r['status'])}, temporary images {len(TEMP_IMAGES)}")
    del OPEN_IMAGE.get_layers

    # On a 100x50 canvas, so its width and height are not mixed up either
    OPEN_IMAGE.get_height = lambda: 50
    for name, layers, renders in (("a layer just below the canvas", [Layer(at=(0, 50))], False),
                                  ("a layer near the right edge", [Layer(at=(85, 0))], True)):
        OPEN_IMAGE.get_layers = lambda layers=layers: layers
        TEMP_IMAGES.clear()
        scenario(png_export)
        r = plugin._get_current_image_bitmap({})
        check(f"bitmap preview of a 100x50 image with {name} "
              f"{'renders' if renders else 'reports an error'}",
              None if (r["status"] == "success") == renders
              and (renders or "No visible layers" in r["error"])
              else f"got {r.get('error', r['status'])}")
    del OPEN_IMAGE.get_layers, OPEN_IMAGE.get_height

    # When file-png-export fails (and Gimp.file_save, missing here), the last
    # fallback, gimp-file-save, must not run interactively: that is its
    # default, and it could open the export dialog and wait for it.
    scenario({"file-png-export": (EXECUTION_ERROR, "boom"), "gimp-file-save": (SUCCESS, None)})
    r = plugin._get_current_image_bitmap({})
    check("bitmap preview's gimp-file-save fallback runs non-interactively",
          None if ("run", "gimp-file-save") in CALLS
          and CONFIG.get("run-mode") == mod.Gimp.RunMode.NONINTERACTIVE
          else f"got {r.get('error', r['status'])}, calls {CALLS}, config {CONFIG}")

    # image_index picks which open image is rendered, full or region.
    second = FakeImage()
    get_images = mod.Gimp.get_images
    mod.Gimp.get_images = staticmethod(lambda: [OPEN_IMAGE, second])
    try:
        # A whole-number float or a digit string works, as for every other tool.
        for params in ({"image_index": 1}, {"image_index": 1.0}, {"image_index": "1"},
                       {"image_index": 1, "region": {"origin_x": 0, "origin_y": 0,
                                                     "width": 10, "height": 10}}):
            scenario(png_export)
            r = plugin._get_current_image_bitmap(params)
            rendered = [c[2] for c in CALLS if c[:2] == ("layer", "new_from_visible")]
            check(f"bitmap preview renders the second image for {params}",
                  None if r["status"] == "success" and rendered == [second]
                  else f"got {r.get('error', r['status'])}, rendered {rendered}")
    finally:
        mod.Gimp.get_images = get_images

    # _render_visible renders the source image into the temporary one, with
    # undo off, and moves the composite so the region's corner lands at (0, 0).
    CALLS.clear()
    TEMP_IMAGES.clear()
    temp = plugin._render_visible(OPEN_IMAGE, 5, 7, 10, 10)
    temp.delete()
    check("_render_visible renders the source into its temporary image, offset by the region",
          None if ("layer", "new_from_visible", OPEN_IMAGE, temp) in CALLS
          and ("layer", "set_offsets", (-5, -7)) in CALLS
          and ("image", "undo_disable") in CALLS else f"calls {CALLS}")

    # If the rendered layer can't be added, it isn't freed with the image, so
    # it is deleted on its own, and the image too.
    CALLS.clear()
    TEMP_IMAGES.clear()
    insert_layer = FakeImage.insert_layer
    FakeImage.insert_layer = lambda self, *a: False
    try:
        reason = raises(lambda: plugin._render_visible(OPEN_IMAGE, 0, 0, 10, 10), "Adding the visible layer")
    finally:
        FakeImage.insert_layer = insert_layer
    check("_render_visible deletes the layer and image when adding the layer fails",
          reason or (None if ("layer", "delete") in CALLS and len(TEMP_IMAGES) == 1
                     and all(i.deleted for i in TEMP_IMAGES)
                     else f"calls {CALLS}, temporary images {TEMP_IMAGES}"))

    # _render_visible renders 8-bit sources at 8 bits and anything deeper at
    # 16 bits (all PNG holds), always non-linear (sRGB): GIMP's Precision
    # values are 100 * type + 0 / 50 / 75.
    for source, expected in ((100, 150), (150, 150), (175, 150), (200, 250), (275, 250),
                             (350, 250), (500, 250), (600, 250), (675, 250), (700, 250)):
        PRECISIONS.clear()
        OPEN_IMAGE.get_precision = lambda source=source: source
        plugin._render_visible(OPEN_IMAGE, 0, 0, 10, 10).delete()
        check(f"_render_visible maps precision {source} to {expected}",
              None if PRECISIONS == [expected] else f"got {PRECISIONS}")
    del OPEN_IMAGE.get_precision

    # _export_to_path must use the GIMP 3 file-*-export procedures, and fail
    # instead of writing PNG data under another format's name (#64, item 5).
    out_dir = tempfile.mkdtemp()

    def export(fmt, quality=80, flatten=False, image=None):
        path = os.path.join(out_dir, f"x.{fmt}")
        with open(path, "wb") as f:
            f.write(b"12345")  # the fake procedure writes nothing; getsize needs a file
        return plugin._export_to_path(image or FakeImage(), path, fmt, quality, flatten)

    all_exports = {f"file-{f}-export": (SUCCESS, None) for f in ("png", "jpeg", "webp", "tiff", "bmp")}
    for fmt, proc_name, quality in (("png", "file-png-export", None),
                                    ("jpeg", "file-jpeg-export", 0.8),
                                    ("JPG", "file-jpeg-export", 0.8),
                                    ("webp", "file-webp-export", 80.0),
                                    ("tiff", "file-tiff-export", None),
                                    ("tif", "file-tiff-export", None),
                                    ("bmp", "file-bmp-export", None)):
        scenario(all_exports)
        try:
            size = export(fmt)
            problem = None
        except Exception as e:
            problem = f"raised {e}"
        runs = [c for c in CALLS if c[0] == "run"]
        check(f"_export_to_path({fmt!r}) runs {proc_name} with quality {quality}",
              problem or (None if size == 5 and runs == [("run", proc_name)]
                          and CONFIG.get("quality") == quality
                          and CONFIG.get("run-mode") == 1
                          else f"size {size}, runs {runs}, config {CONFIG}"))

    scenario({"file-png-export": (SUCCESS, None)})
    problem = raises(lambda: export("jpeg"), "file-jpeg-export", "not found")
    check("_export_to_path raises when the format's procedure is missing, without writing PNG",
          problem or (None if not any(c[0] == "run" for c in CALLS) else f"calls {CALLS}"))

    scenario(all_exports)
    problem = raises(lambda: export("gif", flatten=True), "Unsupported export format 'gif'", "png")
    check("_export_to_path raises for an unknown format before copying the image",
          problem or (None if not CALLS else f"calls {CALLS}"))

    for bad in (150, -1):
        scenario(all_exports)
        problem = raises(lambda: export("jpeg", quality=bad), "quality must be between 0 and 100")
        check(f"_export_to_path rejects JPEG quality {bad}",
              problem or (None if not CALLS else f"calls {CALLS}"))
    scenario(all_exports)
    try:
        export("png", quality=150)
        problem = None
    except Exception as e:
        problem = f"raised {e}"
    check("_export_to_path ignores quality for PNG",
          problem or (None if "quality" not in CONFIG and ("run", "file-png-export") in CALLS
                      else f"calls {CALLS}, config {CONFIG}"))

    scenario(all_exports)
    problem = raises(lambda: export("png", flatten=True, image=LayerlessImage()), "no layers")
    check("_export_to_path refuses an image without layers before copying it",
          problem or (None if not CALLS else f"calls {CALLS}"))

    # Flattening for a format with alpha merges the visible layers instead, so
    # transparent pixels stay transparent (#16), and flattens only an opaque
    # result. JPEG and BMP are flattened as before.
    def pre_export_calls():
        return [c[:2] for c in CALLS if c[0] in ("image", "layer", "select") and c[1] != "duplicate"]

    # A visible layer without alpha (an indexed image's) gets alpha before the
    # merge, or GIMP merges onto the background color. The hidden layer is left
    # alone until the merge, then removed. The histogram range ends below its
    # top bin: 256 bins at 8-bit, 1024 above.
    alpha = mod.Gimp.HistogramChannel.ALPHA
    for fmt in ("png", "webp", "tiff", "tif"):
        for has_alpha, translucent, flattened, precision, top in (
                (True, 5.0, False, 150, 254 / 255), (True, 0.0, True, 150, 254 / 255),
                (False, 5.0, False, 150, 254 / 255), (False, 0.0, True, 150, 254 / 255),
                (True, 5.0, False, 200, 1022 / 1023), (True, 0.0, True, 650, 1022 / 1023)):
            MERGED_ALPHA.update(has_alpha=has_alpha, translucent=translucent)
            scenario(all_exports)
            try:
                export(fmt, flatten=True, image=ImageWithHiddenLayer(precision))
                problem = None
            except Exception as e:
                problem = f"raised {e}"
            expected = [("layer", "add_alpha")] if not has_alpha else []
            expected += [("image", "merge"), ("image", "remove_layer"), ("layer", "resize_to_image_size"), ("select", "none"), ("layer", "histogram")]
            if flattened:
                expected.append(("image", "flatten"))
            expected.append(("image", "delete"))
            removed = [c[2] for c in CALLS if c[:2] == ("image", "remove_layer")]
            histograms = [c[2:] for c in CALLS if c[:2] == ("layer", "histogram")]
            check(f"_export_to_path({fmt!r}, flatten) at precision {precision}, visible layer with "
                  f"alpha={has_alpha}, {translucent:g} translucent pixels "
                  f"{'flattens' if flattened else 'keeps alpha'}",
                  problem or (None if pre_export_calls() == expected
                              and [type(layer) for layer in removed] == [HiddenLayer]
                              and histograms == [(alpha, 0.0, top)]
                              else f"calls {CALLS}"))
    MERGED_ALPHA.update(has_alpha=True, translucent=0.0)

    # add_alpha() refuses a layer with locked pixels, and the copy keeps the
    # lock, so the copy's layer is unlocked first.
    MERGED_ALPHA.update(has_alpha=False, translucent=5.0)
    scenario(all_exports)
    try:
        export("png", flatten=True, image=ImageWithHiddenLayer(locked=True))
        problem = None
    except Exception as e:
        problem = f"raised {e}"
    unlocks = [c for c in CALLS if c[:2] == ("layer", "set_lock_content")]
    check("_export_to_path('png', flatten) unlocks a locked layer of its copy before adding alpha",
          problem or (None if pre_export_calls()[:3] == [("layer", "set_lock_content"), ("layer", "add_alpha"),
                                                          ("image", "merge")]
                      and unlocks == [("layer", "set_lock_content", False)]
                      and ("run", "file-png-export") in CALLS else f"calls {CALLS}"))
    MERGED_ALPHA.update(has_alpha=True, translucent=0.0)

    class MergeFailsImage(FakeImage):
        def duplicate(self):
            CALLS.append(("image", "duplicate"))
            return MergeFailsImage()

        def merge_visible_layers(self, merge_type):
            CALLS.append(("image", "merge"))
            return None

    scenario(all_exports)
    try:
        export("png", flatten=True, image=MergeFailsImage())
        problem = None
    except Exception as e:
        problem = f"raised {e}"
    check("_export_to_path('png', flatten) flattens its copy when merging it fails",
          problem or (None if pre_export_calls() == [("image", "merge"), ("image", "flatten"), ("image", "delete")]
                      and ("run", "file-png-export") in CALLS else f"calls {CALLS}"))

    # With the visible layers all off the canvas, GIMP's merge returns the
    # selected layer, maybe a hidden one; exporting it would show that layer.
    for returned in ("visible", "hidden"):
        scenario(all_exports)
        try:
            export("png", flatten=True, image=ImageWithHiddenLayer(merge_returns=returned))
            problem = None
        except Exception as e:
            problem = f"raised {e}"
        check(f"_export_to_path('png', flatten) flattens its copy when merging returns an existing "
              f"{returned} layer",
              problem or (None if pre_export_calls() == [("image", "merge"), ("image", "flatten"),
                                                          ("image", "delete")]
                          and ("run", "file-png-export") in CALLS else f"calls {CALLS}"))

    for fmt in ("jpeg", "jpg", "bmp"):
        scenario(all_exports)
        export(fmt, flatten=True, image=ImageWithHiddenLayer())
        check(f"_export_to_path({fmt!r}, flatten) flattens its copy without merging",
              None if pre_export_calls() == [("image", "flatten"), ("image", "delete")] else f"calls {CALLS}")

    scenario(all_exports)
    export("png", flatten=False, image=ImageWithHiddenLayer())
    check("_export_to_path without flatten exports the image itself, unmerged",
          None if pre_export_calls() == [] and ("image", "duplicate") not in CALLS else f"calls {CALLS}")

    scenario(all_exports)
    with (
        patch.object(mod.Gimp, "get_images", return_value=[UnnamedImage()]),
        patch.object(FakeImage, "scale", return_value=True) as scale,
        patch.object(plugin, "_export_to_path") as writer,
    ):
        r = plugin._export_icon_sizes({"output_dir": out_dir, "platform": "ios"})
    sizes = {write.args[1]: resize.args for write, resize in
             zip(writer.call_args_list, scale.call_args_list, strict=True)}
    icon_path = os.path.join(out_dir, "icon_83.5@2x.png")
    check("export_icon_sizes scales the 83.5pt iOS icon to 167 pixels at 2x",
          None if r["status"] == "success" and sizes.get(icon_path) == (167, 167)
          and {"size": 167, "file_path": icon_path} in r["results"]["exported"]
          else f"got {r}, scaled sizes {sizes}")

    for kind, link in (("same path", None), ("symlink", os.symlink), ("hardlink", os.link),
                       ("symlink followed by ..", None)):
        with tempfile.TemporaryDirectory() as icon_dir:
            target = Path(icon_dir) / "icon_83.5@2x.png"
            source = Path(icon_dir) / "source.png" if link else target
            source.write_bytes(b"original")
            try:
                if link:
                    link(source, target)
                elif kind == "symlink followed by ..":
                    child = Path(icon_dir) / "other" / "child"
                    child.mkdir(parents=True)
                    alias = Path(icon_dir) / "alias"
                    alias.symlink_to(child, target_is_directory=True)
                    icon_dir = str(alias / "..")
            except (NotImplementedError, OSError) as exc:
                print(f"SKIP: cannot create {kind}: {exc}")
                continue
            scenario(all_exports)
            with (
                patch.object(OPEN_IMAGE, "get_file", create=True) as get_file,
                patch.object(plugin, "_export_to_path") as writer,
            ):
                get_file.return_value.get_path.return_value = str(source)
                r = plugin._export_icon_sizes({"output_dir": icon_dir, "platform": "ios"})
            check(f"export_icon_sizes detects a source collision ({kind}) before any export",
                  None if r["status"] == "error" and repr(str(target)) in r["error"]
                  and not writer.called and ("image", "duplicate") not in CALLS
                  else f"status {r['status']}, exports {writer.call_count}")

    with (
        tempfile.TemporaryDirectory(dir=".") as android_dir,
        patch.object(OPEN_IMAGE, "get_file", create=True) as get_file,
        patch.object(plugin, "_export_to_path") as writer,
    ):
        get_file.return_value.get_path.return_value = os.path.abspath(os.path.join(android_dir, "original.png"))
        relative_dir = os.path.relpath(android_dir)
        r = plugin._export_icon_sizes({"output_dir": os.path.join(relative_dir, "sub", "..")})
        last_icon = os.path.join(relative_dir, "icon_playstore_512.png")
        check("export_icon_sizes writes absolute Android paths and reports relative paths",
              None if r["status"] == "success" and writer.call_count == 6
              and writer.call_args.args[1] == os.path.abspath(last_icon)
              and r["results"]["exported"][-1]["file_path"] == last_icon
              else f"got {r}")

    # Tools exporting several files must reject a bad format before any work,
    # not report success with a per-image error list.
    for handler, params in (("_batch_export", {"format": "gif"}),
                            ("_export_icon_sizes", {"format": "gif"})):
        scenario(all_exports)
        new_dir = os.path.join(out_dir, handler)
        r = getattr(plugin, handler)(dict(params, output_dir=new_dir))
        check(f"{handler[1:]} reports an error for an unsupported format before doing any work",
              None if r["status"] == "error" and "Unsupported export format" in r["error"]
              and not CALLS and not os.path.exists(new_dir)
              else f"got {r}, calls {CALLS}, dir exists {os.path.exists(new_dir)}")

    scenario(all_exports)
    TEMP_IMAGES.clear()
    new_dir = os.path.join(out_dir, "web_optimized")
    r = plugin._export_web_optimized({"output_dir": new_dir, "jpeg_quality": 150})
    check("export_web_optimized rejects jpeg_quality 150 before doing any work",
          None if r["status"] == "error" and "quality must be between" in r["error"]
          and not CALLS and not TEMP_IMAGES and not os.path.exists(new_dir)
          else f"got {r}, calls {CALLS}, dir exists {os.path.exists(new_dir)}")

    scenario(all_exports)
    r = plugin._batch_export({"output_dir": os.path.join(out_dir, "bq"), "format": "webp",
                              "quality": 101})
    check("batch_export reports an error for quality 101",
          None if r["status"] == "error" and "quality must be between" in r["error"] else f"got {r}")

    scenario(all_exports)
    r = plugin._export_image({"file_path": os.path.join(out_dir, "x.gif"), "format": "gif"})
    check("export_image reports an error for an unsupported format",
          None if r["status"] == "error" and "Unsupported export format" in r["error"] else f"got {r}")

    for kind, link in (("symlink", os.symlink), ("hardlink", os.link)):
        with tempfile.TemporaryDirectory() as batch_dir:
            first = Path(batch_dir) / "image_0.png"
            second = Path(batch_dir) / "image_1.png"
            first.write_bytes(b"old export")
            try:
                link(first, second)
            except (NotImplementedError, OSError) as exc:
                print(f"SKIP: cannot create {kind}: {exc}")
                continue
            images = [UnnamedImage(), UnnamedImage()]

            def write_export(image: UnnamedImage, path: str, _fmt: str, _quality: int,
                             _flatten: bool) -> int:
                return Path(path).write_bytes(b"first" if image is images[0] else b"second")

            with (
                patch.object(mod.Gimp, "get_images", return_value=images),
                patch.object(plugin, "_export_to_path", side_effect=write_export) as writer,
            ):
                r = plugin._batch_export({"output_dir": batch_dir})

            result = r.get("results", {})
            errors = result.get("errors", [])
            check(f"batch_export skips a {kind} to the first export and preserves its contents",
                  None if r["status"] == "success" and result.get("count") == 1
                  and [item["file_path"] for item in result["exported"]] == [str(first)]
                  and len(errors) == 1 and errors[0]["index"] == 1
                  and all(repr(str(path)) in errors[0]["error"] for path in (first, second))
                  and writer.call_count == 1 and first.read_bytes() == second.read_bytes() == b"first"
                  else f"got {r}, export calls {writer.call_args_list}")

    print(f"\n{'FAILED' if failures else 'PASSED'}: {len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
