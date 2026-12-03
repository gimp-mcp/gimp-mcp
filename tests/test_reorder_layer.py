"""Offline tests for reorder_layer leaving the image alone when the layer doesn't move (#136).

GIMP's reorder_item marks the image as changed even when the layer stays where it
is, so _reorder_layer must not call it then. GIMP clamps new_position to the
layer's siblings (negative = top, past the end = bottom), so a clamped position
that is the layer's own is also a no-op. Exits 0 on pass, 1 on fail.
"""
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin

SUCCESS = {"status": "success", "results": {"status": "success"}}


class ReorderLayerTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        module = load_plugin()
        self.plugin = module.MCPPlugin()
        self.image = Mock()
        self.layer = Mock()
        self.image.reorder_item.return_value = True
        self.plugin._get_image = Mock(return_value=self.image)
        self.plugin._resolve_layer = Mock(return_value=self.layer)
        self.flush = Mock()
        flush = patch.object(module.Gimp, "displays_flush", self.flush, create=True)
        flush.start()
        self.addCleanup(flush.stop)

    def place(self, position, count, parent=None):
        """Put the layer at `position` among `count` siblings, top level or in `parent`."""
        siblings = [Mock() for _ in range(count)]
        self.layer.get_parent.return_value = parent
        if parent is None:
            self.image.get_layers.return_value = siblings
        else:
            parent.get_children.return_value = siblings
        self.image.get_item_position.return_value = position

    def reorder(self, new_position):
        self.image.reorder_item.reset_mock()
        self.flush.reset_mock()
        return self.plugin._reorder_layer({"layer_name": "x", "new_position": new_position})

    def test_no_move_when_already_at_the_position(self):
        for position in range(4):
            with self.subTest(position=position):
                self.place(position, 4)
                self.assertEqual(self.reorder(position), SUCCESS)
                self.image.reorder_item.assert_not_called()
                self.flush.assert_not_called()

    def test_no_move_when_the_clamped_position_is_the_layer_own(self):
        for position, new_position in ((0, -1), (0, -100), (3, 4), (3, 99)):
            with self.subTest(position=position, new_position=new_position):
                self.place(position, 4)
                self.assertEqual(self.reorder(new_position), SUCCESS)
                self.image.reorder_item.assert_not_called()

    def test_no_move_for_the_only_layer(self):
        for new_position in (-1, 0, 1, 5):
            with self.subTest(new_position=new_position):
                self.place(0, 1)
                self.assertEqual(self.reorder(new_position), SUCCESS)
                self.image.reorder_item.assert_not_called()

    def test_moves_when_the_position_differs(self):
        # Including positions GIMP clamps to a different place than the layer's.
        for position, new_position in ((0, 1), (0, 3), (0, 99), (2, 0), (3, -1), (1, 2)):
            with self.subTest(position=position, new_position=new_position):
                self.place(position, 4)
                self.assertEqual(self.reorder(new_position), SUCCESS)
                self.image.reorder_item.assert_called_once_with(self.layer, None, new_position)
                self.flush.assert_called_once_with()

    def test_grouped_layer_counts_its_siblings_in_the_group(self):
        group = Mock()
        # Two layers in the group, four at the top level: position 2 clamps to 1 there.
        self.image.get_layers.return_value = [Mock() for _ in range(4)]
        self.place(1, 2, parent=group)
        self.assertEqual(self.reorder(2), SUCCESS)
        self.image.reorder_item.assert_not_called()

        self.place(0, 2, parent=group)
        self.assertEqual(self.reorder(2), SUCCESS)
        self.image.reorder_item.assert_called_once_with(self.layer, group, 2)

    def test_a_refused_move_is_still_an_error(self):
        self.place(3, 4)
        self.image.reorder_item.return_value = False
        result = self.reorder(0)
        self.assertEqual(result["status"], "error")
        self.assertIn("Moving the layer failed", result["error"])


if __name__ == "__main__":
    unittest.main()
