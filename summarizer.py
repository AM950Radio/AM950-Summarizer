import os
import re
import glob
import json
import time
import shutil
import subprocess
import datetime
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import xml.etree.ElementTree as ET
import requests
from google import genai
from google.genai import types

print("--- Script Starting ---", flush=True)

# Credentials and Config
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
EMAIL_SENDER = os.environ.get("EMAIL_SENDER")
EMAIL_PASSWORD = os.environ.get("EMAIL_PASSWORD")
EMAIL_RECIPIENT = os.environ.get("EMAIL_RECIPIENT")
SHOW_GROUP = os.environ.get("SHOW_GROUP", "all").strip().lower()
SMTP_SERVER = "smtp.gmail.com"
SMTP_PORT = 465
PROCESSED_FILE = "last_processed_video.txt"
HISTORY_FILE = "episode_history.json"
RAW_AUDIO_PATH = "broadcast_raw.mp3"
CHUNK_PREFIX = "broadcast_part_"

SHOW_FEEDS = {
    "The Matt McNeil Show": {
        "group": "evening",
        "keywords": ["McNeil", "Matt McNeil"],
        "urls": [
            "https://www.am950radio.com/category/the-matt-mcneil-show/feed/",
            "https://www.am950radio.com/category/podcasts/mcneil/feed/",
            "https://www.am950radio.com/category/matt-mcneil/feed/",
            "https://www.am950radio.com/category/mcneil/feed/"
        ]
    },
    "Native Roots Radio": {
        "group": "evening",
        "keywords": ["Native Roots", "Robert Pilot"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/im-awake/feed/",
            "https://www.am950radio.com/category/im-awake/feed/",
            "https://www.am950radio.com/category/native-roots-radio/feed/"
        ]
    },
    "The Gaily Show": {
        "group": "evening",
        "keywords": ["Gaily"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/gaily/feed/",
            "https://www.am950radio.com/category/gaily/feed/",
            "https://www.am950radio.com/category/the-gaily-show/feed/"
        ]
    },
    "Politics Matters": {
        "group": "evening",
        "keywords": ["Politics Matters"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/pm/feed/"
        ]
    },
    "Ghostbox Radio with Greg Bakun": {
        "group": "latenight",
        "keywords": ["Ghostbox", "Ghost Box", "Greg Bakun", "Bakun"],
        "urls": [
            "https://www.am950radio.com/category/podcasts/ghost/feed/",
            "https://www.am950radio.com/category/ghost/feed/",
            "https://www.am950radio.com/category/ghostbox-radio/feed/"
        ]
    }
}

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception:
            pass
    return {}

def save_history(history):
    with open(HISTORY_FILE, "w") as f:
        json.dump(history, f, indent=2)

def clean_html(raw_html):
    if not raw_html:
        return ""
    text = re.sub(r'<[^>]+>', ' ', raw_html)
    text = re.sub(r'\s+', ' ', text).strip()
    return text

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

    raw_xml = ET.tostring(item, encoding="unicode")
    mp3 = extract_mp3_from_text(raw_xml)
    if mp3:
        return mp3

    if link and link.startswith("http"):
        try:
            r = requests.get(link, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if r.status_code == 200:
                mp3 = extract_mp3_from_text(r.text)
                if mp3:
                    print(f"Extracted audio URL from episode page: {mp3}", flush=True)
                    return mp3
        except Exception as e:
            print(f"Page scrape fallback error for {link}: {e}", flush=True)

    return None

def item_matches_show(item, keywords):
    title_node = item.find("title")
    title = title_node.text if (title_node is not None and title_node.text) else ""
    cats = " ".join([cat.text for cat in item.findall("category") if cat.text])
    desc = extract_show_notes(item)
    combined = f"{title} {cats} {desc}"

    for kw in keywords:
        if re.search(kw, combined, re.IGNORECASE):
            return True
    return False

def get_recent_episodes():
    headers = {"User-Agent": "Mozilla/5.0"}
    episodes = []
    seen = set()

    print(f"Active SHOW_GROUP filter: {SHOW_GROUP}", flush=True)

    for show, cfg in SHOW_FEEDS.items():
        if SHOW_GROUP != "all" and cfg["group"] != SHOW_GROUP:
            continue

        urls = cfg["urls"]
        keywords = cfg["keywords"]
        found = False
        print(f"\nChecking feed for: {show}", flush=True)
        for url in urls:
            for net_try in range(2):
                try:
                    r = requests.get(url, headers=headers, timeout=15)
                    print(f"URL {url} -> Status {r.status_code}", flush=True)
                    if r.status_code != 200:
                        break
                    root = ET.fromstring(r.content)
                    items = root.findall(".//item")
                    print(f"  Items in feed: {len(items)}", flush=True)
                    for item in items:
                        title_node = item.find("title")
                        title = title_node.text.strip() if (title_node is not None and title_node.text) else show
                        link_node = item.find("link")
                        link = link_node.text.strip() if (link_node is not None and link_node.text) else ""

                        mp3 = extract_mp3_from_item(item, link)
                        ep_id = link if link else title
                        if mp3 and ep_id not in seen:
                            seen.add(ep_id)
                            notes = extract_show_notes(item)
                            episodes.append({
                                "id": ep_id,
                                "show": show,
                                "title": title,
                                "mp3": mp3,
                                "notes": notes
                            })
                            print(f"Found latest episode: {title}", flush=True)
                            found = True
                            break
                    break
                except Exception as e:
                    print(f"Feed attempt {net_try+1} error {url}: {e}", flush=True)
                    time.sleep(3)
            if found:
                break

        if not found:
            fallback_feeds = [
                "https://www.am950radio.com/category/podcasts/feed/",
                "https://www.am950radio.com/feed/"
            ]
            for fb_url in fallback_feeds:
                try:
                    r = requests.get(fb_url, headers=headers, timeout=15)
                    print(f"Fallback feed {fb_url} for {show} (keywords: {keywords}) -> Status {r.status_code}", flush=True)
                    if r.status_code == 200:
                        root = ET.fromstring(r.content)
                        items = root.findall(".//item")
                        print(f"  Fallback items scanned: {len(items)}", flush=True)
                        for item in items:
                            if item_matches_show(item, keywords):
                                title_node = item.find("title")
                                title = title_node.text.strip() if (title_node is not None and title_node.text) else show
                                link_node = item.find("link")
                                link = link_node.text.strip() if (link_node is not None and link_node.text) else title
                                mp3 = extract_mp3_from_item(item, link)
                                if mp3 and link not in seen:
                                    seen.add(link)
                                    notes = extract_show_notes(item)
                                    episodes.append({
                                        "id": link,
                                        "show": show,
                                        "title": title,
                                        "mp3": mp3,
                                        "notes": notes
                                    })
                                    print(f"Found via {fb_url}: {title}", flush=True)
                                    found = True
                                    break
                except Exception as e:
                    print(f"Fallback feed error ({fb_url}): {e}", flush=True)
                if found:
                    break

        if not found:
            print(f"No active MP3 found for {show}", flush=True)

    print(f"\nTotal episodes ready to check: {len(episodes)}", flush=True)
    return episodes

def cleanup_audio():
    for path in [RAW_AUDIO_PATH] + glob.glob(f"{CHUNK_PREFIX}*.mp3"):
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass

def download_and_prepare_audio(url):
    print(f"Downloading MP3: {url}", flush=True)
    cleanup_audio()
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, stream=True, timeout=120)
        r.raise_for_status()
        with open(RAW_AUDIO_PATH, "wb") as f:
            for chunk in r.iter_content(chunk_size=1048576):
                if chunk:
                    f.write(chunk)
        if not os.path.exists(RAW_AUDIO_PATH):
            return []

        size_mb = os.path.getsize(RAW_AUDIO_PATH) / 1048576
        print(f"Audio downloaded: {size_mb:.2f} MB", flush=True)

        if shutil.which("ffmpeg"):
            print("Preparing speech-optimized audio segment(s) via ffmpeg...", flush=True)
            cmd = [
                "ffmpeg", "-y", "-i", RAW_AUDIO_PATH,
                "-ac", "1", "-ar", "16000", "-b:a", "24k",
                "-f", "segment", "-segment_time", "2700", "-reset_timestamps", "1",
                f"{CHUNK_PREFIX}%02d.mp3"
            ]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            chunks = sorted(glob.glob(f"{CHUNK_PREFIX}*.mp3"))
            for c in chunks:
                c_mb = os.path.getsize(c) / 1048576
                print(f"  Segment ready: {c} ({c_mb:.2f} MB)", flush=True)
            return chunks
        else:
            fallback = f"{CHUNK_PREFIX}00.mp3"
            os.replace(RAW_AUDIO_PATH, fallback)
            return [fallback]
    except Exception as e:
        print(f"Download/prepare failed: {e}", flush=True)
    return []

def call_gemini_with_retry(client, contents, config):
    # Prioritize gemini-3.5-flash-lite (most resilient to 503 spikes), then 3.5-flash and 3.8-flash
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
        print(f"Waiting for audio processing (state: {state})...", flush=True)
        time.sleep(3)
    return uploaded

def generate_summary(show_name, title, notes, past_episodes, chunk_paths):
    client = genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=300000.0))
    today_str = datetime.datetime.now().strftime("%B %d, %Y")

    if past_episodes:
        history_context = "RECENT PREVIOUS EPISODES AND TOPICS COVERED:\n"
        for p in past_episodes[-6:]:
            history_context += f"- Date: {p.get('date', 'Recent')}, Episode: {p.get('title', '')}\n  Topics: {p.get('topics', 'N/A')}\n"
    else:
        history_context = "No previous episode topic history recorded yet for this show."

    notes_block = notes if notes else "No text show notes provided in RSS feed; rely strictly on the spoken audio."

    if len(chunk_paths) > 1:
        print(f"Multi-part broadcast ({len(chunk_paths)} parts). Extracting detailed segment logs per part...", flush=True)
        part_logs = []
        for idx, c_path in enumerate(chunk_paths):
            offset_mins = idx * 45
            uploaded_part = upload_file_and_wait(client, c_path)
            part_prompt = f"""Listen to Part {idx+1} of {len(chunk_paths)} of "{show_name} - {title}".
This audio segment begins at minute {offset_mins:02d}:00 of the full broadcast (add {offset_mins} minutes to all local timestamps so timestamps reflect the full broadcast clock).
Official Show Notes: {notes_block}

Produce a detailed chronological broadcast log covering:
1. Every topic discussed with exact [MM:SS] start/end timestamps (do NOT round to 5-minute blocks).
2. Every guest interviewed: full name, exact arrival timestamp, verbatim quote of how the host introduced them (whether the host stated why they are important to the topic, their relevant title, their background, and the topic to be discussed), key arguments, and verbatim quotes.
3. Any callers (name, city, topic).
4. Any mention of Heartland Signal / HeartlandSignal.com or reporters.
5. Any external audio/video clips played on-air.
6. Any derogatory remarks about rural Minnesotans, unsubstantiated conspiracy theories, sponsors/underwriters thanked, or FCC/decency issues.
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
        final_contents = [f"COMPLETE CHRONOLOGICAL BROADCAST LOG:\n\n{combined_source}\n\n" + build_master_prompt(show_name, title, today_str, notes_block, history_context)]
    else:
        uploaded = upload_file_and_wait(client, chunk_paths[0])
        final_contents = [uploaded, build_master_prompt(show_name, title, today_str, notes_block, history_context)]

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

def build_master_prompt(show_name, title, today_str, notes_block, history_context):
    return f"""You are the Executive Station & Editorial Director at AM950 Radio (KTNF) in Minneapolis-St. Paul, AND the Lead Digital Strategist / SEO Social Copy Expert for Heartland Signal.
Today's Date: {today_str}
Show Name: {show_name}
Episode Title: {title}

OFFICIAL PODCAST EPISODE NOTES (GROUND TRUTH METADATA):
{notes_block}

{history_context}

CRITICAL COMPLETION, TIMESTAMP & ANTI-HALLUCINATION RULES:
1. MANDATORY COMPLETION: You MUST output ALL 13 numbered sections from Section 1 through Section 13 completely. Keep each segment bullet in Section 4 crisp and concise (2–3 tight bullets per segment) so you never run out of space before completing Sections 5–13.
2. Rely strictly on the full broadcast audio / chronological broadcast log from 00:00 to the end — pay close attention to the exact second/minute when the intro music ends and the first topic or guest interview begins.
3. NEVER round timestamps to arbitrary 5-minute blocks (such as "00:00 – 05:00") and NEVER invent generic filler summaries (such as "Host opens the show welcoming listeners and setting the stage for discussions"). State the exact [MM:SS] timestamp when each segment or guest actually starts speaking.
4. Cross-reference with the OFFICIAL PODCAST EPISODE NOTES above. Every named guest, legislator, or topic listed in the Episode Notes MUST be accurately covered with their exact start timestamp and direct quotes.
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
   - Explicitly note when the theme music/intro ends and when the first guest or topic begins.
   - Keep each segment concise (2–3 tight bullets covering core argument, policy/race stakes, and key claim) so all remaining sections fit completely.

5. STORY CONTINUITY & REPEAT COVERAGE MONITOR:
   - Compare today's broadcast against the RECENT PREVIOUS EPISODES list provided above.
   - Note whether this story has been covered previously on this show, if it is a continuing development, a brand new breaking topic, or an interview with a repeating guest.

6. GUESTS, INTERVIEWS, HOST INTRO AUDIT & CALLERS:
   - For EVERY named guest interviewed (including anyone listed in the Episode Notes), list their exact [MM:SS] appearance timestamp, key arguments, and direct quotes, AND include a **Host Introduction Audit** evaluating what the host actually said on-air before/as the guest joined:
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
    - List every business, non-profit, union, or underwriter explicitly promoted or thanked.

12. REGULATORY & FCC FLAGS:
    - Language, broadcast decency, personal attacks, or FCC compliance concerns. If clean, state: "Clean - No compliance flags noted."

13. KEY TOPICS INDEX:
    - Provide a single comma-separated list of 3 to 6 major topics/names discussed in this broadcast (for archiving and historical tracking).
"""

def send_email(show_name, title, body, link):
    raw_recipients = re.split(r'[,;\n\r]+', EMAIL_RECIPIENT or "")
    recipients = [addr.strip().strip("<>") for addr in raw_recipients if "@" in addr]
    if "bjohnson@heartlandsignal.com" not in [r.lower() for r in recipients]:
        recipients.append("bjohnson@heartlandsignal.com")

    msg = MIMEMultipart()
    msg['From'] = EMAIL_SENDER
    msg['To'] = ", ".join(recipients)

    clean_sub = title.replace(show_name, "").strip(" -:|")
    display_title = clean_sub if clean_sub else title
    msg['Subject'] = f"[AM950] {show_name} | {display_title}"

    msg.attach(MIMEText(body + f"\n\n---\nEpisode Link: {link}", 'plain'))

    with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30) as s:
        s.login(EMAIL_SENDER, EMAIL_PASSWORD)
        s.send_message(msg, to_addrs=recipients)
    print(f"Email sent successfully to {len(recipients)} recipient(s): {', '.join(recipients)}", flush=True)

def extract_topics(summary_text):
    match = re.search(r"13\.\s*KEY TOPICS INDEX:\s*\n*(.*?)(?=\n\n|\Z)", summary_text, re.DOTALL)
    if match:
        return match.group(1).replace("-", "").strip()
    return "General news and commentary"

def main():
    if not os.path.exists(PROCESSED_FILE):
        with open(PROCESSED_FILE, "w") as f:
            f.write("")

    with open(PROCESSED_FILE, "r") as f:
        done = set(line.strip() for line in f if line.strip())

    history = load_history()
    candidates = get_recent_episodes()
    pending = [ep for ep in candidates if ep["id"] not in done]

    if not pending:
        print("All target shows already processed. Exiting cleanly.", flush=True)
        return

    print(f"Found {len(pending)} new episode(s) to process.", flush=True)
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")

    for ep in pending:
        show_name = ep["show"]
        print(f"\n--- Processing: {show_name} - {ep['title']} ---", flush=True)
        chunks = download_and_prepare_audio(ep["mp3"])
        if chunks:
            try:
                past_episodes = history.get(show_name, [])
                summary = generate_summary(show_name, ep["title"], ep.get("notes", ""), past_episodes, chunks)
                send_email(show_name, ep["title"], summary, ep["id"])

                with open(PROCESSED_FILE, "a") as f:
                    f.write(ep["id"] + "\n")
                print(f"Recorded ID: {ep['id']}", flush=True)

                topics = extract_topics(summary)
                if show_name not in history:
                    history[show_name] = []
                history[show_name].append({
                    "date": today_str,
                    "title": ep["title"],
                    "topics": topics
                })
                history[show_name] = history[show_name][-15:]
                save_history(history)

            except Exception as e:
                print(f"Processing error: {e}", flush=True)
            finally:
                cleanup_audio()
        time.sleep(3)

    print("\nBatch process complete.", flush=True)

if __name__ == "__main__":
    main()
