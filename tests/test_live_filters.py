"""Offline test: the live (non-destructive) filter tools (#109).

Checks, with fake filters and property specs, that:
- property values are checked and converted by type (numbers, whole numbers,
  booleans, choices, GIMP enums, colors, text), and a bad one changes nothing;
  GIMP enums are read on PyGObject releases with and without __enum_values__;
- operation names are normalized, and blend modes, internal operations and
  operations needing a second input are refused;
- edit_filter sets the filter's current settings, blend mode and opacity again
  before update(), which would otherwise send stale or default values back to
  GIMP, and checks everything before it changes anything; current settings are
  read from a copy of the layer;
- add_filter deletes a filter GIMP didn't add, and grows the layer only after the
  filter is added and checked;
- merge_filters merges with merge_filters(), never merge_filter() on a filter in
  the stack (which leaves GIMP 3.2.8 to crash on the next merge).

Exits 0 on pass, 1 on fail.
"""
import enum
import types
import unittest
from unittest.mock import Mock, call, patch

from test_pdb_status import install_gi_stub, load_plugin


def pspec(gtype, value_type="gdouble", **attrs):
    """A fake GParamSpec of GType gtype."""
    spec = types.SimpleNamespace(__gtype__=types.SimpleNamespace(name=gtype),
                                 value_type=types.SimpleNamespace(name=value_type), **attrs)
    return spec


class Modes:
    """Gimp.LayerMode stand-in: each mode is its own name."""
    def __getattr__(self, name):
        return name


# GIMP's own list leaves out gegl:over and the other compositors, but has its
# blend modes and internal operations.
AVAILABLE = ["gegl:gaussian-blur", "gegl:dropshadow", "gegl:bump-map",
             "gimp:normal", "gimp:fill-source", "gimp:levels"]


class LiveFilterTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()
        gimp = self.module.Gimp
        drawable_filter = types.SimpleNamespace(
            operation_get_available=lambda: list(AVAILABLE), new=Mock())
        for name, value in (("DrawableFilter", drawable_filter), ("LayerMode", Modes())):
            p = patch.object(gimp, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.new_filter = drawable_filter.new
        flush = patch.object(gimp, "displays_flush", Mock(), create=True)
        flush.start()
        self.addCleanup(flush.stop)

    # ── property values ─────────────────────────────────────────────────────
    def value(self, spec, value):
        return self.plugin._filter_value("gegl:op", "prop", spec, value)

    def test_numbers_are_checked_against_their_range(self):
        spec = pspec("GParamDouble", minimum=0.0, maximum=10.0)
        self.assertEqual(self.value(spec, 4), 4.0)
        self.assertIsInstance(self.value(spec, 4), float)
        for bad in (11, -1, float("nan"), "5", True, None):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, self.value, spec, bad)

    def test_integers_take_whole_numbers_only(self):
        spec = pspec("GParamInt", "gint", minimum=1, maximum=100)
        self.assertEqual(self.value(spec, 8.0), 8)
        self.assertRaisesRegex(ValueError, "whole number", self.value, spec, 2.5)
        self.assertRaisesRegex(ValueError, "outside", self.value, spec, 0)

    def test_booleans_take_only_true_or_false(self):
        spec = pspec("GParamBoolean", "gboolean")
        self.assertIs(self.value(spec, False), False)
        self.assertRaises(ValueError, self.value, spec, 0)

    def test_choices_must_be_known_names(self):
        choice = Mock()
        choice.list_nicks.return_value = ["circle", "square"]
        with patch.object(self.module.Gimp, "param_spec_choice_get_choice",
                          Mock(return_value=choice), create=True):
            spec = pspec("GimpParamChoice", "gchararray")
            self.assertEqual(self.value(spec, "square"), "square")
            self.assertRaisesRegex(ValueError, "circle, square", self.value, spec, "blob")

    def test_gimp_enums_take_names_and_become_members_of_gimps_class(self):
        red = types.SimpleNamespace(value_nick="red")
        hue_range = types.SimpleNamespace(
            __gtype__=types.SimpleNamespace(name="GimpHueRange"),
            __enum_values__={0: types.SimpleNamespace(value_nick="all"), 1: red})

        class Spec:
            __gtype__ = types.SimpleNamespace(name="GParamEnum")
            value_type = types.SimpleNamespace(name="GimpHueRange")

            @property
            def enum_class(self):
                # PyGObject frees the class it makes here (see _enum_class).
                raise AssertionError("pspec.enum_class was used")

        with patch.object(self.module.Gimp, "HueRange", hue_range, create=True):
            self.assertIs(self.value(Spec(), "red"), red)
            self.assertRaisesRegex(ValueError, "all, red", self.value, Spec(), "pink")
        # An enum GIMP has no class for can't be set.
        other = pspec("GParamEnum", "GeglSomething")
        self.assertIsNone(self.plugin._pspec_kind(other))
        self.assertRaisesRegex(ValueError, "call_api", self.value, other, "x")

    def test_gimp_enums_without_enum_values_are_read_from_members(self):
        # PyGObject 3.51-3.52 made enums standard Python enums, without __enum_values__.
        class HueRange(enum.IntEnum):
            ALL = 0
            RED = 1

            @property
            def value_nick(self):
                return self.name.lower()

        HueRange.__gtype__ = types.SimpleNamespace(name="GimpHueRange")
        spec = pspec("GParamEnum", "GimpHueRange")
        with patch.object(self.module.Gimp, "HueRange", HueRange, create=True):
            self.assertIs(self.value(spec, "red"), HueRange.RED)
            self.assertRaisesRegex(ValueError, "all, red", self.value, spec, "pink")

    def test_colors_take_the_tools_color_formats(self):
        spec = pspec("GimpParamColor", "GeglColor")
        # The stub's Gegl.Color.new returns the hex it was given.
        self.assertEqual(self.value(spec, "orange"), "#ffa500")
        self.assertRaises(ValueError, self.value, spec, "not-a-color")

    def test_unsupported_types_point_to_call_api(self):
        spec = pspec("GimpParamCurve", "GimpCurve")
        self.assertRaisesRegex(ValueError, "call_api", self.value, spec, "x")

    def test_a_bad_property_changes_nothing(self):
        config = Mock()
        specs = {"a": pspec("GParamDouble", name="a", minimum=0.0, maximum=1.0)}
        config.find_property.side_effect = specs.get
        self.assertRaisesRegex(ValueError, "no property 'b'", self.plugin._filter_values,
                               "gegl:op", config, {"a": 0.5, "b": 1})
        self.assertRaisesRegex(ValueError, "must be an object", self.plugin._filter_values,
                               "gegl:op", config, [("a", 1)])
        config.set_property.assert_not_called()
        self.assertEqual(self.plugin._filter_values("gegl:op", config, None), [])

    # ── operations and blend modes ─────────────────────────────────────────
    def test_operation_names(self):
        self.assertEqual(self.plugin._filter_operation(" Gaussian-Blur "), "gegl:gaussian-blur")
        self.assertEqual(self.plugin._filter_operation("gimp:levels"), "gimp:levels")
        for bad in ("gegl:over", "gimp:normal", "gimp:fill-source", "gegl:bump-map",
                    "gegl:nope", "", None):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, self.plugin._filter_operation, bad)
        self.assertEqual(self.plugin._filter_operations(),
                         ["gegl:dropshadow", "gegl:gaussian-blur", "gimp:levels"])

    def test_blend_modes_and_opacity(self):
        self.assertEqual(self.plugin._filter_blend_mode("replace"), "REPLACE")
        self.assertEqual(self.plugin._filter_blend_mode("Hard Light"), "HARDLIGHT")
        self.assertRaisesRegex(ValueError, "or REPLACE", self.plugin._filter_blend_mode, "x")
        self.assertEqual(self.plugin._filter_opacity(60), 0.6)
        for bad in (-1, 101, float("nan"), "50", True):
            with self.subTest(bad=bad):
                self.assertRaises(ValueError, self.plugin._filter_opacity, bad)

    # ── edit_filter ────────────────────────────────────────────────────────
    def edit_setup(self):
        calls = Mock()
        image, layer, filtr = calls.image, calls.layer, calls.filter
        filtr.get_operation_name.return_value = "gegl:gaussian-blur"
        # The setters change what this process's update() sends; the getters ask
        # GIMP, which has what the last update() sent.
        self.gimp_filter = {"mode": "SCREEN", "opacity": 0.3}
        local = dict(self.gimp_filter)
        filtr.set_blend_mode.side_effect = lambda mode: local.__setitem__("mode", mode)
        filtr.set_opacity.side_effect = lambda opacity: local.__setitem__("opacity", opacity)
        filtr.update.side_effect = lambda: self.gimp_filter.update(local)
        filtr.get_blend_mode.side_effect = lambda: self.gimp_filter["mode"]
        filtr.get_opacity.side_effect = lambda: self.gimp_filter["opacity"]
        config = filtr.get_config.return_value
        config.find_property.side_effect = {
            "std-dev-x": pspec("GParamDouble", name="std-dev-x", minimum=0.0,
                               maximum=1500.0)}.get
        layer.get_lock_content.return_value = False
        layer.get_parent.return_value = None
        filtr.get_id.return_value = 7
        self.plugin._find_filter = Mock(return_value=(image, layer, filtr))
        self.plugin._filter_info = Mock(return_value={"id": 7})
        # GIMP's current values, which the process's cached config may lack;
        # after update() GIMP has whatever was set last on the config.
        self.gimp_has = {"std-dev-x": 6.0, "std-dev-y": 20.0}
        config.set_property.side_effect = self.gimp_has.__setitem__
        self.plugin._current_settings = Mock(side_effect=lambda layer: {7: dict(self.gimp_has)})
        return calls, config

    def test_edit_filter_keeps_the_current_settings_blend_mode_and_opacity(self):
        calls, config = self.edit_setup()
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        self.assertEqual(result["status"], "success", result)
        changes = [c for c in calls.mock_calls if c[0] in (
            "image.undo_group_start", "image.undo_group_end", "filter.set_blend_mode",
            "filter.set_opacity", "filter.update", "filter.get_config().set_property")]
        self.assertEqual(changes, [
            call.image.undo_group_start(),
            call.filter.get_config().set_property("std-dev-x", 6.0),
            call.filter.get_config().set_property("std-dev-y", 20.0),
            call.filter.get_config().set_property("std-dev-x", 12.0),
            call.filter.set_blend_mode("SCREEN"),
            call.filter.set_opacity(0.3),
            call.filter.update(),
            call.image.undo_group_end(),
        ])

    def scratch_copy(self, copy):
        """Have _current_settings copy the layer as copy; return the scratch image."""
        scratch = Mock()
        for target, name, value in (
                (self.module.Gimp.Image, "new_with_precision", Mock(return_value=scratch)),
                (self.module.Gimp.Layer, "new_from_drawable", Mock(return_value=copy))):
            p = patch.object(target, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)
        return scratch

    def test_current_settings_read_a_copy_of_the_layer(self):
        layer, fresh, copy = Mock(), Mock(), Mock()
        stale = Mock()
        stale.get_id.return_value = 7
        layer.get_filters.return_value = [stale]
        scratch = self.scratch_copy(copy)
        copy.get_filters.return_value = [fresh]
        y = pspec("GParamDouble")
        y.name = "std-dev-y"
        fresh.get_config.return_value.list_properties.return_value = [y]
        fresh.get_config.return_value.get_property.return_value = 20.0
        self.assertEqual(self.plugin._current_settings(layer), {7: {"std-dev-y": 20.0}})
        stale.get_config.assert_not_called()
        scratch.delete.assert_called_once_with()
        # A copy whose filters don't line up is an error; the copy is still deleted.
        scratch.reset_mock()
        copy.get_filters.return_value = []
        self.assertRaises(RuntimeError, self.plugin._current_settings, layer)
        scratch.delete.assert_called_once_with()

    def test_current_settings_refuse_a_stack_reordered_while_copying(self):
        layer, copy = Mock(), Mock()
        first, second = Mock(), Mock()
        first.get_id.return_value, second.get_id.return_value = 7, 8
        # GIMP reorders the two filters between get_filters() and the copy.
        layer.get_filters.side_effect = [[first, second], [second, first]]
        scratch = self.scratch_copy(copy)
        copy.get_filters.return_value = [Mock(), Mock()]
        self.assertRaisesRegex(RuntimeError, "changed while they were read",
                               self.plugin._current_settings, layer)
        scratch.delete.assert_called_once_with()

    def test_edit_filter_sets_new_blend_mode_and_opacity(self):
        calls, config = self.edit_setup()
        self.plugin._edit_filter({"filter_id": 7, "blend_mode": "multiply", "opacity": 50})
        calls.filter.set_blend_mode.assert_called_once_with("MULTIPLY")
        calls.filter.set_opacity.assert_called_once_with(0.5)

    def test_edit_filter_checks_everything_before_changing_anything(self):
        for params in ({"properties": {"std-dev-x": 12, "nope": 1}},
                       {"properties": {"std-dev-x": -1}},
                       {"properties": {"std-dev-x": 12}, "opacity": 200},
                       {"blend_mode": "sideways"},
                       {"visible": "yes"}):
            with self.subTest(params=params):
                calls, config = self.edit_setup()
                result = self.plugin._edit_filter(dict(params, filter_id=7))
                self.assertEqual(result["status"], "error", result)
                config.set_property.assert_not_called()
                calls.image.undo_group_start.assert_not_called()
                calls.filter.update.assert_not_called()

    def test_edit_filter_refuses_locked_pixels(self):
        calls, config = self.edit_setup()
        calls.layer.get_lock_content.return_value = True
        result = self.plugin._edit_filter({"filter_id": 7, "opacity": 10})
        self.assertIn("locked", result.get("error", ""))
        calls.image.undo_group_start.assert_not_called()

    def test_visibility_alone_skips_update(self):
        calls, config = self.edit_setup()
        self.plugin._edit_filter({"filter_id": 7, "visible": False})
        calls.filter.set_visible.assert_called_once_with(False)
        calls.filter.update.assert_not_called()

    # ── add_filter ─────────────────────────────────────────────────────────
    def add_setup(self, appended=True):
        calls = Mock()
        image, layer, filtr = calls.image, calls.layer, calls.filter
        layer.get_lock_content.return_value = False
        layer.get_parent.return_value = None
        layer.is_group.return_value = False
        layer.is_text_layer.return_value = False
        layer.get_lock_position.return_value = False
        layer.get_mask.return_value = None
        layer.get_name.return_value = "L"
        filtr.get_id.return_value = 5
        # As in GIMP, a filter removed from a layer stays valid (its undo keeps
        # it), so a second delete() would free it under the undo history.
        filtr.is_valid.return_value = True
        config = filtr.get_config.return_value
        config.find_property.side_effect = {
            "std-dev-x": pspec("GParamDouble", name="std-dev-x", minimum=0.0,
                               maximum=1500.0)}.get
        config.list_properties.return_value = []
        # GIMP keeps what was set, unless a test says otherwise.
        self.gimp_has = {}
        config.set_property.side_effect = self.gimp_has.__setitem__
        self.gimp_filter = {}
        filtr.set_blend_mode.side_effect = lambda mode: self.gimp_filter.__setitem__(
            "mode", mode)
        filtr.set_opacity.side_effect = lambda opacity: self.gimp_filter.__setitem__(
            "opacity", opacity)
        filtr.get_blend_mode.side_effect = lambda: self.gimp_filter["mode"]
        filtr.get_opacity.side_effect = lambda: self.gimp_filter["opacity"]
        other = Mock()
        other.get_id.return_value = 99
        layer.get_filters.return_value = [filtr, other] if appended else [other]
        self.new_filter.return_value = filtr
        self.plugin._get_image = Mock(return_value=image)
        self.plugin._resolve_layer = Mock(return_value=layer)
        self.plugin._filter_info = Mock(return_value={"id": 5})
        self.plugin._current_settings = Mock(side_effect=lambda layer: {5: dict(self.gimp_has)})
        self.plugin._grow_to_image = Mock(side_effect=lambda *a: calls.grow() or True)
        return calls

    def test_add_filter_grows_after_adding(self):
        calls = self.add_setup()
        result = self.plugin._add_filter({"operation": "gaussian-blur", "grow_layer": True,
                                          "properties": {"std-dev-x": 4}})
        self.assertEqual(result["status"], "success", result)
        self.assertTrue(result["results"]["layer_grown"])
        order = [c[0] for c in calls.mock_calls if c[0] in (
            "filter.update", "image.undo_group_start", "grow", "layer.append_filter",
            "image.undo_group_end")]
        self.assertEqual(order, ["filter.update", "image.undo_group_start",
                                 "layer.append_filter", "grow", "image.undo_group_end"])
        calls.filter.delete.assert_not_called()

    def test_a_failed_add_does_not_grow_the_layer(self):
        calls = self.add_setup()
        calls.filter.get_config.return_value.set_property.side_effect = (
            lambda key, value: self.gimp_has.__setitem__(key, 1.0))
        result = self.plugin._add_filter({"operation": "gaussian-blur", "grow_layer": True,
                                          "properties": {"std-dev-x": 4}})
        self.assertIn("GIMP has 1.0", result.get("error", ""))
        calls.grow.assert_not_called()
        calls.filter.delete.assert_called_once_with()
        # Inside the undo group, so GIMP's Undo doesn't bring the filter back.
        order = [c[0] for c in calls.mock_calls
                 if c[0] in ("filter.delete", "image.undo_group_end")]
        self.assertEqual(order, ["filter.delete", "image.undo_group_end"])

    def test_add_filter_removes_the_filter_when_grow_fails(self):
        calls = self.add_setup()
        calls.grow.side_effect = RuntimeError("Could not enlarge layer 'L'")
        result = self.plugin._add_filter({"operation": "gaussian-blur", "grow_layer": True})
        self.assertIn("Could not enlarge", result.get("error", ""))
        calls.filter.delete.assert_called_once_with()

    def test_add_filter_removes_the_filter_when_reading_it_back_fails(self):
        calls = self.add_setup()
        self.plugin._current_settings = Mock(side_effect=RuntimeError("Could not read"))
        result = self.plugin._add_filter({"operation": "gaussian-blur"})
        self.assertIn("Could not read", result.get("error", ""))
        calls.layer.append_filter.assert_called_once_with(calls.filter)
        calls.filter.delete.assert_called_once_with()
        calls.image.undo_group_end.assert_called_once_with()

    def test_add_filter_takes_null_as_not_given(self):
        calls = self.add_setup()
        result = self.plugin._add_filter({"operation": "gaussian-blur", "opacity": None,
                                          "visible": None, "grow_layer": None,
                                          "blend_mode": None, "name": None})
        self.assertEqual(result["status"], "success", result)
        calls.filter.set_opacity.assert_called_once_with(1.0)
        calls.filter.set_blend_mode.assert_called_once_with("REPLACE")
        calls.filter.set_visible.assert_not_called()
        self.assertFalse(result["results"]["layer_grown"])

    def test_add_filter_deletes_a_filter_gimp_did_not_add(self):
        calls = self.add_setup(appended=False)
        result = self.plugin._add_filter({"operation": "gaussian-blur"})
        self.assertIn("did not add", result.get("error", ""))
        calls.filter.delete.assert_called_once_with()

    def test_add_filter_deletes_the_filter_after_a_bad_property(self):
        calls = self.add_setup()
        result = self.plugin._add_filter({"operation": "gaussian-blur",
                                          "properties": {"std-dev-x": -5}})
        self.assertEqual(result["status"], "error")
        calls.filter.delete.assert_called_once_with()
        calls.layer.append_filter.assert_not_called()
        calls.image.undo_group_start.assert_not_called()

    def test_add_filter_refuses_grow_layer_on_a_group(self):
        calls = self.add_setup()
        calls.layer.is_group.return_value = True
        result = self.plugin._add_filter({"operation": "gaussian-blur", "grow_layer": True})
        self.assertIn("layer group", result.get("error", ""))
        self.new_filter.assert_not_called()

    def test_add_filter_refuses_grow_layer_on_a_text_layer(self):
        calls = self.add_setup()
        calls.layer.is_text_layer.return_value = True
        result = self.plugin._add_filter({"operation": "dropshadow", "grow_layer": True})
        self.assertIn("layer group", result.get("error", ""))
        self.new_filter.assert_not_called()
        calls.image.undo_group_start.assert_not_called()

    def test_add_filter_refuses_grow_layer_on_a_layer_with_an_active_mask(self):
        calls = self.add_setup()
        calls.layer.get_mask.return_value = Mock()
        calls.layer.get_apply_mask.return_value = True
        result = self.plugin._add_filter({"operation": "dropshadow", "grow_layer": True})
        self.assertIn("layer mask", result.get("error", ""))
        self.assertIn("layer group", result.get("error", ""))
        self.new_filter.assert_not_called()
        calls.grow.assert_not_called()
        # Without grow_layer, or with the mask turned off, the mask doesn't matter.
        self.assertEqual(self.plugin._add_filter({"operation": "dropshadow"})["status"],
                         "success")
        calls.layer.get_apply_mask.return_value = False
        result = self.plugin._add_filter({"operation": "dropshadow", "grow_layer": True})
        self.assertEqual(result["status"], "success", result)
        calls.grow.assert_called_once_with()

    def test_add_filter_refuses_grow_layer_on_a_locked_position(self):
        calls = self.add_setup()
        group = Mock()
        group.get_lock_position.return_value = True
        group.get_lock_content.return_value = False
        group.get_parent.return_value = None
        group.get_name.return_value = "G"
        calls.layer.get_parent.return_value = group
        result = self.plugin._add_filter({"operation": "dropshadow", "grow_layer": True})
        self.assertIn("group 'G', whose position and size are locked", result.get("error", ""))
        self.new_filter.assert_not_called()
        calls.image.undo_group_start.assert_not_called()
        # Without grow_layer the position lock doesn't matter.
        self.assertEqual(self.plugin._add_filter({"operation": "dropshadow"})["status"],
                         "success")

    def test_add_filter_removes_a_filter_whose_settings_gimp_changed(self):
        calls = self.add_setup()
        # GIMP ends up with another value than the one set.
        calls.filter.get_config.return_value.set_property.side_effect = (
            lambda key, value: self.gimp_has.__setitem__(key, 1.0))
        result = self.plugin._add_filter({"operation": "gaussian-blur",
                                          "properties": {"std-dev-x": 4}})
        self.assertIn("std-dev-x: asked 4.0, GIMP has 1.0", result.get("error", ""))
        calls.filter.delete.assert_called_once_with()
        calls.image.undo_group_end.assert_called_once_with()

    def test_add_filter_removes_a_filter_whose_blend_mode_gimp_changed(self):
        calls = self.add_setup()
        # GIMP ends up with another blend mode than the one set.
        calls.filter.get_blend_mode.side_effect = lambda: "NORMAL"
        result = self.plugin._add_filter({"operation": "gaussian-blur",
                                          "blend_mode": "multiply"})
        error = result.get("error", "")
        self.assertIn("so the filter wasn't added", error)
        self.assertIn("blend_mode: asked MULTIPLY, GIMP has NORMAL", error)
        calls.filter.delete.assert_called_once_with()
        calls.image.undo_group_end.assert_called_once_with()

    def test_add_filter_removes_a_filter_whose_opacity_gimp_changed(self):
        calls = self.add_setup()
        calls.filter.get_opacity.side_effect = lambda: 0.25
        result = self.plugin._add_filter({"operation": "gaussian-blur", "opacity": 90})
        self.assertIn("opacity: asked 90.0, GIMP has 25.0", result.get("error", ""))
        calls.filter.delete.assert_called_once_with()
        calls.image.undo_group_end.assert_called_once_with()

    def test_edit_filter_puts_the_filter_back_when_gimp_changes_a_value(self):
        calls, config = self.edit_setup()
        config.set_property.side_effect = lambda key, value: self.gimp_has.__setitem__(
            key, 1.0 if value == 12.0 else value)
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12},
                                           "opacity": 90})
        self.assertIn("std-dev-x: asked 12.0, GIMP has 1.0", result.get("error", ""))
        self.assertEqual(self.gimp_has, {"std-dev-x": 6.0, "std-dev-y": 20.0})
        self.assertEqual(calls.filter.set_opacity.call_args_list, [call(0.9), call(0.3)])
        self.assertEqual(calls.filter.update.call_count, 2)
        calls.image.undo_group_end.assert_called_once_with()

    def test_edit_filter_puts_the_filter_back_when_reading_it_back_fails(self):
        calls, config = self.edit_setup()
        reads = iter([True, False, True])

        def current_settings(layer):
            # The read before the edit works, the check after it fails, and the
            # check after putting the filter back works.
            if not next(reads):
                raise RuntimeError("Could not read the filters")
            return {7: dict(self.gimp_has)}
        self.plugin._current_settings = Mock(side_effect=current_settings)
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12},
                                           "opacity": 90})
        self.assertIn("Could not read the new settings back", result.get("error", ""))
        self.assertIn("settings, blend mode and opacity are back as they were: read back",
                      result.get("error", ""))
        self.assertIn("numbers to within a millionth, colors as 8-bit hex",
                      result.get("error", ""))
        self.assertIn("Blending Options", result.get("error", ""))
        self.assertEqual(self.gimp_has, {"std-dev-x": 6.0, "std-dev-y": 20.0})
        self.assertEqual(calls.filter.set_opacity.call_args_list, [call(0.9), call(0.3)])
        self.assertEqual(calls.filter.update.call_count, 2)
        calls.image.undo_group_end.assert_called_once_with()

    def test_edit_filter_says_when_gimp_does_not_take_the_old_settings_back(self):
        calls, config = self.edit_setup()
        # GIMP keeps neither the new value nor the old one put back.
        config.set_property.side_effect = lambda key, value: self.gimp_has.__setitem__(
            key, {12.0: 1.0, 6.0: 5.0}.get(value, value))
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        error = result.get("error", "")
        self.assertIn("std-dev-x: asked 12.0, GIMP has 1.0", error)
        self.assertIn("didn't work either (std-dev-x: asked 6.0, GIMP has 5.0)", error)
        self.assertIn("may have changed", error)
        self.assertNotIn("back as they were", error)
        self.assertEqual(calls.filter.update.call_count, 2)
        calls.image.undo_group_end.assert_called_once_with()

    def test_edit_filter_puts_the_filter_back_when_gimp_changes_the_opacity(self):
        calls, config = self.edit_setup()
        # GIMP ends up with another opacity than the one sent.
        update = calls.filter.update.side_effect
        calls.filter.update.side_effect = lambda: (
            update(), self.gimp_filter.__setitem__(
                "opacity", 0.25 if self.gimp_filter["opacity"] == 0.9 else
                self.gimp_filter["opacity"]))
        result = self.plugin._edit_filter({"filter_id": 7, "opacity": 90})
        self.assertIn("opacity: asked 90.0, GIMP has 25.0", result.get("error", ""))
        self.assertIn("are back as they were", result.get("error", ""))
        self.assertEqual(self.gimp_filter, {"mode": "SCREEN", "opacity": 0.3})

    def test_edit_filter_says_when_gimp_does_not_take_the_old_blend_mode_back(self):
        calls, config = self.edit_setup()
        # GIMP keeps neither the new blend mode nor the old one put back.
        update = calls.filter.update.side_effect
        calls.filter.update.side_effect = lambda: (
            update(), self.gimp_filter.__setitem__("mode", "NORMAL"))
        result = self.plugin._edit_filter({"filter_id": 7, "blend_mode": "multiply"})
        error = result.get("error", "")
        self.assertIn("blend_mode: asked MULTIPLY, GIMP has NORMAL", error)
        self.assertIn("didn't work either (blend_mode: asked SCREEN, GIMP has NORMAL)", error)
        self.assertIn("may have changed", error)

    def test_edit_filter_says_when_reading_the_old_settings_back_fails(self):
        calls, config = self.edit_setup()
        config.set_property.side_effect = lambda key, value: self.gimp_has.__setitem__(
            key, 1.0 if value == 12.0 else value)
        reads = iter([True, True, False])

        def current_settings(layer):
            if not next(reads):
                raise RuntimeError("no filters")
            return {7: dict(self.gimp_has)}
        self.plugin._current_settings = Mock(side_effect=current_settings)
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        self.assertIn("Restoring the previous settings failed too (no filters)",
                      result.get("error", ""))
        self.assertIn("may have changed", result.get("error", ""))

    def test_not_applied_accepts_float32_noise_across_a_rounding_boundary(self):
        # GIMP hands back colorize's values as float32: 0.1234565 comes back as
        # 0.12345650047..., which rounds to another sixth decimal.
        self.assertEqual(self.plugin._not_applied([("hue", 0.1234565)],
                                                  {"hue": 0.12345650047}), [])
        self.assertEqual(self.plugin._not_applied([("hue", 0.3)],
                                                  {"hue": 0.30000001192092896}), [])
        # A real difference is still one.
        self.assertEqual(self.plugin._not_applied([("hue", 0.3)], {"hue": 0.3001}),
                         ["hue: asked 0.3, GIMP has 0.3001"])

    def test_edit_filter_reports_the_settings_it_checked(self):
        calls, config = self.edit_setup()
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12},
                                           "visible": False})
        self.assertEqual(result["status"], "success", result)
        # Read once before the edit and once to check it; the check's read is reported,
        # so no read can fail after the edit has been checked.
        self.assertEqual(self.plugin._current_settings.call_count, 2)
        self.plugin._filter_info.assert_called_once_with(
            calls.filter, {"std-dev-x": 12.0, "std-dev-y": 20.0})

    def test_edit_filter_reads_nothing_after_a_visibility_change(self):
        calls, config = self.edit_setup()
        reads = []

        def current_settings(layer):
            reads.append(calls.filter.set_visible.called)
            return {7: dict(self.gimp_has)}
        self.plugin._current_settings = Mock(side_effect=current_settings)
        result = self.plugin._edit_filter({"filter_id": 7, "visible": False})
        self.assertEqual(result["status"], "success", result)
        # One read, before the change; it is the one reported.
        self.assertEqual(reads, [False])
        calls.filter.set_visible.assert_called_once_with(False)
        calls.filter.update.assert_not_called()
        self.plugin._filter_info.assert_called_once_with(
            calls.filter, {"std-dev-x": 6.0, "std-dev-y": 20.0})

    def test_a_colorize_edit_gimp_did_not_keep_suggests_adding_it_again(self):
        calls, config = self.edit_setup()
        calls.filter.get_operation_name.return_value = "gimp:colorize"
        config.set_property.side_effect = lambda key, value: self.gimp_has.__setitem__(
            key, 1.0 if value == 12.0 else value)
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        self.assertIn("isn't sRGB", result.get("error", ""))
        self.assertIn("add it again", result.get("error", ""))
        # Other operations don't get the hint.
        calls.filter.get_operation_name.return_value = "gegl:gaussian-blur"
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        self.assertIn("GIMP didn't keep", result.get("error", ""))
        self.assertNotIn("sRGB", result.get("error", ""))

    def test_edit_filter_says_when_putting_the_filter_back_fails(self):
        calls, config = self.edit_setup()
        config.set_property.side_effect = lambda key, value: self.gimp_has.__setitem__(
            key, 1.0 if value == 12.0 else value)
        calls.filter.update.side_effect = [None, RuntimeError("GIMP went away")]
        result = self.plugin._edit_filter({"filter_id": 7, "properties": {"std-dev-x": 12}})
        self.assertIn("may have changed", result.get("error", ""))
        self.assertIn("GIMP went away", result.get("error", ""))

    def test_property_aliases_use_the_property_name(self):
        config = Mock()
        spec = pspec("GParamDouble", name="std-dev-x", minimum=0.0, maximum=10.0)
        config.find_property.side_effect = {"std-dev-x": spec, "std_dev_x": spec}.get
        self.assertEqual(self.plugin._filter_values("gegl:op", config, {"std_dev_x": 3}),
                         [("std-dev-x", 3.0)])
        self.assertRaisesRegex(ValueError, "same property", self.plugin._filter_values,
                               "gegl:op", config, {"std_dev_x": 3, "std-dev-x": 4})

    def test_colorize_hue_also_sets_the_color_it_is_derived_from(self):
        values = self.plugin._linked_values(
            "gimp:colorize", [("hue", 0.0), ("saturation", 1.0)],
            {"hue": 0.5, "saturation": 0.5, "lightness": 0.0})
        self.assertEqual(values[:2], [("hue", 0.0), ("saturation", 1.0)])
        self.assertEqual(values[2][0], "color")
        # Pure red, as linear floats (the stub's Gegl.Color.new returns its argument).
        self.assertEqual(values[2][1], "rgb(1.0, 0.0, 0.0)")
        # Only colorize links properties.
        self.assertEqual(self.plugin._linked_values("gegl:x", [("hue", 0.0)], {}),
                         [("hue", 0.0)])

    def test_colorize_color_also_sets_hue_saturation_and_lightness(self):
        color = Mock()
        color.get_rgba.return_value = (1.0, 0.0, 0.0, 1.0)
        values = dict(self.plugin._linked_values("gimp:colorize", [("color", color)], {}))
        self.assertIs(values.pop("color"), color)
        for key, expected in {"hue": 0.0, "saturation": 1.0, "lightness": 0.0}.items():
            self.assertAlmostEqual(values.pop(key), expected, places=9)
        self.assertEqual(values, {})
        gray = Mock()
        gray.get_rgba.return_value = (0.5, 0.5, 0.5, 1.0)
        self.assertNotIn("hue", dict(self.plugin._linked_values(
            "gimp:colorize", [("color", gray)], {})))

    def test_grow_to_image_only_grows(self):
        layer = Mock()
        image = Mock()
        image.get_width.return_value, image.get_height.return_value = 100, 60
        cases = [  # offsets, size -> resize args, or None for no resize
            ((30, 20), (10, 10), (100, 60, 30, 20)),
            ((-5, 10), (20, 80), (105, 90, 0, 10)),
            ((0, 0), (100, 60), None),
            ((-10, -10), (200, 200), None),
        ]
        for (ox, oy), (w, h), expected in cases:
            with self.subTest(offsets=(ox, oy), size=(w, h)):
                layer.reset_mock()
                layer.get_offsets.return_value = (True, ox, oy)
                layer.get_width.return_value, layer.get_height.return_value = w, h
                with patch.object(self.module.Gimp.Layer, "resize",
                                  Mock(return_value=True)) as resize:
                    grown = self.plugin._grow_to_image(layer, image)
                self.assertEqual(grown, expected is not None)
                if expected:
                    resize.assert_called_once_with(layer, *expected)
                else:
                    resize.assert_not_called()

    def test_grow_to_image_refuses_more_than_gimps_size_limit(self):
        layer = Mock()
        image = Mock()
        image.get_width.return_value, image.get_height.return_value = 100, 60
        layer.get_offsets.return_value = (True, 600000, 0)
        layer.get_width.return_value, layer.get_height.return_value = 10, 10
        layer.has_alpha.return_value = False
        with patch.object(self.module.Gimp.Layer, "resize", Mock()) as resize:
            self.assertRaisesRegex(ValueError, "524288", self.plugin._grow_to_image,
                                   layer, image)
        layer.add_alpha.assert_not_called()
        resize.assert_not_called()

    def test_grow_to_image_adds_an_alpha_channel_first(self):
        layer = Mock()
        image = Mock()
        image.get_width.return_value, image.get_height.return_value = 100, 60
        layer.get_offsets.return_value = (True, 30, 20)
        layer.get_width.return_value, layer.get_height.return_value = 10, 10
        layer.has_alpha.return_value = False
        with patch.object(self.module.Gimp.Layer, "resize", Mock(
                side_effect=lambda *a: layer.resize_called() or True)):
            self.assertTrue(self.plugin._grow_to_image(layer, image))
        self.assertEqual([c[0] for c in layer.mock_calls
                          if c[0] in ("add_alpha", "resize_called")],
                         ["add_alpha", "resize_called"])
        # A layer that already covers the canvas keeps its format.
        layer.reset_mock()
        layer.get_offsets.return_value = (True, 0, 0)
        layer.get_width.return_value, layer.get_height.return_value = 100, 60
        self.assertFalse(self.plugin._grow_to_image(layer, image))
        layer.add_alpha.assert_not_called()

    def test_huge_integers_are_out_of_range_not_a_crash(self):
        spec = pspec("GParamDouble", minimum=0.0, maximum=10.0)
        self.assertRaisesRegex(ValueError, "prop=.* is out of range", self.value, spec, 10 ** 400)

    # ── merge_filters ──────────────────────────────────────────────────────
    def test_merge_filters_merges_them_all_at_once(self):
        calls = self.add_setup()
        calls.layer.is_group.return_value = False
        calls.layer.merge_filters.return_value = True
        result = self.plugin._merge_filters({})
        self.assertEqual(result["results"]["merged"], 2, result)
        calls.layer.merge_filters.assert_called_once_with()
        calls.layer.merge_filter.assert_not_called()

    def test_merge_filters_counts_only_visible_filters(self):
        calls = self.add_setup()
        visible, hidden = Mock(), Mock()
        visible.get_visible.return_value, hidden.get_visible.return_value = True, False
        calls.layer.get_filters.side_effect = [[visible, hidden], [hidden]]
        calls.layer.merge_filters.return_value = True
        result = self.plugin._merge_filters({})
        self.assertEqual((result["results"]["merged"], result["results"]["hidden_kept"]),
                         (1, 1), result)

    def test_merge_filters_with_only_hidden_filters_is_an_error(self):
        calls = self.add_setup()
        hidden = Mock()
        hidden.get_visible.return_value = False
        calls.layer.get_filters.return_value = [hidden]
        result = self.plugin._merge_filters({})
        self.assertIn("hidden", result.get("error", ""))
        calls.layer.merge_filters.assert_not_called()

    def test_merge_filters_with_no_filters_is_an_error(self):
        calls = self.add_setup()
        calls.layer.get_filters.return_value = []
        result = self.plugin._merge_filters({})
        self.assertIn("no filters", result.get("error", ""))
        calls.image.undo_group_start.assert_not_called()


if __name__ == "__main__":
    unittest.main()
