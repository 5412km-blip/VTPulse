import unittest
import tempfile
import json
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from unittest import mock
import xml.etree.ElementTree as ET
import live_scheduler as ls
import nle_export
import collab_workflow


class CollabTests(unittest.TestCase):
    def setUp(self):
        self.test_mode = mock.patch.dict("os.environ", {"VTPULSE_TEST_MODE": "1"})
        self.test_mode.start()
        self.addCleanup(self.test_mode.stop)

    def test_offsets(self):
        a = ls.ScheduledLiveItem("a", "a", actual_start_utc=1000)
        b = ls.ScheduledLiveItem("b", "b", actual_start_utc=1360)
        self.assertEqual(ls.compute_collab_member_offset(a,b), (-360.0,"metadata"))
        b.actual_start_utc = 820
        self.assertEqual(ls.compute_collab_member_offset(a,b)[0],180)
        a.manual_sync_sec, b.manual_sync_sec = 600, 240
        self.assertEqual(ls.compute_collab_member_offset(a,b),(-360.0,"manual"))
        self.assertEqual(ls.compute_collab_member_offset(a,a),(0.0,"anchor"))

    def test_ranges(self):
        rows = ls.map_anchor_ranges_to_member([(1,600,660,"A"),(2,10,20,"B")],-360)
        self.assertEqual((rows[0]["dl_start"],rows[0]["dl_end"]),(225,315))
        self.assertTrue(rows[1]["skipped"])
        self.assertEqual(rows[1]["skip_reason"],"before_member_start")
        row = ls.map_anchor_ranges_to_member([(1,5,30,"C")],0)[0]
        self.assertEqual(row["dl_start"],0)

    def test_persistence(self):
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
            path = Path(td)/"schedules.json"
            for version in (1,2):
                path.write_text(json.dumps(dict(version=version,items=[dict(id="old",url="https://example.com/old")],
                    projects=[dict(id="relay",name="Relay",project_type="relay")])),encoding="utf-8")
                mgr=ls.LiveScheduleManager(storage_path=path)
                mgr.load()
                p=mgr.create_project("Collab",project_type="collab")
                members=mgr.add_collab_members(p.id,[dict(url="https://example.com/a"),dict(url="https://example.com/b")])
                mgr.update_collab_project(p.id,highlight_ranges=[dict(start=10,end=20,title="A")])
                other=ls.LiveScheduleManager(storage_path=path)
                other.load()
                self.assertEqual(len(other.list_items()),3)
                self.assertEqual(other.get_project(p.id).anchor_item_id,members[0].id)
                self.assertEqual(other.get_project("relay").name,"Relay")

    def test_download_and_manifest(self):
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as td, mock.patch.dict("os.environ",{"VTCLIP_LOCAL_ONLY_PRIVACY":"0"}):
            base=Path(td)
            mgr=ls.LiveScheduleManager(storage_path=base/"schedule.json")
            p=mgr.create_project("Collab",project_type="collab")
            members=mgr.add_collab_members(p.id,[dict(url="https://example.com/%d"%i) for i in range(4)])
            for m in members:
                mgr.update_collab_item(m.id,manual_sync_sec=100)
            mgr.update_collab_project(p.id,highlight_ranges=[dict(start=60,end=70,title="A"),dict(start=100,end=110,title="B")])
            p=mgr.get_project(p.id)
            def fake(url, output_dir, output_stem, start_sec, end_sec, **kw):
                path=Path(output_dir)/(output_stem+".mp4")
                path.write_bytes(b"video")
                path.with_suffix(".info.json").write_text(json.dumps({"_range_offset_sec":int(start_sec)}),encoding="utf-8")
                return {"file":path}
            with mock.patch.object(collab_workflow,"download_collab_highlight",side_effect=fake) as dl:
                result=collab_workflow.download_collab_ranges(mgr,p,base)
                self.assertEqual(len(result),6)
                self.assertEqual(dl.call_count,6)
                with self.assertRaises(ValueError):
                    collab_workflow.download_collab_ranges(mgr,p,base,local_only=True)
                self.assertEqual(dl.call_count,6)
            directory=ls.resolve_collab_output_dir(p,base)
            self.assertEqual(len(list(directory.glob("*.mp4"))),6)
            manifest=json.loads((directory/"collab_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(len(manifest["members"]),4)
            self.assertTrue((directory/".vtpulse_collab_dir").is_file())

    def test_download_sidecar(self):
        import bot
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
            path=Path(td)/"H01.mp4"
            path.write_bytes(b"video")
            with mock.patch.object(bot,"download_generic_video",return_value={"file":path}) as downloader, \
                 mock.patch.dict("os.environ",{"VTCLIP_LOCAL_ONLY_PRIVACY":"0"}):
                bot.download_collab_highlight("https://example.com/a",td,"H01",12.5,30.2)
                data=json.loads(path.with_suffix(".info.json").read_text(encoding="utf-8"))
                self.assertEqual(data["_range_offset_sec"],12)
                self.assertEqual(downloader.call_args.kwargs["end_sec"],31)
                with self.assertRaises(ValueError):
                    bot.download_collab_highlight("https://example.com/a",td,"H01",12,30,local_only=True)
                self.assertEqual(downloader.call_count,1)

    def test_library_preserves_collaboration_media(self):
        from models import LocalVodEntry
        from ui_vod_library import collect_managed_vod_delete_targets
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
            root=Path(td)/"downloads"
            directory=root/"collabs"/"Project"
            directory.mkdir(parents=True)
            video=directory/"view.mp4"
            video.write_bytes(b"video")
            entry=LocalVodEntry(folder_name="collabs",title="Test",video_path=video,chat_path=None,
                                clip_dir=Path(td)/"clips"/"collabs",clip_files=[],mtime=0)
            for mode in ("all","downloads_all","video_only","video_and_chat"):
                self.assertEqual(collect_managed_vod_delete_targets([entry],root,mode),[])

    def test_fcpxml(self):
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
            base=Path(td)
            tracks=[dict(path=base/("v%d.mp4"%i),lane=i,timeline_start_sec=10*i,
                         source_start_sec=0,duration_sec=60) for i in range(3)]
            out=nle_export.export_collab_multitrack_fcpxml(base/"out.fcpxml","Test",tracks)
            root=ET.parse(out).getroot()
            clips=root.findall(".//asset-clip")
            self.assertEqual({c.get("lane") for c in clips},{"0","1","2"})
            self.assertEqual(next(c for c in clips if c.get("lane")=="1").get("offset"),"300/30s")


if __name__ == "__main__":
    unittest.main()
