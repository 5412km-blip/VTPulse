"""下載清單在確認視窗期間更新時的刪除回歸測試。"""

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from converter import ClipperApp, _download_history_path_key, _mark_deleted_download_history


class DownloadHistoryDeletionTests(unittest.TestCase):
    def test_mark_uses_paths_after_reorder(self):
        with tempfile.TemporaryDirectory() as folder:
            first = Path(folder) / "first.png"
            second = Path(folder) / "second.png"
            history = [("完成", "second", second), ("完成", "first", first)]
            _mark_deleted_download_history(history, {_download_history_path_key(first)})
            self.assertEqual(history[0], ("完成", "second", second))
            self.assertEqual(history[1][0], "_deleted")

    def test_both_tabs_handle_history_cleared_during_confirmation(self):
        for tab in ("generic", "media"):
            with self.subTest(tab=tab), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "selected"
                history = [("完成", "url", path)]
                app = SimpleNamespace(
                    _generic_dl_history=history,
                    _media_dl_history=history,
                    _url_map_by_path={_download_history_path_key(path): "url"},
                    _sync_folder_history=Mock(),
                    _save_download_history=Mock(),
                    _clear_media_preview_if_needed=Mock(),
                    log_generic=Mock(),
                    log_media=Mock(),
                )
                setattr(app, "_get_selected_" + tab + "_entries", lambda: [("0", "完成", "url", path)])

                def delete_during_refresh(paths, _logger):
                    history.clear()
                    return paths

                app._action_delete_paths = delete_during_refresh
                getattr(ClipperApp, "_" + tab + "_sel_delete")(app)
                self.assertEqual(history, [])
                self.assertEqual(app._url_map_by_path, {})
                app._sync_folder_history.assert_called_once_with(tab, force=True)
                app._save_download_history.assert_called_once()

    def test_clip_delete_uses_original_objects_after_reorder(self):
        with tempfile.TemporaryDirectory() as folder:
            selected_path = Path(folder) / "selected.mp4"
            selected_path.write_bytes(b"x")
            selected = SimpleNamespace(source_clip_path=selected_path)
            other = SimpleNamespace(source_clip_path=Path(folder) / "other.mp4")
            app = SimpleNamespace(
                clips=[selected, other],
                _get_selected_clip_indices=lambda: [0],
                _learn_from_clip_rejected=Mock(),
                _refresh_clip_tree=Mock(),
                _redraw_overview_timeline=Mock(),
                log=Mock(),
            )

            def delete_during_reorder(paths, _logger):
                app.clips[:] = [other, selected]
                return paths

            app._action_delete_paths = delete_during_reorder
            ClipperApp._delete_selected_clip_files(app)
            self.assertEqual(app.clips, [other])
            app._learn_from_clip_rejected.assert_called_once_with(selected)


if __name__ == "__main__":
    unittest.main()
