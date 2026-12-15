use pyo3::prelude::*;
use serde_json::Value;
use std::cmp::Ordering;
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufRead, BufReader};

/// 音訊波形計算允許的最大 bin 數（防止傳入極大值造成 OOM abort）
const MAX_WAVEFORM_BINS: usize = 100_000;

/// 允許的最大時間軸秒數（100 年，足以涵蓋任何實況並徹底避免 bucket * 10 / + 1 溢位）
const MAX_OFFSET_SEC: u64 = 100 * 365 * 86_400;
const MAX_OFFSET_MSEC: u64 = MAX_OFFSET_SEC * 1000;

/// 安全驗證非負且有限的秒數並轉為 u64（過濾 NaN / Infinity / 負數 / 超界值）
fn parse_nonneg_finite_sec(val: f64) -> Option<u64> {
    if !val.is_finite() || val < 0.0 || val > (MAX_OFFSET_SEC as f64) {
        return None;
    }
    Some(val as u64)
}

/// 安全解析 YouTube live_chat.json 的 videoOffsetTimeMsec（同時支援字串型與數值型，過濾負數 / NaN / Infinity / 溢位）
fn parse_offset_msec(val: Option<&Value>) -> Option<u64> {
    let v = val?;
    if let Some(u) = v.as_u64() {
        return if u <= MAX_OFFSET_MSEC { Some(u) } else { None };
    }
    if let Some(i) = v.as_i64() {
        if i < 0 {
            return None;
        }
        let u = i as u64;
        return if u <= MAX_OFFSET_MSEC { Some(u) } else { None };
    }
    if let Some(f) = v.as_f64() {
        if !f.is_finite() || f < 0.0 || f > (MAX_OFFSET_MSEC as f64) {
            return None;
        }
        return Some(f as u64);
    }
    if let Some(s) = v.as_str() {
        let trimmed = s.trim();
        if trimmed.is_empty() {
            return None;
        }
        if let Ok(u) = trimmed.parse::<u64>() {
            return if u <= MAX_OFFSET_MSEC { Some(u) } else { None };
        }
        if let Ok(f) = trimmed.parse::<f64>() {
            if !f.is_finite() || f < 0.0 || f > (MAX_OFFSET_MSEC as f64) {
                return None;
            }
            return Some(f as u64);
        }
    }
    None
}

/// 判斷字元是否為常見 Unicode 表情符號或 YouTube 貼圖佔位符（□）
fn is_emoji_char(c: char) -> bool {
    c == '\u{25A1}'
        || ('\u{1F300}'..='\u{1FAFF}').contains(&c)
        || ('\u{2600}'..='\u{27BF}').contains(&c)
}

/// 從 YouTube liveChat renderer 的 message.runs 抽出純文字內容與貼圖／表情數量
fn extract_message_info(renderer: &Value) -> (Option<String>, usize) {
    let runs = match renderer
        .get("message")
        .and_then(|m| m.get("runs"))
        .and_then(|r| r.as_array())
    {
        Some(arr) => arr,
        None => return (None, 0),
    };
    let mut text = String::new();
    let mut emoji_count: usize = 0;

    for run in runs {
        if let Some(t) = run.get("text").and_then(|v| v.as_str()) {
            emoji_count += t.chars().filter(|&c| is_emoji_char(c)).count();
            text.push_str(t);
        } else if let Some(emoji_obj) = run.get("emoji") {
            emoji_count += 1;
            if let Some(shortcut) = emoji_obj
                .get("shortcuts")
                .and_then(|s| s.as_array())
                .and_then(|arr| arr.first())
                .and_then(|v| v.as_str())
            {
                text.push_str(shortcut);
            } else {
                text.push_str("[貼圖]");
            }
        }
    }
    let trimmed = text.trim();
    if trimmed.is_empty() {
        (None, emoji_count)
    } else {
        (Some(trimmed.to_string()), emoji_count)
    }
}

/// 從 YouTube liveChat renderer 的 message.runs 抽出純文字內容（相容舊函式）
fn extract_message_text(renderer: &Value) -> Option<String> {
    extract_message_info(renderer).0
}

/// 檢查名稱是否為常見聊天室機器人帳號
fn is_bot_name(raw: &str) -> bool {
    let name = raw.trim().trim_start_matches('@').to_lowercase();
    matches!(
        name.as_str(),
        "nightbot"
            | "streamelements"
            | "streamlabs"
            | "moobot"
            | "fossabot"
            | "wizebot"
            | "cloudbot"
            | "soundalerts"
    )
}

/// 檢查 YouTube renderer 留言者是否為常見聊天室機器人帳號
fn is_bot_author(renderer: &Value) -> bool {
    match renderer
        .get("authorName")
        .and_then(|v| v.get("simpleText"))
        .and_then(|v| v.as_str())
    {
        Some(s) => is_bot_name(s),
        None => false,
    }
}

/// 移除留言中的網址，避免連結參數（如 ?list=...）被誤判為爆點
fn strip_urls(msg: &str) -> String {
    msg.split_whitespace()
        .filter(|tok| {
            let low = tok.to_lowercase();
            !low.starts_with("http://")
                && !low.starts_with("https://")
                && !low.starts_with("www.")
        })
        .collect::<Vec<_>>()
        .join(" ")
}

/// 計算單則留言的反應權重（過濾網址、刷貼圖給高分、不濫給純符號高分；打招呼與降落交由 AI 判斷）
fn calc_message_weight(msg: &str, emoji_count: usize) -> f64 {
    let cleaned = strip_urls(msg);
    let trimmed_clean = cleaned.trim();
    if trimmed_clean.is_empty() && emoji_count == 0 {
        return 0.0;
    }

    let lower = trimmed_clean.to_lowercase();

    // 刷貼圖／表情符號給高分（多張連刷給予最高反應權重）
    let custom_emote_count = trimmed_clean.matches(":").count() / 2;
    let effective_emotes = emoji_count.max(custom_emote_count);
    if effective_emotes >= 2 {
        return 3.2;
    }

    let hype_keywords = [
        "笑死", "救命", "哭啊", "好耶", "太神", "傻眼", "破防", "真假", "可愛", "好可愛",
        "大爆笑", "崩潰", "超好笑", "吐槽", "反轉", "神操作", "😂", "🤣", "👏", "🔥",
    ];

    for kw in hype_keywords {
        if lower.contains(kw) {
            return 2.5;
        }
    }

    // 單張貼圖／表情符號也給予明顯加分
    if effective_emotes == 1 {
        return 2.0;
    }

    // 僅對連續多個驚呼問號（如 "??"、"???"、"？？"、"？！"）給予中度加分；單純符號不給高分
    let non_space_len = trimmed_clean.chars().filter(|c| !c.is_whitespace()).count();
    let punct_count = trimmed_clean.chars().filter(|c| matches!(c, '?' | '？' | '!' | '！')).count();
    let all_punct = trimmed_clean
        .chars()
        .all(|c| matches!(c, '?' | '？' | '!' | '！' | ' '));
    if punct_count >= 2 {
        return 1.7;
    }
    if non_space_len >= 2 && trimmed_clean.chars().any(|c| c == '?' || c == '？') && all_punct {
        return 1.6;
    }

    0.8
}

/// 還原 B 站 XML 彈幕中的常見跳脫字元
fn unescape_xml(s: &str) -> String {
    s.replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&quot;", "\"")
        .replace("&apos;", "'")
}

/// 解析 B 站彈幕 XML（<d p="秒數,類型,字號,顏色,...">彈幕文字</d>）
fn parse_bilibili_xml(
    file_path: &str,
    score_map: &mut HashMap<u64, (f64, Vec<String>)>,
) -> PyResult<()> {
    let content = std::fs::read_to_string(file_path)
        .map_err(|e| PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟 XML 彈幕檔: {}", e)))?;

    let mut pos = 0usize;
    let bytes = content.as_bytes();
    while pos < bytes.len() {
        let start_rel = match content[pos..].find("<d ") {
            Some(i) => i,
            None => break,
        };
        let tag_start = pos + start_rel;
        let tag_end_rel = match content[tag_start..].find('>') {
            Some(i) => i,
            None => break,
        };
        let tag_end = tag_start + tag_end_rel;
        let close_rel = match content[tag_end + 1..].find("</d>") {
            Some(i) => i,
            None => break,
        };
        let close_start = tag_end + 1 + close_rel;
        pos = close_start + 4;

        let attrs = &content[tag_start..tag_end];
        let p_val = if let Some(pi) = attrs.find("p=\"") {
            let s = &attrs[pi + 3..];
            s.find('"').map(|e| &s[..e])
        } else if let Some(pi) = attrs.find("p='") {
            let s = &attrs[pi + 3..];
            s.find('\'').map(|e| &s[..e])
        } else {
            None
        };

        let offset_sec = match p_val
            .and_then(|p| p.split(',').next())
            .and_then(|s| s.trim().parse::<f64>().ok())
            .and_then(parse_nonneg_finite_sec)
        {
            Some(sec) => sec,
            None => continue,
        };

        let raw_msg = content[tag_end + 1..close_start].trim();
        if raw_msg.is_empty() {
            continue;
        }
        let msg = unescape_xml(raw_msg);
        let emoji_count = msg.chars().filter(|&c| is_emoji_char(c)).count();
        let weight = calc_message_weight(&msg, emoji_count);
        if weight <= 0.0 {
            continue;
        }

        let bucket = offset_sec / 10;
        let entry = score_map.entry(bucket).or_insert_with(|| (0.0, Vec::new()));
        entry.0 += weight;
        if entry.1.len() < 10 {
            entry.1.push(msg);
        }
    }
    Ok(())
}

/// 升級版：動態局部基線 + 貼圖／反應詞加權 + Top-K 峰值截斷（支援 YouTube JSON / B 站 XML / 圖奇 JSONL）
/// 回傳格式：Vec<(秒數, 換算後的整數加權分數, 前10則彈幕抽樣)>
#[pyfunction]
fn analyze_yt_chat_dynamic(
    file_path: &str,
    multiplier: f64,
    top_k: usize,
) -> PyResult<Vec<(u64, usize, Vec<String>)>> {
    if !multiplier.is_finite() || multiplier < 0.0 {
        return Err(PyErr::new::<pyo3::exceptions::PyValueError, _>(
            "multiplier 必須為非負的有限數字",
        ));
    }
    let mut score_map: HashMap<u64, (f64, Vec<String>)> = HashMap::new();

    if file_path.to_lowercase().ends_with(".xml") {
        parse_bilibili_xml(file_path, &mut score_map)?;
    } else {
        let file = File::open(file_path)
            .map_err(|e| PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟檔案: {}", e)))?;
        let reader = BufReader::new(file);

        for line in reader.lines() {
            let line_str = match line {
                Ok(s) => s,
                Err(_) => continue,
            };

            let v: Value = match serde_json::from_str(&line_str) {
                Ok(val) => val,
                Err(_) => continue,
            };

            // 格式 1：YouTube live_chat.json
            if let Some(replay) = v.get("replayChatItemAction") {
                let offset_msec: u64 = parse_offset_msec(replay.get("videoOffsetTimeMsec")).unwrap_or(0);
                if offset_msec == 0 {
                    continue;
                }
                let actions = match replay.get("actions").and_then(|a| a.as_array()) {
                    Some(arr) => arr,
                    None => continue,
                };

                let mut is_valid_chat = false;
                let mut msg_text: Option<String> = None;
                let mut emoji_count: usize = 0;

                for action in actions {
                    let item = &action["addChatItemAction"]["item"];
                    if let Some(renderer) = item.get("liveChatTextMessageRenderer") {
                        if !is_bot_author(renderer) {
                            is_valid_chat = true;
                            let (txt, ec) = extract_message_info(renderer);
                            msg_text = txt;
                            emoji_count = ec;
                        }
                        break;
                    } else if let Some(renderer) = item.get("liveChatPaidMessageRenderer") {
                        if !is_bot_author(renderer) {
                            is_valid_chat = true;
                            let (txt, ec) = extract_message_info(renderer);
                            msg_text = txt;
                            emoji_count = ec;
                        }
                        break;
                    }
                }

                if is_valid_chat {
                    let offset_sec = offset_msec / 1000;
                    let bucket = offset_sec / 10;
                    let weight = match msg_text.as_deref() {
                        Some(t) => calc_message_weight(t, emoji_count),
                        None => if emoji_count >= 2 { 2.6 } else if emoji_count == 1 { 1.8 } else { 0.8 },
                    };
                    if !weight.is_finite() || weight <= 0.0 {
                        continue;
                    }
                    let entry = score_map.entry(bucket).or_insert_with(|| (0.0, Vec::new()));
                    entry.0 += weight;
                    if entry.1.len() < 10 {
                        if let Some(t) = msg_text {
                            entry.1.push(t);
                        }
                    }
                }
                continue;
            }

            // 格式 2：圖奇 / 通用 JSONL（offset_sec 或 time_in_seconds + message）
            let offset_sec = match v
                .get("offset_sec")
                .or_else(|| v.get("time_in_seconds"))
                .and_then(|x| x.as_f64())
                .and_then(parse_nonneg_finite_sec)
            {
                Some(sec) => sec,
                None => continue,
            };
            if let Some(author) = v.get("author").and_then(|a| a.as_str()) {
                if is_bot_name(author) {
                    continue;
                }
            }
            let msg_str = match v.get("message").and_then(|m| m.as_str()) {
                Some(s) if !s.trim().is_empty() => s.trim().to_string(),
                _ => continue,
            };
            let emote_extra = v
                .get("emote_count")
                .and_then(|e| e.as_u64())
                .map(|e| usize::try_from(e).unwrap_or(usize::MAX))
                .unwrap_or(0);
            let emoji_count = emote_extra.saturating_add(msg_str.chars().filter(|&c| is_emoji_char(c)).count());
            let weight = calc_message_weight(&msg_str, emoji_count);
            if !weight.is_finite() || weight <= 0.0 {
                continue;
            }
            let bucket = offset_sec / 10;
            let entry = score_map.entry(bucket).or_insert_with(|| (0.0, Vec::new()));
            entry.0 += weight;
            if entry.1.len() < 10 {
                entry.1.push(msg_str);
            }
        }
    }

    Ok(score_dynamic_buckets(&score_map, multiplier, top_k))
}

/// 動態局部基線計分核心（純 Rust，供 PyO3 與單元測試共用）
fn score_dynamic_buckets(
    score_map: &HashMap<u64, (f64, Vec<String>)>,
    multiplier: f64,
    top_k: usize,
) -> Vec<(u64, usize, Vec<String>)> {
    if score_map.is_empty() || !multiplier.is_finite() || multiplier < 0.0 {
        return Vec::new();
    }

    // 計算整場平均熱度作為冷清時段的保護底線
    let total_score: f64 = score_map
        .values()
        .map(|(s, _)| if s.is_finite() && *s > 0.0 { *s } else { 0.0 })
        .sum();
    let global_avg = total_score / (score_map.len() as f64);

    // 依每 1 小時（360 個 10 秒桶）分組計算局部平均熱度，避免長台後半場同接下降被淹沒
    let mut seg_stats: HashMap<u64, (f64, usize)> = HashMap::new();
    for (&bucket, (score, _)) in score_map {
        let safe_score = if score.is_finite() && *score > 0.0 { *score } else { 0.0 };
        let seg = bucket / 360;
        let entry = seg_stats.entry(seg).or_insert((0.0, 0));
        entry.0 += safe_score;
        entry.1 += 1;
    }

    let min_baseline = (global_avg * 0.35).max(0.5);

    // 篩選超過「該時段局部基線 × 倍數」的區間，並以「局部突波倍率 × 100」作為跨時段公平分數
    let mut candidates: Vec<(u64, f64, Vec<String>)> = score_map
        .iter()
        .filter_map(|(&bucket, (score, samples))| {
            if !score.is_finite() || *score <= 0.0 {
                return None;
            }
            let seg = bucket / 360;
            let (seg_sum, seg_cnt) = seg_stats.get(&seg).copied().unwrap_or((total_score, 1));
            let seg_avg = seg_sum / (seg_cnt.max(1) as f64);
            let eff_baseline = seg_avg.max(min_baseline);
            let mut neighbor_sum = 0.0;
            for neighbor in [bucket.checked_sub(1), bucket.checked_add(1)].into_iter().flatten() {
                if let Some((neighbor_score, _)) = score_map.get(&neighbor) {
                    if neighbor_score.is_finite() && *neighbor_score > 0.0 {
                        neighbor_sum += *neighbor_score;
                    }
                }
            }
            let local_avg = neighbor_sum / 2.0;
            let local_ratio = *score / local_avg.max(1.0);
            if *score >= eff_baseline * multiplier || local_ratio >= multiplier.max(2.0) {
                let ratio_score = (local_ratio.max(*score / eff_baseline)) * 100.0;
                if ratio_score.is_finite() {
                    Some((bucket, ratio_score, samples.clone()))
                } else {
                    None
                }
            } else {
                None
            }
        })
        .collect();

    candidates.sort_by(|a, b| b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal));
    if top_k > 0 && candidates.len() > top_k {
        candidates.truncate(top_k);
    }

    // 轉回按時間順序排列
    let max_score_f = (usize::MAX as f64).min(1e15);
    let mut result: Vec<(u64, usize, Vec<String>)> = candidates
        .into_iter()
        .map(|(bucket, ratio_score, samples)| {
            let safe_int = if ratio_score.is_finite() && ratio_score > 0.0 {
                ratio_score.min(max_score_f).round() as usize
            } else {
                0
            };
            (bucket.saturating_mul(10), safe_int, samples)
        })
        .collect();

    result.sort_by_key(|k| k.0);
    result
}

/// 舊版固定門檻介面（保留相容性）
#[pyfunction]
fn analyze_yt_chat_file(
    file_path: &str,
    threshold: usize,
) -> PyResult<Vec<(u64, usize, Vec<String>)>> {
    let file = File::open(file_path)
        .map_err(|e| PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟檔案: {}", e)))?;

    let reader = BufReader::new(file);
    let mut density_map: HashMap<u64, (usize, Vec<String>)> = HashMap::new();

    for line in reader.lines() {
        let line_str = match line {
            Ok(s) => s,
            Err(_) => continue,
        };

        let v: Value = match serde_json::from_str(&line_str) {
            Ok(val) => val,
            Err(_) => continue,
        };

        let offset_msec: u64 = parse_offset_msec(
            v.get("replayChatItemAction")
                .and_then(|r| r.get("videoOffsetTimeMsec")),
        )
        .unwrap_or(0);

        if offset_msec == 0 {
            continue;
        }

        let actions = match v["replayChatItemAction"]["actions"].as_array() {
            Some(arr) => arr,
            None => continue,
        };

        let mut is_valid_chat = false;
        let mut msg_text: Option<String> = None;

        for action in actions {
            let item = &action["addChatItemAction"]["item"];
            if let Some(renderer) = item.get("liveChatTextMessageRenderer") {
                is_valid_chat = true;
                msg_text = extract_message_text(renderer);
                break;
            } else if let Some(renderer) = item.get("liveChatPaidMessageRenderer") {
                is_valid_chat = true;
                msg_text = extract_message_text(renderer);
                break;
            }
        }

        if is_valid_chat {
            let offset_sec = offset_msec / 1000;
            let bucket = offset_sec / 10;
            let entry = density_map.entry(bucket).or_insert_with(|| (0, Vec::new()));
            entry.0 += 1;
            if entry.1.len() < 10 {
                if let Some(t) = msg_text {
                    entry.1.push(t);
                }
            }
        }
    }

    let mut hotspots: Vec<(u64, usize, Vec<String>)> = density_map
        .into_iter()
        .filter(|(_, (count, _))| *count >= threshold)
        .map(|(bucket, (count, samples))| (bucket.saturating_mul(10), count, samples))
        .collect();

    hotspots.sort_by_key(|k| k.0);
    Ok(hotspots)
}

/// 解析單則 YouTube renderer 的作者名稱
fn extract_author_name(renderer: &Value) -> String {
    renderer
        .get("authorName")
        .and_then(|v| v.get("simpleText"))
        .and_then(|v| v.as_str())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "觀眾".to_string())
}

/// 擷取前 N 個 Unicode 字元（避免切斷多位元組中文字）
fn truncate_chars(s: &str, max_chars: usize) -> String {
    if s.chars().count() <= max_chars {
        s.to_string()
    } else {
        s.chars().take(max_chars).collect()
    }
}

/// 剝除字幕中的 HTML / VTT 標籤（例如 <c>, <i>, <00:01:02.000>）
fn strip_subtitle_tags(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut in_tag = false;
    for ch in input.chars() {
        match ch {
            '<' => in_tag = true,
            '>' => in_tag = false,
            _ if !in_tag => out.push(ch),
            _ => {}
        }
    }
    unescape_xml(&out)
        .replace("&nbsp;", " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

/// 解析 VTT/SRT 時間戳（如 01:02:03.456 或 02:03,456）為秒數
fn parse_ts_token(tok: &str) -> Option<f64> {
    let clean = tok.trim().replace(',', ".");
    let parts: Vec<&str> = clean.split(':').collect();
    let sec = match parts.len() {
        3 => {
            let h = parts[0].parse::<f64>().ok()?;
            let m = parts[1].parse::<f64>().ok()?;
            let s = parts[2].parse::<f64>().ok()?;
            if !h.is_finite() || !m.is_finite() || !s.is_finite() || h < 0.0 || m < 0.0 || s < 0.0 {
                return None;
            }
            h * 3600.0 + m * 60.0 + s
        }
        2 => {
            let m = parts[0].parse::<f64>().ok()?;
            let s = parts[1].parse::<f64>().ok()?;
            if !m.is_finite() || !s.is_finite() || m < 0.0 || s < 0.0 {
                return None;
            }
            m * 60.0 + s
        }
        _ => return None,
    };
    if sec.is_finite() && sec >= 0.0 {
        Some(sec)
    } else {
        None
    }
}

/// 原生高速解析彈幕檔（YouTube .live_chat.json / Twitch JSONL / B 站 .xml）
/// 回傳 Vec<(time_sec, author, text)>，大幅加速關鍵字 FTS5 首次建索引速度
#[pyfunction]
fn parse_chat_entries(file_path: &str) -> PyResult<Vec<(f64, String, String)>> {
    let mut out: Vec<(f64, String, String)> = Vec::new();

    if file_path.to_lowercase().ends_with(".xml") {
        let content = std::fs::read_to_string(file_path).map_err(|e| {
            PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟 XML 彈幕檔: {}", e))
        })?;
        let mut pos = 0usize;
        let bytes = content.as_bytes();
        while pos < bytes.len() {
            let start_rel = match content[pos..].find("<d ") {
                Some(i) => i,
                None => break,
            };
            let tag_start = pos + start_rel;
            let tag_end_rel = match content[tag_start..].find('>') {
                Some(i) => i,
                None => break,
            };
            let tag_end = tag_start + tag_end_rel;
            let close_rel = match content[tag_end + 1..].find("</d>") {
                Some(i) => i,
                None => break,
            };
            let close_start = tag_end + 1 + close_rel;
            pos = close_start + 4;

            let attrs = &content[tag_start..tag_end];
            let p_val = if let Some(pi) = attrs.find("p=\"") {
                let s = &attrs[pi + 3..];
                s.find('"').map(|e| &s[..e])
            } else if let Some(pi) = attrs.find("p='") {
                let s = &attrs[pi + 3..];
                s.find('\'').map(|e| &s[..e])
            } else {
                None
            };
            let sec = match p_val
                .and_then(|p| p.split(',').next())
                .and_then(|s| s.trim().parse::<f64>().ok())
            {
                Some(v) if v.is_finite() && v >= 0.0 && v <= (MAX_OFFSET_SEC as f64) => v,
                _ => continue,
            };
            let raw_msg = content[tag_end + 1..close_start].trim();
            if raw_msg.is_empty() {
                continue;
            }
            let msg = truncate_chars(&unescape_xml(raw_msg), 300);
            out.push((sec, "B站觀眾".to_string(), msg));
        }
        return Ok(out);
    }

    let file = File::open(file_path)
        .map_err(|e| PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟彈幕檔: {}", e)))?;
    let reader = BufReader::with_capacity(256 * 1024, file);

    for line in reader.lines() {
        let line_str = match line {
            Ok(s) if !s.trim().is_empty() => s,
            _ => continue,
        };
        let v: Value = match serde_json::from_str(&line_str) {
            Ok(val) => val,
            Err(_) => continue,
        };

        // 格式 1：YouTube live_chat.json
        if let Some(replay) = v.get("replayChatItemAction") {
            let offset_ms = match parse_offset_msec(replay.get("videoOffsetTimeMsec")) {
                Some(ms) => ms as f64,
                None => continue,
            };
            let sec = offset_ms / 1000.0;
            let actions = match replay.get("actions").and_then(|a| a.as_array()) {
                Some(arr) => arr,
                None => continue,
            };
            for action in actions {
                let item = match action.get("addChatItemAction").and_then(|a| a.get("item")) {
                    Some(i) => i,
                    None => continue,
                };
                let renderer = item
                    .get("liveChatTextMessageRenderer")
                    .or_else(|| item.get("liveChatPaidMessageRenderer"))
                    .or_else(|| item.get("liveChatMembershipItemRenderer"));
                if let Some(r) = renderer {
                    if let Some(txt) = extract_message_text(r) {
                        let author = truncate_chars(&extract_author_name(r), 40);
                        out.push((sec, author, truncate_chars(&txt, 300)));
                        break;
                    }
                }
            }
            continue;
        }

        // 格式 2：Twitch / 通用 JSONL
        let sec_opt = v
            .get("offset_sec")
            .or_else(|| v.get("time_in_seconds"))
            .and_then(|x| x.as_f64());
        if let Some(sec) = sec_opt {
            if !sec.is_finite() || sec < 0.0 || sec > (MAX_OFFSET_SEC as f64) {
                continue;
            }
            let txt = v
                .get("message")
                .or_else(|| v.get("text"))
                .and_then(|m| m.as_str())
                .map(|s| s.trim())
                .unwrap_or("");
            if txt.is_empty() {
                continue;
            }
            let author_raw = v
                .get("author")
                .and_then(|a| {
                    a.as_str()
                        .or_else(|| a.get("name").and_then(|n| n.as_str()))
                })
                .unwrap_or("觀眾");
            out.push((sec, truncate_chars(author_raw.trim(), 40), truncate_chars(txt, 300)));
        }
    }

    Ok(out)
}

/// 原生高速解析 VTT / SRT 字幕檔（移除標籤、合併多行、過濾相鄰重複字幕）
#[pyfunction]
fn parse_subtitle_entries_rs(file_path: &str) -> PyResult<Vec<(f64, String)>> {
    let content = std::fs::read_to_string(file_path)
        .map_err(|e| PyErr::new::<pyo3::exceptions::PyIOError, _>(format!("無法開啟字幕檔: {}", e)))?;

    let mut out: Vec<(f64, String)> = Vec::new();
    let mut cur_start: Option<f64> = None;
    let mut buf: Vec<String> = Vec::new();
    let mut last_txt = String::new();

    let flush = |start_opt: &mut Option<f64>,
                 buf_vec: &mut Vec<String>,
                 last: &mut String,
                 res: &mut Vec<(f64, String)>| {
        if let Some(sec) = start_opt.take() {
            if !buf_vec.is_empty() {
                let joined = strip_subtitle_tags(&buf_vec.join(" "));
                if !joined.is_empty() && joined != *last {
                    *last = joined.clone();
                    res.push((sec, truncate_chars(&joined, 300)));
                }
            }
        }
        buf_vec.clear();
    };

    for raw_line in content.lines() {
        let line = raw_line.trim().trim_start_matches('\u{feff}');
        if line.is_empty() {
            flush(&mut cur_start, &mut buf, &mut last_txt, &mut out);
            continue;
        }
        if line.contains("-->") {
            flush(&mut cur_start, &mut buf, &mut last_txt, &mut out);
            if let Some(left) = line.split("-->").next() {
                if let Some(sec) = parse_ts_token(left) {
                    cur_start = Some(sec);
                }
            }
            continue;
        }
        if cur_start.is_none() {
            continue;
        }
        if line.starts_with("WEBVTT") || line.starts_with("NOTE") || line.starts_with("STYLE") {
            continue;
        }
        buf.push(line.to_string());
    }
    flush(&mut cur_start, &mut buf, &mut last_txt, &mut out);
    Ok(out)
}

/// 純 Rust 波形計算核心（含 bins 上限與溢位防護，供 PyO3 與單元測試共用）
fn compute_pcm_waveform_peaks_impl(
    pcm_bytes: &[u8],
    bins: usize,
    use_rms: bool,
) -> Result<Vec<f64>, String> {
    if bins > MAX_WAVEFORM_BINS {
        return Err(format!(
            "bins 超出允許上限（最大 {}，收到 {}）",
            MAX_WAVEFORM_BINS, bins
        ));
    }
    if bins == 0 || pcm_bytes.len() < 2 {
        return Ok(Vec::new());
    }
    let total_samples = pcm_bytes.len() / 2;
    if total_samples == 0 {
        return Ok(Vec::new());
    }

    let step = (total_samples / bins).max(1);
    let cap = bins.min(total_samples);
    let mut vals: Vec<f64> = Vec::with_capacity(cap);
    let mut max_val: f64 = 1.0;

    let mut idx = 0usize;
    while idx < total_samples && vals.len() < bins {
        let end = idx.saturating_add(step).min(total_samples);
        let slice = &pcm_bytes[idx * 2..end * 2];
        let v = if use_rms {
            let mut sum_sq: f64 = 0.0;
            let mut cnt: f64 = 0.0;
            for chunk in slice.chunks_exact(2) {
                let s = i16::from_le_bytes([chunk[0], chunk[1]]) as f64;
                sum_sq += s * s;
                cnt += 1.0;
            }
            if cnt > 0.0 && sum_sq.is_finite() {
                (sum_sq / cnt).sqrt()
            } else {
                0.0
            }
        } else {
            let mut peak: i32 = 0;
            for chunk in slice.chunks_exact(2) {
                let s = (i16::from_le_bytes([chunk[0], chunk[1]]) as i32).abs();
                if s > peak {
                    peak = s;
                }
            }
            peak as f64
        };
        let safe_v = if v.is_finite() && v >= 0.0 { v } else { 0.0 };
        if safe_v > max_val {
            max_val = safe_v;
        }
        vals.push(safe_v);
        idx = end;
    }

    let denom = if max_val.is_finite() && max_val > 0.0 {
        max_val
    } else {
        1.0
    };
    for v in &mut vals {
        let norm = *v / denom;
        *v = if norm.is_finite() {
            norm.clamp(0.0, 1.0)
        } else {
            0.0
        };
    }
    Ok(vals)
}

/// 零拷貝高速計算 16-bit little-endian signed PCM 音訊波形（支援峰值或 RMS，正規化 0.0~1.0）
#[pyfunction]
#[pyo3(signature = (pcm_bytes, bins=360, use_rms=false))]
fn compute_pcm_waveform_peaks(pcm_bytes: &[u8], bins: usize, use_rms: bool) -> PyResult<Vec<f64>> {
    compute_pcm_waveform_peaks_impl(pcm_bytes, bins, use_rms)
        .map_err(|msg| PyErr::new::<pyo3::exceptions::PyValueError, _>(msg))
}

/// 註冊 Python 模組（PyO3 0.21+ Bound 寫法）
#[pymodule]
fn rust_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(analyze_yt_chat_dynamic, m)?)?;
    m.add_function(wrap_pyfunction!(analyze_yt_chat_file, m)?)?;
    m.add_function(wrap_pyfunction!(parse_chat_entries, m)?)?;
    m.add_function(wrap_pyfunction!(parse_subtitle_entries_rs, m)?)?;
    m.add_function(wrap_pyfunction!(compute_pcm_waveform_peaks, m)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn test_waveform_bins_oom_guard() {
        let pcm = [0u8; 16];
        assert!(compute_pcm_waveform_peaks_impl(&pcm, MAX_WAVEFORM_BINS + 1, false).is_err());
        assert!(compute_pcm_waveform_peaks_impl(&pcm, usize::MAX, true).is_err());
        let ok = compute_pcm_waveform_peaks_impl(&pcm, 4, false).unwrap();
        assert_eq!(ok.len(), 4);
        assert!(ok.iter().all(|v| v.is_finite() && *v >= 0.0 && *v <= 1.0));
    }

    #[test]
    fn test_parse_offset_msec_numeric_and_string() {
        assert_eq!(parse_offset_msec(Some(&json!("12000"))), Some(12000));
        assert_eq!(parse_offset_msec(Some(&json!(12000))), Some(12000));
        assert_eq!(parse_offset_msec(Some(&json!(12000.5))), Some(12000));
        assert_eq!(parse_offset_msec(Some(&json!(-500))), None);
        assert_eq!(parse_offset_msec(Some(&json!("NaN"))), None);
        assert_eq!(parse_offset_msec(Some(&json!("inf"))), None);
        assert_eq!(parse_offset_msec(Some(&json!(u64::MAX))), None);
    }

    #[test]
    fn test_nonneg_finite_sec_rejects_nan_inf() {
        assert_eq!(parse_nonneg_finite_sec(f64::NAN), None);
        assert_eq!(parse_nonneg_finite_sec(f64::INFINITY), None);
        assert_eq!(parse_nonneg_finite_sec(f64::NEG_INFINITY), None);
        assert_eq!(parse_nonneg_finite_sec(-1.0), None);
        assert_eq!(parse_nonneg_finite_sec(42.9), Some(42));
    }

    #[test]
    fn test_score_dynamic_buckets_overflow_and_nan_safe() {
        let mut map: HashMap<u64, (f64, Vec<String>)> = HashMap::new();
        map.insert(u64::MAX, (50.0, vec!["peak".to_string()]));
        map.insert(10, (f64::NAN, vec!["nan".to_string()]));
        map.insert(11, (f64::INFINITY, vec!["inf".to_string()]));
        let res = score_dynamic_buckets(&map, 1.0, 10);
        assert_eq!(res.len(), 1);
        assert_eq!(res[0].0, u64::MAX);
        assert!(score_dynamic_buckets(&map, f64::NAN, 10).is_empty());
        assert!(score_dynamic_buckets(&map, f64::INFINITY, 10).is_empty());
        assert!(score_dynamic_buckets(&map, -1.0, 10).is_empty());
    }

    #[test]
    fn test_parse_ts_token_rejects_nan_inf() {
        assert_eq!(parse_ts_token("00:01:02.500"), Some(62.5));
        assert_eq!(parse_ts_token("NaN:00"), None);
        assert_eq!(parse_ts_token("inf:00"), None);
        assert_eq!(parse_ts_token("-1:00"), None);
    }
}
