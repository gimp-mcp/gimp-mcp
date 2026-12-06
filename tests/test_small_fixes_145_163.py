"""Offline tests for the small fixes from #145 and #163.

- gradient_fill takes image coordinates on a layer with offsets (#145 item 1)
- _create_display forgets windows closed by hand (#145 item 5)
- close_image keeps tracking a window whose delete() failed and reports why (#145 item 5)
- get_image_metadata takes image_index (#163 item 2)
- save_xcf has no fallback to the missing Gimp.file_overwrite (#163 item 5)

Run: uv run python tests/test_small_fixes_145_163.py
"""
import json
import unittest
from unittest.mock import Mock, patch

from test_pdb_status import install_gi_stub, load_plugin


class SmallFixesTests(unittest.TestCase):
    def setUp(self):
        install_gi_stub()
        self.module = load_plugin()
        self.plugin = self.module.MCPPlugin()

    def patch_gimp(self, name, value):
        p = patch.object(self.module.Gimp, name, value, create=True)
        p.start()
        self.addCleanup(p.stop)

    # --- gradient_fill (#145 item 1) -------------------------------------

    def gradient_on_offset_layer(self, params):
        gimp = Mock()
        p = patch.object(self.module, "Gimp", gimp)
        p.start()
        self.addCleanup(p.stop)
        image = Mock()
        image.get_width.return_value = 300
        image.get_height.return_value = 200
        layer = Mock()
        layer.get_offsets.return_value = (True, 100, 50)
        layer.edit_gradient_fill.return_value = True
        self.plugin._get_image = Mock(return_value=image)
        self.plugin._resolve_layer = Mock(return_value=layer)
        self.plugin._check_writable = Mock()
        self.plugin._color = Mock(side_effect=lambda c: c)
        result = self.plugin._gradient_fill(params)
        self.assertEqual(result["status"], "success", result)
        args = layer.edit_gradient_fill.call_args.args
        return args[-4:]

    def test_gradient_points_are_image_coordinates(self):
        points = self.gradient_on_offset_layer({"x1": 100, "y1": 50, "x2": 200, "y2": 100})
        self.assertEqual(points, (0.0, 0.0, 100.0, 50.0))

    def test_gradient_default_end_is_the_image_corner(self):
        points = self.gradient_on_offset_layer({})
        self.assertEqual(points, (-100.0, -50.0, 200.0, 150.0))

    # --- _create_display (#145 item 5) ------------------------------------

    def test_create_display_forgets_closed_windows(self):
        new_display = Mock()
        self.patch_gimp("Display", Mock(name=Mock(), new=Mock(return_value=new_display)))
        self.module.Gimp.Display.name.return_value = ":0"
        self.patch_gimp("displays_flush", Mock())
        closed, open_ = Mock(), Mock()
        closed.is_valid.return_value = False
        open_.is_valid.return_value = True
        self.plugin._displays = {1: closed, 2: open_}
        image = Mock()
        image.get_id.return_value = 3
        self.assertTrue(self.plugin._create_display(image))
        self.assertEqual(self.plugin._displays, {2: open_, 3: new_display})

    # --- close_image (#145 item 5) ----------------------------------------

    def close_tracked_image(self, display, image_is_valid):
        self.patch_gimp("displays_flush", Mock())
        image = Mock()
        image.get_id.return_value = 7
        image.is_valid.side_effect = image_is_valid
        self.plugin._get_image = Mock(return_value=image)
        self.plugin._displays = {7: display}
        return image, self.plugin._close_image({})

    def test_close_image_reports_a_failed_window_delete(self):
        display = Mock()
        display.is_valid.return_value = True
        display.delete.side_effect = RuntimeError("boom")
        image, result = self.close_tracked_image(display, [True, True])
        self.assertEqual(result["status"], "error")
        self.assertIn("Could not close the image's window: boom", result["error"])
        self.assertIn(7, self.plugin._displays, "the window must stay tracked for a retry")
        image.delete.assert_not_called()

    def test_close_image_untracks_a_closed_window(self):
        display = Mock()
        display.is_valid.return_value = True
        # Deleting the last display deletes the image too.
        image, result = self.close_tracked_image(display, [False, False])
        self.assertEqual(result, {"status": "success", "results": {"status": "success"}})
        display.delete.assert_called_once_with()
        self.assertEqual(self.plugin._displays, {})

    # --- get_image_metadata (#163 item 2) ---------------------------------

    def metadata(self, request):
        self.plugin._get_image = Mock(side_effect=RuntimeError("stop here"))
        result = self.plugin.execute_command(json.dumps(request))
        self.assertEqual(result["status"], "error")
        self.assertIn("stop here", result["error"])
        return self.plugin._get_image.call_args.args

    def test_metadata_passes_image_index(self):
        self.assertEqual(self.metadata({"type": "get_image_metadata",
                                        "params": {"image_index": 2}}), (2,))

    def test_metadata_defaults_to_image_0(self):
        self.assertEqual(self.metadata({"type": "get_image_metadata"}), (0,))

    def test_metadata_rejects_an_index_past_the_open_images(self):
        # The stub has one image open.
        result = self.plugin._get_current_image_metadata({"image_index": 1})
        self.assertEqual(result["status"], "error")
        self.assertIn("out of range", result["error"])

    # --- save_xcf (#163 item 5) -------------------------------------------

    def test_save_xcf_without_the_procedure_is_a_clear_error(self):
        self.plugin._get_image = Mock(return_value=Mock())
        self.plugin._lookup_pdb = Mock(side_effect=RuntimeError(
            "PDB procedure 'gimp-xcf-save' not found"))
        result = self.plugin._save_xcf({"file_path": "/x/a.xcf"})
        self.assertEqual(result["status"], "error")
        self.assertIn("'gimp-xcf-save' not found", result["error"])

    def test_save_xcf_runs_gimp_xcf_save(self):
        image = Mock()
        proc = Mock()
        self.plugin._get_image = Mock(return_value=image)
        self.plugin._lookup_pdb = Mock(return_value=proc)
        self.plugin._run_pdb = Mock()
        result = self.plugin._save_xcf({"file_path": "/x/a.xcf"})
        self.assertEqual(result["status"], "success", result)
        self.plugin._lookup_pdb.assert_called_once_with("gimp-xcf-save")
        cfg = proc.create_config.return_value
        cfg.set_property.assert_any_call("image", image)
        cfg.set_property.assert_any_call("file", "/x/a.xcf")
        self.plugin._run_pdb.assert_called_once_with(proc, cfg)


if __name__ == "__main__":
    unittest.main()
