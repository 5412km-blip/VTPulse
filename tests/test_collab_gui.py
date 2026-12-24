"""Offline collaboration tab layout checks."""
import tempfile
from pathlib import Path
import sys
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import tkinter as tk
from types import MethodType
from unittest import mock
import i18n
import live_scheduler
import ui_event_planner
import converter


def _check_collab_gui(app):
    for language in ("zh-TW","en","ja","ko"):
        i18n.set_language(language)
        with mock.patch.object(ui_event_planner,"get_screen_work_area",return_value=(0,0,800,600)), \
             mock.patch.object(converter,"get_screen_work_area",return_value=(0,0,800,600)):
            win=ui_event_planner.EventPlannerWindow(app)
            try:
                win.notebook.select(2)
                win.update()
                assert win.winfo_width() <= 738 and win.winfo_height() <= 530
                for button in (win.refresh_btn,win.close_btn):
                    assert button.winfo_ismapped()
                    assert button.winfo_rooty()+button.winfo_height() <= win.winfo_rooty()+win.winfo_height()+2
                    assert button.winfo_rootx()+button.winfo_width() <= win.winfo_rootx()+win.winfo_width()+2
                for title,labels in (("collab.manual",["collab.time_hint"]),
                                     ("collab.add",["collab.col_start","collab.col_end","collab.col_title"])):
                    checked=[]
                    def inspect():
                        dialogs=[c for c in win.winfo_children() if isinstance(c,tk.Toplevel)]
                        for dlg in dialogs:
                            dlg.update_idletasks()
                            checked.append(dlg.winfo_width() <= 720 and dlg.winfo_height() <= 510)
                            dlg.destroy()
                    win.after(120,inspect)
                    win._collab_prompt(title,labels)
                    assert checked and all(checked), (language,title,checked)
            finally:
                win._on_close()
    i18n.set_language("zh-TW")


def check_collab_gui(app):
    with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
        root = Path(td)
        manager = live_scheduler.LiveScheduleManager(storage_path=root / "live_schedules.json")
        with mock.patch.dict("os.environ", {"VTPULSE_TEST_MODE": "1"}), \
             mock.patch.object(app, "live_scheduler", manager), \
             mock.patch.object(ui_event_planner.EventPlannerWindow, "_collab_base", return_value=root / "downloads"), \
             mock.patch.object(converter, "_UI_CRASH_LOG_PATH", root / "ui_crash.log"):
            _check_collab_gui(app)


def main():
    with tempfile.TemporaryDirectory(dir=str(ROOT)) as td:
        app=tk.Tk()
        app.geometry("700x500+0+0")
        app._fit_dialog_to_content=MethodType(converter.ClipperApp._fit_dialog_to_content,app)
        app.live_scheduler=live_scheduler.LiveScheduleManager(storage_path=Path(td)/"schedule.json")
        app.local_only_privacy_var=tk.BooleanVar(value=True)
        app.MAX_CONCURRENT_LIVE_RECORDS=3
        app.clips=[]
        app.update()
        try:
            check_collab_gui(app)
        finally:
            app.destroy()
    print("Collaboration GUI checks passed")


if __name__ == "__main__":
    main()
