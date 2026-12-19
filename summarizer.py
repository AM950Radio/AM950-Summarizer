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
            part_prompt = f"""Listen to Part {idx+1} of {len(chunk_paths)} of the AM950 broadcast "{show_name} - {title}".
This audio segment begins at minute {offset_mins:02d}:00 of the recording (add {offset_mins} minutes to all local timestamps so timestamps reflect the full broadcast clock).
Audio Context: {source_note}

Produce a detailed chronological broadcast log covering:
1. Every editorial topic discussed with exact [MM:SS] start/end timestamps (do NOT round to 5-minute blocks; note commercial/news break timestamps briefly).
2. Every guest interviewed: full name, exact arrival timestamp, verbatim quote of how the host introduced them (whether the host stated why they are important to the topic, their relevant title, their background, and the topic to be discussed), key arguments, and verbatim quotes.
3. Any callers (name, city, topic).
4. Any mention of Heartland Signal / HeartlandSignal.com or reporters.
5. Any external audio/video clips played on-air.
6. Any derogatory remarks about rural Minnesotans, unsubstantiated conspiracy theories, sponsors/underwriters thanked or heard in spots, or FCC/decency issues.
Be exhaustive and strictly factual."""
            try:
                log_text = call_gemini_with_retry(
                    client,
                    [uploaded_part, part_prompt],
                    types.GenerateContentConfig(temperature=0.1, max_output_tokens=4096)
                )
                part_logs.append(f"=== BROADCAST PART {idx+1} (STARTS AT {offset_mins:02d}:00) ===\n{log_text}")
            finally:
                try:
                    client.files.delete(name=uploaded_part.name)
                except Exception:
                    pass

        combined_source = "\n\n".join(part_logs)
        final_contents = [f"COMPLETE CHRONOLOGICAL BROADCAST LOG:\n\n{combined_source}\n\n" + build_master_prompt(show_name, title, today_str, source_note, history_context)]
    else:
        uploaded = upload_file_and_wait(client, chunk_paths[0])
        final_contents = [uploaded, build_master_prompt(show_name, title, today_str, source_note, history_context)]

    print("Generating comprehensive memo...", flush=True)
    try:
        return call_gemini_with_retry(
            client,
            final_contents,
            types.GenerateContentConfig(temperature=0.1, max_output_tokens=8192)
        )
    finally:
        if len(chunk_paths) == 1:
            try:
                client.files.delete(name=final_contents[0].name)
            except Exception:
                pass

def build_master_prompt(show_name, title, today_str, source_note, history_context):
    return f"""You are the Executive Station & Editorial Director at AM950 Radio (KTNF) in Minneapolis-St. Paul, AND the Lead Digital Strategist / SEO Social Copy Expert for Heartland Signal.
Today's Date: {today_str}
Show Name: {show_name}
Broadcast Title: {title}
Audio Source: {source_note}

{history_context}

CRITICAL COMPLETION, TIMESTAMP & ANTI-HALLUCINATION RULES:
1. MANDATORY COMPLETION: You MUST output ALL 13 numbered sections from Section 1 through Section 13 completely. Keep each segment bullet in Section 4 crisp and concise (2–3 tight bullets per segment) so you never run out of space before completing Sections 5–13.
2. Rely strictly on the full broadcast audio / chronological broadcast log from 00:00 to the end — pay close attention to the exact second/minute when the top-of-hour ID/news ends, the show theme music plays, and the first topic or guest interview begins.
3. NEVER round timestamps to arbitrary 5-minute blocks (such as "00:00 – 05:00") and NEVER invent generic filler summaries (such as "Host opens the show welcoming listeners and setting the stage for discussions"). State the exact [MM:SS] timestamp when each segment or guest actually starts speaking.
4. Distinguish between live show segments and commercial/news breaks.
5. Never invent, extrapolate, or fabricate quotes, timestamps, or topics.

----------------------------------------------------------------------
SOCIAL EXCERPT & "WHAT'S IN IT FOR ME" STYLE RULES (FOR SECTION 1):
- Core SEO Rule (Name & State First): Front-load the named official/guest and the specific state (e.g., Minnesota, Wisconsin, Michigan, Illinois, Iowa, Ohio, etc.) at or near the very front of the excerpt. Never use regional labels like "Midwest" when a specific state name does the SEO work.
- Lead with Accountability Tension or Stakes: Hook listeners with what someone in power did, or who a decision affects ("Records reveal," "defended," "skipped," "100,000 lose"). Intrigue, don't give away the whole payoff.
- Keep it Tight & Sentence Case: 2 to 4 short sentences per excerpt. Use sentence case throughout — NO Title Case headlines.
- Register: Default to straight, plainspoken, attribution-forward news voice — factual, no jokes. Only switch to a sharper/voice-forward register if the broadcast segment is explicitly playful opinion/commentary (and flag when you do so).
- Angles to Offer (Provide 3–4 labeled options per broadcast):
  * **Option 1 (accountability angle)** — lead with what an official or public figure did.
  * **Option 2 (stakes angle)** — lead with who's affected and how much ("what's in it for me").
  * **Option 3 (straight-news angle)** — clean who/what/where, name and state up front, no spin.
  * **Option 4 (curiosity angle)** — a question or tension the broadcast resolves (use ONLY when genuinely earned by the audio).

PATTERN EXAMPLES FOR SECTION 1:
Example A:
**Option 1 (accountability angle)**
Rep. Derrick Van Orden calls agriculture his "true love." Wisconsin committee records tell a different story. He skipped at least 10 of 22 House Agriculture hearings since 2024 — as farm bankruptcies surge across the state.
**Option 2 (stakes angle)**
Farm bankruptcies are surging in Wisconsin. The congressman who calls agriculture his top priority, Derrick Van Orden, missed at least 10 of 22 House Agriculture Committee hearings since 2024. The records are public.

Example B:
**Option 1 (stakes angle)**
Nearly 100,000 Tennesseans have lost SNAP food aid since the One Big Beautiful Bill Act took effect last July. Cassandra Boyle is one of them. Her story shows what the enrollment data looks like up close.
**Option 2 (straight-news angle)**
State enrollment data shows about 100,000 Tennesseans have lost SNAP food benefits since the One Big Beautiful Bill Act took effect in July 2025.

----------------------------------------------------------------------
YOUTUBE HEADLINE GENERATOR RULES (FOR SECTION 2):
- Audience & Tone: Direct, sharp, objective yet impactful, exposing political hypocrisy, highlighting labor/rights issues, and amplifying critical political quotes for progressive and Midwestern political observers.
- Hard Limit: NEVER exceed 100 characters (including spaces).
- Ideal Range: Target 50–70 characters for peak mobile and desktop visibility.
- Front-Loading Rule: Put the politician's name, key organization, or major hook within the FIRST 40 CHARACTERS.
- Specificity: Use direct quotes in quotation marks ("...") when a quote is the primary hook.
- Limit Caps: Maximum 1 ALL-CAPS word per title for emphasis (e.g., EXPOSED, REJECTS, ADMITS).
- Generate 8 to 10 title options organized under these 4 news-centric categories:
  1. 📰 Breaking & Headline News (Clear, SEO-focused, name-first for search)
  2. 🧲 Direct Quote / Exposé Hook (Uses candidate quotes or call-outs to drive CTR)
  3. ⚡ Ultra-Punchy / Shorts Ready (< 45 characters, fast scan on mobile)
  4. 🏛️ Policy & Community Impact (Focused on labor, rights, elections, or Midwest politics)
- CRITICAL RULE: Always display the character count at the end of every title, e.g., "Title Text Here [52 chars]".
----------------------------------------------------------------------

Generate the full memorandum in this exact format (ensure ALL 13 sections are completed):

======================================================================
EXECUTIVE BROADCAST MEMORANDUM & COMPLIANCE LOG
SHOW: {show_name}
EPISODE: {title}
DATE: {today_str}
======================================================================

1. SOCIAL EXCERPTS & PROMOTIONAL COPY ("WHAT'S IN IT FOR ME"):
   - Write 3–4 excerpt options (using the Accountability, Stakes, Straight-News, and Curiosity angles above), front-loading named officials/guests and specific states, written in crisp sentence-case prose designed to intrigue people to listen.
   - **Recommendation:** In 1–2 sentences, state which option(s) to lead with and why.
   - **Editorial Flags:** Flag any accuracy risks, sensitive framing, voice questions, or reasons an angle might not land.

2. YOUTUBE HEADLINES (HIGH-CTR & SHORTS PACKAGING):
   - Provide 8–10 YouTube title options organized under the 4 required categories (📰 Breaking & Headline News, 🧲 Direct Quote / Exposé Hook, ⚡ Ultra-Punchy / Shorts Ready, 🏛️ Policy & Community Impact), strictly following the character limits, front-loading, quote, and ALL-CAPS rules, with [XX chars] at the end of every single title.

3. EXECUTIVE SUMMARY:
   - 3-4 dense sentences detailing the lead news events, named guests/interviews, overall broadcast trajectory, and central editorial themes.

4. COMPREHENSIVE SEGMENT BREAKDOWN (EXACT MM:SS TIMESTAMPS):
   - Chronological breakdown starting from 00:00 with exact [MM:SS] start/end times (do NOT round to 5-minute blocks).
   - Explicitly note when the top-of-hour ID/news ends, when theme music plays, and when each topic/guest or commercial break occurs.
   - Keep each segment concise (2–3 tight bullets covering core argument, policy/race stakes, and key claim) so all remaining sections fit completely.

5. STORY CONTINUITY & REPEAT COVERAGE MONITOR:
   - Compare today's broadcast against the RECENT PREVIOUS EPISODES list provided above.
   - Note whether this story has been covered previously on this show, if it is a continuing development, a brand new breaking topic, or an interview with a repeating guest.

6. GUESTS, INTERVIEWS, HOST INTRO AUDIT & CALLERS:
   - For EVERY named guest interviewed, list their exact [MM:SS] appearance timestamp, key arguments, and direct quotes, AND include a **Host Introduction Audit** evaluating what the host actually said on-air before/as the guest joined:
     * **1) Importance to Topic Explained:** [Pass / Missing] — Did the host explain why this guest is important or relevant to the topic? (Quote or note what was missed).
     * **2) Relevant Title Stated:** [Pass / Missing / N/A] — Did the host state the guest's title/role relevant to the topic?
     * **3) Guest Background Provided:** [Pass / Missing] — Did the host give listeners background/credentials on who the guest is?
     * **4) Topic Stated Up Front:** [Pass / Missing] — Did the host clearly state the topic they want to discuss?
     * **Intro Coaching Verdict:** [Complete / Needs Improvement — 1-sentence coaching note on what the host did well or missed].
   - Summarize notable listener call-ins (name, location, topic raised, host response). If no guests or callers, state: "Solo monologue; no guest or caller segments."

7. HEARTLAND SIGNAL MONITORING (HeartlandSignal.com):
   - Explicitly note whether Heartland Signal, HeartlandSignal.com, or Heartland Signal staff/reporters were cited, interviewed, or credited.
   - Detail the specific reporting, scoop, or byline referenced. If none, state: "None cited."

8. PLAYED CLIPS & RECORDED ACTUALITY:
   - List all recorded audio, debate clips, press conference audio, viral clips, or external news segments played on-air during the broadcast with exact [MM:SS] timestamps. Note whose voice was played and the context. If none, state: "No external clips played."

9. RURAL MINNESOTAN TONE & SENSITIVITY MONITOR:
   - Identify any disparaging, dismissive, or condescending language directed broadly at rural Minnesotans, Greater Minnesota communities, or rural voters. If fair policy critique or clean, state: "Clean - No derogatory language toward rural Minnesotans noted."

10. CONSPIRACY THEORIES & UNSUPPORTED CLAIMS:
    - Flag any unsubstantiated conspiracy theories, unevidenced allegations, or fringe claims made by hosts, guests, or callers. If none, state: "Clean - No unsubstantiated conspiracy theories detected."

11. SPONSORS, UNDERWRITING & STATION PROMOTIONS:
    - List every business, non-profit, union, or underwriter explicitly promoted, thanked, or heard in commercial spots.

12. REGULATORY & FCC FLAGS:
    - Language, broadcast decency, personal attacks, or FCC compliance concerns. If clean, state: "Clean - No compliance flags noted."

13. KEY TOPICS INDEX:
    - Provide a single comma-separated list of 3 to 6 major topics/names discussed in this broadcast (for archiving and historical tracking).
"""

def send_email(show_name, title, body, source_footer):
    raw_recipients = re.split(r'[,;\n\r]+', EMAIL_RECIPIENT or "")
    recipients = [addr.strip().strip("<>") for addr in raw_recipients if "@" in addr]
    if "bjohnson@heartlandsignal.com" not in [r.lower() for r in recipients]:
        recipients.append("bjohnson@heartlandsignal.com")

    msg = MIMEMultipart()
    msg['From'] = EMAIL_SENDER
    msg['To'] = ", ".join(recipients)
    msg['Subject'] = f"[AM950] {show_name} | {title}"

    msg.attach(MIMEText(body + f"\n\n---\n{source_footer}", 'plain'))

    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30) as s:
        s.login(EMAIL_SENDER, EMAIL_PASSWORD)
        s.send_message(msg, to_addrs=recipients)
    print(f"Email sent successfully to {len(recipients)} recipient(s): {', '.join(recipients)}", flush=True)

def extract_topics(summary_text):
    match = re.search(r"13\.\s*KEY TOPICS INDEX:\s*\n*(.*?)(?=\n\n|\Z)", summary_text, re.DOTALL)
    if match:
        return match.group(1).replace("-", "").strip()
    return "General news and commentary"

def run_live_capture():
    cfg = SHOW_CONFIGS.get(TARGET_SHOW)
    if not cfg:
        raise ValueError(f"Unknown TARGET_SHOW: {TARGET_SHOW}. Valid options: {list(SHOW_CONFIGS.keys())}")

    show_name = cfg["name"]
    now_ct = datetime.datetime.now(CT_TZ)
    today_display = now_ct.strftime("%B %d, %Y")
    today_iso = now_ct.strftime("%Y-%m-%d")

    if TEST_MINUTES > 0:
        title = f"Live Stream Test ({TEST_MINUTES} min) – {today_display}"
        duration_mins = TEST_MINUTES
    else:
        title = f"Live Broadcast – {today_display}"
        duration_mins = cfg["duration_mins"]
        wait_for_airtime(cfg["start_hour"])

    print(f"\n=== Starting Live Capture: {show_name} ({title}) ===", flush=True)
    chunks = record_live_stream(duration_mins)
    if not chunks:
        raise RuntimeError(f"Failed to capture audio from live stream: {STREAM_URL}")

    try:
        history = load_json(HISTORY_FILE)
        past_episodes = history.get(show_name, [])
        summary = generate_summary(show_name, title, "", past_episodes, chunks, is_live=True)
        send_email(show_name, title, summary, f"Source: Live Cirrus Stream ({STREAM_URL})")

        if TEST_MINUTES == 0:
            # Record in live_captured_log so morning RSS backup knows this show succeeded
            live_log = load_json(LIVE_LOG_FILE)
            if today_iso not in live_log:
                live_log[today_iso] = []
            if TARGET_SHOW not in live_log[today_iso]:
                live_log[today_iso].append(TARGET_SHOW)
            # Keep only last 14 days
            for old_key in sorted(live_log.keys())[:-14]:
                del live_log[old_key]
            save_json(LIVE_LOG_FILE, live_log)

            # Update topic history
            topics = extract_topics(summary)
            if show_name not in history:
                history[show_name] = []
            history[show_name].append({"date": today_iso, "title": title, "topics": topics})
            history[show_name] = history[show_name][-15:]
            save_json(HISTORY_FILE, history)
    finally:
        cleanup_audio()

def run_rss_backup():
    print("=== Running Morning RSS Safety-Net Sweep ===", flush=True)
    now_ct = datetime.datetime.now(CT_TZ)
    yesterday_iso = (now_ct - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    today_iso = now_ct.strftime("%Y-%m-%d")

    live_log = load_json(LIVE_LOG_FILE)
    captured_yesterday = set(live_log.get(yesterday_iso, []))
    print(f"Shows already captured live yesterday ({yesterday_iso}): {captured_yesterday or 'None'}", flush=True)

    if not os.path.exists(PROCESSED_FILE):
        with open(PROCESSED_FILE, "w") as f:
            f.write("")
    with open(PROCESSED_FILE, "r") as f:
        done = set(line.strip() for line in f if line.strip())

    history = load_json(HISTORY_FILE)
    headers = {"User-Agent": "Mozilla/5.0"}

    for key, cfg in SHOW_CONFIGS.items():
        show_name = cfg["name"]
        if key in captured_yesterday:
            print(f"Skipping {show_name} — already delivered via live Cirrus capture yesterday.", flush=True)
            continue

        print(f"\nChecking backup RSS feed for missed show: {show_name}", flush=True)
        for url in cfg["urls"]:
            try:
                r = requests.get(url, headers=headers, timeout=15)
                if r.status_code != 200:
                    continue
                root = ET.fromstring(r.content)
                items = root.findall(".//item")
                if not items:
                    continue
                item = items[0]
                title_node = item.find("title")
                title = title_node.text.strip() if (title_node is not None and title_node.text) else show_name
                link_node = item.find("link")
                link = link_node.text.strip() if (link_node is not None and link_node.text) else title
                mp3 = extract_mp3_from_item(item, link)

                if mp3 and link not in done:
                    print(f"Found missed episode in RSS: {title}", flush=True)
                    chunks = download_and_prepare_rss_audio(mp3)
                    if chunks:
                        try:
                            past_episodes = history.get(show_name, [])
                            notes = extract_show_notes(item)
                            summary = generate_summary(show_name, title, notes, past_episodes, chunks, is_live=False)
                            send_email(show_name, f"[Backup RSS] {title}", summary, f"Backup Episode Link: {link}")

                            with open(PROCESSED_FILE, "a") as f:
                                f.write(link + "\n")
                            done.add(link)

                            topics = extract_topics(summary)
                            if show_name not in history:
                                history[show_name] = []
                            history[show_name].append({"date": today_iso, "title": title, "topics": topics})
                            history[show_name] = history[show_name][-15:]
                            save_json(HISTORY_FILE, history)
                        finally:
                            cleanup_audio()
                else:
                    print(f"No new backup episode found for {show_name}.", flush=True)
                break
            except Exception as e:
                print(f"Backup RSS check error for {show_name}: {e}", flush=True)

if __name__ == "__main__":
    if RUN_MODE == "rss_backup":
        run_rss_backup()
    else:
        run_live_capture()
    print("\nProcess complete.", flush=True)
