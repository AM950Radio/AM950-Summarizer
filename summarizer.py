import os
import re
import glob
import json
import time
import shutil
import subprocess
import datetime
from zoneinfo import ZoneInfo
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import xml.etree.ElementTree as ET
import requests
from google import genai
from google.genai import types

print("--- AM950 Broadcast Monitor Starting ---", flush=True)

# Credentials and Config
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
EMAIL_SENDER = os.environ.get("EMAIL_SENDER")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
EMAIL_RECIPIENT = os.environ.get("EMAIL_RECIPIENT")
RUN_MODE = os.environ.get("RUN_MODE", "live").strip().lower()       # "live" or "rss_backup"
TARGET_SHOW = os.environ.get("TARGET_SHOW", "gaily").strip().lower()
TEST_MINUTES = int(os.environ.get("TEST_MINUTES", "0"))

STREAM_URL = "https://ice25.securenetsystems.net/KTNF"
CT_TZ = ZoneInfo("America/Chicago")

SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 465
PROCESSED_FILE = "last_processed_video.txt"
HISTORY_FILE = "episode_history.json"
LIVE_LOG_FILE = "live_captured_log.json"
RAW_AUDIO_PATH = "broadcast_raw.mp3"
CHUNK_PREFIX = "broadcast_part_"

SHOW_CONFIGS = {
    "gaily": {
        "name": "The Gaily Show",
        "start_hour": 14,   # 2:00 PM CT
        "duration_mins": 61,
        "keywords": ["Gaily"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/gaily/feed/",
            "https://www.am950radio.com/category/gaily/feed/",
            "https://www.am950radio.com/category/the-gaily-show/feed/"
        ]
    },
    "mcneil": {
        "name": "The Matt McNeil Show",
        "start_hour": 15,   # 3:00 PM CT
        "duration_mins": 121,
        "keywords": ["McNeil", "Matt McNeil"],
        "urls": [
            "https://www.am950radio.com/category/the-matt-mcneil-show/feed/",
            "https://www.am950radio.com/category/podcasts/mcneil/feed/",
            "https://www.am950radio.com/category/matt-mcneil/feed/",
            "https://www.am950radio.com/category/mcneil/feed/"
        ]
    },
    "nativeroots": {
        "name": "Native Roots Radio",
        "start_hour": 17,   # 5:00 PM CT
        "duration_mins": 61,
        "keywords": ["Native Roots", "Robert Pilot"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/im-awake/feed/",
            "https://www.am950radio.com/category/im-awake/feed/",
            "https://www.am950radio.com/category/native-roots-radio/feed/"
        ]
    },
    "ghostbox": {
        "name": "Ghostbox Radio with Greg Bakun",
        "start_hour": 22,   # 10:00 PM CT
        "duration_mins": 61,
        "keywords": ["Ghostbox", "Ghost Box", "Greg Bakun", "Bakun"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/ghost/feed/",
            "https://www.am950radio.com/category/ghost/feed/",
            "https://www.am950radio.com/category/ghostbox-radio/feed/"
        ]
    }
}

def load_json(path):
    if os.path.exists(path):
        try:
            with open(path, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

def cleanup_audio():
    for path in [RAW_AUDIO_PATH] + glob.glob(f"{CHUNK_PREFIX}*.mp3"):
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

def wait_for_airtime(start_hour):
    now_ct = datetime.datetime.now(CT_TZ)
    target_start = now_ct.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    diff_secs = (target_start - now_ct).total_seconds()

    # If the runner woke up before top-of-the-hour (up to 90 mins early), sleep until exact airtime
    if 0 < diff_secs <= 5400:
        print(f"Current CT: {now_ct.strftime('%I:%M:%S %p %Z')}. Waiting {int(diff_secs)}s until exact {target_start.strftime('%I:%M %p %Z')} airtime...", flush=True)
        time.sleep(diff_secs)
    # If GitHub delayed the runner by more than 15 minutes past airtime, skip so we don't record the wrong show
    elif diff_secs < -900:
        mins_late = int(abs(diff_secs) / 60)
        print(f"ABORTING live capture: Runner started {mins_late} min late ({now_ct.strftime('%I:%M %p %Z')} vs {target_start.strftime('%I:%M %p %Z')} airtime). Morning RSS backup will catch this episode.", flush=True)
        raise SystemExit(0)
    else:
        print(f"Starting capture immediately at {now_ct.strftime('%I:%M:%S %p %Z')}.", flush=True)

def record_live_stream(duration_mins):
    cleanup_audio()
    duration_secs = duration_mins * 60
    print(f"Connecting to live stream: {STREAM_URL}", flush=True)
    print(f"Recording duration: {duration_mins} minutes ({duration_secs} seconds)...", flush=True)

    cmd = [
        "ffmpeg", "-y",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "10",
        "-user_agent", "Mozilla/5.0",
        "-i", STREAM_URL,
        "-t", str(duration_secs),
        "-ac", "1",
        "-ar", "16000",
        "-b:a", "24k",
        "-f", "segment",
        "-segment_time", "2700",
        "-reset_timestamps", "1",
        f"{CHUNK_PREFIX}%02d.mp3"
    ]

    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=True)
    except subprocess.CalledProcessError as e:
        print(f"ffmpeg stream warning/error: {e.stderr[-500:] if e.stderr else e}", flush=True)

    chunks = sorted(glob.glob(f"{CHUNK_PREFIX}*.mp3"))
    valid_chunks = []
    for c in chunks:
        size_mb = os.path.getsize(c) / 1048576
        if size_mb > 0.05:
            print(f"  Segment ready: {c} ({size_mb:.2f} MB)", flush=True)
            valid_chunks.append(c)
    return valid_chunks

def clean_html(raw_html):
    if not raw_html:
        return ""
    text = re.sub(r'<[^>]+>', ' ', raw_html)
    return re.sub(r'\s+', ' ', text).strip()

def extract_show_notes(item):
    parts = []
    for child in item:
        tag = child.tag.lower()
        if tag.endswith("description") or tag.endswith("encoded") or tag.endswith("summary"):
            if child.text:
                cleaned = clean_html(child.text)
                if cleaned and cleaned not in parts:
                    parts.append(cleaned)
    return "\n".join(parts).strip()

def extract_mp3_from_text(text):
    if not text:
        return None
    patterns = [
        r'https?://[^\s"\'<>]+\.mp3(?:\?[^\s"\'<>]*)?',
        r'https?://media\.blubrry\.com/[^\s"\'<>]+',
        r'https?://feeds\.soundcloud\.com/stream/[^\s"\'<>]+'
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(0)
    return None

def extract_mp3_from_item(item, link=""):
    enc = item.find("enclosure")
    if enc is not None and "url" in enc.attrib:
        return enc.attrib["url"]
    mp3 = extract_mp3_from_text(ET.tostring(item, encoding="unicode"))
    if mp3:
        return mp3
    if link and link.startswith("http"):
        try:
            r = requests.get(link, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if r.status_code == 200:
                return extract_mp3_from_text(r.text)
        except Exception:
            pass
    return None

def download_and_prepare_rss_audio(url):
    print(f"Downloading backup RSS MP3: {url}", flush=True)
    cleanup_audio()
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, stream=True, timeout=120)
        r.raise_for_status()
        with open(RAW_AUDIO_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=1048576):
                if chunk:
                    f.write(chunk)
        cmd = [
            "ffmpeg", "-y", "-i", RAW_AUDIO_PATH,
            "-ac", "1", "-ar", "16000", "-b:a", "24k",
            "-f", "segment", "-segment_time", "2700", "-reset_timestamps", "1",
            f"{CHUNK_PREFIX}%02d.mp3"
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return sorted(glob.glob(f"{CHUNK_PREFIX}*.mp3"))
    except Exception as e:
        print(f"Backup RSS download failed: {e}", flush=True)
    return []

def call_gemini_with_retry(client, contents, config):
    models = ["gemini-3.5-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash"]
    for model in models:
        for attempt in range(1, 4):
            try:
                print(f"Calling {model} (attempt {attempt}/3)...", flush=True)
                res = client.models.generate_content(model=model, contents=contents, config=config)
                if res and res.text:
                    return res.text
            except Exception as e:
                err_str = str(e)
                print(f"{model} attempt {attempt} error: {err_str}", flush=True)
                if "404" in err_str or "NOT_FOUND" in err_str:
                    break
                time.sleep(20 * attempt)
    raise RuntimeError("All models failed to generate response.")

def upload_file_and_wait(client, path):
    print(f"Uploading {path} to Gemini...", flush=True)
    uploaded = client.files.upload(file=path)
    for _ in range(12):
        file_info = client.files.get(name=uploaded.name)
        state = getattr(file_info.state, "name", str(file_info.state))
        if "ACTIVE" in state:
            return uploaded
        time.sleep(3)
    return uploaded

def generate_summary(show_name, title, notes_block, past_episodes, chunk_paths, is_live=True):
    client = genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=300000.0))
    today_str = datetime.datetime.now(CT_TZ).strftime("%B %d, %Y")

    if past_episodes:
        history_context = "RECENT PREVIOUS EPISODES AND TOPICS COVERED:\n"
        for p in past_episodes[-6:]:
            history_context += f"- Date: {p.get('date', 'Recent')}, Episode: {p.get('title', '')}\n  Topics: {p.get('topics', 'N/A')}\n"
    else:
        history_context = "No previous episode topic history recorded yet for this show."

    source_note = "Live Over-the-Air Cirrus Stream (includes live station IDs, news breaks, and commercial spots)." if is_live else f"Backup RSS Podcast Upload. Notes: {notes_block}"

    if len(chunk_paths) > 1:
        print(f"Multi-part broadcast ({len(chunk_paths)} parts). Extracting detailed segment logs per part...", flush=True)
        part_logs = []
        for idx, c_path in enumerate(chunk_paths):
            offset_mins = idx * 45
            uploaded_part = upload_file_and_wait(client, c_path)
            part_prompt = f"""Listen to
