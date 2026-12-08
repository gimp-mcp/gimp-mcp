"""_current_settings deletes its layer copy's filters before the copy (#145 item 4).

GIMP leaks two GeglBuffers for each filter on a layer copy that is deleted
without ever being in the image. Runs offline, with gi stubbed out.
"""
import unittest
from unittest.mock import Mock, call

from test_pdb_status import install_gi_stub, load_plugin


def filter_mock(filter_id):
    f = Mock()
    f.get_id.return_value = filter_id
    f.get_config.return_value.list_properties.return_value = []
    return f


class FilterSettingsCopyTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.current_settings = load_plugin().MCPPlugin._current_settings
        self.order = Mock()
        self.layer = Mock()
        self.layer.get_name.return_value = "red"
        self.layer.get_filters.return_value = [filter_mock(1), filter_mock(2)]
        self.copy = Mock()
        self.fresh = [filter_mock(11), filter_mock(12)]
        self.copy.get_filters.return_value = self.fresh
        self.layer.copy.return_value = self.copy
        self.order.attach_mock(self.fresh[0].delete, "fresh1")
        self.order.attach_mock(self.fresh[1].delete, "fresh2")
        self.order.attach_mock(self.copy.delete, "copy")

    def test_deletes_the_copys_filters_then_the_copy(self):
        self.assertEqual(self.current_settings(self.layer), {1: {}, 2: {}})
        self.assertEqual(self.order.mock_calls, [call.fresh1(), call.fresh2(), call.copy()])

    def test_cleans_up_when_reading_fails(self):
        self.copy.get_filters.side_effect = [self.fresh[:1], self.fresh]
        with self.assertRaisesRegex(RuntimeError, "Could not read the filters"):
            self.current_settings(self.layer)
        self.assertEqual(self.order.mock_calls, [call.fresh1(), call.fresh2(), call.copy()])

    def test_deletes_the_copy_when_deleting_a_filter_fails(self):
        self.fresh[0].delete.side_effect = RuntimeError("delete failed")
        with self.assertRaisesRegex(RuntimeError, "delete failed"):
            self.current_settings(self.layer)
        self.copy.delete.assert_called_once_with()

    def test_no_copy_without_filters(self):
        self.layer.get_filters.return_value = []
        self.assertEqual(self.current_settings(self.layer), {})
        self.layer.copy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
