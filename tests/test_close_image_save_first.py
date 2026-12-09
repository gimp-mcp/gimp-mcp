"""Offline test: close_image(save_first=True) doesn't overwrite another .xcf file (#145).

Run: uv run python tests/test_close_image_save_first.py
"""
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin


class CloseImageSaveFirstTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugin._lookup_pdb = Mock()
        self.plugin._run_pdb = Mock()

    def _image(self, path):
        image = Mock()
        image.get_file.return_value.get_path.return_value = path
        image.get_id.return_value = 7
        # The image is gone only once delete() has run
        image.is_valid.return_value = True
        image.delete.side_effect = lambda: setattr(image.is_valid, "return_value", False)
        self.plugin._get_image = Mock(return_value=image)
        return image

    def test_existing_xcf_is_not_overwritten(self):
        xcf = os.path.join(self.tmp.name, "photo.xcf")
        with open(xcf, "w") as f:
            f.write("keep me")
        image = self._image(os.path.join(self.tmp.name, "photo.png"))
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "error", result)
        self.assertIn("already exists", result["error"])
        self.plugin._run_pdb.assert_not_called()
        image.delete.assert_not_called()

    def test_new_xcf_is_saved(self):
        image = self._image(os.path.join(self.tmp.name, "photo.png"))
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["results"]["saved_path"], os.path.join(self.tmp.name, "photo.xcf"))
        self.plugin._run_pdb.assert_called_once()
        image.delete.assert_called_once()

    def test_images_own_xcf_is_saved_over(self):
        xcf = os.path.join(self.tmp.name, "photo.xcf")
        with open(xcf, "w") as f:
            f.write("old")
        image = self._image(xcf)
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["results"]["saved_path"], xcf)
        self.plugin._run_pdb.assert_called_once()
        image.delete.assert_called_once()

    def test_hard_link_to_the_xcf_name_is_the_images_own_file(self):
        # photo.XCF is the same file as photo.xcf, so saving over it is fine
        xcf = os.path.join(self.tmp.name, "photo.xcf")
        with open(xcf, "w") as f:
            f.write("old")
        upper = os.path.join(self.tmp.name, "photo.XCF")
        if not os.path.exists(upper):  # on a case-insensitive file system it already does
            try:
                os.link(xcf, upper)
            except OSError as e:
                self.skipTest(f"hard links not supported: {e}")
        image = self._image(upper)
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "success", result)
        self.plugin._run_pdb.assert_called_once()
        image.delete.assert_called_once()

    def test_stale_temp_backup_of_unsaved_image_is_replaced(self):
        # Image ids restart with each GIMP session, so a backup from an earlier session can exist
        backup = os.path.join(self.tmp.name, "gimp_backup_7.xcf")
        with open(backup, "w") as f:
            f.write("old backup")
        image = self._image(None)
        image.get_file.return_value = None
        with patch("tempfile.gettempdir", return_value=self.tmp.name):
            result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["results"]["saved_path"], backup)
        self.plugin._run_pdb.assert_called_once()
        image.delete.assert_called_once()

    def test_no_saved_path_without_save_first(self):
        image = self._image(os.path.join(self.tmp.name, "photo.png"))
        result = self.plugin._close_image({})
        self.assertEqual(result, {"status": "success", "results": {"status": "success"}})
        self.plugin._run_pdb.assert_not_called()
        image.delete.assert_called_once()

    def test_error_after_saving_names_the_file(self):
        # Saved, but the image stays open (a window the plugin doesn't track)
        image = self._image(os.path.join(self.tmp.name, "photo.png"))
        image.delete.side_effect = None
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "error", result)
        self.assertIn(os.path.join(self.tmp.name, "photo.xcf"), result["error"])
        self.plugin._run_pdb.assert_called_once()

    def test_failed_save_is_not_reported_as_saved(self):
        image = self._image(os.path.join(self.tmp.name, "photo.png"))
        self.plugin._run_pdb.side_effect = RuntimeError("disk full")
        result = self.plugin._close_image({"save_first": True})
        self.assertEqual(result["status"], "error", result)
        self.assertNotIn("saved to", result["error"])
        image.delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
