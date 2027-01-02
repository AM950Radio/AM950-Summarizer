import json
import os
import re
import smtplib
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
from google import genai

# Optional Google Sheets integration
try:
    import gspread
    from google.oauth2.service_account import Credentials
    HAS_GSPREAD = True
except ImportError:
    HAS_GSPREAD = False

# ==========================================
# CONFIGURATION
# ==========================================
TZ = ZoneInfo("America/Chicago")
STATION_NAME = "AM950"
GEMINI_MODEL = "gemini-3.5-flash-lite"

STREAM_URL = os.environ.get("AM950_STREAM_URL", "https://ice25.securenetsystems.net/KTNF")

SHOW_CONFIG = {
    "gaily": {
        "name": "The Gaily Show",
        "air_hour": 14,   # 2:05 PM CT
        "air_minute": 5,
        "duration_mins": 55,
        "keywords": ["Gaily"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/gaily/feed/",
            "https://www.am950radio.com/category/gaily/feed/",
            "https://www.am950radio.com/category/the-gaily-show/feed/",
        ],
    },
    "mcneil": {
        "name": "The Matt McNeil Show",
        "air_hour": 15,   # 3:05 PM CT
        "air_minute": 5,
        "duration_mins": 115,
        "keywords": ["McNeil", "Matt McNeil"],
        "urls": [
            "https://www.am950radio.com/category/the-matt-mcneil-show/feed/",
            "https://www.am950radio.com/category/podcasts/mcneil/feed/",
            "https://www.am950radio.com/category/matt-mcneil/feed/",
            "https://www.am950radio.com/category/mcneil/feed/",
        ],
    },
    "nativeroots": {
        "name": "Native Roots Radio",
        "air_hour": 17,   # 5:05 PM CT
        "air_minute": 5,
        "duration_mins": 55,
        "keywords": ["Native Roots", "Robert Pilot"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/im-awake/feed/",
            "https://www.am950radio.com/category/im-awake/feed/",
            "https://www.am950radio.com/category/native-roots-radio/feed/",
        ],
    },
    "workersfirst": {
        "name": "Workers First with Jacob Morrison",
        "air_hour": 18,   # 6:05 PM CT (AM950 playback)
        "air_minute": 5,
        "duration_mins": 55,
        "keywords": ["Workers First", "Jacob Morrison"],
        "urls": [
            "https://feeds.soundcloud.com/users/soundcloud:users:373235669/sounds.rss",
            "https://www.am950radio.com/category/podcasts/wf/feed/",
            "https://www.am950radio.com/category/workers-first/feed/",
        ],
    },
    "ghostbox": {
        "name": "Ghostbox Radio with Greg Bakun",
        "air_hour": 22,   # 10:05 PM CT
        "air_minute": 5,
        "duration_mins": 56,
        "keywords": ["Ghostbox", "Ghost Box", "Greg Bakun", "Bakun"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/ghost/feed/",
            "https://www.am950radio.com/category/ghost/feed/",
            "https://www.am950radio.com/category/ghostbox-radio/feed/",
        ],
    },
}

HISTORY_PATH = Path("episode_history.json")
CAPTURED_LOG_PATH = Path("live_captured_log.json")
FCC_DRAFTS_DIR = Path("public_file_drafts")
REPEAT_KEYWORDS = ("replay", "best of", "encore", "rerun", "classic episode")
LATE_START_THRESHOLD_MINS = 30

# ==========================================
# FILE & LOG HELPERS
# ==========================================
def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return default
    return default


def save_json(path: Path, data):
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


# ==========================================
# GOOGLE SHEETS HELPER
# ==========================================
def get_sheets_client():
    creds_raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    sheet_id = os.environ.get("GOOGLE_SHEET_ID", "").strip()
    if not (HAS_GSPREAD and creds_raw and sheet_id):
        return None
    try:
        creds_dict = json.loads(creds_raw)
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
        gc = gspread.authorize(creds)
        return gc.open_by_key(sheet_id)
    except Exception as e:
        print(f"Warning: Google Sheets connection skipped ({e})")
        return None


def append_rows_safe(spreadsheet, tab_name: str, rows: list):
    if not spreadsheet or not rows:
        return
    try:
        ws = spreadsheet.worksheet(tab_name)
        ws.append_rows(rows, value_input_option="USER_ENTERED")
    except Exception as e:
        print(f"Warning: Could not append to tab '{tab_name}': {e}")


# ==========================================
# EMAIL HELPER
# ==========================================
def send_email(subject: str, body: str):
    sender = os.environ.get("EMAIL_SENDER")
    password = os.environ.get("EMAIL_PASSWORD")
    recipient = os.environ.get("EMAIL_RECIPIENT")
    if not (sender and password and recipient):
        print("Email secrets missing; printing summary to log instead.")
        print(f"SUBJECT: {subject}\n\n{body}")
        return

    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg)
    print(f"Email sent: {subject}")


# ==========================================
# AUDIO SPLITTING & GEMINI ANALYSIS
# ==========================================
def split_audio_into_chunks(audio_path: Path, chunk_mins: int = 60) -> list[Path]:
    """Splits a long MP3 into ~1-hour chunks without re-encoding."""
    out_pattern = str(audio_path.with_suffix("")) + "_part%02d.mp3"
    cmd = [
        "ffmpeg", "-y", "-i", str(audio_path),
        "-f", "segment",
        "-segment_time", str(chunk_mins * 60),
        "-c", "copy",
        out_pattern,
    ]
    subprocess.run(cmd, check=True)
    return sorted(audio_path.parent.glob(f"{audio_path.stem}_part*.mp3"))


def generate_with_retry(client, model, contents, config=None, retries: int = 3, delay: int = 15):
    for attempt in range(1, retries + 1):
        try:
            kwargs = {"model": model, "contents": contents}
            if config:
                kwargs["config"] = config
            return client.models.generate_content(**kwargs)
        except Exception as e:
            if "503" in str(e) or "UNAVAILABLE" in str(e):
                if attempt < retries:
                    wait_secs = delay * attempt
                    print(f"Gemini 503 busy (attempt {attempt}/{retries}) — retrying in {wait_secs}s...")
                    time.sleep(wait_secs)
                    continue
            raise


def analyze_audio_and_extract(client, audio_path: Path, show_name: str, air_date: str, duration_mins: int = 60):
    if duration_mins > 65:
        print(f"Show is {duration_mins} min (>65 min) — splitting into 1-hour chunks...")
        chunks = split_audio_into_chunks(audio_path, chunk_mins=60)
    else:
        chunks = [audio_path]

    part_memos = []
    for idx, chunk_path in enumerate(chunks, start=1):
        label = f"Part {idx} of {len(chunks)}" if len(chunks) > 1 else "Full Broadcast"
        print(f"Uploading {chunk_path.name} ({label}) to Gemini...")
        uploaded = client.files.upload(file=str(chunk_path))
        while uploaded.state.name == "PROCESSING":
            time.sleep(5)
            uploaded = client.files.get(name=uploaded.name)
        if uploaded.state.name == "FAILED":
            raise RuntimeError(f"Gemini audio processing failed for {label}.")

        offset_note = (
            f"Note: This file is {label} (starting {60 * (idx - 1)} minutes into the broadcast). "
            "Use exact MM:SS timestamps relative to this 1-hour file (00:00 to 60:00) and cover the entire hour."
            if len(chunks) > 1 else
            "Use exact MM:SS timestamps from 00:00 through the end of the broadcast."
        )

        memo_prompt = (
            f"Listen to this {STATION_NAME} broadcast of '{show_name}' ({label}) from {air_date}. "
            f"{offset_note} "
            "Only report facts, guests, and quotes actually heard in this audio file; do not infer or invent content from outside knowledge. "
            "IGNORE any Associated Press (AP) news updates, top-of-the-hour/bottom-of-the-hour newscasts, "
            "commercials (except when logging sponsors in Section 11), weather forecasts, and station IDs/promos "
            "when writing the editorial summary, topics, and guests. Only summarize the actual host program and its segments.\n\n"
            "Do NOT output a verbatim transcription of the audio and do NOT repeat sentences. "
            "Summarize concisely in each section so all 13 sections finish completely within the response, and write 'None in this segment' if a section has no applicable content.\n\n"
            "Produce a comprehensive producer memo using EXACTLY these 13 numbered sections:\n"
            "1. SOCIAL EXCERPTS & PROMOTIONAL COPY (\"WHAT'S IN IT FOR ME\"):\n"
            "   - **Option 1 (straight-news angle):** 1-2 sentences naming the host, guest(s), and core topic.\n"
            "   - **Option 2 (stakes angle):** 1-2 sentences framing why the topic matters or challenges assumptions.\n"
            "   - **Option 3 (curiosity angle):** 1-2 sentences leading with an intriguing question.\n"
            "   - **Recommendation:** Which option to lead with and briefly why.\n"
            "   - **Editorial Flags:** Note any sensitive political/policy angles or confirm if clean standard framing applies.\n"
            "2. YOUTUBE HEADLINES (HIGH-CTR & SHORTS PACKAGING):\n"
            "   Provide 2 headline options WITH exact character counts in brackets [XX chars] under EACH of these 4 categories:\n"
            "   - **📰 Breaking & Headline News**\n"
            "   - **🧲 Direct Quote / Exposé Hook**\n"
            "   - **⚡ Ultra-Punchy / Shorts Ready**\n"
            "   - **🏛️ Policy & Community Impact**\n"
            "3. EXECUTIVE SUMMARY\n"
            "4. COMPREHENSIVE SEGMENT BREAKDOWN (EXACT MM:SS TIMESTAMPS — concise 1-2 sentence summaries per major segment, covering 00:00 through the end)\n"
            "5. STORY CONTINUITY & REPEAT COVERAGE MONITOR\n"
            "6. GUESTS, INTERVIEWS, HOST INTRO AUDIT & CALLERS\n"
            "   For each interviewed guest, include a **Host Introduction Audit:** using exactly this 5-bullet format (use 'Pass' or 'Miss' with a brief note):\n"
            "   - **1) Importance to Topic Explained:** Pass/Miss — brief note\n"
            "   - **2) Relevant Title Stated:** Pass/Miss — brief note\n"
            "   - **3) Guest Background Provided:** Pass/Miss — brief note\n"
            "   - **4) Topic Stated Up Front:** Pass/Miss — brief note\n"
            "   - **Intro Coaching Verdict:** Complete / Needs Work — brief note\n"
            "   Also list any callers (name, city/state, timestamp, topic) or write 'No callers in this segment.'\n"
            "7. HEARTLAND SIGNAL MONITORING (HeartlandSignal.com)\n"
            "8. PLAYED CLIPS & RECORDED ACTUALITY\n"
            "9. RURAL MINNESOTAN TONE & SENSITIVITY MONITOR\n"
            "10. CONSPIRACY THEORIES & UNSUPPORTED CLAIMS\n"
            "11. SPONSORS, UNDERWRITING & STATION PROMOTIONS\n"
            "12. REGULATORY & FCC FLAGS (only flag actual candidate appearances/voices/call-ins, NOT mere news mentions)\n"
            "13. KEY TOPICS INDEX\n"
        )
        memo_resp = generate_with_retry(
            client,
            GEMINI_MODEL,
            [uploaded, memo_prompt],
            config={
                "max_output_tokens": 8192,
                "temperature": 0.3,
            },
        )
        part_text = memo_resp.text or ""
        if len(chunks) > 1:
            part_memos.append(f"=== HOUR {idx} ({label}) ===\n\n{part_text}")
        else:
            part_memos.append(part_text)

        try:
            client.files.delete(name=uploaded.name)
        except Exception:
            pass

    summary_text = ("\n\n" + "=" * 60 + "\n\n").join(part_memos)

    # Single combined structured JSON extraction across the merged memo
    json_prompt = f"""
Based on the full broadcast memo below for "{show_name}" ({air_date}), extract ONE combined structured JSON object (merging guests, topics, candidates, and calls across all hours without duplicating the same guest).
IGNORE any Associated Press (AP) news updates, top-of-the-hour/bottom-of-the-hour newscasts, commercials, weather forecasts, or station promos—do NOT include them in guests, topics, or candidates.
For "candidates": ONLY include legally qualified political candidates who ACTUALLY APPEARED on the broadcast (Interview, Call-in, or played Audio Clip of their voice). Do NOT include candidates who were merely mentioned, discussed, or critiqued by the host. If none appeared, return "candidates": [].
{{
  "episode_title": "concise descriptive title",
  "guests": [
    {{"name": "", "title_role": "", "synopsis": ""}}
  ],
  "topics": [
    {{"primary_topic": "", "sub_topics": "", "summary": ""}}
  ],
  "candidates": [
    {{
      "name": "",
      "party": "",
      "race": "",
      "district_state": "",
      "appearance_type": "Interview | Call-in | Clip",
      "start": "HH:MM:SS",
      "end": "HH:MM:SS",
      "duration_mins": 0.0
    }}
  ],
  "calls": [
    {{
      "caller_name": "",
      "city_state": "",
      "start": "HH:MM:SS",
      "end": "HH:MM:SS",
      "duration_secs": 0,
      "topic": "",
      "caller_id": "lowercase_name_city"
    }}
  ]
}}

BROADCAST MEMO:
{summary_text}
"""
    json_resp = generate_with_retry(
        client,
        GEMINI_MODEL,
        json_prompt,
        config={"response_mime_type": "application/json"},
    )
    try:
        extracted = json.loads(json_resp.text)
    except Exception:
        extracted = {}

    if not isinstance(extracted, dict):
        extracted = {}
    extracted.setdefault("episode_title", f"{show_name} ({air_date})")
    for key in ("guests", "topics", "candidates", "calls"):
        items = extracted.get(key, [])
        if not isinstance(items, list):
            items = []
        extracted[key] = [i for i in items if isinstance(i, dict)]

    return summary_text.strip(), extracted


# ==========================================
# REPEAT DETECTION
# ==========================================
def detect_repeat_broadcast(
    client,
    show_name: str,
    episode_title: str,
    air_date: str,
    extracted_data: dict,
    history: list,
    lookback_limit: int = 25,
) -> dict:
    title_lower = (episode_title or "").lower()

    if any(kw in title_lower for kw in REPEAT_KEYWORDS):
        orig_date = None
        for ep in reversed(history):
            if isinstance(ep, dict) and ep.get("show") == show_name and ep.get("title", "").lower() == title_lower:
                orig_date = ep.get("date")
                break
        return {
            "is_repeat": True,
            "confidence": "high",
            "original_air_date": orig_date,
            "reason": f"Title contains repeat keyword: '{episode_title}'",
        }

    show_history = [
        ep for ep in history
        if isinstance(ep, dict) and ep.get("show") == show_name and not ep.get("is_repeat", False)
    ][-lookback_limit:]

    if not show_history:
        return {"is_repeat": False, "confidence": "none", "original_air_date": None, "reason": "No prior show history."}

    for ep in reversed(show_history):
        if ep.get("title") and ep.get("title").strip().lower() == title_lower.strip():
            return {
                "is_repeat": True,
                "confidence": "high",
                "original_air_date": ep.get("date"),
                "reason": "Exact episode title match in episode_history.json",
            }

    current_guests = [g.get("name", "") for g in extracted_data.get("guests", []) if isinstance(g, dict)]
    current_topics = [t.get("primary_topic", "") for t in extracted_data.get("topics", []) if isinstance(t, dict)]
    if not current_guests and not current_topics:
        return {"is_repeat": False, "confidence": "none", "original_air_date": None, "reason": "No guests/topics to compare."}

    compact_history = [
        {"date": ep.get("date"), "title": ep.get("title"), "guests": ep.get("guests", []), "topics": ep.get("topics", [])}
        for ep in show_history
    ]

    prompt = f"""
Determine whether today's radio broadcast is a REPEAT/ENCORE of a previous episode of "{show_name}".
A returning guest talking about a *new* news event is NOT a repeat.

TODAY ({air_date}): Title="{episode_title}", Guests={current_guests}, Topics={current_topics}
RECENT HISTORY: {json.dumps(compact_history)}

Respond strictly as JSON:
{{"is_repeat": true/false, "confidence": "high" | "medium" | "none", "original_air_date": "YYYY-MM-DD" or null, "reason": "brief explanation"}}
"""
    resp = generate_with_retry(
        client,
        GEMINI_MODEL,
        prompt,
        config={"response_mime_type": "application/json"},
    )
    try:
        result = json.loads(resp.text)
        return result if isinstance(result, dict) else {"is_repeat": False, "confidence": "none", "original_air_date": None, "reason": "Repeat check returned non-dict."}
    except Exception:
        return {"is_repeat": False, "confidence": "none", "original_air_date": None, "reason": "Repeat check parse failed."}


# ==========================================
# FCC DRAFT STATEMENT GENERATOR
# ==========================================
def save_fcc_draft(show_name: str, air_date: str, candidates: list, is_repeat: bool, orig_date: str):
    FCC_DRAFTS_DIR.mkdir(exist_ok=True)
    safe_show = re.sub(r"[^a-zA-Z0-9_-]", "_", show_name)
    draft_path = FCC_DRAFTS_DIR / f"FCC_Draft_{air_date}_{safe_show}.txt"
    lines = [
        "FCC ONLINE POLITICAL FILE - DRAFT REVIEW STATEMENT",
        f"Station: {STATION_NAME} | Show: {show_name} | Air Date: {air_date}",
        f"Repeat Broadcast: {'YES (Orig: ' + orig_date + ')' if is_repeat else 'NO'}",
        "Action Required: Confirm same day if bona fide news interview (exempt) or reportable free time ('use').",
        "-" * 60,
    ]
    for c in candidates:
        lines.append(
            f"Candidate: {c.get('name')} ({c.get('party')}) | Race: {c.get('race')} ({c.get('district_state')})\n"
            f"Type: {c.get('appearance_type')} | Airtime: {c.get('start')} - {c.get('end')} ({c.get('duration_mins')} mins)\n"
        )
    draft_path.write_text("\n".join(lines), encoding="utf-8")
    return draft_path


# ==========================================
# ROUTING, LOGGING & EMAIL DELIVERY
# ==========================================
def process_and_deliver(client, spreadsheet, show_key: str, audio_path: Path, air_date: str, duration_mins: int, episode_title_hint: str = ""):
    show_name = SHOW_CONFIG[show_key]["name"]
    history = load_json(HISTORY_PATH, [])
    if not isinstance(history, list):
        history = []

    summary_body, extracted = analyze_audio_and_extract(client, audio_path, show_name, air_date, duration_mins=duration_mins)
    episode_title = episode_title_hint or extracted.get("episode_title") or f"{show_name} ({air_date})"

    repeat_info = detect_repeat_broadcast(client, show_name, episode_title, air_date, extracted, history)
    is_repeat = repeat_info.get("is_repeat", False)
    orig_date = repeat_info.get("original_air_date") or "Unknown"
    candidates = extracted.get("candidates", [])
    has_candidates = bool(candidates)

    # 1. Guest Directory (SKIP repeats to prevent duplicates)
    if not is_repeat:
        guest_rows = [
            [air_date, STATION_NAME, show_name, g.get("name", ""), g.get("title_role", ""), g.get("synopsis", ""), episode_title, "Active"]
            for g in extracted.get("guests", [])
        ]
        append_rows_safe(spreadsheet, "Guest_Directory", guest_rows)

    # 2. Calls_Log & Show_Call_Summary (SKIP repeats so averages aren't skewed)
    calls = extracted.get("calls", [])
    if not is_repeat:
        call_rows = [
            [air_date, STATION_NAME, show_name, c.get("caller_name", ""), c.get("city_state", ""),
             c.get("start", ""), c.get("end", ""), c.get("duration_secs", 0), c.get("topic", ""), c.get("caller_id", "unknown")]
            for c in calls
        ]
        append_rows_safe(spreadsheet, "Calls_Log", call_rows)

        total_calls = len(calls)
        total_secs = sum(int(c.get("duration_secs", 0) or 0) for c in calls)
        avg_secs = round(total_secs / total_calls, 1) if total_calls else 0
        total_mins = round(total_secs / 60, 2)
        pct_show = round((total_mins / duration_mins) * 100, 1) if duration_mins else 0
        append_rows_safe(
            spreadsheet,
            "Show_Call_Summary",
            [[air_date, STATION_NAME, show_name, total_calls, total_mins, avg_secs, duration_mins, pct_show]],
        )

    # 3. Topics_Log (ALWAYS log, tagged with Is Repeat)
    topic_rows = [
        [air_date, STATION_NAME, show_name, episode_title, t.get("primary_topic", ""), t.get("sub_topics", ""),
         t.get("summary", ""), "Yes" if is_repeat else "No", orig_date if is_repeat else ""]
        for t in extracted.get("topics", [])
    ]
    append_rows_safe(spreadsheet, "Topics_Log", topic_rows)

    # 4. Candidate_Log & FCC Draft (ALWAYS log, even on repeats!)
    if has_candidates:
        cand_rows = [
            [air_date, STATION_NAME, show_name, c.get("name", ""), c.get("party", ""), c.get("race", ""),
             c.get("district_state", ""), c.get("appearance_type", ""), c.get("start", ""), c.get("end", ""),
             c.get("duration_mins", 0), "Yes" if is_repeat else "No", orig_date if is_repeat else "",
             "Pending Review", "No"]
            for c in candidates
        ]
        append_rows_safe(spreadsheet, "Candidate_Log", cand_rows)
        save_fcc_draft(show_name, air_date, candidates, is_repeat, orig_date)

    # 5. Build Email Subject & Repeat Banner
    tags = []
    if is_repeat:
        tags.append("REPEAT")
    if has_candidates:
        tags.append("CANDIDATE ALERT - FCC FILE CHECK")
    prefix = f"[{' | '.join(tags)}] " if tags else ""
    subject = f"{prefix}{STATION_NAME} Summary: {show_name} ({air_date})"

    if is_repeat:
        banner = (
            f"*** REPEAT / ENCORE DETECTED ***\n"
            f"Original Air Date: {orig_date}\n"
            f"Reason: {repeat_info.get('reason')}\n"
            f"Logging Action: Guest Directory & Call Totals skipped. "
            f"Topics tagged as Repeat. Candidates STILL logged for FCC compliance.\n"
            f"{'-' * 60}\n\n"
        )
        summary_body = banner + summary_body

    send_email(subject, summary_body)

    # 6. Update episode_history.json & live_captured_log.json
    history.append({
        "date": air_date,
        "show": show_name,
        "title": episode_title,
        "is_repeat": is_repeat,
        "original_air_date": orig_date if is_repeat else None,
        "guests": [g.get("name", "") for g in extracted.get("guests", [])],
        "topics": [t.get("primary_topic", "") for t in extracted.get("topics", [])],
    })
    save_json(HISTORY_PATH, history)

    captured = load_json(CAPTURED_LOG_PATH, {})
    captured[f"{air_date}_{show_key}"] = True
    save_json(CAPTURED_LOG_PATH, captured)


# ==========================================
# RSS HELPER (KEYWORD & DATE-AWARE)
# ==========================================
def find_latest_rss_item(cfg: dict, min_date: str = None):
    """
    Returns (title, enclosure_url) for the newest matching RSS item.
    If min_date ('YYYY-MM-DD') is provided, ignores items published before that date (CT).
    """
    rss_urls = cfg.get("urls", [])
    keywords = [k.lower() for k in cfg.get("keywords", [])]
    for rss_url in rss_urls:
        try:
            resp = requests.get(rss_url, timeout=20)
            if resp.status_code != 200:
                continue
            root = ET.fromstring(resp.content)
            for item in root.findall("./channel/item")[:30]:
                item_title = item.findtext("title") or ""
                if keywords and not any(kw in item_title.lower() for kw in keywords):
                    continue

                if min_date:
                    pub_raw = item.findtext("pubDate")
                    if pub_raw:
                        try:
                            pub_date_ct = parsedate_to_datetime(pub_raw).astimezone(TZ).strftime("%Y-%m-%d")
                            if pub_date_ct < min_date:
                                print(f"Skipping older RSS item '{item_title}' (published {pub_date_ct} < {min_date})")
                                continue
                        except Exception:
                            pass

                enclosure = item.find("enclosure")
                if enclosure is not None and enclosure.attrib.get("url"):
                    print(f"Found matching RSS item for {cfg['name']}: {item_title} ({rss_url})")
                    return (item_title or cfg["name"], enclosure.attrib["url"])
        except Exception:
            continue
    return None


def download_audio(audio_url: str, dest_path: Path):
    with requests.get(audio_url, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=8192):
                f.write(chunk)


# ==========================================
# CAPTURE MODES
# ==========================================
def run_live(client, spreadsheet, target_show: str, test_minutes: int):
    cfg = SHOW_CONFIG[target_show]
    now = datetime.now(TZ)
    air_date = now.strftime("%Y-%m-%d")

    # Skip if already captured today (e.g., Workers First caught via SoundCloud RSS at 2:30/4:00 PM)
    if test_minutes == 0:
        captured = load_json(CAPTURED_LOG_PATH, {})
        if captured.get(f"{air_date}_{target_show}"):
            print(f"Skipping live capture for {cfg['name']} ({air_date}) - already captured today.")
            return

    scheduled = now.replace(hour=cfg["air_hour"], minute=cfg["air_minute"], second=0, microsecond=0)
    late_mins = int((now - scheduled).total_seconds() // 60)

    if test_minutes == 0 and late_mins > LATE_START_THRESHOLD_MINS:
        # Handle late-night Ghostbox crossing midnight CT/UTC
        if target_show == "ghostbox" and now.hour < 6:
            air_date = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            print(
                f"ABORTING live capture: Runner started {late_mins} min late "
                f"({now.strftime('%I:%M %p %Z')} vs {scheduled.strftime('%I:%M %p %Z')} airtime). "
                "Morning RSS backup will catch this episode."
            )
            return

    duration = test_minutes if test_minutes > 0 else cfg["duration_mins"]
    audio_path = Path(f"/tmp/{target_show}_live.mp3")
    print(f"Capturing {cfg['name']} for {duration} minutes...")
    cmd = [
        "ffmpeg", "-y",
        "-user_agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "-rw_timeout", "30000000",  # 30-second connection timeout
        "-i", STREAM_URL,
        "-t", str(duration * 60),
        "-acodec", "libmp3lame", "-b:a", "64k",
        str(audio_path),
    ]
    capture_succeeded = False
    for attempt in range(1, 6):
        try:
            subprocess.run(cmd, check=True)
            capture_succeeded = True
            break
        except subprocess.CalledProcessError:
            if attempt < 5:
                print(f"FFmpeg connection failed (attempt {attempt}/5) — retrying in 30s...")
                time.sleep(30)

    if not capture_succeeded:
        print(f"All 5 live stream attempts timed out for {cfg['name']}. Checking RSS fallback for {air_date}...")
        found_item = find_latest_rss_item(cfg, min_date=air_date)
        if not found_item:
            print(
                f"No RSS episode posted yet for {cfg['name']} ({air_date}). "
                "Exiting cleanly so the morning rss_backup sweep can catch it."
            )
            return

        title, audio_url = found_item
        rss_path = Path(f"/tmp/{target_show}_rss_fallback.mp3")
        download_audio(audio_url, rss_path)
        process_and_deliver(
            client, spreadsheet, target_show, rss_path, air_date, duration, episode_title_hint=title
        )
        return

    process_and_deliver(client, spreadsheet, target_show, audio_path, air_date, duration)


def run_workersfirst_rss(client, spreadsheet):
    print("=== Running Midday Workers First SoundCloud RSS Check ===")
    show_key = "workersfirst"
    cfg = SHOW_CONFIG[show_key]
    today = datetime.now(TZ).strftime("%Y-%m-%d")
    captured = load_json(CAPTURED_LOG_PATH, {})

    if captured.get(f"{today}_{show_key}"):
        print(f"Skipping {cfg['name']} ({today}) - already captured today.")
        return

    found_item = find_latest_rss_item(cfg, min_date=today)
    if not found_item:
        print(f"No matching RSS episode found yet for {cfg['name']}.")
        return

    title, audio_url = found_item
    try:
        audio_path = Path(f"/tmp/{show_key}_rss.mp3")
        download_audio(audio_url, audio_path)
        process_and_deliver(
            client, spreadsheet, show_key, audio_path, today, cfg["duration_mins"], episode_title_hint=title
        )
    except Exception as e:
        print(f"Workers First RSS download/processing error: {e}")


def run_rss_backup(client, spreadsheet):
    print("=== Running Morning RSS Safety-Net Sweep ===")
    captured = load_json(CAPTURED_LOG_PATH, {})
    yesterday = (datetime.now(TZ) - timedelta(days=1)).strftime("%Y-%m-%d")

    for show_key, cfg in SHOW_CONFIG.items():
        if captured.get(f"{yesterday}_{show_key}"):
            print(f"Skipping {cfg['name']} ({yesterday}) - already captured.")
            continue

        found_item = find_latest_rss_item(cfg, min_date=yesterday)
        if not found_item:
            print(f"No valid RSS episode found for {cfg['name']}.")
            continue

        title, audio_url = found_item
        try:
            audio_path = Path(f"/tmp/{show_key}_rss.mp3")
            download_audio(audio_url, audio_path)
            process_and_deliver(
                client, spreadsheet, show_key, audio_path, yesterday, cfg["duration_mins"], episode_title_hint=title
            )
        except Exception as e:
            print(f"RSS backup download/processing error for {cfg['name']}: {e}")


def main():
    print("--- AM950 Broadcast Monitor Starting ---")
    api_key = os.environ["GEMINI_API_KEY"]
    run_mode = os.environ.get("RUN_MODE", "live").strip()
    target_show = os.environ.get("TARGET_SHOW", "gaily").strip()
    test_minutes = int(os.environ.get("TEST_MINUTES", "0") or 0)

    client = genai.Client(api_key=api_key)
    spreadsheet = get_sheets_client()

    if run_mode == "rss_backup":
        run_rss_backup(client, spreadsheet)
    elif run_mode == "workersfirst_rss":
        run_workersfirst_rss(client, spreadsheet)
    else:
        run_live(client, spreadsheet, target_show, test_minutes)


if __name__ == "__main__":
    main()
