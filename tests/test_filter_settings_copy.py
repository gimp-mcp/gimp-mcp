"""_current_settings reads filters from a copy in a scratch image (#145 item 4).

Deleted outside any image, a layer copy leaks two GeglBuffers in GIMP for each
filter on it, and deleting the copy's filters first adds undo steps to the
layer's image. So the copy goes into a scratch image with undo off, and that
image is deleted. Runs offline, with gi stubbed out.
"""
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin

RGB, GRAY, INDEXED = 0, 1, 2  # Gimp.ImageBaseType in the stub


def filter_mock(filter_id):
    f = Mock()
    f.get_id.return_value = filter_id
    f.get_config.return_value.list_properties.return_value = []
    return f


class FilterSettingsCopyTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        mod = load_plugin()
        self.current_settings = mod.MCPPlugin._current_settings
        self.image = Mock(name="image")
        self.image.get_width.return_value = 120
        self.image.get_height.return_value = 80
        self.image.get_base_type.return_value = GRAY
        self.image.get_precision.return_value = "u8"
        self.image.get_color_profile.return_value = None
        self.layer = Mock(name="layer")
        self.layer.get_name.return_value = "red"
        self.layer.get_image.return_value = self.image
        self.layer.get_filters.return_value = [filter_mock(1), filter_mock(2)]
        self.scratch = Mock(name="scratch")
        self.scratch.insert_layer.return_value = True
        self.copy = Mock(name="copy")
        self.copy.get_filters.return_value = [filter_mock(11), filter_mock(12)]
        self.new_image = Mock(return_value=self.scratch)
        self.new_layer = Mock(return_value=self.copy)
        for target, name, value in (
                (mod.Gimp.Image, "new_with_precision", self.new_image),
                (mod.Gimp.Layer, "new_from_drawable", self.new_layer)):
            p = patch.object(target, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def test_reads_a_copy_in_a_scratch_image(self):
        self.assertEqual(self.current_settings(self.layer), {1: {}, 2: {}})
        self.new_image.assert_called_once_with(120, 80, GRAY, "u8")
        self.scratch.undo_disable.assert_called_once_with()
        self.new_layer.assert_called_once_with(self.layer, self.scratch)
        self.scratch.insert_layer.assert_called_once_with(self.copy, None, 0)
        self.scratch.delete.assert_called_once_with()
        self.scratch.set_color_profile.assert_not_called()
        # Nothing on the layer's image or its copy is changed or deleted.
        self.copy.delete.assert_not_called()
        for f in self.copy.get_filters.return_value:
            f.delete.assert_not_called()
        self.assertEqual({c[0] for c in self.image.method_calls},
                         {"get_width", "get_height", "get_base_type", "get_precision",
                          "get_color_profile"})

    def test_scratch_image_takes_the_color_profile(self):
        self.image.get_color_profile.return_value = "profile"
        self.current_settings(self.layer)
        self.scratch.set_color_profile.assert_called_once_with("profile")

    def test_indexed_image_gets_an_rgb_scratch_image(self):
        self.image.get_base_type.return_value = INDEXED
        self.current_settings(self.layer)
        self.new_image.assert_called_once_with(120, 80, RGB, "u8")

    def test_deletes_the_scratch_image_when_reading_fails(self):
        self.copy.get_filters.return_value = self.copy.get_filters.return_value[:1]
        with self.assertRaisesRegex(RuntimeError, "Could not read the filters of 'red'"):
            self.current_settings(self.layer)
        self.scratch.delete.assert_called_once_with()

    def test_deletes_a_refused_copy(self):
        self.scratch.insert_layer.return_value = False
        with self.assertRaisesRegex(RuntimeError, "Could not read the filters of 'red'"):
            self.current_settings(self.layer)
        self.copy.delete.assert_called_once_with()
        self.scratch.delete.assert_called_once_with()

    def test_no_copy(self):
        self.new_layer.return_value = None
        with self.assertRaisesRegex(RuntimeError, "Could not read the filters of 'red'"):
            self.current_settings(self.layer)
        self.scratch.delete.assert_called_once_with()

    def test_no_scratch_image(self):
        self.new_image.return_value = None
        with self.assertRaisesRegex(RuntimeError, "Could not read the filters of 'red'"):
            self.current_settings(self.layer)
        self.new_layer.assert_not_called()

    def test_nothing_made_without_filters(self):
        self.layer.get_filters.return_value = []
        self.assertEqual(self.current_settings(self.layer), {})
        self.new_image.assert_not_called()


if __name__ == "__main__":
    unittest.main()
