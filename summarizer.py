import json
import os
import re
import smtplib
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.message import EmailMessage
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
GEMINI_MODEL = "gemini-2.5-flash"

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
            "IGNORE any Associated Press (AP) news updates, top-of-the-hour/bottom-of-the-hour newscasts, "
            "commercials, weather forecasts, and station IDs/promos—do NOT include them in the summary, "
            "topics, or guests. Only summarize the actual host program and its segments. "
            "Provide a clear producer memo with: (1) Executive Summary, (2) Segment-by-Segment "
            "Timeline with timestamps, (3) Guests (name, title, short synopsis), "
            "(4) Any Political Candidates mentioned/appearing with race and exact airtime, "
            "and (5) Listener Calls summary."
        )
        memo_resp = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[uploaded, memo_prompt],
            config={"max_output_tokens": 8192},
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
    json_resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=json_prompt,
        config={"response_mime_type": "application/json"},
    )
    try:
        extracted = json.loads(json_resp.text)
    except Exception:
        extracted = {"episode_title": f"{show_name} ({air_date})", "guests": [], "topics": [], "candidates": [], "calls": []}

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
            if ep.get("show") == show_name and ep.get("title", "").lower() == title_lower:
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
        if ep.get("show") == show_name and not ep.get("is_repeat", False)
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

    current_guests = [g.get("name", "") for g in extracted_data.get("guests", [])]
    current_topics = [t.get("primary_topic", "") for t in extracted_data.get("topics", [])]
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
    resp = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config={"response_mime_type": "application/json"},
    )
    try:
        return json.loads(resp.text)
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
        "
