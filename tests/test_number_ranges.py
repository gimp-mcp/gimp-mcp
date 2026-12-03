#!/usr/bin/env python3
"""Regression test for #152 and #160: bad numbers are errors, before any edit.

A PDB config given a number outside its argument's range keeps the
argument's default instead, NaN included, and the procedure then runs with
it and returns SUCCESS (#152). NaN and inf also slipped past several tools'
own checks, and the GEGL filter tools checked their values only inside their
undo group, leaving the image marked as changed (#160). Every tool here must
reject NaN, inf and an out-of-range value with an error that names its own
parameter, before it opens an undo group or changes anything.

Runs offline with the gi stub from test_pdb_status. Exits 0 on pass, 1 on fail.
"""
import sys
import unittest
from unittest.mock import Mock, patch

import test_pdb_status
from test_pdb_status import SUCCESS, install_gi_stub, load_plugin

NAN, INF = float("nan"), float("inf")

# tool -> (params every call needs, [(bad params, text the error must contain)])
CASES = {
    "_adjust_hue_saturation": ({}, [
        ({"hue": 181}, "hue must be between -180 and 180, got 181"),
        ({"hue": NAN}, "hue must be a finite number"),
        ({"saturation": -101}, "saturation must be between -100 and 100"),
        ({"lightness": INF}, "lightness must be a finite number"),
    ]),
    "_adjust_color_balance": ({}, [
        ({"cyan_red": 101}, "cyan_red must be between -100 and 100"),
        ({"magenta_green": NAN}, "magenta_green must be a finite number"),
        ({"yellow_blue": -INF}, "yellow_blue must be a finite number"),
    ]),
    "_sharpen": ({}, [
        ({"amount": 30001}, "amount must be between 0 and 30000, got 30001"),
        ({"amount": NAN}, "amount must be a finite number"),
        ({"radius": -1}, "radius must be between 0 and 1500"),
    ]),
    "_blur": ({}, [
        ({"radius_x": 2000}, "radius_x must be between 0 and 1500, got 2000"),
        ({"radius_y": NAN}, "radius_y must be a finite number"),
    ]),
    "_denoise": ({}, [
        ({"strength": 101}, "strength must be between 0 and 100"),
        ({"strength": NAN}, "strength must be a whole number"),
    ]),
    "_apply_gaussian_blur": ({}, [
        ({"radius": -1}, "radius must be between 0 and 1500"),
        ({"radius": INF}, "radius must be a finite number"),
    ]),
    "_apply_pixelate": ({}, [
        ({"block_size": 0}, "block_size must be at least 1, got 0"),
        ({"block_size": NAN}, "block_size must be a whole number"),
        # GEGL's G_MAXINT maximum is real, though the message leaves it out below it.
        ({"block_size": 2 ** 31}, "block_size must be between 1 and 2147483647"),
    ]),
    "_apply_emboss": ({}, [
        ({"azimuth": 361}, "azimuth must be between 0 and 360"),
        ({"elevation": -1}, "elevation must be between 0 and 180"),
        ({"depth": NAN}, "depth must be a finite number"),
        ({"depth": 0}, "depth must be between 1 and 100"),
    ]),
    "_apply_vignette": ({}, [
        ({"softness": 1.5}, "softness must be between 0 and 1"),
        ({"softness": NAN}, "softness must be a finite number"),
    ]),
    "_apply_noise": ({}, [
        ({"amount": NAN}, "amount must be a finite number"),
        ({"amount": 2}, "amount must be between 0 and 1"),
    ]),
    "_select_rectangle": ({"width": 10, "height": 10}, [
        ({"feather": NAN}, "feather must be a finite number"),
        ({"feather": -1}, "feather must be at least 0, got -1"),
    ]),
    "_select_ellipse": ({"width": 10, "height": 10}, [
        ({"feather": INF}, "feather must be a finite number"),
        ({"feather": -1}, "feather must be at least 0"),
    ]),
    "_draw_line": ({"x1": 0, "y1": 0, "x2": 5, "y2": 5}, [
        ({"x1": NAN}, "x1 must be a finite number"),
        ({"y2": INF}, "y2 must be a finite number"),
    ]),
    "_gradient_fill": ({}, [
        ({"x1": NAN}, "x1 must be a finite number"),
        ({"end_y": -INF}, "end_y must be a finite number"),
    ]),
    "_create_layer": ({}, [
        ({"opacity": NAN}, "opacity must be a finite number"),
        ({"opacity": 101}, "opacity must be between 0 and 100"),
    ]),
    "_add_text": ({"text": "X"}, [
        ({"size": NAN}, "size must be a finite number"),
        ({"size": -5}, "size must be greater than 0 and at most 8192"),
        ({"size": 0}, "size must be greater than 0 and at most 8192"),
        ({"size": 9000}, "size must be greater than 0 and at most 8192"),
    ]),
}

# Calls on the image or layer that change it, or start doing so.
EDITS = ("undo_group_start", "select_rectangle", "select_ellipse", "insert_layer",
         "edit_gradient_fill", "merge_filter")


class NumberRangeTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()
        self.calls = Mock()
        self.calls.image.get_width.return_value = 100
        self.calls.image.get_height.return_value = 100
        self.plugin._get_image = Mock(return_value=self.calls.image)
        self.plugin._resolve_layer = Mock(return_value=self.calls.layer)
        self.plugin._check_writable = Mock()
        self.plugin._apply_gegl_filter = self.calls.gegl
        self.plugin._run_pdb = self.calls.run_pdb
        # Enums these tools read that the shared stub lacks.
        for name, members in (("HueRange", ("ALL", "RED", "YELLOW", "GREEN", "CYAN", "BLUE",
                                            "MAGENTA")),
                              ("GradientType", ("LINEAR", "RADIAL"))):
            stub = patch.object(self.module.Gimp, name, Mock(spec=list(members)), create=True)
            stub.start()
            self.addCleanup(stub.stop)
        test_pdb_status.CALLS.clear()
        test_pdb_status.PDB_PROCS.clear()
        test_pdb_status.PDB_PROCS.update({
            "gimp-drawable-hue-saturation": (SUCCESS, None),
            "gimp-drawable-color-balance": (SUCCESS, None),
        })

    def test_bad_numbers_are_errors_before_any_edit(self):
        for tool, (base, cases) in CASES.items():
            for bad, message in cases:
                with self.subTest(tool=tool, params=bad):
                    self.calls.reset_mock()
                    test_pdb_status.CALLS.clear()
                    result = getattr(self.plugin, tool)({**base, **bad})
                    self.assertEqual(result["status"], "error", result)
                    self.assertIn(message, result["error"])
                    edits = [c for c in self.calls.mock_calls
                             if c[0].split(".")[-1] in EDITS or c[0].startswith(("gegl", "run_pdb"))]
                    self.assertEqual(edits, [])
                    # Gimp.pencil, Selection.feather and the like record here.
                    self.assertEqual(test_pdb_status.CALLS, [])

    def test_values_at_the_limits_pass_the_checks(self):
        cases = {
            "_adjust_hue_saturation": {"hue": -180, "saturation": 100, "lightness": -100},
            "_adjust_color_balance": {"cyan_red": 100, "magenta_green": -100, "yellow_blue": 0},
            "_sharpen": {"amount": 30000, "radius": 1500},
            "_blur": {"radius_x": 0, "radius_y": 1500},
            "_denoise": {"strength": 100},
            "_apply_gaussian_blur": {"radius": 1500},
            "_apply_pixelate": {"block_size": 1},
            "_apply_emboss": {"azimuth": 360, "elevation": 0, "depth": 100},
            "_apply_vignette": {"softness": 1},
            "_apply_noise": {"amount": 0},
        }
        for tool, params in cases.items():
            with self.subTest(tool=tool):
                self.calls.reset_mock()
                # The fake PDB has no plug-in-gauss or plug-in-unsharp-mask, as
                # GIMP 3.2 hasn't: blur and sharpen take the GEGL filter.
                result = getattr(self.plugin, tool)(params)
                self.assertEqual(result["status"], "success", result)

    def test_number_helper(self):
        number = self.module.MCPPlugin._number
        self.assertEqual(number("2.5", "x"), 2.5)
        self.assertEqual(number(7, "x", 0, 10), 7.0)
        for bad, message in ((True, "x must be a number"), (None, "x must be a number"),
                             ("abc", "x must be a number"), ("nan", "x must be a finite number"),
                             (10 ** 400, "x must be a number"),
                             (11, "x must be between 0 and 10, got 11"),
                             (-1, "x must be between 0 and 10")):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError) as e:
                    number(bad, "x", 0, 10)
                self.assertIn(message, str(e.exception))
        with self.assertRaises(ValueError) as e:
            number(-0.5, "x", lo=0)
        self.assertIn("x must be at least 0, got -0.5", str(e.exception))
        with self.assertRaises(ValueError) as e:
            number(3, "x", hi=2)
        self.assertIn("x must be at most 2, got 3", str(e.exception))
        # The bounds apply to value * scale; the message quotes them on the tool's scale.
        self.assertEqual(number(30000, "amount", 0, 300, scale=0.01), 30000.0)
        with self.assertRaises(ValueError) as e:
            number(30000.5, "amount", 0, 300, scale=0.01)
        self.assertIn("amount must be between 0 and 30000", str(e.exception))

    def test_unbounded_ends_are_left_out_of_messages(self):
        number = self.module.MCPPlugin._number
        big = test_pdb_status.MAX_DOUBLE
        for value, lo, hi, message in (
                (-1, 0.0, big, "r must be at least 0, got -1"),
                (0, 1, 2 ** 31 - 1, "r must be at least 1, got 0"),
                (2 ** 31, 1, 2 ** 31 - 1, "r must be between 1 and 2147483647"),
                (2 ** 31, None, 2 ** 31 - 1, "r must be at most 2147483647"),
                (-5, -2, 2, "r must be between -2 and 2")):
            with self.subTest(value=value, lo=lo, hi=hi):
                with self.assertRaises(ValueError) as e:
                    number(value, "r", lo, hi)
                self.assertIn(message, str(e.exception))
        self.assertEqual(number(1e300, "x", -big, big), 1e300)

    def test_unknown_arguments_raise(self):
        proc = test_pdb_status.FakeProc("gimp-drawable-hue-saturation", SUCCESS)
        with self.assertRaises(RuntimeError):
            self.plugin._pdb_number(proc, "no-such-arg", 1, "x")
        with self.assertRaises(RuntimeError):
            self.plugin._gegl_number("gegl:emboss", "no-such-prop", 1, "x")


if __name__ == "__main__":
    result = unittest.main(exit=False).result
    sys.exit(0 if result.wasSuccessful() else 1)
