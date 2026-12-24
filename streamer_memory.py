"""主播專屬學習記憶引擎（自動學習剪裁手感、保留／排除品味與專屬梗詞，越剪越準）"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_STREAMER_MEMORY_PATH = Path(__file__).resolve().parent / "streamer_memory.json"

# 通用彈幕停用詞（跨主播都常見，不需當成單一主播專屬梗詞）
_GENERIC_CHAT_STOPWORDS = {
    "草", "www", "wwww", "wwwww", "笑死", "哈哈", "哈哈哈", "哈哈哈哈", "好笑", "超好笑",
    "888", "8888", "666", "6666", "777", "233", "2333", "lul", "kekw", "pog", "lmao",
    "omegalul", "clip", "晚安", "安安", "早安", "午安", "哈囉", "嗨", "掰掰", "88",
    "太強", "太扯", "真假", "有料", "救命", "什麼", "謝謝", "感謝", "可愛", "好可愛",
    "辛苦了", "加油", "讚", "神", "來了", "報到", "降落", "貼圖", "好耶", "確實",
    "真的", "笑死我", "哈哈哈", "對啊", "沒錯", "不是", "可以", "怎麼", "這個", "那個",
}

_BRACKET_RE = re.compile(r"[【\[]([^【\[\]】]{1,24})[】\]]")
_HASHTAG_RE = re.compile(r"#([^\s#【】\[\]()（）/|]{2,18})")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]{2,6}|[A-Za-z0-9_]{3,16}")
_EMOJI_STRIP_RE = re.compile(r"[\U00010000-\U0010ffff\u2600-\u27bf\ufe0f]+")
_DATE_LIKE_RE = re.compile(r"^(?:\d{2,4}[/\-.])?\d{1,2}[/\-.]\d{1,2}$|^\d{5}(?:\.0+)?$|^\d{4}年\d{1,2}月(?:\d{1,2}日?)?$")

# 常見直播類型關鍵詞（自動從標題關鍵字補標籤）
_TYPE_KEYWORD_MAP: Sequence[Tuple[str, str]] = (
    ("3D", "3D"),
    ("雜談", "雜談"),
    ("閒聊", "雜談"),
    ("深夜談", "雜談"),
    ("歌回", "歌回"),
    ("歌雜", "歌回"),
    ("唱歌", "歌回"),
    ("恐遊", "恐遊"),
    ("會限", "會限"),
    ("凸待", "凸待"),
    ("聯動", "聯動"),
    ("連動", "聯動"),
    ("企劃", "企劃"),
    ("抽獎", "抽獎"),
    ("工作台", "工作台"),
    ("繪圖", "繪圖"),
    ("ASMR", "ASMR"),
    ("快打旋風", "快打旋風6"),
    ("瑪奇", "瑪奇M"),
)

_IGNORED_TITLE_TAGS = {
    "台灣vtuber", "台v", "vtuber", "twvtuber", "live", "stream", "精華", "直播",
}


def _is_project_or_channel_tag(raw: str) -> bool:
    """排除接力企劃與頻道標籤，避免當作遊戲名稱。"""
    text = (raw or "").strip().lower()
    return (
        text.startswith("#")
        or "#" in text
        or any(word in text for word in ("リレー", "コラボ", "ホロライブ_", "hololive", "holostars"))
    )


def extract_game_type_tags_from_title(
    vod_title: str,
    known_streamers: Sequence[str] = (),
) -> List[str]:
    """從直播標題自動萃取『遊戲／類型』標籤（自動排除主播名與日期）"""
    title = (vod_title or "").strip()
    if not title:
        return []
    streamer_lows = {str(s).strip().lower() for s in known_streamers if str(s).strip()}
    tags: List[str] = []

    def _add(raw: str) -> None:
        if _is_project_or_channel_tag(raw):
            return
        cleaned = _EMOJI_STRIP_RE.sub("", raw).strip(" _-|/·・#！!？?")
        if not cleaned or len(cleaned) < 2 or len(cleaned) > 18:
            return
        low = cleaned.lower()
        if low in _IGNORED_TITLE_TAGS or _DATE_LIKE_RE.match(cleaned):
            return
        if any(sl and (sl == low or (len(sl) >= 2 and sl in low)) for sl in streamer_lows):
            return
        if cleaned not in tags:
            tags.append(cleaned)

    # 1. 括號內的遊戲或類型（例：【 #3D 】、【快打旋風6】、【工作台】）
    for m in _BRACKET_RE.findall(title):
        for part in re.split(r"[/｜|、,，]", m):
            p = part.strip()
            if not p:
                continue
            # 排除純數字集數如 #5、#6
            if re.fullmatch(r"#?\d+", p):
                continue
            _add(p)

    # Hashtag 常為主播或企劃名稱，僅採用下方已知類型關鍵詞。
    low_title = title.lower()
    for kw, label in _TYPE_KEYWORD_MAP:
        if kw.lower() in low_title and label not in tags:
            tags.append(label)

    # 4. 偵測多人聯動關鍵字（ft. / with / 凸待 / 聯動）
    if re.search(r"\b(ft\.?|feat\.?|with)\b", low_title) and "聯動" not in tags:
        tags.append("聯動")

    return tags[:8]


def detect_collab_streamers(
    vod_title: str,
    known_streamers: Sequence[str] = (),
    primary_streamer: str = "",
) -> List[str]:
    """依據開台主與標題內容推斷出演主播名單（支援多人聯動自動偵測已知主播）"""
    out: List[str] = []
    prim = (primary_streamer or "").strip()
    if prim and not _DATE_LIKE_RE.match(prim):
        out.append(prim)
    title = (vod_title or "").strip()
    if title:
        low_title = title.lower()
        for ks in known_streamers:
            k = str(ks or "").strip()
            if not k or len(k) < 2 or _DATE_LIKE_RE.match(k):
                continue
            if k in out:
                continue
            if k.lower() in low_title:
                out.append(k)
    return out


def resolve_streamer_name(
    *,
    group_name: str = "",
    uploader: str = "",
    vod_title: str = "",
    generic_group_names: Sequence[str] = (),
) -> str:
    """自動推斷目前直播的主播名稱（群組優先 → 頻道名 → 標題括號，自動排除日期字串）"""
    generic_set = {str(g).strip().lower() for g in generic_group_names if str(g).strip()}

    up = (uploader or "").strip()
    if up:
        cleaned = _EMOJI_STRIP_RE.sub("", up).strip(" _-|/·・")
        cleaned = re.sub(r"\s*(Ch\.?|Channel|官方頻道|Official)$", "", cleaned, flags=re.IGNORECASE).strip()
        if cleaned:
            return cleaned

    g = (group_name or "").strip()
    if g and g.lower() not in generic_set and not _DATE_LIKE_RE.match(g) and not _is_project_or_channel_tag(g) and "_" not in g:
        return g[:32]

    title = (vod_title or "").strip()
    if title:
        matches = _BRACKET_RE.findall(title)
        for cand in reversed(matches):
            if cand.startswith("ホロライブ_"):
                name = cand.split("_", 1)[1].strip()
                if name:
                    return name
            if _is_project_or_channel_tag(cand) or "_" in cand:
                continue
            c = _EMOJI_STRIP_RE.sub("", cand).strip(" _-|/·・#")
            # 排除常見標籤如 #3D、#雜談、#歌回、#恐遊
            if not c or len(c) < 2:
                continue
            if any(tag in c for tag in ("3D", "雜談", "歌回", "恐遊", "突發", "公告", "初配信", "台灣vtuber")):
                continue
            return c[:32]
    return ""


def _extract_meme_tokens(chats: Iterable[str]) -> List[str]:
    """從精華片段彈幕抽樣中萃取候選專屬梗詞（支援中文 2~4 字詞組切分與英文詞，排除通用停用詞）"""
    from collections import Counter

    cjk_span_re = re.compile(r"[\u4e00-\u9fff]{2,12}")
    eng_re = re.compile(r"[A-Za-z0-9_]{3,16}")
    counts: Counter[str] = Counter()

    for raw in chats:
        txt = (raw or "").strip()
        if not txt or "http://" in txt or "https://" in txt:
            continue
        seen_line = set()
        for span in cjk_span_re.findall(txt):
            # 若整段 2~4 字直接當候選；若較長（如「蛋打臂太扯」），切出 2~4 字滑動詞組找共同梗詞
            n = len(span)
            if n <= 4:
                cands = [span]
            else:
                cands = [span[i : i + k] for k in (3, 4, 2) for i in range(n - k + 1)]
            for tok in cands:
                if tok in _GENERIC_CHAT_STOPWORDS:
                    continue
                if len(set(tok)) == 1 and len(tok) >= 2:
                    continue
                seen_line.add(tok)
        for tok in eng_re.findall(txt):
            low = tok.lower()
            if low in _GENERIC_CHAT_STOPWORDS or low.isdigit() or len(set(low)) == 1:
                continue
            seen_line.add(tok)
        for t in seen_line:
            counts[t] += 1

    # 若單支精華有多則彈幕，優先保留該精華中出現 >= 2 次（或純短句完整詞）的候選，降噪不亂收碎片
    result: List[str] = []
    for tok, cnt in counts.most_common(25):
        if cnt >= 2 or len(tok) >= 3:
            result.append(tok)
    return result


@dataclass
class StreamerProfile:
    """單一主播的長期剪輯學習檔案"""

    name: str
    trim_samples: List[Dict[str, float]] = field(default_factory=list)
    positive_clips: List[Dict[str, Any]] = field(default_factory=list)
    negative_clips: List[Dict[str, Any]] = field(default_factory=list)
    meme_counts: Dict[str, int] = field(default_factory=dict)
    custom_notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "trim_samples": list(self.trim_samples[-30:]),
            "positive_clips": list(self.positive_clips[-14:]),
            "negative_clips": list(self.negative_clips[-12:]),
            "meme_counts": dict(self.meme_counts),
            "custom_notes": self.custom_notes,
        }

    @classmethod
    def from_dict(cls, name: str, d: Dict[str, Any]) -> "StreamerProfile":
        return cls(
            name=str(d.get("name") or name),
            trim_samples=[
                {
                    "start_delta": float(x.get("start_delta", 0.0)),
                    "end_delta": float(x.get("end_delta", 0.0)),
                }
                for x in (d.get("trim_samples") or [])
                if isinstance(x, dict)
            ][-30:],
            positive_clips=[
                {
                    "title": str(x.get("title", "")).strip(),
                    "summary": str(x.get("summary", "")).strip(),
                    "duration": int(x.get("duration", 0) or 0),
                }
                for x in (d.get("positive_clips") or [])
                if isinstance(x, dict) and str(x.get("title", "")).strip()
            ][-14:],
            negative_clips=[
                {
                    "title": str(x.get("title", "")).strip(),
                    "summary": str(x.get("summary", "")).strip(),
                }
                for x in (d.get("negative_clips") or [])
                if isinstance(x, dict) and str(x.get("title", "")).strip()
            ][-12:],
            meme_counts={
                str(k): int(v)
                for k, v in (d.get("meme_counts") or {}).items()
                if str(k).strip() and int(v) > 0
            },
            custom_notes=str(d.get("custom_notes") or "").strip(),
        )


class StreamerMemoryStore:
    """本機 JSON 持久化主播學習記憶庫"""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or DEFAULT_STREAMER_MEMORY_PATH
        self.profiles: Dict[str, StreamerProfile] = {}
        self.load()

    def load(self) -> None:
        self.profiles.clear()
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(raw, dict):
                items = raw.get("streamers") if isinstance(raw.get("streamers"), dict) else raw
                for k, v in items.items():
                    if isinstance(v, dict) and str(k).strip():
                        self.profiles[str(k).strip()] = StreamerProfile.from_dict(str(k).strip(), v)
        except Exception as exc:
            import logging
            import shutil

            logging.getLogger("vtpulse").warning("[警告] 讀取主播記憶檔失敗（%s）：%s", self.path.name, exc)
            try:
                corrupt_bak = self.path.with_suffix(self.path.suffix + ".corrupt")
                shutil.copy2(self.path, corrupt_bak)
                logging.getLogger("vtpulse").warning("[警告] 已將損毀的主播記憶檔備份至：%s", corrupt_bak)
            except Exception:
                pass

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "streamers": {k: p.to_dict() for k, p in self.profiles.items()},
            }
            self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            import logging

            logging.getLogger("vtpulse").warning("[警告] 寫入主播記憶檔失敗（%s）：%s", self.path.name, exc)

    def _get_or_create(self, streamer: str) -> Optional[StreamerProfile]:
        key = (streamer or "").strip()
        if not key:
            return None
        if key not in self.profiles:
            self.profiles[key] = StreamerProfile(name=key)
        return self.profiles[key]

    def get_profile(self, streamer: str) -> Optional[StreamerProfile]:
        return self.profiles.get((streamer or "").strip())

    def list_streamers(self) -> List[str]:
        return sorted(self.profiles.keys())

    def record_trim_feedback(
        self,
        streamer: str,
        ai_start: float,
        ai_end: float,
        user_start: float,
        user_end: float,
    ) -> bool:
        """記錄使用者在剪裁視窗對 AI 原始起訖點的微調量（自動排除 ±60s 以上的極端重拉）"""
        prof = self._get_or_create(streamer)
        if prof is None:
            return False
        ds = round(float(user_start) - float(ai_start), 2)
        de = round(float(user_end) - float(ai_end), 2)
        if abs(ds) < 0.5 and abs(de) < 0.5:
            return False
        if abs(ds) > 60.0 or abs(de) > 60.0:
            return False
        prof.trim_samples.append({"start_delta": ds, "end_delta": de})
        prof.trim_samples = prof.trim_samples[-30:]
        self.save()
        return True

    def get_trim_calibration(
        self,
        streamer: str,
        min_samples: int = 3,
    ) -> Optional[Tuple[float, float, int]]:
        """回傳 (avg_start_delta, avg_end_delta, sample_count)，限制於 ±15s 安全區間內"""
        prof = self.get_profile(streamer)
        if prof is None or len(prof.trim_samples) < min_samples:
            return None
        n = len(prof.trim_samples)
        avg_s = sum(x["start_delta"] for x in prof.trim_samples) / n
        avg_e = sum(x["end_delta"] for x in prof.trim_samples) / n
        avg_s = max(-15.0, min(15.0, round(avg_s, 1)))
        avg_e = max(-15.0, min(15.0, round(avg_e, 1)))
        if abs(avg_s) < 0.5 and abs(avg_e) < 0.5:
            return None
        return avg_s, avg_e, n

    def record_clip_kept(
        self,
        streamer: str,
        title: str,
        summary: str = "",
        duration_sec: int = 0,
        sample_chats: Optional[Iterable[str]] = None,
    ) -> bool:
        """記錄使用者保留／切出的正例精華，並自動累計該精華的專屬彈幕梗詞"""
        prof = self._get_or_create(streamer)
        t = (title or "").strip()
        if prof is None or not t or t.startswith(("[AI略過]", "[保底候選]")):
            return False

        # 若原本被誤記在負例中，移出負例
        prof.negative_clips = [x for x in prof.negative_clips if x.get("title") != t]
        # 去重後推到最新
        prof.positive_clips = [x for x in prof.positive_clips if x.get("title") != t]
        prof.positive_clips.append(
            {
                "title": t[:60],
                "summary": (summary or "").strip()[:120],
                "duration": max(0, int(duration_sec)),
            }
        )
        prof.positive_clips = prof.positive_clips[-14:]

        if sample_chats:
            seen_in_clip = set(_extract_meme_tokens(sample_chats))
            for tok in seen_in_clip:
                prof.meme_counts[tok] = prof.meme_counts.get(tok, 0) + 1
            # 僅保留前 40 個高頻詞避免檔案膨脹
            if len(prof.meme_counts) > 40:
                top_items = sorted(prof.meme_counts.items(), key=lambda kv: kv[1], reverse=True)[:40]
                prof.meme_counts = dict(top_items)

        self.save()
        return True

    def record_clip_rejected(
        self,
        streamer: str,
        title: str,
        summary: str = "",
    ) -> bool:
        """記錄使用者明確取消勾選或刪掉的負例，讓 AI 下次少挑這類片段"""
        prof = self._get_or_create(streamer)
        t = (title or "").strip()
        if prof is None or not t or t.startswith("[AI略過]"):
            return False

        prof.positive_clips = [x for x in prof.positive_clips if x.get("title") != t]
        prof.negative_clips = [x for x in prof.negative_clips if x.get("title") != t]
        prof.negative_clips.append(
            {
                "title": t[:60],
                "summary": (summary or "").strip()[:120],
            }
        )
        prof.negative_clips = prof.negative_clips[-12:]
        self.save()
        return True

    def get_top_memes(self, streamer: str, limit: int = 15, min_count: int = 2) -> List[str]:
        prof = self.get_profile(streamer)
        if prof is None:
            return []
        ranked = [
            k for k, v in sorted(prof.meme_counts.items(), key=lambda kv: kv[1], reverse=True)
            if v >= min_count
        ]
        return ranked[:limit]

    def set_custom_notes(self, streamer: str, notes: str) -> None:
        prof = self._get_or_create(streamer)
        if prof is None:
            return
        prof.custom_notes = (notes or "").strip()
        self.save()

    def delete_positive(self, streamer: str, idx: int) -> None:
        prof = self.get_profile(streamer)
        if prof and 0 <= idx < len(prof.positive_clips):
            prof.positive_clips.pop(idx)
            self.save()

    def delete_negative(self, streamer: str, idx: int) -> None:
        prof = self.get_profile(streamer)
        if prof and 0 <= idx < len(prof.negative_clips):
            prof.negative_clips.pop(idx)
            self.save()

    def reset_streamer(self, streamer: str) -> None:
        key = (streamer or "").strip()
        if key in self.profiles:
            del self.profiles[key]
            self.save()

    @staticmethod
    def _resolve_prompt_lang(ui_language: Optional[str] = None) -> str:
        code = str(ui_language or "").strip().lower()
        if not code:
            try:
                from i18n import get_language

                code = str(get_language() or "").strip().lower()
            except Exception:
                code = "zh-tw"
        if code.startswith("en"):
            return "en"
        if code.startswith("ja"):
            return "ja"
        if code.startswith("ko"):
            return "ko"
        return "zh-TW"

    def build_ai_guidance_prompt(self, streamer: str, ui_language: Optional[str] = None) -> str:
        """產出注入給 LLM 的【主播專屬學習記憶】精簡提示區塊（依 ui_language 避免跨語系語言污染）"""
        prof = self.get_profile(streamer)
        if prof is None:
            return ""
        lang = self._resolve_prompt_lang(ui_language)

        lines: List[str] = []
        if prof.custom_notes:
            if lang == "en":
                lines.append(f"- Editor notes for {prof.name}: {prof.custom_notes}")
            elif lang == "ja":
                lines.append(f"- 「{prof.name}」に関する編集メモ：{prof.custom_notes}")
            elif lang == "ko":
                lines.append(f"- '{prof.name}' 편집자 메모: {prof.custom_notes}")
            else:
                lines.append(f"- 剪輯師對「{prof.name}」的專屬筆記：{prof.custom_notes}")

        # 偏好的平均精華長度
        durs = [int(x.get("duration", 0)) for x in prof.positive_clips if int(x.get("duration", 0)) > 10]
        if len(durs) >= 3:
            avg_dur = int(round(sum(durs) / len(durs)))
            if lang == "en":
                lines.append(f"- Preferred highlight duration is around {avg_dur}s (keep full setup and ending reaction).")
            elif lang == "ja":
                lines.append(f"- 好まれる切り抜きの長さは約 {avg_dur} 秒前後（前振りとオチの反応を含めること）。")
            elif lang == "ko":
                lines.append(f"- 선호하는 하이라이트 길이는 약 {avg_dur}초 내외입니다(빌드업과 마무리 반응 포함).")
            else:
                lines.append(f"- 剪輯師對此主播偏好的精華長度約 {avg_dur} 秒上下（請保留完整前因鋪梗與結尾收尾）。")

        # 專屬梗詞
        memes = self.get_top_memes(streamer, limit=12, min_count=2)
        if memes:
            if lang == "en":
                lines.append(f"- High-energy chat memes/keywords (strong highlight signal): {', '.join(memes)}")
            elif lang == "ja":
                lines.append(f"- チャット欄の盛り上がり定番ワード／ミーム：{'、'.join(memes)}")
            elif lang == "ko":
                lines.append(f"- 채팅창 고화력 밈/키워드(등장 시 하이라이트 가능성 높음): {', '.join(memes)}")
            else:
                lines.append(f"- 此主播聊天室高能專屬梗詞／關鍵字（出現時高機率是精華）：{'、'.join(memes)}")

        # 正例（最多取最近 6 筆，精簡省 token）
        if prof.positive_clips:
            pos_str = "；".join(
                f"《{x['title']}》" + (f"({x['summary'][:40]})" if x.get("summary") else "")
                for x in prof.positive_clips[-6:]
            )
            if lang == "en":
                lines.append(f"- Past liked highlight styles (style reference only; still write output 100% in English): {pos_str}")
            elif lang == "ja":
                lines.append(f"- 過去に採用された切り抜き傾向（構成参考用・出力は必ず100%日本語）：{pos_str}")
            elif lang == "ko":
                lines.append(f"- 과거 채택된 하이라이트 스타일(구성 참고용, 출력은 반드시 100% 한국어): {pos_str}")
            else:
                lines.append(f"- 過往【受喜愛並保留】的精華範例（請優先抓類似節奏與笑點）：{pos_str}")

        # 負例（最多取最近 5 筆）
        if prof.negative_clips:
            neg_str = "；".join(
                f"《{x['title']}》" + (f"({x['summary'][:36]})" if x.get("summary") else "")
                for x in prof.negative_clips[-5:]
            )
            if lang == "en":
                lines.append(f"- Past skipped clip styles (downrank or skip): {neg_str}")
            elif lang == "ja":
                lines.append(f"- 過去に除外された傾向（優先度を下げるか除外）：{neg_str}")
            elif lang == "ko":
                lines.append(f"- 과거 제외된 구간 유형(우선순위 하향 또는 제외): {neg_str}")
            else:
                lines.append(f"- 過往【被剪輯師捨棄／不剪】的片段類型（請降低分數或略過）：{neg_str}")

        if not lines:
            return ""
        if lang == "en":
            return f"[Streamer Long-Term Memory: {prof.name}]\n" + "\n".join(lines) + "\n\n"
        if lang == "ja":
            return f"【配信者「{prof.name}」の長期学習メモ】\n" + "\n".join(lines) + "\n\n"
        if lang == "ko":
            return f"【스트리머 '{prof.name}' 장기 학습 메모리】\n" + "\n".join(lines) + "\n\n"
        return f"【主播「{prof.name}」專屬長期學習記憶（請高度參考）】\n" + "\n".join(lines) + "\n\n"

    def build_multi_streamer_guidance_prompt(
        self,
        streamers: Sequence[str],
        game_tags: Sequence[str] = (),
        ui_language: Optional[str] = None,
    ) -> str:
        """產出支援多人聯動＋遊戲／類型標籤的 AI 指導提示詞（合併所有出演主播的梗詞、筆記與正負例）"""
        lang = self._resolve_prompt_lang(ui_language)
        clean_streamers: List[str] = []
        for s in streamers:
            ss = str(s or "").strip()
            if ss and not _DATE_LIKE_RE.match(ss) and ss not in clean_streamers:
                clean_streamers.append(ss)
        clean_tags: List[str] = []
        for t in game_tags:
            tt = str(t or "").strip()
            if tt and tt not in clean_tags:
                clean_tags.append(tt)

        header_lines: List[str] = []
        if len(clean_streamers) >= 2:
            if lang == "en":
                header_lines.append(
                    f"- Collab stream cast: {', '.join(clean_streamers)}. "
                    "Use context and chat to identify speakers accurately; prioritize funny banter and group reactions."
                )
            elif lang == "ja":
                header_lines.append(
                    f"- コラボ配信出演者：{'、'.join(clean_streamers)}。"
                    "発言者の取り違えに注意し、掛け合い・ツッコミ・集団爆笑シーンを優先してください。"
                )
            elif lang == "ko":
                header_lines.append(
                    f"- 합방 출연진: {', '.join(clean_streamers)}. "
                    "대화 맥락으로 화자를 정확히 구분하고 티키타카·단체 폭소 장면을 우선 선별하세요."
                )
            else:
                header_lines.append(
                    f"- 本場為【多人聯動直播】，出演主播：{'、'.join(clean_streamers)}。"
                    "撰寫精華標題與前因爆點時，請結合對話稱呼與彈幕上下文辨識說話者，避免張冠李戴；多人互動反差、互相吐槽或集體爆笑片段請優先加分。"
                )
        elif len(clean_streamers) == 1:
            if lang == "en":
                header_lines.append(f"- Streamer: {clean_streamers[0]}")
            elif lang == "ja":
                header_lines.append(f"- 出演配信者：{clean_streamers[0]}")
            elif lang == "ko":
                header_lines.append(f"- 출연 스트리머: {clean_streamers[0]}")
            else:
                header_lines.append(f"- 本場出演主播：{clean_streamers[0]}")
        if clean_tags:
            if lang == "en":
                header_lines.append(f"- Game / stream tags: {', '.join(clean_tags)}")
            elif lang == "ja":
                header_lines.append(f"- ゲーム／配信タグ：{'、'.join(clean_tags)}")
            elif lang == "ko":
                header_lines.append(f"- 게임/방송 태그: {', '.join(clean_tags)}")
            else:
                header_lines.append(f"- 本場遊戲／直播類型標籤：{'、'.join(clean_tags)}（請結合該遊戲／類型語境判斷高光與笑點）")

        if len(clean_streamers) == 1 and not clean_tags:
            return self.build_ai_guidance_prompt(clean_streamers[0], ui_language=lang)

        notes_lines: List[str] = []
        all_memes: List[str] = []
        pos_items: List[str] = []
        neg_items: List[str] = []
        durs: List[int] = []

        for s in clean_streamers:
            prof = self.get_profile(s)
            if prof is None:
                continue
            if prof.custom_notes:
                notes_lines.append(f"  * {prof.name}: {prof.custom_notes}" if lang in ("en", "ko") else f"  * {prof.name}：{prof.custom_notes}")
            for m in self.get_top_memes(s, limit=8 if len(clean_streamers) > 1 else 12, min_count=2):
                if m not in all_memes:
                    all_memes.append(m)
            per_pos = 4 if len(clean_streamers) > 1 else 6
            for x in prof.positive_clips[-per_pos:]:
                dur = int(x.get("duration", 0) or 0)
                if dur > 10:
                    durs.append(dur)
                prefix = f"[{prof.name}]" if len(clean_streamers) > 1 else ""
                item_s = f"{prefix}《{x['title']}》" + (f"({x['summary'][:36]})" if x.get("summary") else "")
                if item_s not in pos_items:
                    pos_items.append(item_s)
            per_neg = 3 if len(clean_streamers) > 1 else 5
            for x in prof.negative_clips[-per_neg:]:
                prefix = f"[{prof.name}]" if len(clean_streamers) > 1 else ""
                item_s = f"{prefix}《{x['title']}》" + (f"({x['summary'][:32]})" if x.get("summary") else "")
                if item_s not in neg_items:
                    neg_items.append(item_s)

        body_lines: List[str] = list(header_lines)
        if notes_lines:
            lbl = {"en": "- Editor notes:\n", "ja": "- 編集メモ：\n", "ko": "- 편집자 메모:\n"}.get(lang, "- 剪輯師專屬筆記：\n")
            body_lines.append(lbl + "\n".join(notes_lines))
        if len(durs) >= 3:
            avg_dur = int(round(sum(durs) / len(durs)))
            if lang == "en":
                body_lines.append(f"- Preferred highlight duration: ~{avg_dur}s (include complete setup and ending reaction).")
            elif lang == "ja":
                body_lines.append(f"- 好まれる切り抜きの長さ：約 {avg_dur} 秒前後（前振りとオチを含めること）。")
            elif lang == "ko":
                body_lines.append(f"- 선호 하이라이트 길이: 약 {avg_dur}초 내외(빌드업과 마무리 포함).")
            else:
                body_lines.append(f"- 剪輯師偏好的精華長度約 {avg_dur} 秒上下（請保留完整前因鋪梗與結尾收尾）。")
        if all_memes:
            if lang == "en":
                body_lines.append(f"- High-energy chat memes/keywords: {', '.join(all_memes[:16])}")
            elif lang == "ja":
                body_lines.append(f"- 出演配信者の盛り上がり定番ワード：{'、'.join(all_memes[:16])}")
            elif lang == "ko":
                body_lines.append(f"- 출연진 고화력 채팅 밈/키워드: {', '.join(all_memes[:16])}")
            else:
                body_lines.append(f"- 出演主播高能專屬梗詞／關鍵字（出現時高機率是精華）：{'、'.join(all_memes[:16])}")
        if pos_items:
            if lang == "en":
                body_lines.append(f"- Past liked styles (style reference only; write output 100% in English): {' ; '.join(pos_items[-8:])}")
            elif lang == "ja":
                body_lines.append(f"- 過去に採用された傾向（構成参考用・出力は必ず100%日本語）：{'；'.join(pos_items[-8:])}")
            elif lang == "ko":
                body_lines.append(f"- 과거 채택된 유형(참고용, 출력은 반드시 100% 한국어): {' ; '.join(pos_items[-8:])}")
            else:
                body_lines.append(f"- 過往【受喜愛並保留】的精華範例：{'；'.join(pos_items[-8:])}")
        if neg_items:
            if lang == "en":
                body_lines.append(f"- Past skipped styles: {' ; '.join(neg_items[-6:])}")
            elif lang == "ja":
                body_lines.append(f"- 過去に除外された傾向：{'；'.join(neg_items[-6:])}")
            elif lang == "ko":
                body_lines.append(f"- 과거 제외된 유형: {' ; '.join(neg_items[-6:])}")
            else:
                body_lines.append(f"- 過往【被剪輯師捨棄／不剪】的片段類型：{'；'.join(neg_items[-6:])}")

        if not body_lines:
            return ""
        if lang == "en":
            title_who = ", ".join(clean_streamers) if clean_streamers else "This Stream"
            return f"[Stream Tags & Streamer Memory ({title_who})]\n" + "\n".join(body_lines) + "\n\n"
        if lang == "ja":
            title_who = "、".join(clean_streamers) if clean_streamers else "今回の配信"
            return f"【配信タグ・配信者学習メモ（{title_who}）】\n" + "\n".join(body_lines) + "\n\n"
        if lang == "ko":
            title_who = ", ".join(clean_streamers) if clean_streamers else "이번 방송"
            return f"【방송 태그 및 스트리머 학습 메모리({title_who})】\n" + "\n".join(body_lines) + "\n\n"
        title_who = "、".join(clean_streamers) if clean_streamers else "本場直播"
        return f"【直播標籤與主播專屬記憶（{title_who}，請務必參考）】\n" + "\n".join(body_lines) + "\n\n"
