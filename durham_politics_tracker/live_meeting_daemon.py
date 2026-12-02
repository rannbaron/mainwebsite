#!/usr/bin/env python3
"""
Real-Time Live Meeting Monitor, Audio ASR + Voiceprint Processor & Auto-Archiver
for Durham Politics Tracker (ALL Durham Governing Bodies & Committees).

Capabilities:
1. Continuously monitors ALL official Durham YouTube channels:
   - @CityofDurhamNC (City Council, Planning Commission, JCCPC, Joint City-County,
     BPAC, BOA, HPC, AHIC, CAC, SCAD, Council Procedures/Legislative, etc.)
   - @DCoWebmaster (BOCC, Joint BOCC-BOE, BOER, Board of Elections, DSS)
   - @durhampublicschoolsboardof2290 & @durhampublicschools (DPS Board of Education,
     Meet & Confer, Joint BOE/BOCC)
2. When ANY tracked meeting is live:
   - Activates `/durhampolitics/live_status.json` (`is_live: true`) so the
     'Live Meeting in Progress' tab appears on rannbar-on.com/durhampolitics.
   - Captures real-time audio directly from the live video stream via
     `yt-dlp` + `ffmpeg` (16kHz PCM) — NEVER relies on captions.
   - Transcribes rolling 20-second audio chunks via `faster-whisper` + WeSpeaker
     ResNet34-LM voiceprint diarization (strictly capped <= 6 CPU threads, nice 10).
   - Every 60 seconds, recomputes a dynamic executive summary, chronological topics,
     and observed motions/votes, writing `live_status.json` and pushing to GitHub Pages.
3. Upon meeting completion (and on periodic archive checks + GitHub Actions catch-up):
   - Uses `dual_transcriber.py` (audio ASR + captions reliability comparison + WeSpeaker
     voiceprint attribution) to archive into `durham_politics.db` (auto-creating missing
     `bodies` / annual `board_cohorts` rows cleanly).
   - Generates the Executive Summary PDF in `durhampolitics/summaries/`.
   - When running locally (against the full 226 MB DB):
     * Rebuilds BOTH legacy `durhampolitics/index.html` AND `/durhampolitics/beta/`
       (verified via `verify_beta_site()`).
     * Mirrors the archived meeting into `mainwebsite/durham_politics_tracker/durham_politics.db`
       so GitHub Actions stays synchronized and never re-archives it.
     * Pulls any meetings GitHub Actions archived while the laptop was asleep/offline,
       upgrades them with local WeSpeaker voiceprint diarization, and rebuilds `/beta/`.
   - Rebases and pushes cleanly to `origin/main`.
"""

import argparse
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np

# Enforce permanent laptop CPU cap (<= 6 total threads, low priority)
os.environ.setdefault("OMP_NUM_THREADS", "6")
os.environ.setdefault("MKL_NUM_THREADS", "6")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "6")
try:
    os.nice(10)
except OSError:
    pass

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR.parent) not in sys.path:
    sys.path.insert(0, str(BASE_DIR.parent))
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))
if "/home/rann/src" not in sys.path and Path("/home/rann/src").exists():
    sys.path.insert(0, "/home/rann/src")

from durham_politics_tracker.config import BODIES, DB_PATH, OUTPUT_DIR
from durham_politics_tracker.database import DurhamPoliticsDB
from durham_politics_tracker.dual_transcriber import transcribe_dual_pick_best
from durham_politics_tracker.scripts.build_pdfs_and_update_db import (
    SUMMARIES_DIR,
    build_meeting_pdf,
    format_seconds,
)
from durham_politics_tracker.site_generator import generate_durhampolitics_page
from durham_politics_tracker.stream_classifier import (
    CHANNEL_STREAMS,
    classify_stream,
    get_body_meta,
    parse_date_from_title,
)

try:
    from durham_politics_tracker.durham_officials import correct_transcript_names
except ImportError:
    from video_topic_summarizer.durham_officials import correct_transcript_names

YT_DLP = shutil.which("yt-dlp") or "/home/rann/.local/bin/yt-dlp"
WEBSITE_REPO = OUTPUT_DIR.parent
LIVE_STATUS_PATH = OUTPUT_DIR / "live_status.json"
CACHE_DIR = BASE_DIR / "transcripts_cache"
LOCK_PATH = BASE_DIR / ".cache" / "live_daemon.lock"
IS_GITHUB_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"
MIRROR_DB_PATH = WEBSITE_REPO / "durham_politics_tracker" / "durham_politics.db"
IS_FULL_LOCAL_DB = (not IS_GITHUB_ACTIONS) and (DB_PATH.resolve() != MIRROR_DB_PATH.resolve())

CATEGORY_RULES = [
    ("Budget & Taxes", ["budget", "tax", "appropriation", "audit", "fiscal", "finance", "bond", "million"]),
    ("Staff Compensation & Labor", ["salary", "pay", "supplement", "dae", "union", "wage", "worker", "classified"]),
    ("Zoning & Development (SCAD)", ["scad", "zoning", "rezoning", "annexation", "subdivision", "udo", "development", "comprehensive plan", "planning"]),
    ("Affordable Housing", ["housing", "affordable", "tenant", "eviction", "homeless", "encampment"]),
    ("Community Safety & HEART", ["heart", "police", "sheriff", "safety", "crime", "axon", "surveillance", "911"]),
    ("School Facilities & Closures", ["consolidation", "closure", "facility", "school", "campus", "mgt", "construction"]),
    ("Transit & Public Works", ["transit", "bus", "godurham", "sidewalk", "water", "sewer", "paving", "road", "bicycle", "pedestrian", "greenway"]),
]


def classify_category(text: str) -> str:
    tl = text.lower()
    for cat, kws in CATEGORY_RULES:
        if any(k in tl for k in kws):
            return cat
    return "Governance & Transparency"


def _extract_yt_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else ""


def _checkpoint_sqlite(db_path: Path) -> None:
    """Safely checkpoints SQLite WAL so read-only immutable=1 readers always see fresh rows."""
    try:
        conn = sqlite3.connect(str(db_path), timeout=120)
        conn.execute("PRAGMA busy_timeout=120000;")
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("PRAGMA journal_mode=DELETE;")
        except sqlite3.OperationalError:
            try:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
            except sqlite3.OperationalError:
                pass
        conn.close()
    except Exception as e:
        print(f"[SQLite] Checkpoint warning ({db_path.name}): {e}", flush=True)


def ensure_body_and_cohort(conn: sqlite3.Connection, body_id: str, date_str: str) -> Optional[str]:
    """Ensures `bodies` and `board_cohorts` contain a matching row for (body_id, date_str)."""
    meta = get_body_meta(body_id, BODIES)
    conn.execute(
        """
        INSERT OR IGNORE INTO bodies (
            id, name, short_name, acronym, portal_url, youtube_channel, description, total_seats
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            body_id,
            meta.get("name", body_id.upper()),
            meta.get("short_name", body_id.upper()),
            meta.get("acronym", body_id.upper()[:8]),
            meta.get("portal_url", ""),
            meta.get("youtube_channel", ""),
            meta.get("description", ""),
            int(meta.get("total_seats") or 7),
        ),
    )

    try:
        row = conn.execute(
            """
            SELECT id FROM board_cohorts
            WHERE body_id = ?
              AND start_date <= ?
              AND (end_date IS NULL OR end_date = '' OR end_date >= ?)
            ORDER BY start_date DESC
            LIMIT 1
            """,
            (body_id, date_str, date_str),
        ).fetchone()
        if row:
            return row[0]

        # Auto-create calendar-year cohort for committees/planning/joint boards entering a new year
        yr = date_str[:4] if len(date_str) >= 4 and date_str[:4].isdigit() else str(datetime.now().year)
        cid = f"{body_id}_{yr}"
        label = f"{yr} {meta.get('short_name', body_id.upper())}"
        conn.execute(
            """
            INSERT OR IGNORE INTO board_cohorts (id, body_id, label, start_date, end_date)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cid, body_id, label, f"{yr}-01-01", f"{yr}-12-31"),
        )
        return cid
    except sqlite3.OperationalError:
        return None


def git_pull_website() -> bool:
    """Safely pulls latest origin/main in WEBSITE_REPO before reading mirror DB or pushing."""
    try:
        res = subprocess.run(
            ["git", "-C", str(WEBSITE_REPO), "pull", "--rebase", "--autostash", "origin", "main"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        if res.returncode != 0:
            print(f"[GitPull] Warning: {(res.stderr or res.stdout).strip()[:200]}", flush=True)
            return False
        return True
    except Exception as e:
        print(f"[GitPull] Warning: {e}", flush=True)
        return False


def git_publish(paths: List[str], message: str) -> bool:
    try:
        existing_paths = [p for p in paths if (WEBSITE_REPO / p).exists()]
        if not existing_paths:
            return True
        subprocess.run(
            ["git", "-C", str(WEBSITE_REPO), "add", *existing_paths],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        diff = subprocess.run(["git", "-C", str(WEBSITE_REPO), "diff", "--cached", "--quiet"])
        if diff.returncode == 0:
            return True
        subprocess.run(
            ["git", "-C", str(WEBSITE_REPO), "commit", "-m", message],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        subprocess.run(
            ["git", "-C", str(WEBSITE_REPO), "pull", "--rebase", "--autostash", "origin", "main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
        subprocess.run(
            ["git", "-C", str(WEBSITE_REPO), "push", "origin", "main"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
        print(f"[GitPublish] Pushed: {message}", flush=True)
        # On GitHub Actions, GITHUB_TOKEN pushes don't trigger downstream push workflows,
        # so explicitly dispatch deploy_pages.yml to publish updated live_status.json / pages.
        if IS_GITHUB_ACTIONS and shutil.which("gh"):
            subprocess.run(
                ["gh", "workflow", "run", "deploy_pages.yml"],
                cwd=str(WEBSITE_REPO),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
            )
        return True
    except Exception as e:
        print(f"[GitPublish] Warning: {e}", flush=True)
        return False


def detect_live_meetings() -> List[Dict[str, Any]]:
    """Checks all official Durham YouTube channels for active live broadcasts across ALL bodies."""
    live_found = []
    seen_vids: Set[str] = set()
    for channel_key, url in CHANNEL_STREAMS.items():
        cmd = [YT_DLP, "--flat-playlist", "--dump-json", "--playlist-end", "10", "--no-warnings", url]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45)
            for line in res.stdout.splitlines():
                if not line.strip().startswith("{"):
                    continue
                data = json.loads(line)
                if data.get("live_status") != "is_live":
                    continue
                vid = data.get("id")
                title = data.get("title", "")
                if not vid or vid in seen_vids:
                    continue
                body_id = classify_stream(channel_key, title)
                if not body_id:
                    continue
                seen_vids.add(vid)
                meta = get_body_meta(body_id, BODIES)
                live_found.append({
                    "body_id": body_id,
                    "body_name": meta["name"],
                    "video_id": vid,
                    "video_url": f"https://www.youtube.com/watch?v={vid}",
                    "title": title,
                })
        except Exception as e:
            print(f"[LiveDetect] Warning for {channel_key}: {e}", flush=True)
    return live_found


def resolve_live_audio_url(video_url: str) -> Optional[str]:
    cf = os.environ.get("YT_COOKIES_FILE", "").strip()
    cookie_args = ["--cookies", cf] if (cf and Path(cf).exists()) else []
    cmds = [
        [YT_DLP, *cookie_args, "--remote-components", "ejs:github", "-g", "-f", "bestaudio/best", "--no-warnings", video_url],
    ]
    if not IS_GITHUB_ACTIONS:
        cmds.append([
            YT_DLP, "--cookies-from-browser", "firefox", "--remote-components", "ejs:github",
            "-g", "-f", "bestaudio/best", "--no-warnings", video_url,
        ])
    for cmd in cmds:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=45)
        if res.returncode == 0:
            urls = [u.strip() for u in res.stdout.splitlines() if u.strip().startswith("http")]
            if urls:
                return urls[-1]
    return None


def synthesize_live_summary(
    body_name: str,
    title: str,
    transcript_lines: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Dynamically synthesizes an executive summary, chronological topics so far,
    and observed motions/votes from the live/archived audio transcript.
    """
    if not transcript_lines:
        return {
            "executive_summary": f"Audio analysis active for {body_name} — {title}. Waiting for opening remarks...",
            "topics_so_far": [],
            "votes_so_far": [],
        }

    topic_triggers = re.compile(
        r"\b(item\s+(?:number\s+)?\d+|next\s+item|public\s+hearing|consent\s+agenda|"
        r"general\s+business\s+agenda|presentation\s+on|moving\s+on\s+to|budget\s+update|"
        r"rezoning|annexation|closed\s+session|public\s+comment|comprehensive\s+plan|"
        r"text\s+amendment|udo\s+amendment)\b",
        re.IGNORECASE,
    )
    vote_triggers = re.compile(
        r"\b(motion\s+(?:passes|carries|fails|approved|adopted)|passes\s+unanimously|"
        r"carries\s+\d+\s*(?:to|-)\s*\d+|passes\s+\d+\s*(?:to|-)\s*\d+|"
        r"all\s+(?:those\s+)?in\s+favor|so\s+moved|seconded\s+by)\b",
        re.IGNORECASE,
    )

    topics: List[Dict[str, Any]] = []
    votes: List[Dict[str, Any]] = []

    current_block: List[Dict[str, Any]] = []
    block_start = transcript_lines[0]["seconds"]
    block_title = "Opening Remarks & Call to Order"

    def flush_block(blk, start_s, blk_title):
        if not blk:
            return
        combined = " ".join(x["text"] for x in blk).strip()
        if len(combined) < 40:
            return
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", combined) if len(s.strip()) > 20]
        summary = " ".join(sents[:3])[:420]
        if len(summary) == 420:
            summary = summary.rsplit(" ", 1)[0] + "..."
        vote_note = ""
        for x in blk:
            if vote_triggers.search(x["text"]):
                vote_note = x["text"][:180]
                break
        topics.append({
            "title": blk_title,
            "category": classify_category(combined),
            "start_seconds": start_s,
            "timestamp_label": format_seconds(start_s),
            "discussion_summary": summary,
            "vote_summary": vote_note or "Ongoing discussion / no formal vote detected in segment",
        })

    for line in transcript_lines:
        txt = line["text"]
        sec = line["seconds"]
        m_top = topic_triggers.search(txt)
        if m_top and (sec - block_start >= 60 or len(current_block) >= 6):
            flush_block(current_block, block_start, block_title)
            current_block = [line]
            block_start = sec
            snippet = txt[m_top.start():m_top.start() + 70].strip(" ,.;:-")
            block_title = snippet[0].upper() + snippet[1:] if snippet else "Agenda Discussion"
        else:
            current_block.append(line)
            if sec - block_start >= 300 and len(current_block) >= 12:
                flush_block(current_block, block_start, block_title)
                current_block = []
                block_start = sec
                block_title = f"Continued Deliberation ({format_seconds(sec)})"

        if vote_triggers.search(txt):
            if not votes or (sec - votes[-1]["timestamp_seconds"]) >= 30:
                tally_m = re.search(r"\b(\d+)\s*(?:to|-)\s*(\d+)\b", txt, re.IGNORECASE)
                is_unam = "unanimous" in txt.lower()
                outcome = "Failed" if "fail" in txt.lower() else "Passed"
                tally = f"{tally_m.group(1)}-{tally_m.group(2)}" if tally_m else ("Unanimous" if is_unam else "Voice / Roll Call")
                ctx_lines = [x["text"] for x in current_block[-5:]]
                disc_ctx = " ".join(ctx_lines).strip()[:650]
                votes.append({
                    "item_title": block_title,
                    "outcome": outcome,
                    "tally": tally,
                    "timestamp_seconds": sec,
                    "timestamp_label": format_seconds(sec),
                    "discussion_detail": disc_ctx,
                    "notes": txt[:200],
                })

    flush_block(current_block, block_start, block_title)

    elapsed_min = max(1, int((transcript_lines[-1]["seconds"] - transcript_lines[0]["seconds"]) // 60))
    cat_counts: Dict[str, int] = {}
    for t in topics:
        cat_counts[t["category"]] = cat_counts.get(t["category"], 0) + 1
    top_cats = ", ".join(sorted(cat_counts, key=cat_counts.get, reverse=True)[:3]) or "General Governance"

    exec_summary = (
        f"Audio-verified analysis of {body_name} — {title} ({elapsed_min} min transcribed, "
        f"{len(transcript_lines)} speech segments). Primary areas covered: {top_cats}. "
        f"Identified {len(topics)} discussion segment(s) and {len(votes)} motion/vote cue(s)."
    )

    return {
        "executive_summary": exec_summary,
        "topics_so_far": topics,
        "votes_so_far": votes,
    }


def write_live_status(payload: Dict[str, Any], push: bool = True):
    LIVE_STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    LIVE_STATUS_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if push:
        git_publish(["durhampolitics/live_status.json"], f"Live meeting update: {payload.get('title') or 'offline'}")


def process_live_meeting(live_info: Dict[str, Any], model_size: str = "tiny.en", max_seconds: Optional[int] = None):
    """
    Captures live video audio in real time (no captions), runs faster-whisper ASR +
    WeSpeaker voiceprint diarization chunk-by-chunk, updates executive summary every
    60 seconds, and archives the completed meeting upon stream end.
    """
    from faster_whisper import WhisperModel

    body_id = live_info["body_id"]
    body_meta = get_body_meta(body_id, BODIES)
    vid = live_info["video_id"]
    video_url = live_info["video_url"]
    title = live_info["title"]
    today_str = parse_date_from_title(title) or datetime.now().strftime("%Y-%m-%d")
    started_at = datetime.now(timezone.utc).isoformat()

    print(f"[LiveDaemon] Starting real-time audio processing for {body_id.upper()}: {title} ({vid})", flush=True)
    model = WhisperModel(model_size, device="auto", compute_type="int8", cpu_threads=4)
    diarizer = None
    live_seg_records: List[Dict[str, Any]] = []
    try:
        from durham_politics_tracker.voiceprint_engine.diarizer import (
            MeetingSpeakerIdentifier,
            merge_speaker_turns,
            save_meeting_speaker_turns,
        )
        diarizer = MeetingSpeakerIdentifier(body_id=body_id, meeting_date=today_str)
    except Exception as e:
        print(f"[LiveDaemon] Voiceprint diarizer unavailable ({e}); continuing ASR without live speaker tags.", flush=True)

    transcript_lines: List[Dict[str, Any]] = []
    status_payload = {
        "is_live": True,
        "body_id": body_id,
        "body_name": body_meta["name"],
        "video_id": vid,
        "video_url": video_url,
        "title": title,
        "started_at": started_at,
        "summary_updated_at": started_at,
        "transcript_updated_at": started_at,
        "executive_summary": f"Connected to live {body_meta['name']} stream. Real-time audio ASR initializing...",
        "topics_so_far": [],
        "votes_so_far": [],
        "debates_so_far": [],
        "transcript_lines": [],
        "source_mode": "realtime_audio_asr",
    }
    write_live_status(status_payload, push=True)

    stream_url = resolve_live_audio_url(video_url)
    if not stream_url:
        print(f"[LiveDaemon] Could not resolve live audio stream URL for {video_url}", flush=True)
        status_payload["is_live"] = False
        write_live_status(status_payload, push=True)
        return

    ff_cmd = [
        "ffmpeg", "-nostdin", "-loglevel", "error", "-threads", "2",
        "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
        "-i", stream_url,
        "-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le", "-ar", "16000", "-",
    ]
    proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    chunk_seconds = 20
    bytes_per_chunk = 16000 * 2 * chunk_seconds
    elapsed_audio_sec = 0
    last_summary_push = time.time()
    start_wall = time.time()

    try:
        while True:
            if max_seconds and (time.time() - start_wall) >= max_seconds:
                break
            raw = proc.stdout.read(bytes_per_chunk)
            if not raw or len(raw) < 16000 * 2:
                break

            audio_np = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
            segments, _ = model.transcribe(audio_np, vad_filter=True)
            for seg in segments:
                txt = correct_transcript_names(seg.text.strip())
                if txt:
                    ts_sec = int(elapsed_audio_sec + seg.start)
                    spk_lbl, spk_role, spk_score = ("", "unknown", 0.0)
                    if diarizer is not None:
                        a0 = max(0, int(seg.start * 16000))
                        a1 = min(len(audio_np), int(seg.end * 16000))
                        spk_lbl, spk_role, spk_score = diarizer.identify_segment(audio_np[a0:a1], txt, elapsed_audio_sec + seg.start)
                        live_seg_records.append({
                            "start": float(elapsed_audio_sec + seg.start),
                            "end": float(elapsed_audio_sec + seg.end),
                            "speaker": spk_lbl,
                            "role": spk_role,
                            "score": spk_score,
                            "text": txt,
                        })
                    entry = {
                        "seconds": ts_sec,
                        "timestamp": format_seconds(ts_sec),
                        "text": txt,
                    }
                    if spk_lbl and spk_lbl != "Unknown":
                        entry["speaker"] = spk_lbl
                        entry["speaker_role"] = spk_role
                    transcript_lines.append(entry)

            elapsed_audio_sec += chunk_seconds
            now_iso = datetime.now(timezone.utc).isoformat()
            status_payload["transcript_lines"] = transcript_lines[-400:]
            status_payload["speakers_heard"] = sorted({l["speaker"] for l in transcript_lines if l.get("speaker")})
            status_payload["transcript_updated_at"] = now_iso

            if (time.time() - last_summary_push) >= 60.0:
                synth = synthesize_live_summary(body_meta["name"], title, transcript_lines)
                status_payload.update(synth)
                status_payload["summary_updated_at"] = now_iso
                write_live_status(status_payload, push=True)
                last_summary_push = time.time()
            else:
                write_live_status(status_payload, push=False)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()

    out_dir = CACHE_DIR / body_id
    out_dir.mkdir(parents=True, exist_ok=True)
    full_txt = "\n".join(
        f"[{l['timestamp']}] [{l['speaker']}] {l['text']}" if l.get("speaker") else f"[{l['timestamp']}] {l['text']}"
        for l in transcript_lines
    )
    if full_txt:
        (out_dir / f"{vid}.audio.txt").write_text(full_txt, encoding="utf-8")
        (out_dir / f"{vid}.txt").write_text(full_txt, encoding="utf-8")
    if diarizer is not None and live_seg_records:
        try:
            merged_turns = merge_speaker_turns(live_seg_records)
            (out_dir / f"{vid}.speakers.json").write_text(json.dumps(merged_turns, indent=2), encoding="utf-8")
            save_meeting_speaker_turns(body_id, vid, merged_turns, date_str=today_str)
            diarizer.flush_repeat_speaker_promotions(vid)
        except Exception as e:
            print(f"[LiveDaemon] Speaker turn save warning: {e}", flush=True)

    status_payload["is_live"] = False
    write_live_status(status_payload, push=False)
    archive_completed_meeting(body_id, vid, title, video_url, transcript_lines, date_str=today_str)


def _write_meeting_into_db(
    db: DurhamPoliticsDB,
    body_id: str,
    meeting_id: str,
    title: str,
    date_str: str,
    video_url: str,
    dur_str: str,
    synth: Dict[str, Any],
) -> None:
    """Inserts/updates a meeting, its body/cohort metadata, agenda items, and votes into `db`."""
    with db.get_connection() as conn:
        conn.execute("PRAGMA busy_timeout=120000;")
        cohort_id = ensure_body_and_cohort(conn, body_id, date_str)

    db.insert_meeting({
        "id": meeting_id,
        "body_id": body_id,
        "title": title,
        "meeting_type": "Work Session" if "work session" in title.lower() else "Regular Meeting",
        "date": date_str,
        "video_url": video_url,
        "duration": dur_str,
        "executive_summary": synth["executive_summary"],
        "tags": list({t["category"] for t in synth["topics_so_far"]})[:3] or ["Governance & Transparency"],
        "summary_pdf_url": f"/durhampolitics/summaries/{meeting_id}.pdf",
        "cohort_id": cohort_id,
    })

    with db.get_connection() as conn:
        conn.execute("PRAGMA busy_timeout=120000;")
        conn.execute(
            "UPDATE meetings SET summary_pdf_url = ?, cohort_id = COALESCE(cohort_id, ?) WHERE id = ?",
            (f"/durhampolitics/summaries/{meeting_id}.pdf", cohort_id, meeting_id),
        )
        conn.execute("DELETE FROM agenda_items WHERE meeting_id = ?", (meeting_id,))
        for idx, t in enumerate(synth["topics_so_far"], 1):
            conn.execute(
                """
                INSERT OR REPLACE INTO agenda_items (
                    id, meeting_id, item_number, title, category,
                    description, discussion_summary, start_seconds, timestamp_label, vote_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"ag_{meeting_id}_{idx:02d}", meeting_id, f"Topic {idx}",
                    t["title"], t["category"], "", t["discussion_summary"],
                    t["start_seconds"], t["timestamp_label"], t["vote_summary"],
                ),
            )
        for idx, v in enumerate(synth["votes_so_far"], 1):
            vid_row = f"v_{meeting_id}_{idx:02d}"
            db.insert_vote({
                "id": vid_row,
                "meeting_id": meeting_id,
                "body_id": body_id,
                "item_title": v["item_title"],
                "outcome": v["outcome"],
                "tally": v["tally"],
                "ayes": ["All present members"] if v["outcome"] == "Passed" else [],
                "nays": [],
                "notes": v.get("notes", ""),
                "category": classify_category(v["item_title"]),
            })
            conn.execute(
                "UPDATE votes SET timestamp_seconds = ?, timestamp_label = ?, discussion_detail = ? WHERE id = ?",
                (v["timestamp_seconds"], v["timestamp_label"], v.get("discussion_detail", ""), vid_row),
            )


def _rebuild_beta_site_if_local() -> bool:
    """Rebuilds and verifies /durhampolitics/beta/ when running locally against the full DB."""
    if not IS_FULL_LOCAL_DB:
        return False
    try:
        from durham_politics_tracker.beta_site_generator import generate_beta_site
        from durham_politics_tracker.scripts.build_beta_site import verify_beta_site

        beta_dir = OUTPUT_DIR / "beta"
        info = generate_beta_site(beta_dir=beta_dir, min_meetings=1)
        print(
            f"[BetaRebuild] Built {info['terms_generated']} terms, "
            f"{info['meetings_indexed']} meetings, {info['clips_indexed']} clips.",
            flush=True,
        )
        rc = verify_beta_site(beta_dir)
        if rc != 0:
            print("[BetaRebuild] WARNING: verify_beta_site returned non-zero!", flush=True)
            return False
        return True
    except Exception as e:
        print(f"[BetaRebuild] Warning: {e}", flush=True)
        return False


def archive_completed_meeting(
    body_id: str,
    vid: str,
    title: str,
    video_url: str,
    transcript_lines: List[Dict[str, Any]],
    date_str: Optional[str] = None,
    push: bool = True,
) -> str:
    """
    Archives a completed meeting into durham_politics.db, mirrors into mainwebsite DB
    (if running locally), builds its Executive Summary PDF, rebuilds legacy + /beta/
    sites, and pushes to origin/main.
    """
    date_str = date_str or parse_date_from_title(title) or datetime.now().strftime("%Y-%m-%d")
    meeting_id = f"{body_id}_{date_str.replace('-', '_')}_{vid}"
    body_meta = get_body_meta(body_id, BODIES)
    synth = synthesize_live_summary(body_meta["name"], title, transcript_lines)
    dur_sec = transcript_lines[-1]["seconds"] if transcript_lines else 0
    dur_str = f"{dur_sec // 3600}h {(dur_sec % 3600) // 60:02d}m" if dur_sec >= 3600 else f"{max(1, dur_sec // 60)}m"

    db = DurhamPoliticsDB()
    _write_meeting_into_db(db, body_id, meeting_id, title, date_str, video_url, dur_str, synth)
    _checkpoint_sqlite(DB_PATH)

    # Mirror into mainwebsite's embedded DB when running locally so GitHub Actions knows it's archived
    if IS_FULL_LOCAL_DB and MIRROR_DB_PATH.exists():
        try:
            mirror_db = DurhamPoliticsDB(db_path=MIRROR_DB_PATH)
            _write_meeting_into_db(mirror_db, body_id, meeting_id, title, date_str, video_url, dur_str, synth)
            _checkpoint_sqlite(MIRROR_DB_PATH)
            print(f"[Archive] Mirrored {meeting_id} into {MIRROR_DB_PATH.name}.", flush=True)
        except Exception as e:
            print(f"[Archive] Mirror DB warning: {e}", flush=True)

    # Build Executive Summary PDF (works for core 7 bodies AND all committee bodies)
    dataset = db.export_full_dataset()
    SUMMARIES_DIR.mkdir(parents=True, exist_ok=True)
    pdf_path = SUMMARIES_DIR / f"{meeting_id}.pdf"
    matched_mtg = next((m for m in dataset["meetings"] if m["id"] == meeting_id), None)
    if matched_mtg:
        build_meeting_pdf(matched_mtg, pdf_path)
        print(f"[Archive] Built Executive Summary PDF: {pdf_path.name}", flush=True)

    # Rebuild legacy site safely:
    # - On GitHub Actions: run generate_durhampolitics_page() directly against the repo DB (only for core 3 legacy bodies).
    # - Locally: run mainwebsite's own site_generator against MIRROR_DB_PATH so legacy index.html never mixes schemas with the 226 MB DB.
    legacy_rebuilt = False
    if body_id in ("city", "bocc", "dps"):
        try:
            if IS_FULL_LOCAL_DB and MIRROR_DB_PATH.exists():
                env = dict(os.environ)
                env["PYTHONPATH"] = str(WEBSITE_REPO)
                env["DURHAM_OUTPUT_DIR"] = str(OUTPUT_DIR)
                res_leg = subprocess.run(
                    [sys.executable, "-m", "durham_politics_tracker.site_generator"],
                    cwd=str(WEBSITE_REPO),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=180,
                )
                legacy_rebuilt = (res_leg.returncode == 0)
                if not legacy_rebuilt:
                    print(f"[Archive] Legacy site rebuild warning: {res_leg.stderr.strip()[:200]}", flush=True)
            else:
                generate_durhampolitics_page()
                legacy_rebuilt = True
        except Exception as e:
            print(f"[Archive] Legacy site rebuild warning: {e}", flush=True)

    # Update /durhampolitics/beta/:
    # - Locally (against full 226 MB DB): full rebuild & verify via build_beta_site
    # - In the cloud (GitHub Actions, zero laptop dependency): incremental JSON updater
    beta_rebuilt = False
    beta_incremental_paths: List[str] = []
    if IS_FULL_LOCAL_DB:
        beta_rebuilt = _rebuild_beta_site_if_local()
    elif matched_mtg:
        try:
            from durham_politics_tracker.beta_incremental_updater import update_beta_for_meeting
            beta_incremental_paths = update_beta_for_meeting(OUTPUT_DIR / "beta", matched_mtg, SUMMARIES_DIR)
            if beta_incremental_paths:
                print(f"[BetaIncremental] Updated {len(beta_incremental_paths)} beta file(s) in cloud.", flush=True)
        except Exception as e:
            print(f"[BetaIncremental] Warning: {e}", flush=True)

    if push:
        publish_paths = [
            "durhampolitics/live_status.json",
            f"durhampolitics/summaries/{meeting_id}.pdf",
            "durhampolitics/summaries/index.html",
        ]
        if legacy_rebuilt:
            publish_paths.extend([
                "durhampolitics.html",
                "durhampolitics/index.html",
                "durhampolitics/live.html",
                "durhampolitics/durham_politics_data.json",
            ])
        if beta_rebuilt:
            publish_paths.append("durhampolitics/beta")
        elif beta_incremental_paths:
            publish_paths.extend(beta_incremental_paths)
        if MIRROR_DB_PATH.exists():
            publish_paths.append("durham_politics_tracker/durham_politics.db")
        git_publish(publish_paths, f"Archive {body_id.upper()} meeting: {title}")

    return meeting_id


def _parse_transcript_lines(best_text: str) -> List[Dict[str, Any]]:
    lines = []
    for ln in best_text.splitlines():
        m = re.match(r"\[(\d{2}:\d{2}:\d{2})\]\s*(?:\[([^\]]+)\]\s*)?(.*)", ln)
        if m:
            h, mi, s = map(int, m.group(1).split(":"))
            entry: Dict[str, Any] = {
                "seconds": h * 3600 + mi * 60 + s,
                "timestamp": m.group(1),
                "text": m.group(3),
            }
            if m.group(2):
                entry["speaker"] = m.group(2)
            lines.append(entry)
    return lines


def sync_from_github_archive(lookback_days: int = 30) -> int:
    """
    Local-only catch-up: pulls origin/main in mainwebsite, finds any meeting archived by
    GitHub Actions into `mainwebsite/durham_politics_tracker/durham_politics.db` that is
    not yet in the full local 226 MB DB (or is missing WeSpeaker speaker turns), upgrades
    it locally with dual audio+captions + WeSpeaker voiceprints, and rebuilds /beta/.
    """
    if not IS_FULL_LOCAL_DB or not MIRROR_DB_PATH.exists():
        return 0

    git_pull_website()
    cutoff = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    try:
        mconn = sqlite3.connect(f"file:{MIRROR_DB_PATH}?mode=ro&immutable=1", uri=True)
        mconn.row_factory = sqlite3.Row
        gh_rows = mconn.execute(
            "SELECT id, body_id, title, date, video_url FROM meetings WHERE date >= ? AND COALESCE(video_url, '') != ''",
            (cutoff,),
        ).fetchall()
        mconn.close()
    except Exception as e:
        print(f"[SyncGH] Could not read mirror DB: {e}", flush=True)
        return 0

    db = DurhamPoliticsDB()
    with db.get_connection() as conn:
        local_vids = {
            _extract_yt_id(r[0]) for r in conn.execute("SELECT video_url FROM meetings WHERE video_url IS NOT NULL").fetchall()
        }
        try:
            diarized_vids = {
                r[0] for r in conn.execute("SELECT DISTINCT video_id FROM meeting_speaker_turns").fetchall()
            }
        except sqlite3.OperationalError:
            diarized_vids = set()

    synced = 0
    for row in gh_rows:
        vid = _extract_yt_id(row["video_url"])
        if not vid:
            continue
        needs_ingest = vid not in local_vids
        needs_diarize = (row["date"] >= "2026-12-01") and (vid not in diarized_vids)
        if not needs_ingest and not needs_diarize:
            continue
        print(
            f"[SyncGH] Upgrading GitHub-archived meeting locally with WeSpeaker + /beta/: "
            f"{row['body_id'].upper()} | {row['date']} | {row['title']} ({vid})",
            flush=True,
        )
        best_text, _meta = transcribe_dual_pick_best(
            row["body_id"], vid, row["video_url"], duration_sec=0, meeting_date=row["date"]
        )
        if not best_text:
            continue
        lines = _parse_transcript_lines(best_text)
        archive_completed_meeting(
            row["body_id"], vid, row["title"], row["video_url"], lines, date_str=row["date"], push=True
        )
        local_vids.add(vid)
        diarized_vids.add(vid)
        synced += 1
    return synced


def scan_and_archive_newly_finished_meetings(lookback_days: int = 21) -> int:
    """Checks ALL official Durham channels for recently ended meetings not yet in DB."""
    cutoff_date = (datetime.now() - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    db = DurhamPoliticsDB()
    with db.get_connection() as conn:
        rows = conn.execute("SELECT body_id, date, video_url FROM meetings WHERE video_url IS NOT NULL").fetchall()
        existing_urls: Set[str] = set()
        existing_vids: Set[str] = set()
        existing_body_dates: Set[Tuple[str, str]] = set()
        for r in rows:
            u = r[2] or ""
            existing_urls.add(u)
            vid_ex = _extract_yt_id(u)
            if vid_ex:
                existing_vids.add(vid_ex)
            if r[0] and r[1]:
                existing_body_dates.add((r[0], r[1]))

    archived_count = 0
    for channel_key, url in CHANNEL_STREAMS.items():
        cmd = [YT_DLP, "--flat-playlist", "--dump-json", "--playlist-end", "15", "--no-warnings", url]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
            for line in res.stdout.splitlines():
                if not line.strip().startswith("{"):
                    continue
                data = json.loads(line)
                if data.get("live_status") in ("is_live", "is_upcoming") or not data.get("duration"):
                    continue
                vid = data.get("id")
                title = data.get("title", "")
                if not vid:
                    continue
                body_id = classify_stream(channel_key, title)
                if not body_id:
                    continue
                vurl = f"https://www.youtube.com/watch?v={vid}"
                if vurl in existing_urls or vid in existing_vids:
                    continue
                raw_ud = str(data.get("upload_date") or "")
                mdate = parse_date_from_title(title, upload_date=raw_ud)
                if not mdate:
                    # Fetch exact upload_date via single-video metadata when title has no date
                    try:
                        mres = subprocess.run(
                            [YT_DLP, "--print", "%(upload_date)s", "--no-warnings", vurl],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=30,
                        )
                        ud = (mres.stdout or "").strip()
                        if len(ud) == 8 and ud.isdigit():
                            mdate = f"{ud[:4]}-{ud[4:6]}-{ud[6:8]}"
                    except Exception:
                        pass
                if not mdate:
                    mdate = datetime.now().strftime("%Y-%m-%d")
                if mdate < cutoff_date:
                    continue
                # Skip same-date mirror streams on main @durhampublicschools channel if BOE already archived
                if channel_key == "dps_main_channel" and (body_id, mdate) in existing_body_dates:
                    continue

                print(
                    f"[AutoArchive] Newly completed meeting detected: {body_id.upper()} | {mdate} | {title} ({vid})",
                    flush=True,
                )
                best_text, _meta = transcribe_dual_pick_best(
                    body_id, vid, vurl, duration_sec=data.get("duration") or 0, meeting_date=mdate
                )
                if not best_text:
                    print(f"[AutoArchive] WARNING: Dual transcription produced no text for {vid}", flush=True)
                    continue
                lines = _parse_transcript_lines(best_text)
                archive_completed_meeting(body_id, vid, title, vurl, lines, date_str=mdate, push=True)
                existing_urls.add(vurl)
                existing_vids.add(vid)
                existing_body_dates.add((body_id, mdate))
                archived_count += 1
        except Exception as e:
            print(f"[AutoArchive] Warning for {channel_key}: {e}", flush=True)
    return archived_count


def _acquire_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        return fh
    except BlockingIOError:
        fh.close()
        return None


def main():
    parser = argparse.ArgumentParser(description="Durham Politics Tracker Real-Time Live Meeting Daemon (All Bodies)")
    parser.add_argument("--once", action="store_true", help="Run a single live + sync + archive check cycle")
    parser.add_argument("--daemon", action="store_true", help="Run continuously in the background")
    parser.add_argument("--poll-seconds", type=int, default=60, help="Seconds between live checks (default: 60)")
    parser.add_argument("--lookback-days", type=int, default=21, help="Auto-archive lookback window in days (default: 21)")
    args = parser.parse_args()

    lock_fh = _acquire_lock()
    if lock_fh is None:
        print("[LiveDaemon] Another instance is already running; exiting cleanly.", flush=True)
        return

    try:
        if args.once or not args.daemon:
            if IS_FULL_LOCAL_DB:
                sync_from_github_archive(lookback_days=max(args.lookback_days, 30))
            live_list = detect_live_meetings()
            if live_list:
                process_live_meeting(live_list[0])
            else:
                print("[LiveDaemon] No meeting currently live.", flush=True)
                n = scan_and_archive_newly_finished_meetings(lookback_days=args.lookback_days)
                print(f"[LiveDaemon] Archive scan finished ({n} new meeting(s) archived).", flush=True)
            return

        print(f"[LiveDaemon] Continuous monitor started across ALL Durham bodies (polling every {args.poll_seconds}s)...", flush=True)
        last_archive_scan = 0.0
        while True:
            live_list = detect_live_meetings()
            if live_list:
                process_live_meeting(live_list[0])
                last_archive_scan = time.time()
            elif (time.time() - last_archive_scan) >= 900:
                if IS_FULL_LOCAL_DB:
                    sync_from_github_archive(lookback_days=max(args.lookback_days, 30))
                scan_and_archive_newly_finished_meetings(lookback_days=args.lookback_days)
                last_archive_scan = time.time()
            time.sleep(args.poll_seconds)
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
            lock_fh.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
