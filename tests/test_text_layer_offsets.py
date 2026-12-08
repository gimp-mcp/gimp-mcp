"""add_text reports a failed positioning of the new text layer (#122).

`Layer.set_offsets()` returns False when GIMP refuses; the result was ignored,
so the text stayed at (0, 0) with a success status. The failed layer is now
removed and an error returned, without the gimp-text-font fallback inserting a
second layer, and the layers selected before are selected again. Exits 0 on
pass, 1 on fail.
"""
import sys
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin


class TextLayerOffsetTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()
        self.image = Mock()
        self.image.get_layers.return_value = []
        self.layer = Mock()
        self.layer.get_name.return_value = "Hello"
        self.layer.get_id.return_value = 7
        self.layer.get_width.return_value = 50
        self.layer.get_height.return_value = 20
        # GIMP selects an inserted layer, and another one when it's removed.
        self.chosen = Mock(get_id=Mock(return_value=3))
        self.other = Mock(get_id=Mock(return_value=4))
        self.selected = [self.chosen]
        self.image.get_selected_layers.side_effect = lambda: self.selected
        self.image.get_selected_channels.return_value = []
        self.image.get_selected_paths.return_value = []
        self.image.insert_layer.side_effect = lambda *a: setattr(self, "selected", [self.layer])
        self.image.remove_layer.side_effect = lambda *a: setattr(self, "selected", [self.other])
        self.image.set_selected_layers.side_effect = lambda layers: setattr(self, "selected", layers) or True
        self.plugin._get_image = Mock(return_value=self.image)
        self.plugin._resolve_font = Mock(return_value=(Mock(get_name=Mock(return_value="Sans-serif")), False))
        self.plugin._color = Mock()
        self.plugin._create_text_layer_pdb = Mock()
        gimp = self.module.Gimp
        for name, value in (("TextLayer", Mock(new=Mock(return_value=self.layer))),
                            ("Unit", Mock()), ("context_push", Mock()),
                            ("context_pop", Mock()), ("context_set_foreground", Mock()),
                            ("displays_flush", Mock())):
            patcher = patch.object(gimp, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)

    def add(self):
        return self.plugin._add_text({"text": "Hello", "x": 10, "y": 20})

    def test_failed_positioning_is_an_error_and_removes_the_layer(self):
        self.layer.set_offsets.return_value = False
        result = self.add()
        self.layer.set_offsets.assert_called_once_with(10, 20)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("Positioning the text layer", result["error"])
        self.image.remove_layer.assert_called_once_with(self.layer)
        self.plugin._create_text_layer_pdb.assert_not_called()

    def test_failed_positioning_selects_the_callers_layer_again(self):
        # Else a later call without layer_name edits the layer GIMP picked.
        self.layer.set_offsets.return_value = False
        self.add()
        self.image.set_selected_layers.assert_called_once_with([self.chosen])
        self.assertEqual(self.selected, [self.chosen])

    def test_successful_positioning_still_succeeds(self):
        self.layer.set_offsets.return_value = True
        result = self.add()
        self.layer.set_offsets.assert_called_once_with(10, 20)
        self.assertEqual(result["status"], "success", result)
        self.image.remove_layer.assert_not_called()


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
