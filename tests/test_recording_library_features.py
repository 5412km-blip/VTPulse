"""離線側錄與直播庫功能測試。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bot import cleanup_verified_mkv_fragments, _cleanup_invalid_live_part_files, _finalize_live_recorded_part_file
from media_ops import has_unmerged_recording_files
from streamer_memory import extract_game_type_tags_from_title, resolve_streamer_name


class RecordingLibraryTests(unittest.TestCase):
    def test_finalize_manual_stop_cleans_multiple_untracked_parts(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            tiny, zero = folder / "tiny.part", folder / "zero.part"
            tiny.write_bytes(b"x")
            zero.write_bytes(b"")
            with patch("bot._probe_has_valid_media_streams", return_value=False):
                self.assertIsNone(_finalize_live_recorded_part_file([tiny, zero]))
                self.assertTrue(tiny.exists() and zero.exists())
                track = folder / "show.f140.mkv.part"
                track.write_bytes(b"x")
                self.assertIsNone(_finalize_live_recorded_part_file([tiny, zero], manual_stop=True))
                self.assertTrue(tiny.exists() and zero.exists() and track.exists())
                track.unlink()
                self.assertIsNone(_finalize_live_recorded_part_file([tiny, zero], manual_stop=True))
                self.assertFalse(tiny.exists() or zero.exists())

    def test_manual_stop_only_cleans_tiny_single_part(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            tiny = folder / "single.mkv.part"
            tiny.write_bytes(b"x")
            with patch("bot._probe_has_valid_media_streams", return_value=False):
                _cleanup_invalid_live_part_files([tiny])
                self.assertTrue(tiny.exists())
                _cleanup_invalid_live_part_files([tiny], manual_stop=True)
                self.assertFalse(tiny.exists())
                for name in ("show.f140.mkv.part", "show.mkv.part-Frag1.part", "show.ytdl"):
                    part = folder / name
                    part.write_bytes(b"x")
                    _cleanup_invalid_live_part_files([part], manual_stop=True)
                    self.assertTrue(part.exists())
                    part.unlink()
                large = folder / "show_live_123.mkv.part"
                large.write_bytes(b"x" * (64 * 1024 + 1))
                _cleanup_invalid_live_part_files([large], manual_stop=True)
                self.assertTrue(large.exists())

    def test_cleanup_requires_verified_final(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            names = ["show.f303.mkv", "show.f140.mkv.part", "show.f303.mkv.part-Frag1.part",
                     "show.f303.mkv.ytdl", "show_live_123.mkv", ".vtpulse_live_stream"]
            for name in names:
                (folder / name).write_bytes(b"x")
            final = folder / "show.mkv"
            with patch("bot._probe_has_valid_media_streams", return_value=False):
                cleanup_verified_mkv_fragments(final)
                final.write_bytes(b"x" * (512 * 1024 + 1))
                cleanup_verified_mkv_fragments(final)
            self.assertTrue(all((folder / name).exists() for name in names))
            with patch("bot._probe_has_valid_media_streams", return_value=True):
                cleanup_verified_mkv_fragments(final)
            self.assertFalse((folder / names[2]).exists())
            self.assertFalse((folder / names[3]).exists())
            self.assertTrue(all((folder / names[i]).exists() for i in (0, 1, 4, 5)))

    def test_unmerged_warning(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "show.f303.mkv").write_bytes(b"x")
            (folder / "show.f140.mkv.part").write_bytes(b"x")
            self.assertTrue(has_unmerged_recording_files(folder))
            (folder / "show.mkv").write_bytes(b"x" * (512 * 1024 + 1))
            with patch("bot._probe_has_valid_media_streams", return_value=True):
                self.assertFalse(has_unmerged_recording_files(folder))

    def test_title_and_uploader(self):
        title = "【#ホロクリスマス歌枠リレー】歌【#綺々羅々ヴィヴィ #hololive】"
        self.assertEqual(resolve_streamer_name(uploader="Takanashi Kiara", vod_title=title), "Takanashi Kiara")
        tags = extract_game_type_tags_from_title(title)
        self.assertFalse(any("hololive" in tag.lower() or "リレー" in tag for tag in tags))
        self.assertEqual(resolve_streamer_name(vod_title="【#ホロクリスマス歌枠リレー】歌"), "")
        self.assertEqual(resolve_streamer_name(vod_title="【ホロライブ_さくらみこ】歌"), "さくらみこ")


if __name__ == "__main__":
    unittest.main()
