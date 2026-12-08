"""Offline test: layers inside layer groups (#131).

Checks, with fake layers, that:
- layer_name finds a layer inside a group (also nested two levels deep), and a
  missing name is still an error;
- layer_index still counts only top-level layers;
- reorder_layer moves a layer within its own group;
- duplicate_layer inserts the copy in the source's group, at the source's index,
  and a refused insert is an error that frees the copy;
- apply_drop_shadow inserts the shadow directly below the source, in its group,
  and a refused insert is an error that frees the shadow layer.

Exits 0 on pass, 1 on fail.
"""
import unittest
from unittest.mock import Mock, call, patch

from test_pdb_status import install_gi_stub, load_plugin


class FakeLayer:
    def __init__(self, name, children=None):
        self.name = name
        self.parent = None
        self.children = children
        for child in children or []:
            child.parent = self

    def get_name(self):
        return self.name

    def get_parent(self):
        return self.parent

    def is_group_layer(self):
        return self.children is not None

    def get_children(self):
        return list(self.children)


class GroupedLayersTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        module = load_plugin()
        self.plugin = module.MCPPlugin()
        # top
        # outer/          (group)
        #   inner/        (group)
        #     deep
        #   child
        # bottom
        self.deep = FakeLayer("deep")
        self.inner = FakeLayer("inner", [self.deep])
        self.child = FakeLayer("child")
        self.outer = FakeLayer("outer", [self.inner, self.child])
        self.top, self.bottom = FakeLayer("top"), FakeLayer("bottom")
        self.by_name = {layer.name: layer for layer in (
            self.top, self.outer, self.inner, self.deep, self.child, self.bottom)}
        self.image = Mock()
        self.image.get_layers.return_value = [self.top, self.outer, self.bottom]
        self.image.get_selected_layers.return_value = []
        self.plugin._get_image = Mock(return_value=self.image)
        flush = patch.object(module.Gimp, "displays_flush", Mock(), create=True)
        flush.start()
        self.addCleanup(flush.stop)
        last_error = patch.object(module.Gimp, "get_pdb", Mock(), create=True)
        last_error.start().return_value.get_last_error.return_value = "refused"
        self.addCleanup(last_error.stop)

    def test_layer_name_finds_layers_inside_groups(self):
        for name, layer in (("top", self.top), ("outer", self.outer), ("inner", self.inner),
                            ("deep", self.deep), ("child", self.child),
                            ("bottom", self.bottom)):
            with self.subTest(name=name):
                self.assertIs(self.plugin._resolve_layer(self.image, name, None), layer)

    def test_missing_layer_name_is_still_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "Layer 'nope' not found"):
            self.plugin._resolve_layer(self.image, "nope", None)

    def test_layer_index_counts_only_top_level_layers(self):
        self.assertIs(self.plugin._resolve_layer(self.image, None, 1), self.outer)
        self.assertIs(self.plugin._resolve_layer(self.image, None, 2), self.bottom)
        with self.assertRaisesRegex(RuntimeError, "layer_index 3 out of range"):
            self.plugin._resolve_layer(self.image, None, 3)

    def test_reorder_layer_keeps_a_grouped_layer_in_its_group(self):
        for name, parent in (("child", self.outer), ("deep", self.inner), ("top", None)):
            with self.subTest(name=name):
                self.image.reset_mock()
                self.image.reorder_item.return_value = True
                result = self.plugin._reorder_layer({"layer_name": name, "new_position": 1})
                self.assertEqual(result["status"], "success", result)
                self.assertEqual(self.image.reorder_item.mock_calls,
                                 [call(self.by_name[name], parent, 1)])

    def test_duplicate_layer_inserts_the_copy_in_the_source_group(self):
        for name, parent, position in (("child", self.outer, 1), ("deep", self.inner, 0),
                                       ("bottom", None, 2)):
            with self.subTest(name=name):
                self.image.reset_mock()
                self.image.get_item_position.return_value = position
                source = self.by_name[name]
                copy = Mock()
                source.copy = Mock(return_value=copy)
                result = self.plugin._duplicate_layer({"layer_name": name})
                self.assertEqual(result["status"], "success", result)
                self.image.get_item_position.assert_called_once_with(source)
                self.image.insert_layer.assert_called_once_with(copy, parent, position)

    def test_duplicate_layer_frees_the_copy_when_the_insert_is_refused(self):
        self.image.insert_layer.return_value = False
        self.image.get_item_position.return_value = 1
        copy = Mock()
        self.child.copy = Mock(return_value=copy)
        result = self.plugin._duplicate_layer({"layer_name": "child"})
        self.assertEqual(result["status"], "error", result)
        self.assertIn("Inserting the copy failed: refused", result["error"])
        copy.delete.assert_called_once_with()
        self.image.undo_group_end.assert_called_once_with()

    def _drop_shadow(self, name, inserted=True):
        """Run apply_drop_shadow on a fake layer; return (result, shadow layer)."""
        self.image.reset_mock()
        self.image.get_item_position.return_value = 1
        self.image.insert_layer.return_value = inserted
        for getter in (self.image.get_selected_layers, self.image.get_selected_channels,
                       self.image.get_selected_paths):
            getter.return_value = []
        source = self.by_name[name]
        source.is_group = Mock(return_value=False)
        shadow = Mock()
        source.copy = Mock(return_value=shadow)
        self.plugin._color = Mock()
        self.plugin._build_drop_shadow = Mock()
        return self.plugin._apply_drop_shadow({"layer_name": name}), shadow

    def test_apply_drop_shadow_inserts_the_shadow_in_the_source_group(self):
        for name, parent in (("child", self.outer), ("deep", self.inner), ("top", None)):
            with self.subTest(name=name):
                result, shadow = self._drop_shadow(name)
                self.assertEqual(result["status"], "success", result)
                self.image.get_item_position.assert_called_once_with(self.by_name[name])
                self.image.insert_layer.assert_called_once_with(shadow, parent, 2)

    def test_apply_drop_shadow_frees_the_shadow_when_the_insert_is_refused(self):
        result, shadow = self._drop_shadow("child", inserted=False)
        self.assertEqual(result["status"], "error", result)
        self.assertIn("Inserting the shadow layer failed: refused", result["error"])
        shadow.delete.assert_called_once_with()
        self.plugin._build_drop_shadow.assert_not_called()
        self.image.undo_group_end.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
