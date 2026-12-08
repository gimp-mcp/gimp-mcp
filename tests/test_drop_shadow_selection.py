"""apply_drop_shadow builds the shadow with no selection, then restores it (#156).

The fill and the blur only touch selected pixels, so an active selection left
the rest of the shadow as an unblurred copy of the source layer.
Exits 0 on pass, 1 on fail.
"""
import sys
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin


class DropShadowSelectionTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()
        self.events = []
        self.saved = Mock()
        self.mask = Mock()
        self.mask.combine_masks.side_effect = (
            lambda *a: self.events.append("restore") or True)
        self.image = Mock()
        self.image.get_selection.return_value = Mock(copy=Mock(return_value=self.saved))
        self.layer = Mock()
        self.layer.is_group.return_value = False
        self.shadow = Mock()
        self.shadow.is_valid.return_value = True
        self.layer.copy.return_value = self.shadow
        self.image.get_item_position.return_value = 0
        # GIMP selects an inserted layer, and another one when it's removed.
        self.other = Mock(get_id=Mock(return_value=4))
        self.layer.get_id.return_value = 3
        self.selected = [self.layer]
        self.image.get_selected_layers.side_effect = lambda: self.selected
        self.image.get_selected_channels.return_value = []
        self.image.get_selected_paths.return_value = []
        self.image.insert_layer.side_effect = lambda *a: setattr(self, "selected", [self.shadow]) or True
        self.image.remove_layer.side_effect = lambda *a: setattr(self, "selected", [self.other])
        self.image.set_selected_layers.side_effect = lambda layers: setattr(self, "selected", layers) or True
        self.plugin._get_image = Mock(return_value=self.image)
        self.plugin._resolve_layer = Mock(return_value=self.layer)
        self.plugin._color = Mock()
        self.plugin._check_ok = Mock()
        self.plugin._check_item = Mock(side_effect=lambda item, what: item)
        self.plugin._build_drop_shadow = Mock(
            side_effect=lambda *a: self.events.append("build"))

    def assert_restored_with_replace(self):
        self.mask.combine_masks.assert_called_once_with(
            self.saved, self.module.Gimp.ChannelOps.REPLACE, 0, 0)

    def run_shadow(self, selected):
        gimp = self.module.Gimp
        none = Mock(side_effect=lambda image: self.events.append("none"))
        for target, name, value in (
                (gimp.Selection, "is_empty", Mock(return_value=not selected)),
                (gimp.Selection, "none", none),
                (gimp, "displays_flush", Mock()),):
            patcher = patch.object(target, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.image.get_selection.return_value = Mock(
            copy=Mock(return_value=self.saved), combine_masks=self.mask.combine_masks)
        return self.plugin._apply_drop_shadow({"layer_name": "Box"})

    def test_shadow_is_built_with_the_selection_cleared_then_restored(self):
        result = self.run_shadow(selected=True)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self.events, ["none", "build", "restore"])
        self.assert_restored_with_replace()
        self.saved.delete.assert_called_once_with()

    def test_selection_is_restored_when_the_shadow_fails(self):
        self.plugin._build_drop_shadow = Mock(side_effect=RuntimeError("boom"))
        result = self.run_shadow(selected=True)
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(self.events, ["none", "restore"])
        self.assert_restored_with_replace()
        self.saved.delete.assert_called_once_with()
        self.image.remove_layer.assert_called_once_with(self.shadow)

    def test_shadow_layer_is_removed_when_the_selection_copy_fails(self):
        self.plugin._check_item = Mock(side_effect=RuntimeError("no copy"))
        result = self.run_shadow(selected=True)
        self.assertEqual(result["status"], "error", result)
        self.assertEqual(self.events, [])
        self.image.remove_layer.assert_called_once_with(self.shadow)

    def test_shadow_layer_is_removed_when_clearing_the_selection_fails(self):
        self.plugin._check_ok = Mock(side_effect=[None, RuntimeError("no clear"), None])
        result = self.run_shadow(selected=True)
        self.assertEqual(result["status"], "error", result)
        self.image.remove_layer.assert_called_once_with(self.shadow)
        self.assert_restored_with_replace()

    def test_failed_shadow_selects_the_source_layer_again(self):
        # Else a later call without layer_name edits the layer GIMP picked.
        self.plugin._build_drop_shadow = Mock(side_effect=RuntimeError("boom"))
        result = self.run_shadow(selected=False)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("boom", result["error"])
        self.image.set_selected_layers.assert_called_once_with([self.layer])
        self.assertEqual(self.selected, [self.layer])

    def test_successful_shadow_selects_the_source_layer_again(self):
        result = self.run_shadow(selected=False)
        self.assertEqual(result["status"], "success", result)
        self.image.set_selected_layers.assert_called_once_with([self.layer])
        self.assertEqual(self.selected, [self.layer])

    def test_no_selection_is_left_alone(self):
        result = self.run_shadow(selected=False)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(self.events, ["build"])


if __name__ == "__main__":
    sys.exit(0 if unittest.main(exit=False).result.wasSuccessful() else 1)
