"""VTPulse 自動化 GUI 操作壓測腳本（Smoke / Monkey Test）。

啟動真實 ClipperApp，透過 after() 事件排程模擬使用者操作：
1. 五大主分頁切換與邊界輸入防呆
2. 拆歌模式「鎖定 -> 解鎖 -> 切換 -> 重鎖」聯動
3. 主要輔助視窗開啟、排版驗證與銷毀
4. 背景運行 withdraw() 期間透過 local_bridge 連續送出請求與 /api/focus 還原
5. 「🔒 僅本機模式」全鏈路攔截驗證
"""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import messagebox
from typing import Any, List, Optional, Tuple
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _http_json(
    port: int,
    method: str,
    path: str,
    payload: Any = None,
    token: str = "",
    host_header: str = "",
) -> Tuple[int, str]:
    url = f"http://127.0.0.1:{port}{path}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Clipper-Token"] = token
    if host_header:
        headers["Host"] = host_header
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), body


def run_gui_smoke() -> int:
    import converter
    import llm_client
    import local_bridge
    import sheet_sync
    import vocal_separator
    import whisper_engine

    crash_log = ROOT_DIR / "cache" / "ui_crash.log"
    initial_crash_size = crash_log.stat().st_size if crash_log.is_file() else 0

    # 完整隔離設定檔至臨時目錄（僅唯讀複製初始結構，絕不寫回真實 config.json 或 bridge_config.json）
    import live_scheduler as _live_sched_mod
    isolated_tmp = tempfile.TemporaryDirectory()
    isolated_cfg_path = Path(isolated_tmp.name) / "config.json"
    isolated_sched_path = Path(isolated_tmp.name) / "live_schedules.json"
    real_cfg_path = ROOT_DIR / "config.json"
    if real_cfg_path.is_file():
        isolated_cfg_path.write_bytes(real_cfg_path.read_bytes())

    recorded_dialogs: List[Tuple[str, str, str]] = []
    failures: List[str] = []
    passed: List[str] = []

    def _rec_box(kind: str, default_ret: Any):
        def _fn(title: str = "", message: str = "", *args: Any, **kwargs: Any) -> Any:
            recorded_dialogs.append((kind, str(title), str(message)))
            return default_ret
        return _fn

    # 攔截實際下載工作緒、彈窗與本機設定／橋接配對寫入，避免壓測期間連網或汙染真實檔案
    patches = [
        mock.patch.dict(os.environ, {"VTPULSE_TEST_MODE": "1"}),
        mock.patch.object(converter, "_UI_CRASH_LOG_PATH", Path(isolated_tmp.name) / "ui_crash.log"),
        mock.patch.object(messagebox, "showinfo", side_effect=_rec_box("info", "ok")),
        mock.patch.object(messagebox, "showwarning", side_effect=_rec_box("warn", "ok")),
        mock.patch.object(messagebox, "showerror", side_effect=_rec_box("error", "ok")),
        mock.patch.object(messagebox, "askyesno", side_effect=_rec_box("yesno", False)),
        mock.patch.object(messagebox, "askokcancel", side_effect=_rec_box("okcancel", False)),
        mock.patch.object(messagebox, "askyesnocancel", side_effect=_rec_box("yesnocancel", None)),
        mock.patch.object(converter, "CONFIG_PATH", isolated_cfg_path),
        mock.patch.object(_live_sched_mod, "DEFAULT_SCHEDULES_PATH", isolated_sched_path),
        mock.patch.object(converter, "register_vtpulse_url_protocol", return_value=True),
        mock.patch.object(converter, "write_bridge_pairing_config", return_value=None),
        mock.patch.object(local_bridge, "write_bridge_pairing_config", return_value=None),
        mock.patch.object(converter.ClipperApp, "_write_bridge_pairing_config", return_value=True),
    ]
    for p in patches:
        p.start()

    app: Any = None
    try:
        app = converter.ClipperApp()
        # 禁止壓測期間實際啟動外部下載子程序、系統匣背景圖示或寫入設定檔
        app._start_generic_queue_worker = lambda *a, **kw: None
        app._enqueue_bridge_stream = lambda url, mode="assets_analyze": (True, "已模擬排入直播佇列")
        app._enqueue_bridge_media_download = lambda url: (True, "已模擬排入圖片佇列")
        app._start_tray_icon = lambda: None
        app._save_config = lambda *a, **kw: None

        def _check(name: str, cond: bool, detail: str = "") -> None:
            if cond:
                passed.append(name)
            else:
                failures.append(f"{name}: {detail}")

        def _close_extra_toplevels() -> None:
            for w in list(app.winfo_children()):
                if isinstance(w, tk.Toplevel):
                    try:
                        if w.winfo_exists():
                            w.destroy()
                    except Exception:
                        pass
            app.update()

        def step_1_tabs_and_edge_inputs() -> None:
            try:
                tab_count = len(app.notebook.tabs())
                _check("五大主分頁數量", tab_count == 5, f"實際 {tab_count}")
                for idx in range(tab_count):
                    app.notebook.select(idx)
                    app.update()

                # 分頁 0：直播精華剪輯 — 空網址、不存在路徑、異常範圍
                app.notebook.select(0)
                app.update()
                app.url_var.set("   ")
                app.video_var.set(r"Z:\non_existent_vtpulse_video_999.mp4")
                if hasattr(app, "dl_start_var") and hasattr(app, "dl_end_var"):
                    app.dl_start_var.set("01:00:00")
                    app.dl_end_var.set("00:10:00")
                app.update()

                # 分頁 1：人聲／背景分離 — 不存在檔案與帶入直播頁影片
                app.notebook.select(1)
                app.update()
                if hasattr(app, "vocal_sep_tab") and app.vocal_sep_tab is not None:
                    app.vocal_sep_tab.add_paths([r"Z:\non_existent_vtpulse_audio_999.mp4"])
                    app.vocal_sep_tab._import_from_tab1_video()
                    app.update()

                # 分頁 2：影片轉 SRT 字幕 — 不存在檔案
                app.notebook.select(2)
                app.update()
                app._srt_add_paths([Path(r"Z:\non_existent_vtpulse_srt_999.mp4")])
                app.update()

                # 分頁 3：全平台純下載影片 — 多行無效文字 + 異常時間區間
                app.notebook.select(3)
                app.update()
                app.generic_url_text.delete("1.0", tk.END)
                app.generic_url_text.insert("1.0", "\n   \n這不是網址\nhttps://example.com/test_vtpulse\n")
                if hasattr(app, "generic_range_start_var") and hasattr(app, "generic_range_end_var"):
                    app.generic_range_start_var.set("00:15:00")
                    app.generic_range_end_var.set("00:02:00")
                    app._add_generic_range_segment()
                app.update()

                # 分頁 4：圖片／GIF 下載 — 空行與無效文字
                app.notebook.select(4)
                app.update()
                app.media_url_text.delete("1.0", tk.END)
                app.media_url_text.insert("1.0", "\n  \n無效網址文字\n")
                app.update()

                app.notebook.select(0)
                app.update()
                _check("五大分頁切換與邊界輸入", True)

                # 測試 7 套現代主題即時切換
                import ui_theme
                for tname in ui_theme.THEME_ORDER:
                    app.ui_theme_var.set(tname)
                    app._apply_ui_theme(save=False)
                    app.update()
                app.ui_theme_var.set(ui_theme.DEFAULT_THEME_NAME)
                app._apply_ui_theme(save=False)
                app.update()
                _check("七套配色主題即時切換", len(ui_theme.THEME_ORDER) == 7, str(ui_theme.THEME_ORDER))
            except Exception as exc:
                failures.append(f"step_1_tabs_and_edge_inputs 例外: {exc!r}")
            app.after(50, step_2_song_lock)

        def step_2_song_lock() -> None:
            try:
                # 確認預設上鎖
                st_init = str(app.song_split_cb.cget("state"))
                val_init = app.song_split_mode_var.get()
                _check(
                    "拆歌模式預設上鎖",
                    st_init == "disabled" and ("🔒" in val_init or "鎖定" in val_init or "Locked" in val_init),
                    f"state={st_init}, val={val_init}",
                )
                # 解鎖
                app._toggle_song_split_lock()
                app.update()
                st_unlocked = str(app.song_split_cb.cget("state"))
                _check("拆歌模式解鎖成功", st_unlocked == "readonly", f"state={st_unlocked}")
                # 切換為僅拆歌曲
                vals = list(app.song_split_cb.cget("values"))
                if len(vals) >= 3:
                    app.song_split_mode_var.set(vals[2])
                    app.update()
                # 重新上鎖
                app._toggle_song_split_lock()
                app.update()
                st_relocked = str(app.song_split_cb.cget("state"))
                val_relocked = app.song_split_mode_var.get()
                _check(
                    "拆歌模式重鎖歸位",
                    st_relocked == "disabled" and ("🔒" in val_relocked or "鎖定" in val_relocked or "Locked" in val_relocked),
                    f"state={st_relocked}, val={val_relocked}",
                )
            except Exception as exc:
                failures.append(f"step_2_song_lock 例外: {exc!r}")
            app.after(50, step_3_dialogs)

        def step_3_dialogs() -> None:
            dialog_openers = [
                ("系統設定", lambda: app.open_settings_dialog()),
                ("瀏覽器插件管理", lambda: app.open_browser_bridge_dialog()),
                ("本機直播庫", lambda: app.open_vod_library_window()),
                ("標籤管理", lambda: app.open_vod_tags_dialog()),
                ("專名詞庫", lambda: app.open_whisper_glossary_dialog()),
                ("關鍵字搜尋", lambda: app.open_keyword_search_window()),
                ("表格批次處理", lambda: app.open_sheet_batch_window()),
                ("歌詞對齊對話框", lambda: app._open_lyrics_align_dialog()),
                ("自訂 ASR 管理", lambda: app.open_custom_asr_manager_dialog()),
            ]
            for label, opener in dialog_openers:
                try:
                    _close_extra_toplevels()
                    # 標籤管理在沒有目前直播資料夾時會依設計提示並返回；
                    # 煙霧測試提供固定資料夾情境，才能驗證其實際視窗與四語版面。
                    if label == "標籤管理" and not app._current_vod_folder.strip():
                        app._current_vod_folder = "gui_smoke_vod"
                    opener()
                    app.update()
                    tops = [w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_exists()]
                    _check(f"開啟視窗：{label}", len(tops) >= 1, "未偵測到 Toplevel 視窗")
                    for w in tops:
                        w.update_idletasks()
                        req_w, req_h = w.winfo_reqwidth(), w.winfo_reqheight()
                        _check(f"視窗尺寸正常：{label}", req_w > 100 and req_h > 60, f"{req_w}x{req_h}")
                        if label == "專名詞庫":
                            swatches = list(getattr(w, "_color_swatch_buttons", []) or [])
                            swatch_ok = len(swatches) == 8 and all(
                                str(b.cget("bg")).strip().lower()
                                == str(getattr(b, "_vtp_swatch_color", "")).strip().lower()
                                and bool(str(b.cget("bg")).strip())
                                for b in swatches
                            )
                            _check(
                                "專名詞庫快速選色色票存在且保留原色",
                                swatch_ok,
                                f"count={len(swatches)}, bgs={[str(b.cget('bg')) for b in swatches]}",
                            )
                    _close_extra_toplevels()
                except Exception as exc:
                    failures.append(f"開啟／關閉視窗「{label}」例外: {exc!r}")
                    _close_extra_toplevels()
            app.after(50, step_4_background_bridge)

        def step_4_background_bridge() -> None:
            bridge_srv = None
            try:
                app.background_run_var.set(True)
                token = local_bridge.generate_bridge_token()
                # 挑選一個閒置埠號啟動獨立橋接測試，避免與既有實例衝突
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", 0))
                    test_port = int(s.getsockname()[1])
                bridge_srv = local_bridge.LocalBridgeServer(
                    port=test_port,
                    token=token,
                    on_focus=lambda: app.after(0, app._restore_and_focus_window),
                    on_add_marker=lambda payload: app._handle_bridge_marker(payload),
                    on_send_url=lambda payload: app._handle_bridge_url(payload),
                    get_status=lambda: {"app": "VTPulse", "connected": True},
                )
                started = bridge_srv.start()
                _check("獨立橋接伺服器啟動成功", started, bridge_srv.last_error)

                # 模擬縮至系統匣隱藏
                app.withdraw()
                app.update()
                _check("背景運行 withdraw 隱藏", app.state() == "withdrawn", f"state={app.state()}")

                results: dict[str, Tuple[int, str]] = {}

                def _fire_http() -> None:
                    results["ping"] = _http_json(test_port, "GET", "/api/ping")
                    results["dns_rebind"] = _http_json(
                        test_port, "GET", "/api/ping", host_header="evil.example.com"
                    )
                    results["send_url"] = _http_json(
                        test_port,
                        "POST",
                        "/api/send_url",
                        {
                            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
                            "action": "download_video",
                            "mode": "direct",
                        },
                        token=token,
                    )
                    results["send_batch"] = _http_json(
                        test_port,
                        "POST",
                        "/api/send_urls_batch",
                        {
                            "urls": [
                                "https://www.youtube.com/watch?v=abc12345678",
                                "https://www.youtube.com/watch?v=def12345678",
                            ],
                            "action": "download_video",
                        },
                        token=token,
                    )
                    results["add_marker"] = _http_json(
                        test_port,
                        "POST",
                        "/api/add_marker",
                        {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "timestamp_sec": 123.4, "note": "壓測標記"},
                        token=token,
                    )
                    results["focus"] = _http_json(test_port, "POST", "/api/focus", {}, token=token)

                th = threading.Thread(target=_fire_http, daemon=True)
                th.start()
                deadline = time.time() + 8.0
                while th.is_alive() and time.time() < deadline:
                    app.update()
                    time.sleep(0.03)
                th.join(timeout=1.0)
                # 處理所有排隊的 after(0, ...)
                for _ in range(10):
                    app.update()
                    time.sleep(0.02)

                ping_code, ping_body = results.get("ping", (0, ""))
                _check("橋接 /api/ping 正常且不洩漏標題", ping_code == 200 and "youtube" not in ping_body.lower(), f"{ping_code}: {ping_body}")
                _check("橋接 DNS Rebinding 防禦 403", results.get("dns_rebind", (0, ""))[0] == 403, str(results.get("dns_rebind")))
                _check("隱藏期間 /api/send_url 成功", results.get("send_url", (0, ""))[0] in (200, 202), str(results.get("send_url")))
                _check("隱藏期間 /api/send_urls_batch 成功", results.get("send_batch", (0, ""))[0] in (200, 202), str(results.get("send_batch")))
                _check("隱藏期間 /api/add_marker 成功", results.get("add_marker", (0, ""))[0] in (200, 202), str(results.get("add_marker")))
                _check("橋接 /api/focus 回傳成功", results.get("focus", (0, ""))[0] in (200, 202), str(results.get("focus")))
                _check("橋接 /api/focus 還原視窗成功", app.state() == "normal", f"state={app.state()}")
            except Exception as exc:
                failures.append(f"step_4_background_bridge 例外: {exc!r}")
            finally:
                if bridge_srv is not None:
                    try:
                        bridge_srv.stop()
                    except Exception:
                        pass
            app.after(50, step_5_local_only_privacy)

        def step_5_local_only_privacy() -> None:
            try:
                app.local_only_privacy_var.set(True)
                app._on_toggle_local_only_privacy()
                app.update()

                def _has_local_only_hint(msg: Any) -> bool:
                    s = str(msg or "")
                    low = s.lower()
                    return any(
                        tok in s or tok in low
                        for tok in ("僅本機", "local-only", "local only", "ローカル限定", "로컬 전용")
                    )

                # 1. llm_client 僅本機模式阻擋 Gemini 與遠端 OpenAI 相容端點
                blocked_llm = False
                try:
                    llm_client.analyze_batch_with_gemini(
                        items=[(1, converter.HotspotCluster(10.0, 20.0, 15.0, 10, 5.0), "test")],
                        model_name="gemini-2.5-flash",
                        provider="gemini",
                    )
                except RuntimeError as e:
                    blocked_llm = _has_local_only_hint(e)
                _check("僅本機模式阻擋 Gemini LLM", blocked_llm, "未被攔截")

                blocked_remote_oai = False
                try:
                    llm_client._call_openai_compat_chat(
                        base_url="https://api.openai.com/v1",
                        api_key="sk-dummy",
                        model_name="gpt-4o-mini",
                        system_prompt="sys",
                        user_prompt="test",
                    )
                except RuntimeError as e:
                    blocked_remote_oai = _has_local_only_hint(e)
                _check("僅本機模式阻擋遠端 OpenAI 端點", blocked_remote_oai, "未被攔截")

                # 2. _select_glossary_for_context 退回本機不拋例外
                sel = app._select_glossary_for_context(title="測試直播標題")
                _check("僅本機模式挑詞庫退回本機", isinstance(sel, list), f"ret={type(sel)}")

                # 3. whisper_engine.translate_srt_segments 攔截遠端翻譯
                blocked_trans = False
                try:
                    whisper_engine.translate_srt_segments(
                        [whisper_engine.SrtSegment(0.0, 2.0, "hello")],
                        target_lang="繁體中文",
                        api_key="dummy",
                        provider="gemini",
                        local_only=True,
                    )
                except RuntimeError as e:
                    blocked_trans = _has_local_only_hint(e)
                _check("僅本機模式阻擋遠端字幕翻譯", blocked_trans, "未被攔截")

                # 4. sheet_sync 阻擋遠端試算表與 Webhook
                blocked_sheet = False
                try:
                    sheet_sync.load_rows_from_google_sheet("https://docs.google.com/spreadsheets/d/dummy")
                except RuntimeError as e:
                    blocked_sheet = _has_local_only_hint(e)
                _check("僅本機模式阻擋 Google 試算表", blocked_sheet, "未被攔截")

                wh_ok, wh_msg = sheet_sync.push_rows_to_webhook(
                    "https://script.google.com/macros/s/dummy/exec", []
                )
                _check("僅本機模式阻擋 Webhook 回寫", (not wh_ok) and _has_local_only_hint(wh_msg), f"{wh_ok}: {wh_msg}")

                # 5. 確認全域與 Tkinter 異常捕捉鉤子皆已安裝
                _check(
                    "異常捕捉鉤子已安裝",
                    hasattr(converter.ClipperApp, "report_callback_exception")
                    and getattr(sys.excepthook, "__name__", "") == "_sys_hook",
                    f"sys.excepthook={sys.excepthook}",
                )
            except Exception as exc:
                failures.append(f"step_5_local_only_privacy 例外: {exc!r}")
            app.after(50, step_6_four_lang_layout_audit)

        def step_6_four_lang_layout_audit() -> None:
            try:
                from tkinter import font as tkfont, ttk
                import i18n

                style = ttk.Style(app)

                def _get_font(w: tk.Misc) -> tkfont.Font:
                    cls = w.winfo_class()
                    fspec: Any = None
                    try:
                        fspec = w.cget("font")
                    except Exception:
                        fspec = None
                    if not fspec:
                        try:
                            st = str(w.cget("style") or "") or cls
                            fspec = style.lookup(st, "font")
                        except Exception:
                            fspec = None
                    if not fspec:
                        fspec = "TkDefaultFont"
                    try:
                        if isinstance(fspec, tkfont.Font):
                            return fspec
                        return tkfont.nametofont(str(fspec))
                    except Exception:
                        try:
                            return tkfont.Font(root=w, font=fspec)
                        except Exception:
                            return tkfont.nametofont("TkDefaultFont")

                def _measure(fnt: tkfont.Font, text: str) -> int:
                    if not text:
                        return 0
                    return max((fnt.measure(ln) for ln in str(text).splitlines()), default=0)

                def _audit_real_pixels(root_widget: tk.Misc, scope: str) -> List[str]:
                    issues: List[str] = []

                    def _walk(w: tk.Misc) -> None:
                        try:
                            if not w.winfo_exists():
                                return
                        except Exception:
                            return
                        cls = w.winfo_class()
                        try:
                            mapped = bool(w.winfo_ismapped())
                        except Exception:
                            mapped = False
                        if mapped and w is not root_widget:
                            try:
                                x = w.winfo_x()
                                width = w.winfo_width()
                                parent = w.master
                                pw = parent.winfo_width() if parent is not None else 0
                                fnt = _get_font(w)

                                # 5. 邊界溢出檢查（右邊界與底部可視邊界）
                                if pw > 30 and width > 1 and (x + width > pw + 8):
                                    txt = ""
                                    try:
                                        txt = str(w.cget("text"))[:28]
                                    except Exception:
                                        pass
                                    issues.append(f"[{scope}] OVERFLOW_X {cls} '{txt}' x+w={x+width}>pw={pw}")
                                if cls in ("TButton", "Button") and root_widget.winfo_height() > 100:
                                    # 若位於可捲動 Canvas 內部則屬正常捲動內容，不誤判為視窗下緣裁切
                                    in_scroll_canvas = False
                                    anc = w.master
                                    while anc is not None and anc is not root_widget:
                                        if anc.winfo_class() == "Canvas":
                                            in_scroll_canvas = True
                                            break
                                        anc = getattr(anc, "master", None)
                                    if not in_scroll_canvas:
                                        wy_bottom = (w.winfo_rooty() - root_widget.winfo_rooty()) + w.winfo_height()
                                        if wy_bottom > root_widget.winfo_height() + 6:
                                            txt = str(w.cget("text") or "")[:28]
                                            issues.append(f"[{scope}] OVERFLOW_Y {cls} '{txt}' bottom={wy_bottom}>win_h={root_widget.winfo_height()}")

                                # 1. Button / Checkbutton / Radiobutton / Label 真實像素寬度
                                if cls in ("TButton", "Button", "TCheckbutton", "Checkbutton", "TRadiobutton", "Radiobutton"):
                                    txt = str(w.cget("text") or "")
                                    if txt and "\n" not in txt and width > 1:
                                        px = _measure(fnt, txt)
                                        pad = 18 if ("Check" in cls or "Radio" in cls) else 8
                                        if px > width - pad:
                                            issues.append(f"[{scope}] BTN_CLIP {cls} '{txt}' px={px}>avail={width-pad}")
                                elif cls in ("TLabel", "Label"):
                                    txt = str(w.cget("text") or "")
                                    wrap = 0
                                    try:
                                        wrap = int(w.cget("wraplength") or 0)
                                    except Exception:
                                        wrap = 0
                                    if txt and "\n" not in txt and wrap <= 0 and width > 1:
                                        px = _measure(fnt, txt)
                                        if px > width + 4:
                                            issues.append(f"[{scope}] LBL_CLIP {cls} '{txt[:32]}' px={px}>w={width}")

                                # 2. Combobox 當前值與全部 values 像素寬度（扣除 30px 下拉箭頭）
                                elif cls == "TCombobox" and width > 1:
                                    cur_v = str(w.get() or "")
                                    vals = tuple(str(v) for v in (w.cget("values") or ()))
                                    avail = width - 30
                                    for item in [cur_v] + list(vals):
                                        if item:
                                            px = _measure(fnt, item)
                                            if px > avail:
                                                issues.append(f"[{scope}] COMBO_CLIP '{item[:30]}' px={px}>avail={avail}")
                                                break

                                # 3. Notebook 分頁標籤總寬度
                                elif cls == "TNotebook" and width > 1:
                                    tot_px = sum(_measure(fnt, str(w.tab(tid, "text") or "")) + 28 for tid in w.tabs())
                                    if tot_px > width:
                                        issues.append(f"[{scope}] NB_CLIP tabs_px={tot_px}>w={width}")

                                # 4. Treeview 欄位標題像素寬度
                                elif cls == "Treeview":
                                    cols = list(w.cget("columns") or ())
                                    for col in cols:
                                        hd = str(w.heading(col, "text") or "")
                                        cw = int(w.column(col, "width") or 0)
                                        if hd and cw > 0 and _measure(fnt, hd) > cw - 8:
                                            issues.append(f"[{scope}] TV_CLIP ({col}) '{hd}' > col_w={cw}")
                            except Exception:
                                pass
                        for ch in w.winfo_children():
                            _walk(ch)

                    _walk(root_widget)
                    return issues

                # 還原非僅本機模式，逐語實機量測五大分頁＋主要彈窗
                app.local_only_privacy_var.set(False)
                app._on_toggle_local_only_privacy()
                app.update()

                for code in ("zh-TW", "en", "ja", "ko"):
                    _close_extra_toplevels()
                    app.ui_language_var.set(i18n.UI_LANGUAGE_LABELS[code])
                    app._apply_ui_language(save=False, force=True)
                    app.update()
                    app._update_cuda_runtime_widgets({"has_nvidia": True, "runtime_ready": False})
                    _check(
                        f"四語分頁 3 GPU 安裝入口顯示（{code}）",
                        str(app.srt_cuda_install_btn.cget("text")) == i18n.t("cuda_runtime.install_button")
                        and app.srt_cuda_install_btn.winfo_manager() == "pack",
                        str(app.srt_cuda_install_btn.cget("text")),
                    )
                    app._show_cuda_runtime_welcome()
                    app.update()
                    welcome = next(
                        (w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_exists()),
                        None,
                    )
                    welcome_buttons: List[ttk.Button] = []
                    def _collect_welcome_buttons(widget: tk.Misc) -> None:
                        for child in widget.winfo_children():
                            if isinstance(child, ttk.Button):
                                welcome_buttons.append(child)
                            _collect_welcome_buttons(child)
                    if welcome is not None:
                        _collect_welcome_buttons(welcome)
                    expected_welcome_buttons = {
                        i18n.t("cuda_runtime.prompt_install"),
                        i18n.t("cuda_runtime.prompt_later"),
                        i18n.t("cuda_runtime.prompt_never"),
                    }
                    _check(
                        f"四語 GPU 引導三選項與 footer 可視（{code}）",
                        welcome is not None
                        and expected_welcome_buttons.issubset({str(button.cget("text")) for button in welcome_buttons})
                        and all(button.winfo_rooty() + button.winfo_height() <= welcome.winfo_rooty() + welcome.winfo_height() - 2 for button in welcome_buttons),
                        f"buttons={[str(button.cget('text')) for button in welcome_buttons]}",
                    )
                    if welcome is not None:
                        welcome.destroy()
                        app.update()
                    app.update_idletasks()

                    # 驗證左上角主視窗標題列與所有分頁名稱皆已隨語系翻譯、零殘留中文
                    win_title = str(app.title() or "")
                    tab_texts = [str(app.notebook.tab(tid, "text") or "") for tid in app.notebook.tabs()]
                    if code in ("en", "ko"):
                        _check(
                            f"主視窗標題列零殘留中文（{code}）",
                            not any("\u4e00" <= c <= "\u9fff" for c in win_title),
                            f"title={win_title}",
                        )
                        leaked_tabs = [tt for tt in tab_texts if any("\u4e00" <= c <= "\u9fff" for c in tt)]
                        _check(
                            f"主視窗全部分頁標籤零殘留中文（{code}）",
                            len(leaked_tabs) == 0,
                            f"leaked={leaked_tabs}",
                        )
                    elif code == "ja":
                        _check(
                            "主視窗標題列日文化（ja）",
                            "VTuber 直播精華" not in win_title and "配信" in win_title,
                            f"title={win_title}",
                        )
                        _check(
                            "主視窗全部分頁標籤日文化（ja）",
                            all("直播精華剪輯" not in tt and "純下載影片" not in tt for tt in tab_texts),
                            f"tabs={tab_texts}",
                        )

                    # 驗證動態按鈕（自動分類燈）與 Combobox（主題選單）已隨語系連動
                    badge_txt = str(app.auto_group_badge_lbl.cget("text") or "")
                    theme_txt = str(app.theme_cb.get() or "")
                    if code == "en":
                        _check("英文自動分類按鈕同步", "Auto-Group" in badge_txt, f"badge={badge_txt}")
                        _check("英文主題下拉選單同步", not any("\u4e00" <= c <= "\u9fff" for c in theme_txt), f"theme={theme_txt}")

                    main_issues: List[str] = []
                    for tab_idx in range(len(app.notebook.tabs())):
                        app.notebook.select(tab_idx)
                        app.update()
                        app.update_idletasks()
                        main_issues.extend(_audit_real_pixels(app, f"Tab{tab_idx}"))
                    _check(
                        f"四語主視窗五大分頁真實像素防裁切（{code}）",
                        len(main_issues) == 0,
                        "; ".join(main_issues[:5]),
                    )

                    def _open_env_check_mocked() -> None:
                        import env_check

                        mock_report = env_check.EnvCheckReport(
                            items=[
                                env_check.EnvCheckItem("python", env_check.GROUP_REQUIRED, "env_check.item_python", env_check.STATUS_OK, i18n.t("env_check.python_ok", version="3.9.9"), i18n.t("env_check.python_detail"), "3.9.9"),
                                env_check.EnvCheckItem("yt_dlp", env_check.GROUP_REQUIRED, "env_check.item_ytdlp", env_check.STATUS_WARN, i18n.t("env_check.ytdlp_venv_warn", version="2025.09"), i18n.t("env_check.ytdlp_venv_hint"), "2025.09", "download_ytdlp", "env_check.btn_download_ytdlp", "https://github.com/yt-dlp/yt-dlp/releases/latest"),
                                env_check.EnvCheckItem("ffmpeg", env_check.GROUP_REQUIRED, "env_check.item_ffmpeg", env_check.STATUS_OK, i18n.t("env_check.ffmpeg_ok", version="7.1"), i18n.t("env_check.ffmpeg_ok_detail"), "7.1"),
                                env_check.EnvCheckItem("js_runtime", env_check.GROUP_REQUIRED, "env_check.item_js_runtime", env_check.STATUS_WARN, i18n.t("env_check.js_missing"), i18n.t("env_check.js_missing_hint"), "", "open_url", "env_check.btn_open_download", "https://nodejs.org/"),
                                env_check.EnvCheckItem("cuda_runtime", env_check.GROUP_OPTIONAL, "env_check.item_cuda", env_check.STATUS_OK, i18n.t("env_check.cuda_ready") + i18n.t("env_check.size_suffix", size=env_check.format_approx_disk_size(1200 * 1024 * 1024)), i18n.t("env_check.cuda_ready_detail"), "CUDA ready", uninstall_component="cuda_runtime", disk_size_bytes=1200 * 1024 * 1024),
                                env_check.EnvCheckItem("audio_separator", env_check.GROUP_OPTIONAL, "env_check.item_audio_separator", env_check.STATUS_OK, i18n.t("env_check.audio_sep_ok", size=env_check.format_approx_disk_size(1800 * 1024 * 1024)), i18n.t("env_check.audio_sep_detail"), "ready", uninstall_component="audio_separator", disk_size_bytes=1800 * 1024 * 1024),
                                env_check.EnvCheckItem("streamlink", env_check.GROUP_OPTIONAL, "env_check.item_streamlink", env_check.STATUS_OK, i18n.t("env_check.streamlink_ok", version="7.1.0") + i18n.t("env_check.size_suffix", size=env_check.format_approx_disk_size(95 * 1024 * 1024)), i18n.t("env_check.streamlink_ok_detail", path="bin/streamlink/bin/streamlink.exe"), "7.1.0", uninstall_component="streamlink", disk_size_bytes=95 * 1024 * 1024),
                                env_check.EnvCheckItem("config_summary", env_check.GROUP_OPTIONAL, "env_check.item_config_summary", env_check.STATUS_WARN, i18n.t("env_check.config_summary_line", ai=i18n.t("env_check.ai_not_configured"), sheet=i18n.t("env_check.sheet_not_configured")), i18n.t("env_check.config_summary_detail"), "", "open_ai_and_sheet"),
                            ],
                            has_required_missing=False,
                            os_info="Windows 11",
                            python_version="3.9.9",
                            winget_available=False,
                        )
                        app.open_env_check_dialog(preloaded_report=mock_report)

                    for dlg_label, opener in (
                        ("系統設定", app.open_settings_dialog),
                        ("進階選用（MCP）", app.open_advanced_mcp_dialog),
                        ("環境健檢精靈", _open_env_check_mocked),
                        ("AI 模型後端與 API Key 設定", app.open_api_key_dialog),
                        ("表格批次", app.open_sheet_batch_window),
                        ("本機直播庫", app.open_vod_library_window),
                        ("管理標籤", app.open_vod_tags_dialog),
                    ):
                        _close_extra_toplevels()
                        if dlg_label == "管理標籤" and not app._current_vod_folder.strip():
                            app._current_vod_folder = "gui_smoke_vod"
                        opener()
                        app.update()
                        tops = [w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_exists()]
                        dlg_issues: List[str] = []
                        for top in tops:
                            top.update()
                            top.update_idletasks()
                            if code == "en" and dlg_label == "表格批次" and hasattr(top, "_update_selection_buttons"):
                                try:
                                    items = top.tree.get_children()
                                    if items:
                                        top.tree.selection_set(items[0])
                                    top._update_selection_buttons()
                                    top.update_idletasks()
                                    run_txt = str(top.run_sel_btn.cget("text") or "") if hasattr(top, "run_sel_btn") else ""
                                    _check(
                                        "英文表格批次點擊列按鈕不彈回中文",
                                        not any("\u4e00" <= c <= "\u9fff" for c in run_txt),
                                        f"run_btn={run_txt}",
                                    )
                                except Exception as _exc:
                                    failures.append(f"英文表格批次點選檢查例外: {_exc!r}")
                            if dlg_label == "AI 模型後端與 API Key 設定":
                                save_btn = next(
                                    (w for w in top.winfo_children() if isinstance(w, ttk.Frame)), None
                                )
                                buttons = []
                                def _collect_buttons(widget: tk.Misc) -> None:
                                    for child in widget.winfo_children():
                                        if isinstance(child, ttk.Button):
                                            buttons.append(child)
                                        _collect_buttons(child)
                                _collect_buttons(top)
                                save_btn = next((b for b in buttons if str(b.cget("text")) == i18n.t("ai.settings_save_apply_btn")), None)
                                if save_btn is None:
                                    save_btn = next((b for b in buttons if "Save and Apply" in str(b.cget("text")) or "保存して適用" in str(b.cget("text")) or "저장 후 적용" in str(b.cget("text"))), None)
                                test_conn_btn = next((b for b in buttons if str(b.cget("text")) == i18n.t("ai.test_connection_btn")), None)
                                _check(
                                    "AI 設定儲存按鈕位於視窗可視高度內",
                                    save_btn is not None and test_conn_btn is not None and save_btn.winfo_rooty() + save_btn.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2 and test_conn_btn.winfo_rooty() + test_conn_btn.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2,
                                    f"找不到按鈕或 footer 超出視窗底邊；window={top.winfo_geometry()} req={top.winfo_reqwidth()}x{top.winfo_reqheight()} children={len(top.winfo_children())}",
                                )
                                if save_btn is not None:
                                    with mock.patch.object(converter, "get_screen_work_area", return_value=(0, 0, 800, 600)):
                                        app._fit_dialog_to_content(top, min_w=480, max_w=720, min_h=280, max_h=700)
                                    top.update_idletasks()
                                    _check(
                                        "AI 設定低解析度工作區夾限",
                                        top.winfo_height() <= 510 and save_btn.winfo_rooty() + save_btn.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2,
                                        f"window={top.winfo_geometry()} req={top.winfo_reqwidth()}x{top.winfo_reqheight()} button={save_btn.winfo_rooty()}+{save_btn.winfo_height()}",
                                    )
                                    if hasattr(top, "_ai_dialog_refs"):
                                        refs = top._ai_dialog_refs
                                        refs["prov_var"].set(converter.LLM_PROVIDER_OPENAI)
                                        top.update()
                                        top.update_idletasks()
                                        dlg_issues.extend(_audit_real_pixels(top, f"{dlg_label}[OpenAI]"))
                                        refs["prov_var"].set(converter.LLM_PROVIDER_GEMINI)
                                        top.update()
                                        top.update_idletasks()
                            if dlg_label == "環境健檢精靈":
                                footer_btns = [getattr(top, name, None) for name in ("rescan_btn", "copy_btn", "close_btn")]
                                _check(
                                    f"環境健檢精靈底部按鈕列四語可視（{code}）",
                                    all(b is not None and b.winfo_rooty() + b.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2 for b in footer_btns),
                                    f"window={top.winfo_geometry()}",
                                )
                                with mock.patch.object(converter, "get_screen_work_area", return_value=(0, 0, 800, 600)):
                                    app._fit_dialog_to_content(top, min_w=640, max_w=820, min_h=440, max_h=680)
                                top.update_idletasks()
                                _check(
                                    f"環境健檢精靈低解析度工作區夾限（{code}）",
                                    top.winfo_height() <= 510 and all(b is not None and b.winfo_rooty() + b.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2 for b in footer_btns),
                                    f"window={top.winfo_geometry()}",
                                )
                            if dlg_label == "進階選用（MCP）":
                                adv_btns = [getattr(top, name, None) for name in ("save_btn", "close_btn")]
                                _check(
                                    f"進階 MCP 子視窗底部按鈕列四語可視（{code}）",
                                    all(b is not None and b.winfo_rooty() + b.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2 for b in adv_btns),
                                    f"window={top.winfo_geometry()}",
                                )
                                with mock.patch.object(converter, "get_screen_work_area", return_value=(0, 0, 800, 600)):
                                    app._fit_dialog_to_content(top, min_w=640, max_w=820, min_h=440, max_h=680)
                                top.update_idletasks()
                                _check(
                                    f"進階 MCP 子視窗低解析度工作區夾限（{code}）",
                                    top.winfo_height() <= 510 and all(b is not None and b.winfo_rooty() + b.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2 for b in adv_btns),
                                    f"window={top.winfo_geometry()}",
                                )
                            if dlg_label == "系統設定":
                                cuda_btn = next(
                                    (w for w in top.winfo_children() if isinstance(w, ttk.Button)
                                     and str(w.cget("text")) == i18n.t("cuda_runtime.install_button")),
                                    None,
                                )
                                def _find_cuda_button(widget: tk.Misc) -> Optional[ttk.Button]:
                                    for child in widget.winfo_children():
                                        if isinstance(child, ttk.Button) and str(child.cget("text")) == i18n.t("cuda_runtime.install_button"):
                                            return child
                                        found = _find_cuda_button(child)
                                        if found is not None:
                                            return found
                                    return None
                                cuda_btn = cuda_btn or _find_cuda_button(top)
                                _check(
                                    f"系統設定 GPU 安裝入口四語可視（{code}）",
                                    cuda_btn is not None and cuda_btn.winfo_rooty() + cuda_btn.winfo_height() <= top.winfo_rooty() + top.winfo_height() - 2,
                                    f"找不到按鈕或超出視窗底邊；window={top.winfo_geometry()}",
                                )
                            dlg_issues.extend(_audit_real_pixels(top, dlg_label))
                        _check(
                            f"四語{dlg_label}真實像素防裁切（{code}）",
                            len(tops) >= 1 and len(dlg_issues) == 0,
                            "; ".join(dlg_issues[:5]),
                        )
                        _close_extra_toplevels()

                # 檢查分頁 2（人聲分離）在「背景變小聲」與「進階自訂」展開狀態與 800x600 低解析度下零裁切
                import ui_vocal_sep as uvs
                orig_geom = app.geometry()
                app.notebook.select(app.vocal_sep_tab)
                for lang_code in ("zh-TW", "en", "ja", "ko"):
                    app.geometry(orig_geom)
                    app.ui_language_var.set(i18n.UI_LANGUAGE_LABELS[lang_code])
                    app._apply_ui_language(save=False, force=True)
                    vsep_issues: list[str] = []
                    for mode_key in (uvs.OUTPUT_MODE_REMIX_LOWER_BGM, uvs.OUTPUT_MODE_CUSTOM):
                        app.vocal_sep_tab.set_output_mode(mode_key)
                        app.update_idletasks()
                        app.update()
                        vsep_issues.extend(_audit_real_pixels(app.vocal_sep_tab, f"vsep-{lang_code}-{mode_key}"))
                    # 800x600 低解析度檢查：確認輸出成品選單、dB 列與同資料夾勾選框皆在可視區內
                    app.geometry("800x600")
                    app.vocal_sep_tab.set_output_mode(uvs.OUTPUT_MODE_REMIX_LOWER_BGM)
                    app.update_idletasks()
                    app.update()
                    lowres_ok = (
                        app.vocal_sep_tab.output_mode_combo.winfo_ismapped()
                        and app.vocal_sep_tab.remix_db_row.winfo_ismapped()
                        and app.vocal_sep_tab.same_dir_cb.winfo_ismapped()
                    )
                    _check(
                        f"分頁 2 展開狀態與 800x600 零裁切（{lang_code}）",
                        len(vsep_issues) == 0 and lowres_ok,
                        "; ".join(vsep_issues[:5]) if vsep_issues else "lowres widget not mapped",
                    )
                app.vocal_sep_tab.set_output_mode(uvs.OUTPUT_MODE_AUDIO_ONLY)
                app.geometry(orig_geom)

                # 檢查分頁 4（影片）與分頁 5（圖片／GIF）含新資料夾分類側欄於四語與 800x600 零裁切
                for tab_label, tab_widget, panel_attr, cb_attr, add_btn_attr, scope_name in (
                    ("分頁 4", app._dl_tab, "generic_folder_panel", "video_target_folder_cb", "video_target_folder_add_btn", "video"),
                    ("分頁 5", app._media_tab, "media_folder_panel", "image_target_folder_cb", "image_target_folder_add_btn", "image"),
                ):
                    app.notebook.select(tab_widget)
                    for lang_code in ("zh-TW", "en", "ja", "ko"):
                        app.geometry("800x600")
                        app.ui_language_var.set(i18n.UI_LANGUAGE_LABELS[lang_code])
                        app._apply_ui_language(save=False, force=True)
                        app.update_idletasks()
                        app.update()
                        panel_w = getattr(app, panel_attr, None)
                        cb_w = getattr(app, cb_attr, None)
                        add_w = getattr(app, add_btn_attr, None)
                        tab_issues = _audit_real_pixels(tab_widget, f"{tab_label}-800x600-{lang_code}")
                        mapped_ok = bool(
                            panel_w is not None and panel_w.winfo_ismapped()
                            and cb_w is not None and cb_w.winfo_ismapped()
                            and add_w is not None and add_w.winfo_ismapped()
                        )
                        _check(
                            f"{tab_label}含新資料夾側欄於 800x600 零裁切（{lang_code}）",
                            mapped_ok and len(tab_issues) == 0,
                            "; ".join(tab_issues[:5]) if tab_issues else f"mapped_ok={mapped_ok}",
                        )
                    # 驗證側欄折疊與展開切換正常
                    app._toggle_media_folder_sidebar(scope_name)
                    app.update_idletasks()
                    app._toggle_media_folder_sidebar(scope_name)
                    app.update_idletasks()
                    # 驗證資料夾樹自訂彩色 16x16 圖示渲染不影響 800x600 零裁切
                    panel_w = getattr(app, panel_attr, None)
                    if panel_w is not None:
                        orig_folders = list(panel_w._folders)
                        orig_counts = dict(panel_w._folder_counts)
                        orig_total = panel_w._total_count
                        orig_root = panel_w._root_count
                        orig_colors = dict(panel_w._folder_colors)
                        try:
                            panel_w.refresh_tree(
                                ["Hololive", "Hololive / 熙歌"],
                                {"Hololive": 2, "Hololive / 熙歌": 1},
                                total_count=2,
                                root_count=0,
                                folder_colors={"Hololive": "#EF4444", "Hololive / 熙歌": "#0EA5E9"},
                            )
                            app.update_idletasks()
                            app.update()
                            has_icon_0 = bool(panel_w.tree.item("mf_0", "image"))
                            has_icon_1 = bool(panel_w.tree.item("mf_1", "image"))
                            color_issues = _audit_real_pixels(tab_widget, f"{tab_label}-color-icons-800x600")
                            _check(
                                f"{tab_label}彩色資料夾圖示於 800x600 正常渲染零裁切",
                                has_icon_0 and has_icon_1 and len(color_issues) == 0,
                                "; ".join(color_issues[:5]) if color_issues else f"icons=({has_icon_0},{has_icon_1})",
                            )
                        finally:
                            panel_w.refresh_tree(
                                orig_folders,
                                orig_counts,
                                total_count=orig_total,
                                root_count=orig_root,
                                folder_colors=orig_colors,
                            )

                # 驗證獨立資料夾配色視窗於 800x600 與四語零裁切
                import ui_media_folders as _umf
                for lang_code in ("zh-TW", "en", "ja", "ko"):
                    app.geometry("800x600")
                    app.ui_language_var.set(i18n.UI_LANGUAGE_LABELS[lang_code])
                    app._apply_ui_language(save=False, force=True)
                    app.update_idletasks()
                    color_dlg, _color_state = _umf.ask_media_folder_color_dialog(
                        app,
                        app,
                        folder_key="Hololive / 熙歌",
                        current_color="#0EA5E9",
                        wait=False,
                    )
                    try:
                        color_dlg.update_idletasks()
                        color_dlg.update()
                        dlg_w = color_dlg.winfo_width()
                        dlg_h = color_dlg.winfo_height()
                        dlg_issues = _audit_real_pixels(color_dlg, f"folder-color-dlg-800x600-{lang_code}")
                        _check(
                            f"資料夾配色視窗於 800x600 零裁切（{lang_code}）",
                            dlg_w <= 800 and dlg_h <= 600 and len(dlg_issues) == 0,
                            "; ".join(dlg_issues[:5]) if dlg_issues else f"size={dlg_w}x{dlg_h}",
                        )
                    finally:
                        try:
                            color_dlg.destroy()
                        except Exception:
                            pass
                app.geometry(orig_geom)

                # 還原為繁體中文
                app._update_cuda_runtime_widgets({"has_nvidia": False, "runtime_ready": False})
                app.notebook.select(0)
                app.ui_language_var.set(i18n.UI_LANGUAGE_LABELS["zh-TW"])
                app._apply_ui_language(save=False, force=True)
                app.update()

                # 驗證任務一：系統設定「未改鎖定 → 修改亮起 → 改回原值再鎖定」與 X／取消／Esc 離開防呆
                app.open_settings_dialog()
                app.update_idletasks()
                app.update()
                st_dlg = getattr(app, "_settings_window", None)
                if st_dlg is not None and st_dlg.winfo_exists():
                    init_disabled = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()
                    orig_confirm = bool(st_dlg.show_confirm_var.get())
                    st_dlg.show_confirm_var.set(not orig_confirm)
                    app.update_idletasks()
                    dirty_enabled = str(st_dlg.save_btn.cget("state")) == "normal" and st_dlg._is_dirty()
                    # 有未儲存變更時按取消／X／Esc：三鍵防呆選「取消」(None) 則留在視窗
                    ask_calls: list[str] = []
                    with mock.patch("tkinter.messagebox.askyesnocancel", side_effect=lambda title, msg, **kw: (ask_calls.append(title), None)[1]):
                        st_dlg._request_close()
                    stayed_open = st_dlg.winfo_exists() and len(ask_calls) == 1
                    # 改回原值後自動重新鎖定儲存按鈕，且直接關閉不再詢問
                    st_dlg.show_confirm_var.set(orig_confirm)
                    app.update_idletasks()
                    relocked = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()

                    # 驗證新增的 Streamlink、SponsorBlock 與開機自動檢查更新開關也完整納入 Dirty State 快照比對與底部按鈕可見
                    orig_sl = bool(st_dlg.prefer_streamlink_twitch_var.get())
                    orig_sb = bool(st_dlg.youtube_sponsorblock_var.get())
                    orig_upd = bool(st_dlg.auto_check_updates_var.get())
                    orig_cap = int(st_dlg.max_concurrent_live_records_var.get())
                    st_dlg.prefer_streamlink_twitch_var.set(not orig_sl)
                    app.update_idletasks()
                    sl_dirty = str(st_dlg.save_btn.cget("state")) == "normal" and st_dlg._is_dirty()
                    st_dlg.prefer_streamlink_twitch_var.set(orig_sl)
                    app.update_idletasks()
                    sl_relocked = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()
                    st_dlg.youtube_sponsorblock_var.set(not orig_sb)
                    app.update_idletasks()
                    sb_dirty = str(st_dlg.save_btn.cget("state")) == "normal" and st_dlg._is_dirty()
                    st_dlg.youtube_sponsorblock_var.set(orig_sb)
                    app.update_idletasks()
                    sb_relocked = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()
                    st_dlg.auto_check_updates_var.set(not orig_upd)
                    app.update_idletasks()
                    upd_dirty = str(st_dlg.save_btn.cget("state")) == "normal" and st_dlg._is_dirty()
                    st_dlg.auto_check_updates_var.set(orig_upd)
                    app.update_idletasks()
                    upd_relocked = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()
                    st_dlg.max_concurrent_live_records_var.set(5 if orig_cap != 5 else 6)
                    app.update_idletasks()
                    cap_dirty = str(st_dlg.save_btn.cget("state")) == "normal" and st_dlg._is_dirty()
                    st_dlg.max_concurrent_live_records_var.set(orig_cap)
                    app.update_idletasks()
                    cap_relocked = str(st_dlg.save_btn.cget("state")) == "disabled" and not st_dlg._is_dirty()
                    has_check_upd_btn = hasattr(st_dlg, "check_update_btn") and st_dlg.check_update_btn.winfo_exists()
                    st_footer_ok = (
                        st_dlg.save_btn.winfo_ismapped()
                        and st_dlg.cancel_btn.winfo_ismapped()
                        and st_dlg.save_btn.winfo_rooty() + st_dlg.save_btn.winfo_height() <= st_dlg.winfo_rooty() + st_dlg.winfo_height()
                        and st_dlg.cancel_btn.winfo_rooty() + st_dlg.cancel_btn.winfo_height() <= st_dlg.winfo_rooty() + st_dlg.winfo_height()
                    )

                    with mock.patch("tkinter.messagebox.askyesnocancel", side_effect=AssertionError("無變更不應彈出確認視窗")):
                        st_dlg._request_close()
                    closed_cleanly = not st_dlg.winfo_exists()
                    _check(
                        "系統設定 Dirty State（含 Streamlink／SponsorBlock／自動更新／並發上限快照與底部按鈕可見）與離開防呆",
                        init_disabled and dirty_enabled and stayed_open and relocked and sl_dirty and sl_relocked and sb_dirty and sb_relocked and upd_dirty and upd_relocked and cap_dirty and cap_relocked and has_check_upd_btn and st_footer_ok and closed_cleanly,
                        f"init={init_disabled}, dirty={dirty_enabled}, stayed={stayed_open}, relocked={relocked}, sl={sl_dirty}/{sl_relocked}, sb={sb_dirty}/{sb_relocked}, upd={upd_dirty}/{upd_relocked}, cap={cap_dirty}/{cap_relocked}, btn={has_check_upd_btn}, footer={st_footer_ok}, closed={closed_cleanly}",
                    )
                else:
                    _check("系統設定 Dirty State（未改鎖定→修改亮起→改回再鎖定）與離開防呆", False, "無法開啟 AppSettingsDialog")

                # 額外驗證：直播庫「開啟資料夾」按鈕／選單四語對齊與候選剪裁預覽防連點恢復
                import json as _json
                required_new_keys = [
                    "vod_lib.btn_open_source_folder",
                    "vod_lib.btn_open_clip_folder",
                    "vod_lib.btn_open_segment_folder",
                    "vod_lib.menu_open_source_folder",
                    "vod_lib.menu_open_clip_folder",
                    "vod_lib.menu_load_segment",
                    "vod_lib.menu_open_segment_folder",
                    "vod_lib.select_vod_first",
                    "vod_lib.open_folder_single_only",
                    "vod_lib.external_source_offline",
                    "vod_lib.no_source_folder",
                    "vod_lib.no_clip_folder",
                    "vod_lib.select_segment_first",
                    "vod_lib.segment_file_missing",
                    "trim.opening_status",
                    "trim.already_opening_status",
                    "trim.focused_existing_status",
                    "vod_lib.delete_confirm_header",
                    "vod_lib.remove_external_header",
                    "settings.prefer_streamlink_twitch",
                    "settings.youtube_sponsorblock",
                    "env_check.item_streamlink",
                    "env_check.btn_download_streamlink",
                    "env_check.streamlink_dl_local_only",
                    "log.streamlink_twitch_start",
                    "log.twitch_ad_filtering",
                    "log.twitch_ad_resumed",
                    "log.streamlink_fallback_ytdlp",
                    "vod_lib.delete_targets_section",
                    "vod_lib.delete_failed_title",
                    "vod_lib.delete_failed_header",
                    "tab1.asset_video_missing",
                    "tab1.asset_chat_missing",
                    "tab1.loaded_media_missing_notice",
                    "ad_cuts.chapter_main_start",
                    "ad_cuts.chapter_preroll",
                    "ad_cuts.chapter_midroll",
                    "ad_cuts.txt_header_file",
                    "ad_cuts.txt_header_summary",
                    "ad_cuts.txt_line_preroll",
                    "ad_cuts.txt_line_midroll",
                    "log.twitch_ad_chapters_written",
                    "settings.auto_check_updates",
                    "settings.btn_check_update_now",
                    "update_dlg.title",
                    "update_dlg.version_banner",
                    "update_dlg.release_name_prefix",
                    "update_dlg.notes_section",
                    "update_dlg.notes_empty",
                    "update_dlg.guide_section",
                    "update_dlg.step1",
                    "update_dlg.step2",
                    "update_dlg.step3",
                    "update_dlg.step4",
                    "update_dlg.app_dir_label",
                    "update_dlg.btn_open_app_dir",
                    "update_dlg.btn_auto_update",
                    "update_dlg.btn_cancel_update",
                    "update_dlg.btn_manual_guide_show",
                    "update_dlg.btn_manual_guide_hide",
                    "update_dlg.btn_download",
                    "update_dlg.btn_later",
                    "update_dlg.btn_skip",
                    "update_dlg.open_dir_error",
                    "update_dlg.status_ready",
                    "update_dlg.status_no_archive",
                    "update_dlg.err_local_only",
                    "update_dlg.confirm_busy_title",
                    "update_dlg.confirm_git_title",
                    "settings.max_concurrent_live_label",
                    "settings.max_concurrent_live_hint",
                    "planner.toolbar_btn",
                    "planner.window_title",
                    "planner.tab_schedule",
                    "planner.sleep_active",
                    "planner.sleep_idle",
                    "planner.pool_status",
                    "planner.btn_add_schedule",
                    "planner.hint_probing",
                    "planner.hint_upcoming_loaded",
                    "planner.hint_already_live",
                    "planner.hint_already_ended",
                    "relay.tab_title",
                    "relay.cap_warn_banner",
                    "relay.btn_bulk_import",
                    "relay.status_handoff_watch",
                    "relay.status_skipped",
                    "relay.bulk_title",
                    "relay.bulk_btn_probe_add",
                ]
                _proj_root = Path(__file__).resolve().parent.parent
                locale_dicts = {
                    lc: _json.loads((_proj_root / "locales" / f"{lc}.json").read_text(encoding="utf-8"))
                    for lc in ("zh-TW", "en", "ja", "ko")
                }
                i18n_aligned = all(
                    bool(str(locale_dicts[lc].get(k) or "").strip())
                    for lc in ("zh-TW", "en", "ja", "ko")
                    for k in required_new_keys
                )
                app.open_vod_library_window()
                app.update_idletasks()
                lib_win = getattr(app, "_library_window", None)
                has_lib_btns = bool(
                    lib_win is not None
                    and lib_win.winfo_exists()
                    and hasattr(lib_win, "btn_open_vod_dir")
                    and hasattr(lib_win, "btn_open_clip_dir")
                    and hasattr(lib_win, "btn_open_segment_dir")
                    and hasattr(lib_win, "_on_segment_right_click")
                )
                if lib_win is not None and lib_win.winfo_exists():
                    # 彈窗防按鈕擠出回歸測試：15 筆超長中文路徑傳入「第二次確認永久刪除」
                    long_details = "\n\n".join(
                        f"直播：第 {i:02d} 場超長標題測試直播歌回雜談馬拉松特別企劃完整實況錄影檔\n"
                        f"原始影片：D:\\超長路徑測試資料夾\\VTuber直播側錄歸檔\\2026_12_23_第{i:02d}場超長中文檔名實況錄影原始檔.mkv\n"
                        f"切片資料夾：D:\\vtuber_clipper\\clips\\2026_12_23_第{i:02d}場超長中文檔名實況錄影精華切片資料夾"
                        for i in range(1, 16)
                    )
                    confirm_dlg = lib_win._build_fitted_confirmation_dialog(
                        "第二次確認永久刪除",
                        long_details,
                        confirm_key="lib.confirm_delete",
                        header_text=i18n.t("vod_lib.delete_confirm_header", count=15),
                        detail_text=long_details,
                    )
                    confirm_dlg.update_idletasks()
                    confirm_dlg.update()
                    work_left, work_top, work_right, work_bottom = converter.get_screen_work_area(confirm_dlg)
                    work_h = max(1, work_bottom - work_top)
                    dlg_top = confirm_dlg.winfo_rooty()
                    dlg_h = confirm_dlg.winfo_height()
                    c_btn = getattr(confirm_dlg, "_vtp_confirm_btn", None)
                    x_btn = getattr(confirm_dlg, "_vtp_cancel_btn", None)
                    s_txt = getattr(confirm_dlg, "_vtp_scroll_text", None)
                    btn_in_view = bool(
                        c_btn is not None
                        and x_btn is not None
                        and c_btn.winfo_ismapped()
                        and x_btn.winfo_ismapped()
                        and (c_btn.winfo_rooty() + c_btn.winfo_height()) <= (dlg_top + dlg_h)
                        and (x_btn.winfo_rooty() + x_btn.winfo_height()) <= (dlg_top + dlg_h)
                    )
                    has_scroll_text = bool(s_txt is not None and s_txt.winfo_ismapped())
                    height_clamped = dlg_h <= int(work_h * 0.88) + 2
                    confirm_dlg.destroy()
                    _check(
                        "15 筆超長路徑「第二次確認永久刪除」按鈕永不被擠出且具捲動容器",
                        height_clamped and btn_in_view and has_scroll_text,
                        f"dlg_h={dlg_h}, work_h={work_h}, btn_in_view={btn_in_view}, has_scroll_text={has_scroll_text}",
                    )
                    # 驗證直播庫空白篩選時底部詳情與分段面板立即清空無殘留
                    lib_win.search_var.set("__nonexistent_vod_smoke_filter_xyz__")
                    lib_win._apply_filter()
                    app.update_idletasks()
                    empty_panel_ok = (
                        len(lib_win.vod_tree.get_children()) == 0
                        and len(lib_win.clip_tree.get_children()) == 0
                        and len(getattr(lib_win, "_current_segments", [])) == 0
                    )
                    lib_win.search_var.set("")
                    _check(
                        "本機直播庫清空後底部詳情／分段／切片面板即時清空",
                        empty_panel_ok,
                        f"vods={len(lib_win.vod_tree.get_children())}, clips={len(lib_win.clip_tree.get_children())}, segs={len(getattr(lib_win, '_current_segments', []))}",
                    )
                    lib_win._on_close()
                    app.update_idletasks()

                # 驗證分頁 4 / 分頁 5 外部刪除即時同步與預覽參照釋放（離線暫存目錄，不動本機歷史檔）
                import tempfile as _tf
                orig_gen_dir = app.generic_out_dir_var.get()
                orig_med_dir = app.media_out_dir_var.get()
                orig_gen_hist = list(app._generic_dl_history)
                orig_med_hist = list(app._media_dl_history)
                orig_url_map = dict(app._url_map_by_path)
                try:
                    with _tf.TemporaryDirectory() as _td:
                        td_p = Path(_td)
                        td_v = td_p / "v"
                        td_i = td_p / "i"
                        td_v.mkdir()
                        td_i.mkdir()
                        vf = td_v / "smoke_vid.mp4"
                        imf = td_i / "smoke_img.png"
                        vf.write_bytes(b"v")
                        imf.write_bytes(b"i")
                        app.generic_out_dir_var.set(str(td_v))
                        app.media_out_dir_var.set(str(td_i))
                        with mock.patch.object(converter, "DOWNLOAD_HISTORY_PATH", td_p / "hist.json"):
                            app.sync_tab_histories_and_prune_missing()
                            app._media_preview_path = imf
                            app._media_preview_photo = object()
                            vf.unlink()
                            imf.unlink()
                            sync_res = app.sync_tab_histories_and_prune_missing()
                            app.update_idletasks()
                        ui_synced_ok = (
                            sync_res["generic_pruned"]
                            and sync_res["media_pruned"]
                            and len(app.generic_tree.get_children()) == 0
                            and len(app.media_tree.get_children()) == 0
                            and app._media_preview_path is None
                            and app._media_preview_photo is None
                        )
                        _check(
                            "分頁 4／分頁 5 外部刪除即時同步並清空清單與圖片預覽",
                            ui_synced_ok,
                            f"sync_res={sync_res}, gen_rows={len(app.generic_tree.get_children())}, med_rows={len(app.media_tree.get_children())}",
                        )
                finally:
                    app.generic_out_dir_var.set(orig_gen_dir)
                    app.media_out_dir_var.set(orig_med_dir)
                    app._generic_dl_history = orig_gen_hist
                    app._media_dl_history = orig_med_hist
                    app._url_map_by_path = orig_url_map
                    app._folder_sig_cache.clear()
                _check(
                    "直播庫開啟資料夾按鈕／分段右鍵與四語語系對齊",
                    i18n_aligned and has_lib_btns,
                    f"i18n_aligned={i18n_aligned}, has_lib_btns={has_lib_btns}",
                )

                # 候選剪裁預覽防連點與狀態恢復
                from models import HighlightClip
                orig_clips = list(app.clips)
                orig_sel_idx = app._selected_clip_idx
                try:
                    app.clips = [HighlightClip(start_time=5.0, end_time=25.0, title="煙霧測試精華", reason="", is_highlight=True, peak_sec=15.0)]
                    app._selected_clip_idx = 0
                    app._trim_launch_in_progress = False
                    app._trim_last_launch_ts = 0.0
                    launch_cnt = [0]

                    def _fake_qt_launch(*_a, **_kw):
                        launch_cnt[0] += 1
                        return True

                    with mock.patch.object(app, "_launch_qt_trim_dialog", side_effect=_fake_qt_launch):
                        r1 = app.open_local_trim_preview(0, Path("D:/fake/smoke.mp4"))
                        r2 = app.open_local_trim_preview(0, Path("D:/fake/smoke.mp4"))
                        r3 = app.open_local_trim_preview(0, Path("D:/fake/smoke.mp4"))
                    busy_locked = bool(r1 and (not r2) and (not r3) and launch_cnt[0] == 1 and app._trim_launch_in_progress)
                    app._set_trim_launch_busy(False)
                    recovered = (not app._trim_launch_in_progress) and (str(app.cget("cursor") or "") == "")
                    _check(
                        "候選剪裁預覽防連點鎖定與狀態恢復",
                        busy_locked and recovered,
                        f"busy_locked={busy_locked}, recovered={recovered}, calls={launch_cnt[0]}",
                    )
                finally:
                    app.clips = orig_clips
                    app._selected_clip_idx = orig_sel_idx
                    app._set_trim_launch_busy(False)

                # 驗證 AppUpdateDialog 四語與 800x600／1920x1080 夾限＋一鍵自動更新／進度列／固定底列 100% 零裁切，以及測試模式啟動不連網
                import version as _ver_mod
                import ui_dialogs as _uid_mod

                sample_upd = _ver_mod.UpdateCheckResult(
                    status=_ver_mod.STATUS_UPDATE_AVAILABLE,
                    current_version="1.0.0",
                    latest_version="1.0.1",
                    release_url="https://github.com/5412km-blip/VTPulse/releases/tag/v1.0.1",
                    release_name="VTPulse v1.0.1 安全與體驗更新",
                    release_notes="• 新增 App 內一鍵自動更新\n• 新增下載進度條與安全回滾保護\n• 修復多項邊界問題",
                    download_url="https://github.com/5412km-blip/VTPulse/releases/download/v1.0.1/VTPulse-1.0.1.zip",
                    asset_name="VTPulse-1.0.1.zip",
                    asset_size=4_500_000,
                    tag_name="v1.0.1",
                )
                upd_lang_fails: list[str] = []
                for res_w, res_h in ((800, 600), (1920, 1080)):
                    for lc in ("zh-TW", "en", "ja", "ko"):
                        i18n.set_language(lc)
                        with mock.patch.object(_uid_mod, "get_screen_work_area", return_value=(0, 0, res_w, res_h)):
                            udlg = _uid_mod.AppUpdateDialog(app, sample_upd, parent=app)
                            udlg.update_idletasks()
                            udlg.update()
                            dw = udlg.winfo_width()
                            dh = udlg.winfo_height()
                            dtop = udlg.winfo_rooty()
                            dleft = udlg.winfo_rootx()
                            btns = (
                                udlg.auto_update_btn,
                                udlg.download_btn,
                                udlg.later_btn,
                                udlg.skip_btn,
                                udlg.cancel_update_btn,
                            )
                            btns_ok = all(
                                b.winfo_ismapped()
                                and (b.winfo_rooty() + b.winfo_height()) <= (dtop + dh + 2)
                                and (b.winfo_rootx() + b.winfo_width()) <= (dleft + dw + 2)
                                and b.winfo_width() >= b.winfo_reqwidth() - 2
                                for b in btns
                            )
                            prog_ok = (
                                udlg.progress_bar.winfo_ismapped()
                                and udlg.status_lbl.winfo_ismapped()
                                and udlg.progress_bar.winfo_width() >= 80
                                and (udlg.progress_bar.winfo_rooty() + udlg.progress_bar.winfo_height()) <= (dtop + dh + 2)
                            )
                            clamped_ok = dw <= int(res_w * 0.92) + 2 and dh <= int(res_h * 0.88) + 2
                            pix_issues = _audit_real_pixels(udlg, f"AppUpdateDialog-{lc}-{res_w}x{res_h}")
                            if not (btns_ok and prog_ok and clamped_ok and len(pix_issues) == 0):
                                upd_lang_fails.append(
                                    f"{lc}@{res_w}x{res_h}: dw={dw}, dh={dh}, btns_ok={btns_ok}, prog_ok={prog_ok}, clamped={clamped_ok}, pix={pix_issues[:3]}"
                                )
                            udlg._on_close()
                i18n.set_language("zh-TW")
                _check(
                    "AppUpdateDialog 四語與 800x600／1920x1080 夾限＋一鍵更新與進度列零裁切",
                    len(upd_lang_fails) == 0,
                    "; ".join(upd_lang_fails),
                )

                # 確認測試模式下啟動檢查絕不發起外網請求或彈窗
                app._startup_update_checked = False
                with mock.patch.object(_ver_mod, "check_github_update", side_effect=AssertionError("測試模式不應連網檢查更新")):
                    app._schedule_startup_update_check()
                _check("測試模式啟動更新檢查靜默跳過不連網", True)

                # 驗證 EventPlannerWindow（含第二分頁「🚩 接力企劃」與批次貼入對話框）四語與 800x600 低解析度夾限＋固定底列不裁切
                import ui_event_planner as _ep_mod

                ep_lang_fails: list[str] = []
                smoke_proj = app.live_scheduler.create_project("Smoke Relay")
                for lc in ("zh-TW", "en", "ja", "ko"):
                    i18n.set_language(lc)
                    with mock.patch.object(_ep_mod, "get_screen_work_area", return_value=(0, 0, 800, 600)):
                        ep_win = _ep_mod.EventPlannerWindow(app)
                        ep_win.notebook.select(ep_win._relay_tab)
                        ep_win.update_idletasks()
                        ep_win.update()
                        ew = ep_win.winfo_width()
                        eh = ep_win.winfo_height()
                        etop = ep_win.winfo_rooty()
                        eleft = ep_win.winfo_rootx()
                        ebtns = (ep_win.refresh_btn, ep_win.close_btn)
                        ebtns_ok = all(
                            b.winfo_ismapped()
                            and (b.winfo_rooty() + b.winfo_height()) <= (etop + eh + 2)
                            and (b.winfo_rootx() + b.winfo_width()) <= (eleft + ew + 2)
                            and b.winfo_width() >= b.winfo_reqwidth() - 2
                            for b in ebtns
                        )
                        eclamped = ew <= int(800 * 0.92) + 2 and eh <= int(600 * 0.88) + 2
                        # 同步檢查批次貼入對話框在 800x600 下的固定底列與夾限
                        bdlg = _ep_mod.RelayBulkImportDialog(app, ep_win, smoke_proj.id)
                        bdlg.update_idletasks()
                        bdlg.update()
                        bw = bdlg.winfo_width()
                        bh = bdlg.winfo_height()
                        btop = bdlg.winfo_rooty()
                        bleft = bdlg.winfo_rootx()
                        bbtns = (bdlg.probe_add_btn, bdlg.direct_add_btn, bdlg.cancel_btn)
                        bbtns_ok = all(
                            b.winfo_ismapped()
                            and (b.winfo_rooty() + b.winfo_height()) <= (btop + bh + 2)
                            and (b.winfo_rootx() + b.winfo_width()) <= (bleft + bw + 2)
                            and b.winfo_width() >= b.winfo_reqwidth() - 2
                            for b in bbtns
                        )
                        bclamped = bw <= int(800 * 0.92) + 2 and bh <= int(600 * 0.88) + 2
                        bdlg._on_close()
                        if not (ebtns_ok and eclamped and bbtns_ok and bclamped):
                            ep_lang_fails.append(
                                f"{lc}: ep=({ew}x{eh},btns={ebtns_ok},clamp={eclamped}), bulk=({bw}x{bh},btns={bbtns_ok},clamp={bclamped})"
                            )
                        ep_win._on_close()
                from test_planner_gui import check_planner_gui
                check_planner_gui(app)
                from test_collab_gui import check_collab_gui
                check_collab_gui(app)
                app.live_scheduler.delete_project(smoke_proj.id)
                i18n.set_language("zh-TW")
                _check(
                    "EventPlannerWindow（含接力企劃分頁與批次貼入）四語與 800x600 夾限＋固定底列不裁切",
                    len(ep_lang_fails) == 0,
                    "; ".join(ep_lang_fails),
                )

                # 驗證 EnvCheckDialog 已無殘留語言下拉選單，且卸載按鈕正常呈現
                import env_check as _ec_mod

                _close_extra_toplevels()
                _ec_rep = _ec_mod.EnvCheckReport(
                    items=[
                        _ec_mod.EnvCheckItem("python", _ec_mod.GROUP_REQUIRED, "env_check.item_python", _ec_mod.STATUS_OK, i18n.t("env_check.python_ok", version="3.9.9"), i18n.t("env_check.python_detail"), "3.9.9"),
                        _ec_mod.EnvCheckItem("streamlink", _ec_mod.GROUP_OPTIONAL, "env_check.item_streamlink", _ec_mod.STATUS_OK, i18n.t("env_check.streamlink_ok", version="7.1.0"), i18n.t("env_check.streamlink_ok_detail", path="bin/streamlink"), "7.1.0", uninstall_component="streamlink", disk_size_bytes=50 * 1024 * 1024),
                    ],
                    has_required_missing=False,
                    os_info="Windows 11",
                    python_version="3.9.9",
                    winget_available=False,
                )
                app.open_env_check_dialog(preloaded_report=_ec_rep)
                app.update()
                ec_win = getattr(app, "_env_check_window", None)
                ec_combos: list[Any] = []
                ec_uninstall_btns: list[Any] = []

                def _walk_ec(w: tk.Misc) -> None:
                    for ch in w.winfo_children():
                        if isinstance(ch, ttk.Combobox):
                            ec_combos.append(ch)
                        if isinstance(ch, ttk.Button) and str(ch.cget("text")) == i18n.t("env_check.btn_uninstall"):
                            ec_uninstall_btns.append(ch)
                        _walk_ec(ch)

                if ec_win is not None and ec_win.winfo_exists():
                    _walk_ec(ec_win)
                _check(
                    "EnvCheckDialog 已移除語言下拉選單且顯示隔離元件移除鈕",
                    ec_win is not None and not hasattr(ec_win, "lang_cb") and len(ec_combos) == 0 and len(ec_uninstall_btns) == 1,
                    f"combos={len(ec_combos)}, uninstall_btns={len(ec_uninstall_btns)}",
                )
                _close_extra_toplevels()

                # 全站設定／編輯對話框初始 disabled -> 修改變 normal -> 改回原值恢復 disabled 實機驗證
                dirty_fails: list[str] = []

                def _assert_btn_roundtrip(label: str, btn: ttk.Button, mutate_fn: Any, revert_fn: Any) -> None:
                    app.update_idletasks()
                    s0 = str(btn.cget("state"))
                    if s0 != "disabled":
                        dirty_fails.append(f"{label} 初始 state={s0} (應為 disabled)")
                        return
                    mutate_fn()
                    app.update_idletasks()
                    s1 = str(btn.cget("state"))
                    if s1 != "normal":
                        dirty_fails.append(f"{label} 修改後 state={s1} (應為 normal)")
                        return
                    revert_fn()
                    app.update_idletasks()
                    s2 = str(btn.cget("state"))
                    if s2 != "disabled":
                        dirty_fails.append(f"{label} 還原後 state={s2} (應為 disabled)")

                # 1. AppSettingsDialog
                _close_extra_toplevels()
                app.open_settings_dialog()
                app.update()
                s_dlg = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "show_confirm_var")), None)
                if s_dlg is not None:
                    orig_sc = bool(s_dlg.show_confirm_var.get())
                    _assert_btn_roundtrip("AppSettingsDialog", s_dlg.save_btn, lambda: s_dlg.show_confirm_var.set(not orig_sc), lambda: s_dlg.show_confirm_var.set(orig_sc))
                else:
                    dirty_fails.append("AppSettingsDialog 未開啟")
                _close_extra_toplevels()

                # 2. AI 設定（open_api_key_dialog）
                app.open_api_key_dialog()
                app.update()
                ai_dlg = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_ai_dialog_refs")), None)
                if ai_dlg is not None:
                    refs = ai_dlg._ai_dialog_refs
                    orig_k = refs["gem_key_var"].get()
                    _assert_btn_roundtrip("AI 設定", refs["save_btn"], lambda: refs["gem_key_var"].set(orig_k + "_tmp"), lambda: refs["gem_key_var"].set(orig_k))
                else:
                    dirty_fails.append("AI 設定未開啟")
                _close_extra_toplevels()

                # 3. 橋接設定（open_browser_bridge_dialog）
                app.open_browser_bridge_dialog()
                app.update()
                br_dlg = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_bridge_dialog_refs")), None)
                if br_dlg is not None:
                    brefs = br_dlg._bridge_dialog_refs
                    orig_en = bool(brefs["enabled_var"].get())
                    _assert_btn_roundtrip("瀏覽器橋接設定", brefs["save_btn"], lambda: brefs["enabled_var"].set(not orig_en), lambda: brefs["enabled_var"].set(orig_en))
                else:
                    dirty_fails.append("瀏覽器橋接設定未開啟")
                _close_extra_toplevels()

                # 4. 進階 MCP（AdvancedMcpDialog）
                app.open_advanced_mcp_dialog()
                app.update()
                mcp_dlg = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "mcp_endpoint_var")), None)
                if mcp_dlg is not None:
                    orig_ep = mcp_dlg.mcp_endpoint_var.get()
                    _assert_btn_roundtrip("AdvancedMcpDialog", mcp_dlg.save_btn, lambda: mcp_dlg.mcp_endpoint_var.set(orig_ep + "/x"), lambda: mcp_dlg.mcp_endpoint_var.set(orig_ep))
                else:
                    dirty_fails.append("AdvancedMcpDialog 未開啟")
                _close_extra_toplevels()

                # 5. 標籤編輯（VodTagsEditDialog）
                if not app._current_vod_folder.strip():
                    app._current_vod_folder = "gui_smoke_vod"
                app.open_vod_tags_dialog()
                app.update()
                tag_dlg = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "extra_tags_var")), None)
                if tag_dlg is not None:
                    orig_et = tag_dlg.extra_tags_var.get()
                    _assert_btn_roundtrip("VodTagsEditDialog", tag_dlg.save_btn, lambda: tag_dlg.extra_tags_var.set(orig_et + ", SmokeTag"), lambda: tag_dlg.extra_tags_var.set(orig_et))
                else:
                    dirty_fails.append("VodTagsEditDialog 未開啟")
                _close_extra_toplevels()

                # 6. Tk 快捷鍵設定（ShortcutConfigDialog）
                import trim_shortcuts as _ts_mod
                from ui_trim_tk import ShortcutConfigDialog as _TkScDlg

                _sc_base = dict(_ts_mod.SHORTCUT_PRESETS[_ts_mod.PRESET_DAVINCI])
                tk_sc = _TkScDlg(app, _sc_base, lambda _m: None)
                tk_sc.update()
                _orig_in_k = _sc_base["mark_in"]
                _alt_in_k = "F9" if _orig_in_k != "F9" else "F10"
                _assert_btn_roundtrip(
                    "Tk ShortcutConfigDialog",
                    tk_sc.save_btn,
                    lambda: (tk_sc._keymap.__setitem__("mark_in", _alt_in_k), tk_sc._update_dirty_state()),
                    lambda: (tk_sc._keymap.__setitem__("mark_in", _orig_in_k), tk_sc._update_dirty_state()),
                )
                tk_sc.destroy()

                # 7. 直播庫「編輯標題與紀錄」與「編輯中繼資料」
                from types import SimpleNamespace as _SNS

                app.open_vod_library_window()
                app.update()
                vl_win = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_edit_selected_vod_record")), None)
                if vl_win is not None:
                    _fake_entry = _SNS(
                        folder_name="smoke_vod_folder",
                        title="Smoke Stream Title",
                        uploader="SmokeVT",
                        video_path="",
                        note="initial note",
                        is_external=False,
                    )
                    with mock.patch.object(vl_win, "_get_selected_vod_entries", return_value=[_fake_entry]):
                        vl_win._edit_selected_vod_record()
                        app.update()
                        rec_dlg = next((w for w in vl_win.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_vtp_title_var")), None)
                        if rec_dlg is not None:
                            _orig_t = rec_dlg._vtp_title_var.get()
                            _assert_btn_roundtrip("直播庫編輯紀錄", rec_dlg._vtp_save_btn, lambda: rec_dlg._vtp_title_var.set(_orig_t + "2"), lambda: rec_dlg._vtp_title_var.set(_orig_t))
                            rec_dlg.destroy()
                        else:
                            dirty_fails.append("直播庫編輯紀錄未開啟")

                        vl_win._edit_selected_vod_metadata()
                        app.update()
                        meta_dlg = next((w for w in vl_win.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_vtp_streamer_var")), None)
                        if meta_dlg is not None:
                            _orig_s = meta_dlg._vtp_streamer_var.get()
                            _assert_btn_roundtrip("直播庫編輯中繼資料", meta_dlg._vtp_save_btn, lambda: meta_dlg._vtp_streamer_var.set(_orig_s + "2"), lambda: meta_dlg._vtp_streamer_var.set(_orig_s))
                            meta_dlg.destroy()
                        else:
                            dirty_fails.append("直播庫編輯中繼資料未開啟")
                else:
                    dirty_fails.append("VodLibraryWindow 未開啟")
                _close_extra_toplevels()

                # 8. 表格批次「自訂表單名稱」
                app.open_sheet_batch_window()
                app.update()
                sb_win = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_save_or_rename_profile_dialog")), None)
                if sb_win is not None:
                    sb_win._save_or_rename_profile_dialog()
                    app.update()
                    pf_dlg = next((w for w in sb_win.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "_vtp_name_var")), None)
                    if pf_dlg is not None:
                        _orig_pn = pf_dlg._vtp_name_var.get()
                        _assert_btn_roundtrip("表格批次自訂表單名稱", pf_dlg._vtp_save_btn, lambda: pf_dlg._vtp_name_var.set(_orig_pn + "_v2"), lambda: pf_dlg._vtp_name_var.set(_orig_pn))
                        pf_dlg.destroy()
                    else:
                        dirty_fails.append("表格批次自訂表單名稱未開啟")
                else:
                    dirty_fails.append("SheetBatchWindow 未開啟")
                _close_extra_toplevels()

                _check(
                    "全站設定／編輯對話框初始 disabled→改動 normal→還原 disabled 閉環",
                    len(dirty_fails) == 0,
                    "; ".join(dirty_fails),
                )

                # 驗證分頁 3「區分講者」列與新版「關閉靜音過濾（停用 VAD）」文案於 800x600 四語零裁切，且勾選切換下拉狀態
                import i18n as _i18n_mod

                orig_geo = app.geometry()
                orig_lang_t3 = _i18n_mod.get_language()
                tab3_diar_fails: List[str] = []
                try:
                    app.geometry("800x600")
                    app.notebook.select(2)
                    app.update()
                    for lang_c, exp_vad in (
                        ("zh-TW", "關閉靜音過濾（停用 VAD）"),
                        ("en", "No Silence Filter (Disable VAD)"),
                        ("ja", "無音カット無効（VADオフ）"),
                        ("ko", "무음 필터 끄기 (VAD 비활성화)"),
                    ):
                        app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[lang_c])
                        app._apply_ui_language(save=False, force=True)
                        app.update_idletasks()
                        app.update()
                        got_vad = str(app.srt_disable_vad_cb.cget("text"))
                        if got_vad != exp_vad:
                            tab3_diar_fails.append(f"{lang_c} disable_vad 文案不符: {got_vad!r} != {exp_vad!r}")
                        spk_vals = list(app.srt_diarize_speakers_cb.cget("values") or ())
                        if len(spk_vals) != 5 or any(v in ("自動", "Auto", "자동") for v in spk_vals):
                            tab3_diar_fails.append(f"{lang_c} 人數下拉選項異常: {spk_vals!r}")
                        win_r = app.winfo_rootx() + app.winfo_width()
                        win_b = app.winfo_rooty() + app.winfo_height()
                        for w_name, w_obj in (
                            ("srt_disable_vad_cb", app.srt_disable_vad_cb),
                            ("srt_diarize_cb", app.srt_diarize_cb),
                            ("srt_diarize_speakers_cb", app.srt_diarize_speakers_cb),
                            ("srt_diarize_output_cb", app.srt_diarize_output_cb),
                            ("srt_voiceprint_btn", app.srt_voiceprint_btn),
                        ):
                            wx2 = w_obj.winfo_rootx() + w_obj.winfo_width()
                            wy2 = w_obj.winfo_rooty() + w_obj.winfo_height()
                            if wx2 > win_r + 2 or wy2 > win_b + 2 or w_obj.winfo_width() <= 1:
                                tab3_diar_fails.append(
                                    f"{lang_c} {w_name} 800x600 裁切 (w={w_obj.winfo_width()}, x2={wx2}>{win_r}, y2={wy2}>{win_b})"
                                )
                    # 驗證勾選／取消勾選切換下拉狀態
                    app.srt_diarize_enabled_var.set(False)
                    app._on_srt_diarize_toggle()
                    app.update()
                    if str(app.srt_diarize_speakers_cb.cget("state")) != "disabled" or str(app.srt_diarize_output_cb.cget("state")) != "disabled":
                        tab3_diar_fails.append("取消勾選區分講者時下拉未呈 disabled")
                    app.srt_diarize_enabled_var.set(True)
                    app._on_srt_diarize_toggle()
                    app.update()
                    if str(app.srt_diarize_speakers_cb.cget("state")) == "disabled" or str(app.srt_diarize_output_cb.cget("state")) == "disabled":
                        tab3_diar_fails.append("勾選區分講者時下拉未啟用")
                    app.srt_diarize_enabled_var.set(False)
                    app._on_srt_diarize_toggle()
                    app.update()
                finally:
                    app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[orig_lang_t3])
                    app._apply_ui_language(save=False, force=True)
                    app.geometry(orig_geo)
                    app.update()
                _check(
                    "分頁 3 區分講者列（含聲紋庫鈕）與新版停用 VAD 文案四語 800x600 零裁切＋下拉連動",
                    len(tab3_diar_fails) == 0,
                    "; ".join(tab3_diar_fails),
                )

                # 驗證 VoiceprintLibraryDialog 四語 800x600 與 1920x1080 全子元件（含 Canvas 內層）零右側裁切＋安心提示＋Dirty State 閉環
                import ui_voiceprints as _vp_mod

                vp_fails: List[str] = []
                iso_vp_path = Path(isolated_tmp.name) / "speaker_voiceprints.json"
                try:
                    for wa_label, wa_rect in (("800x600", (0, 0, 800, 600)), ("1920x1080", (0, 0, 1920, 1080))):
                        with mock.patch.object(converter, "get_screen_work_area", return_value=wa_rect), \
                             mock.patch.object(_vp_mod, "get_screen_work_area", return_value=wa_rect):
                            for lang_c in ("zh-TW", "en", "ja", "ko"):
                                app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[lang_c])
                                app._apply_ui_language(save=False, force=True)
                                vp_dlg = app.open_voiceprint_library_dialog(store_path=iso_vp_path)
                                app.update_idletasks()
                                app.update()
                                dw, dh = vp_dlg.winfo_width(), vp_dlg.winfo_height()
                                if wa_label == "800x600":
                                    if dw > int(800 * 0.92) + 4 or dh > int(600 * 0.88) + 4:
                                        vp_fails.append(f"{lang_c} ({wa_label}) 尺寸超出夾限: {dw}x{dh}")
                                dr = vp_dlg.winfo_rootx() + dw
                                db = vp_dlg.winfo_rooty() + dh
                                cv_r = vp_dlg._canvas.winfo_rootx() + vp_dlg._canvas.winfo_width()

                                # 驗證安心提示文字與「儲存並關閉」文案、雙清單多選拖曳
                                if str(vp_dlg.privacy_lbl.cget("text")) != _i18n_mod.t("voiceprint.privacy_notice"):
                                    vp_fails.append(f"{lang_c} ({wa_label}) privacy_lbl 文案不符")
                                if str(vp_dlg.save_btn.cget("text")) != _i18n_mod.t("voiceprint.btn_save"):
                                    vp_fails.append(f"{lang_c} ({wa_label}) save_btn 文案不符")
                                if (
                                    str(vp_dlg.speakers_tree.cget("selectmode")) != "extended"
                                    or str(vp_dlg.samples_tree.cget("selectmode")) != "extended"
                                    or not getattr(vp_dlg.speakers_tree, "_vtpulse_drag_select_enabled", False)
                                    or not getattr(vp_dlg.samples_tree, "_vtpulse_drag_select_enabled", False)
                                ):
                                    vp_fails.append(f"{lang_c} ({wa_label}) 雙清單未啟用 extended 拖曳連選")

                                # 驗證底部按鈕位於視窗可視範圍內
                                for b_name, b_obj in (("save_btn", vp_dlg.save_btn), ("cancel_btn", vp_dlg.cancel_btn)):
                                    bx2 = b_obj.winfo_rootx() + b_obj.winfo_width()
                                    by2 = b_obj.winfo_rooty() + b_obj.winfo_height()
                                    if bx2 > dr + 2 or by2 > db + 2 or b_obj.winfo_width() <= 1:
                                        vp_fails.append(f"{lang_c} ({wa_label}) {b_name} 裁切")

                                # 遞迴遍歷整個視窗與 Canvas 內層所有可見元件，嚴格驗證右緣零裁切
                                checked_types = (ttk.Button, ttk.Entry, ttk.Spinbox, ttk.Scale, ttk.Label, ttk.Treeview)

                                def _walk_vp_right_edge(parent_w: tk.Misc, right_limit: int, scope: str) -> None:
                                    for ch in parent_w.winfo_children():
                                        if ch.winfo_ismapped() and isinstance(ch, checked_types):
                                            cw = ch.winfo_width()
                                            cx2 = ch.winfo_rootx() + cw
                                            if cw <= 1 or cx2 > right_limit + 2:
                                                vp_fails.append(
                                                    f"{lang_c} ({wa_label}) {scope}.{type(ch).__name__} 右緣裁切 (w={cw}, x2={cx2}>{right_limit})"
                                                )
                                        _walk_vp_right_edge(ch, right_limit, scope)

                                _walk_vp_right_edge(vp_dlg._content, min(dr, cv_r), "canvas")
                                _walk_vp_right_edge(vp_dlg._footer, dr, "footer")

                                if wa_label == "800x600" and lang_c == "zh-TW":
                                    _orig_th = vp_dlg.threshold_str_var.get()
                                    s0 = str(vp_dlg.save_btn.cget("state"))
                                    vp_dlg.threshold_str_var.set("0.72")
                                    vp_dlg._on_threshold_spin_changed()
                                    app.update_idletasks()
                                    s1 = str(vp_dlg.save_btn.cget("state"))
                                    vp_dlg.threshold_str_var.set(_orig_th)
                                    vp_dlg._on_threshold_spin_changed()
                                    app.update_idletasks()
                                    s2 = str(vp_dlg.save_btn.cget("state"))
                                    if (s0, s1, s2) != ("disabled", "normal", "disabled"):
                                        vp_fails.append(f"VoiceprintLibraryDialog Dirty State 異常: {(s0, s1, s2)}")
                                    vp_dlg.threshold_str_var.set("0.66")
                                    vp_dlg._on_threshold_spin_changed()
                                    vp_dlg._save_and_close()
                                    app.update()
                                    if vp_dlg.winfo_exists():
                                        vp_fails.append("VoiceprintLibraryDialog 儲存並關閉後視窗未關閉")
                                if vp_dlg.winfo_exists():
                                    vp_dlg.destroy()
                                app.update()
                finally:
                    app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[orig_lang_t3])
                    app._apply_ui_language(save=False, force=True)
                    _close_extra_toplevels()
                _check(
                    "VoiceprintLibraryDialog 四語 800x600／1920x1080 全子元件右緣零裁切＋安心提示＋Dirty State 閉環",
                    len(vp_fails) == 0,
                    "; ".join(vp_fails[:8]),
                )

                # 驗證 SheetBatchWindow 預設收合結果欄、點擊可展開切換，且 800x600 四語切換零裁切、既有控制項完整無損
                sheet_ui_fails: List[str] = []
                try:
                    _close_extra_toplevels()
                    app.open_sheet_batch_window()
                    app.update()
                    sb = next((w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and hasattr(w, "show_result_cols_var")), None)
                    if sb is None:
                        sheet_ui_fails.append("SheetBatchWindow 未開啟或缺少 show_result_cols_var")
                    else:
                        sb.geometry("800x600")
                        sb.update()
                        sb.update_idletasks()
                        if sb.show_result_cols_var.get():
                            sheet_ui_fails.append("預設結果欄應收合（False）")
                        disp_default = tuple(sb.tree.cget("displaycolumns"))
                        for hidden_col in ("review", "preview", "summary", "output"):
                            if hidden_col in disp_default:
                                sheet_ui_fails.append(f"預設收合時不應顯示 {hidden_col}")
                        sb.show_result_cols_var.set(True)
                        sb._apply_tree_columns()
                        sb.update_idletasks()
                        disp_expanded = tuple(sb.tree.cget("displaycolumns"))
                        for exp_col in ("review", "preview", "summary", "output"):
                            if exp_col not in disp_expanded:
                                sheet_ui_fails.append(f"展開後缺少結果欄 {exp_col}")
                        sb.show_result_cols_var.set(False)
                        sb._apply_tree_columns()
                        sb.update_idletasks()

                        for lang_c in ("zh-TW", "en", "ja", "ko"):
                            app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[lang_c])
                            app._apply_ui_language(save=False, force=True)
                            sb.geometry("800x600")
                            sb.update()
                            sb.update_idletasks()
                            win_right = sb.winfo_rootx() + sb.winfo_width()
                            for attr in ("profile_combo", "template_menu_btn", "test_conn_btn", "show_result_cols_chk", "start_sel_btn", "start_all_btn", "push_wh_btn"):
                                w = getattr(sb, attr, None)
                                if w is None or not w.winfo_exists():
                                    sheet_ui_fails.append(f"{lang_c} 缺少元件 {attr}")
                                    continue
                                if not w.winfo_ismapped():
                                    sheet_ui_fails.append(f"{lang_c} 元件未顯示 {attr}")
                                    continue
                                w_right = w.winfo_rootx() + w.winfo_width()
                                if w_right > win_right + 4:
                                    sheet_ui_fails.append(f"{lang_c} 800x600 元件 {attr} 右緣裁切 ({w_right}>{win_right})")
                            if hasattr(sb, "template_menu_btn"):
                                got_tpl_txt = str(sb.template_menu_btn.cget("text"))
                                exp_tpl_txt = _i18n_mod.t("sheet.template_tools_btn")
                                if got_tpl_txt != exp_tpl_txt:
                                    sheet_ui_fails.append(f"{lang_c} 範本工具按鈕文案不符 ({got_tpl_txt!r} != {exp_tpl_txt!r})")
                                if getattr(sb, "template_menu", None) is None or sb.template_menu.index("end") is None or int(sb.template_menu.index("end")) < 3:
                                    sheet_ui_fails.append(f"{lang_c} 範本工具下拉選單項目不完整")
                        # 驗證僅本機模式下點擊官方範本 /copy 被嚴格攔截不開外連
                        app.local_only_privacy_var.set(True)
                        with mock.patch("sheet_sync.webbrowser.open", side_effect=AssertionError("僅本機模式不得開啟外連")):
                            sb._open_official_google_template()
                        app.local_only_privacy_var.set(False)
                        sb.destroy()
                        app.update()
                finally:
                    app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[orig_lang_t3])
                    app._apply_ui_language(save=False, force=True)
                    _close_extra_toplevels()
                _check(
                    "SheetBatchWindow 預設收合結果欄／展開切換與 800x600 四語零裁切",
                    len(sheet_ui_fails) == 0,
                    "; ".join(sheet_ui_fails[:8]),
                )

                # 永久守門測試：實機四語零殘留中文稽核（主視窗全 5 分頁＋主要子視窗＋出廠預設四語化＋自訂內容保留）
                zero_zh_fails: List[str] = []
                import re as _re_zh
                _cjk_re = _re_zh.compile(r"[\u4e00-\u9fff]")
                _tw_only_ja_re = _i18n_mod._TW_ONLY_FOR_JA_RE
                _preserve_vals = sorted(
                    {
                        val.replace("\r", " ").replace("\n", " ")
                        for lc in _i18n_mod.SUPPORTED_LANGUAGES
                        for k in _i18n_mod.VTUBER_PRESERVE_ORIGINAL_KEYS
                        for val in (_i18n_mod._load_catalog(lc).get(k, ""),)
                        if val
                    }
                    | set(_i18n_mod._VTUBER_PROTECT_WORDS),
                    key=len,
                    reverse=True,
                )
                _custom_marker_group = "自訂群組_CustomKeep"
                _orig_vod_groups = list(app.vod_groups)
                _orig_gl_groups = list(app.whisper_glossary_groups)
                _orig_custom_tags = list(app.custom_game_tags)
                _orig_video_v = app.video_var.get()
                _orig_chat_v = app.chat_var.get()
                _orig_sub_v = app.sub_var.get()
                try:
                    # 模擬乾淨初始狀態並刻意加入一個使用者自訂中文群組，驗證「出廠預設轉四語、自訂群組原樣保留」
                    app.video_var.set("")
                    app.chat_var.set("")
                    app.sub_var.set("")
                    app.vod_groups = [dict(g) for g in converter.DEFAULT_VOD_GROUPS] + [
                        {"name": _custom_marker_group, "color": "", "keywords": ""}
                    ]
                    app.whisper_glossary_groups = [dict(g) for g in converter.DEFAULT_WHISPER_GLOSSARY_GROUPS]
                    app.custom_game_tags = ["雜談", "歌回", "恐遊", "3D", "聯動", "企劃", "凸待", "會限", "快打旋風6", "工作台"]

                    def _is_ui_leak(txt: str, lang_c: str) -> bool:
                        s = str(txt or "").strip()
                        if not s or s in ("繁體中文", "English", "日本語", "한국어") or _custom_marker_group in s:
                            return False
                        for pv in _preserve_vals:
                            if pv and pv in s:
                                s = s.replace(pv, "")
                        if lang_c in ("en", "ko"):
                            return bool(_cjk_re.search(s))
                        if lang_c == "ja":
                            return bool(_tw_only_ja_re.search(s))
                        return False

                    def _walk_zero_zh(root_w: tk.Misc, lang_c: str, scope: str) -> None:
                        if hasattr(root_w, "title") and callable(root_w.title):
                            try:
                                ttl = str(root_w.title() or "")
                                if _is_ui_leak(ttl, lang_c):
                                    zero_zh_fails.append(f"[{lang_c}][{scope}] TITLE={ttl!r}")
                            except Exception:
                                pass
                        def _w(node: tk.Misc) -> None:
                            try:
                                if not node.winfo_exists():
                                    return
                            except Exception:
                                return
                            cls = str(node.winfo_class() or "")
                            if cls == "TNotebook":
                                for tid in node.tabs():
                                    tt = str(node.tab(tid, "text") or "")
                                    if _is_ui_leak(tt, lang_c):
                                        zero_zh_fails.append(f"[{lang_c}][{scope}] TAB={tt!r}")
                            elif cls == "Treeview":
                                for col in ("#0",) + tuple(node.cget("columns") or ()):
                                    try:
                                        hd = str(node.heading(col, "text") or "")
                                        if _is_ui_leak(hd, lang_c):
                                            zero_zh_fails.append(f"[{lang_c}][{scope}] TV_HEAD({col})={hd!r}")
                                    except Exception:
                                        pass
                            elif cls == "TCombobox":
                                cur_v = str(node.get() or "")
                                if _is_ui_leak(cur_v, lang_c):
                                    zero_zh_fails.append(f"[{lang_c}][{scope}] COMBO_CUR={cur_v!r}")
                                for v in (node.cget("values") or ()):
                                    sv = str(v or "")
                                    # 排除本機磁碟實際存在的自訂子資料夾／試算表名稱
                                    if scope == "MainWindow" and node in (
                                        getattr(app, "video_target_folder_cb", None),
                                        getattr(app, "image_target_folder_cb", None),
                                    ):
                                        continue
                                    if scope == "SheetBatch" and node is getattr(root_w, "profile_combo", None):
                                        continue
                                    if _is_ui_leak(sv, lang_c):
                                        zero_zh_fails.append(f"[{lang_c}][{scope}] COMBO_VAL={sv!r}")
                            elif cls in ("Label", "TLabel", "Button", "TButton", "Checkbutton", "TCheckbutton", "Radiobutton", "TRadiobutton", "Labelframe", "TLabelframe"):
                                try:
                                    txt = str(node.cget("text") or "")
                                    if _is_ui_leak(txt, lang_c):
                                        zero_zh_fails.append(f"[{lang_c}][{scope}] {cls}={txt!r}")
                                except Exception:
                                    pass
                                try:
                                    tvn = str(node.cget("textvariable") or "").strip()
                                    if tvn:
                                        tvv = str(node.tk.globalgetvar(tvn) or "")
                                        if _is_ui_leak(tvv, lang_c):
                                            zero_zh_fails.append(f"[{lang_c}][{scope}] {cls}_TV={tvv!r}")
                                except Exception:
                                    pass
                            for ch in node.winfo_children():
                                _w(ch)
                        _w(root_w)

                    for lang_c in ("en", "ja", "ko"):
                        _close_extra_toplevels()
                        app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[lang_c])
                        app._apply_ui_language(save=False, force=True)
                        app.update()
                        app.update_idletasks()

                        # 特別驗證分頁 1 Auto-Pairing Status 與分頁 3 ASR 引擎提示無殘留中文
                        ast_v = app.asset_status_var.get()
                        if _is_ui_leak(ast_v, lang_c):
                            zero_zh_fails.append(f"[{lang_c}][MainWindow] asset_status_var={ast_v!r}")
                        hint_v = app.srt_engine_hint_var.get()
                        if _is_ui_leak(hint_v, lang_c):
                            zero_zh_fails.append(f"[{lang_c}][MainWindow] srt_engine_hint_var={hint_v!r}")

                        for ti in range(len(app.notebook.tabs())):
                            app.notebook.select(ti)
                            app.update()
                        _walk_zero_zh(app, lang_c, "MainWindow")

                        for d_lbl, d_open in (
                            ("Settings", app.open_settings_dialog),
                            ("AIKey", app.open_api_key_dialog),
                            ("BrowserBridge", app.open_browser_bridge_dialog),
                            ("Glossary", app.open_whisper_glossary_dialog),
                            ("KeywordSearch", app.open_keyword_search_window),
                            ("SheetBatch", app.open_sheet_batch_window),
                            ("LyricsAlign", app._open_lyrics_align_dialog),
                            ("CustomASR", app.open_custom_asr_manager_dialog),
                            ("StreamerMemory", app.open_streamer_memory_dialog),
                            ("BatchQueue", app.open_batch_queue_window),
                        ):
                            _close_extra_toplevels()
                            d_open()
                            app.update()
                            app.update_idletasks()
                            for top in [w for w in app.winfo_children() if isinstance(w, tk.Toplevel) and w.winfo_exists()]:
                                _walk_zero_zh(top, lang_c, d_lbl)
                                # 在專名詞庫視窗驗證出廠預設群組與詞組皆已四語化
                                if d_lbl == "Glossary" and hasattr(top, "tree"):
                                    for iid in top.tree.get_children():
                                        it_txt = str(top.tree.item(iid, "text") or "")
                                        if _is_ui_leak(it_txt, lang_c):
                                            zero_zh_fails.append(f"[{lang_c}][Glossary] tree_item={it_txt!r}")
                                        for ci, cv in enumerate(top.tree.item(iid, "values") or ()):
                                            if _is_ui_leak(str(cv), lang_c):
                                                zero_zh_fails.append(f"[{lang_c}][Glossary] tree_cell[{ci}]={cv!r}")
                            _close_extra_toplevels()

                        # 驗證 VodGroupManagerDialog：出廠預設四語化 + 使用者自訂群組原樣保留
                        import ui_tags_groups as _utg_mod
                        _close_extra_toplevels()
                        grp_dlg = _utg_mod.VodGroupManagerDialog(app, app)
                        app.update()
                        app.update_idletasks()
                        _walk_zero_zh(grp_dlg, lang_c, "VodGroupManager")
                        grp_texts = [str(grp_dlg.tree.item(iid, "text") or "") for iid in grp_dlg.tree.get_children()]
                        if not any(_custom_marker_group in gt for gt in grp_texts):
                            zero_zh_fails.append(f"[{lang_c}][VodGroupManager] 自訂群組遺失: {grp_texts!r}")
                        for gt in grp_texts:
                            if _custom_marker_group not in gt and _is_ui_leak(gt, lang_c):
                                zero_zh_fails.append(f"[{lang_c}][VodGroupManager] builtin_group_leak={gt!r}")
                        grp_dlg.destroy()
                        app.update()
                finally:
                    app.vod_groups = _orig_vod_groups
                    app.whisper_glossary_groups = _orig_gl_groups
                    app.custom_game_tags = _orig_custom_tags
                    app.video_var.set(_orig_video_v)
                    app.chat_var.set(_orig_chat_v)
                    app.sub_var.set(_orig_sub_v)
                    app.notebook.select(0)
                    app.ui_language_var.set(_i18n_mod.UI_LANGUAGE_LABELS[orig_lang_t3])
                    app._apply_ui_language(save=False, force=True)
                    _close_extra_toplevels()
                _check(
                    "實機四語零殘留中文稽核（全分頁＋11 大子視窗＋出廠預設四語化＋自訂內容保護）",
                    len(zero_zh_fails) == 0,
                    "; ".join(zero_zh_fails[:8]),
                )
            except Exception as exc:
                failures.append(f"step_6_four_lang_layout_audit 例外: {exc!r}")
            app.after(50, finish_smoke)

        def finish_smoke() -> None:
            try:
                _close_extra_toplevels()
                app._shutdown_started = True
                if getattr(app, "_bridge_server", None) is not None:
                    try:
                        app._bridge_server.stop()
                    except Exception:
                        pass
                app.destroy()
            except Exception as exc:
                failures.append(f"finish_smoke 例外: {exc!r}")

        app.after(150, step_1_tabs_and_edge_inputs)
        app.mainloop()
    finally:
        for p in patches:
            p.stop()
        try:
            isolated_tmp.cleanup()
        except OSError:
            pass

    # 檢查壓測期間是否寫入任何新的 ui_crash.log
    final_crash_size = crash_log.stat().st_size if crash_log.is_file() else 0
    if final_crash_size > initial_crash_size:
        new_crash = crash_log.read_bytes()[initial_crash_size:].decode("utf-8", errors="replace")
        failures.append(f"cache/ui_crash.log 新增未捕獲異常:\n{new_crash}")

    print(f"=== VTPulse GUI Smoke Test 結果：通過 {len(passed)} 項，失敗 {len(failures)} 項 ===")
    for item in passed:
        print(f"  [PASS] {item}")
    if failures:
        print("--- 失敗明細 ---")
        for fail in failures:
            print(f"  [FAIL] {fail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run_gui_smoke())
