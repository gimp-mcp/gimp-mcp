#!/usr/bin/env python3
"""get_context_state and get_gimp_info report the context colors as sRGB (#85).

Gegl.Color.get_rgba() gives linear-light values, and get_context_state used to
return them as they were, so a foreground of #808080 read back as about 0.216
per channel, a much darker color. It now converts them like get_pixel_color
and returns color_hex, color_rgb (0-255) and alpha (0-255). get_gimp_info's
context section returned str() of the Gegl.Color, only its Python repr; it now
returns the same colors, without the description.

Runs without GIMP: the colors are fakes that return linear values, as GIMP's do.
Exits 0 on pass, 1 on fail.
"""
import sys
import unittest
from unittest.mock import patch

from test_pdb_status import install_gi_stub, load_plugin


def srgb_to_linear(byte):
    value = byte / 255
    return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4


class FakeColor:
    """A Gegl.Color holding an sRGB color the way GIMP does: in linear light."""

    def __init__(self, red, green, blue, alpha=255):
        self.rgba = (srgb_to_linear(red), srgb_to_linear(green), srgb_to_linear(blue),
                     alpha / 255)

    def get_rgba(self):
        return self.rgba


class BrokenColor:
    def get_rgba(self):
        raise RuntimeError("no color")


class ContextColorTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()

    def state(self, foreground, background):
        gimp = self.module.Gimp
        with patch.object(gimp, "context_get_foreground", lambda: foreground, create=True), \
             patch.object(gimp, "context_get_background", lambda: background, create=True):
            result = self.plugin._get_context_state()
        self.assertEqual(result["status"], "success", result)
        return result["results"]

    def test_colors_are_srgb(self):
        state = self.state(FakeColor(0x80, 0x80, 0x80), FakeColor(0xff, 0x57, 0x33))
        self.assertEqual(state["foreground_color"], {
            "color_hex": "#808080", "color_rgb": [128, 128, 128], "alpha": 255,
            "description": "Current foreground color"})
        self.assertEqual(state["background_color"], {
            "color_hex": "#ff5733", "color_rgb": [255, 87, 51], "alpha": 255,
            "description": "Current background color"})

    def test_round_trips_exactly(self):
        for rgb in [(0, 0, 0), (255, 255, 255), (0x12, 0x34, 0x56), (0x64, 0x95, 0xed),
                    (1, 2, 3), (254, 253, 252)]:
            with self.subTest(rgb=rgb):
                state = self.state(FakeColor(*rgb), FakeColor(0, 0, 0))
                self.assertEqual(state["foreground_color"]["color_rgb"], list(rgb))

    def test_alpha_is_not_gamma_encoded(self):
        state = self.state(FakeColor(0x33, 0x66, 0xcc, 128), FakeColor(0, 0, 0))
        self.assertEqual(state["foreground_color"]["color_hex"], "#3366cc")
        self.assertEqual(state["foreground_color"]["alpha"], 128)

    def test_one_failing_color_keeps_the_other(self):
        state = self.state(BrokenColor(), FakeColor(0xff, 0xff, 0xff))
        self.assertEqual(state["foreground_color"],
                         {"error": "no color", "description": "Current foreground color"})
        self.assertEqual(state["background_color"]["color_hex"], "#ffffff")


class GimpInfoColorTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()

    def context(self, foreground, background):
        gimp = self.module.Gimp
        with patch.object(gimp, "context_get_foreground", lambda: foreground, create=True), \
             patch.object(gimp, "context_get_background", lambda: background, create=True):
            result = self.plugin._get_gimp_info()
        self.assertEqual(result["status"], "success", result)
        return result["results"]["context"]

    def test_colors_are_srgb_like_get_context_state(self):
        context = self.context(FakeColor(0x80, 0x80, 0x80), FakeColor(0x33, 0x66, 0xcc, 128))
        self.assertEqual(context["foreground_color"], {
            "color_hex": "#808080", "color_rgb": [128, 128, 128], "alpha": 255})
        self.assertEqual(context["background_color"], {
            "color_hex": "#3366cc", "color_rgb": [51, 102, 204], "alpha": 128})

    def test_one_failing_color_keeps_the_other(self):
        context = self.context(FakeColor(0, 0, 0), BrokenColor())
        self.assertEqual(context["foreground_color"]["color_hex"], "#000000")
        self.assertEqual(context["background_color"], {"error": "no color"})


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
