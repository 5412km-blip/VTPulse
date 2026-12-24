"""Offline planner interaction and layout checks."""
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace, MethodType
from unittest import mock
import tkinter as tk

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import converter
import i18n
import live_scheduler
import ui_event_planner


def check_planner_gui(app):
    with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
        root = Path(td)
        manager = live_scheduler.LiveScheduleManager(storage_path=root/"live_schedules.json")
        p = manager.create_project("Long project " * 12)
        manager.add_relay_legs(p.id,[{"url":"https://example.com/a","title":"Long title "*15,
                                    "streamer":"Streamer"},
                                   {"url":"https://example.com/b","title":"Second"}],sort_by_schedule=False)
        with mock.patch.dict("os.environ", {"VTPULSE_TEST_MODE":"1"}), \
             mock.patch.object(app,"live_scheduler",manager,create=True), \
             mock.patch.object(converter,"_UI_CRASH_LOG_PATH",root/"ui_crash.log"), \
             mock.patch.object(ui_event_planner,"get_screen_work_area",return_value=(0,0,800,600)), \
             mock.patch.object(converter,"get_screen_work_area",return_value=(0,0,800,600)):
            for language in ("zh-TW","en","ja","ko"):
                i18n.set_language(language)
                win=ui_event_planner.EventPlannerWindow(app)
                try:
                    win.notebook.select(0)
                    win.update()
                    assert win.winfo_width() <= 738 and win.winfo_height() <= 530
                    for button in (win.refresh_btn,win.close_btn):
                        assert button.winfo_ismapped()
                        assert button.winfo_rooty()+button.winfo_height() <= win.winfo_rooty()+win.winfo_height()+2
                    row=win.tree.get_children()[0]
                    win.tree.selection_set(row)
                    win.update()
                    assert win._schedule_detail.get("1.0","end").strip()
                    win._schedule_tip.row=row
                    win._schedule_tip.show(row,10,10)
                    assert win._schedule_tip.tip is not None
                    win._schedule_tip.hide()
                    assert win._schedule_tip.tip is None
                    win._sort_schedule_column("time")
                    assert "▼" in win.tree.heading("time","text")
                    win.notebook.select(1)
                    win.update()
                    rows=win.relay_tree.get_children()
                    assert len(rows)==2
                    original=[x.id for x in manager.list_project_items(p.id)]
                    box=win.relay_tree.bbox(rows[0])
                    box2=win.relay_tree.bbox(rows[1])
                    def event(box):
                        return SimpleNamespace(x=box[0]+5,y=box[1]+box[3]//2,
                                               x_root=box[0]+5,y_root=box[1]+box[3]//2)
                    win._relay_drag.press(event(box))
                    win._relay_drag.motion(event(box2))
                    win._relay_drag.release(event(box2))
                    reordered=manager.list_project_items(p.id)
                    assert [x.id for x in reordered]==original[::-1]
                    assert [x.order_index for x in reordered]==[1,2]
                    assert win._relay_drag.state is None
                finally:
                    win._on_close()
                assert win._schedule_tip.tip is None and win._relay_tip.tip is None
    i18n.set_language("zh-TW")


def main():
    with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
        app=tk.Tk()
        app.geometry("700x500+0+0")
        app._fit_dialog_to_content=MethodType(converter.ClipperApp._fit_dialog_to_content,app)
        app.local_only_privacy_var=tk.BooleanVar(value=True)
        app.MAX_CONCURRENT_LIVE_RECORDS=3
        app.clips=[]
        app.update()
        try:
            check_planner_gui(app)
        finally:
            app.destroy()
    print("Planner GUI checks passed")


if __name__ == "__main__":
    main()
