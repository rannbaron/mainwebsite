#!/usr/bin/env python3
"""
NCGA live meeting recorder (14 official Icecast rooms + YouTube-only remote meetings).

Reads the official schedule from ncleg.gov (/Streaming + /LegislativeCalendar), and for each
scheduled House/Senate floor session or committee meeting records the room's live audio
(`audio1..audio9.ncleg.gov/<room>`, Icecast MP3 ~39 kbps, stream copy = ~0% CPU) from a few
minutes before the start until the room has been silent for 15 minutes (or a hard cap).
Floor sessions additionally log the live chamber bill board
(dashboard.ncleg.gov/api/Services/ChamberDisplayText/<biennium>/<H|S>) with second offsets,
giving an exact bill-on-the-floor timeline for later segmentation.

Modes:
  --schedule                 Print parsed upcoming events + resolved stream URLs.
  --once                     Record every event starting in [now-60m, now+14m] (or capped & resumable),
                             then exit. Designed for GitHub Actions cron (stdlib + ffmpeg only).
  --daemon                   Local always-on loop (refresh schedule every 10 min).
  --upload-release           (with --once) Upload MP3 + JSON sidecars as GitHub Release assets
                             (tag ncga-audio-YYYY-MM) via `gh`, and use release markers for dedupe.
  --test-room ROOM --seconds N   Record N seconds from one room (smoke test).

Output: <out-dir>/<YYYY-MM-DD>/<YYYY-MM-DD>_<room>_<HHMM>_<slug>.partN.mp3 + .json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UA = "Mozilla/5.0 (X11; Linux x86_64) nc_politics_tracker recorder (rb6@duke.edu)"
BASE = "https://www.ncleg.gov"
DEFAULT_OUT = Path(__file__).resolve().parent.parent / "recordings"

ROOM_STREAMS = {
    "house": "https://audio1.ncleg.gov/house",
    "senate": "https://audio2.ncleg.gov/senate",
    "1027": "https://audio3.ncleg.gov/1027",
    "1124": "https://audio4.ncleg.gov/1124",
    "1228": "https://audio5.ncleg.gov/1228",
    "1425": "https://audio6.ncleg.gov/1425",
    "414": "https://audio7.ncleg.gov/414",
    "415": "https://audio8.ncleg.gov/415",
    "421": "https://audio9.ncleg.gov/421",
    "422": "https://audio9.ncleg.gov/422",
    "423": "https://audio9.ncleg.gov/423",
    "544": "https://audio9.ncleg.gov/544",
    "643": "https://audio9.ncleg.gov/643",
    "auditorium": "https://audio9.ncleg.gov/auditorium",
    "press": "https://audio9.ncleg.gov/press",
}

SILENCE_DB = -48.0          # mean_volume below this over a check window = silent (idle room ≈ -57 dB, speech ≈ -25..-35 dB)
SPEECH_TRIGGER_DB = -45.0   # unscheduled room probe above this triggers ad-hoc pop-up recording
CHECK_EVERY_SEC = 300       # loudness check cadence
SILENT_CHECKS_TO_STOP = 3   # 3 x 5 min = 15 min of silence
MIN_AFTER_START_SEC = 20 * 60
PRE_ROLL_SEC = 180


def log(msg: str) -> None:
    print(f"[{datetime.now(ET).strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def fetch(url: str, timeout: int = 60) -> str:
    for i in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", errors="ignore")
        except Exception as e:
            if i == 2:
                raise
            time.sleep(5 * (i + 1))
    return ""


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s or ""))).strip()


def biennium(dt: datetime) -> str:
    return str(dt.year if dt.year % 2 == 1 else dt.year - 1)


def resolve_room(location: str, title: str) -> Optional[str]:
    loc = f"{location} {title}".lower()
    if re.search(r"\bhouse\b", location.lower()) and ("session" in loc or location.strip().lower() == "house"):
        return "house"
    if "senate" in location.lower() and ("session" in loc or "audio" in location.lower() or location.strip().lower() == "senate"):
        return "senate"
    m = re.search(r"\b(1027|1124|1228|1425|414|415|421|422|423|544|643)\b", location)
    if m:
        return m.group(1)
    if "auditorium" in loc:
        return "auditorium"
    if "press" in location.lower():
        return "press"
    return None


def parse_schedule_html(body: str) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for day_blk in re.split(r'<div class="row cal-event-day">', body)[1:]:
        dm = re.search(r'cal-event-day-full">\s*([^<]+?)\s*<', day_blk)
        if not dm:
            continue
        day_str = dm.group(1).strip()
        for ev in re.split(r'<div class="cal-event row">', day_blk)[1:]:
            tm = re.search(r"\b(\d{1,2}:\d{2}\s*[AP]M)\b", ev)
            cols = re.findall(r'<div class="col-12[^"]*order-[^"]*">([\s\S]*?)</div>', ev)
            if not tm:
                continue
            try:
                start = datetime.strptime(f"{day_str} {tm.group(1)}", "%A, %B %d, %Y %I:%M %p").replace(tzinfo=ET)
            except ValueError:
                continue
            title_html = cols[1] if len(cols) > 1 else ev
            title = clean(title_html)
            loc_html = cols[2] if len(cols) > 2 else ""
            lm = re.search(r'title="Event details"[^>]*>([^<]+)</a>|<a[^>]+class="me-2"[^>]*>([^<]+)</a>', loc_html)
            if not lm:
                lm = re.search(r'<a[^>]*>([^<]+)</a>', loc_html)
            location = clean((lm.group(1) or (lm.group(2) if lm.lastindex and lm.lastindex >= 2 else "")) if lm else loc_html)
            evm = re.search(r"/LegislativeCalendarEvent/(\d+)", ev)
            has_stream = "fa-signal-stream" in ev
            room = resolve_room(location, title)
            slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "meeting"
            key = f"{start.strftime('%Y-%m-%d')}_{room or 'remote'}_{start.strftime('%H%M')}"
            events.append({
                "key": key, "start": start.isoformat(), "title": title, "location": location, "room": room,
                "stream_url": ROOM_STREAMS.get(room) if room else None,
                "event_id": evm.group(1) if evm else "", "has_stream_badge": has_stream, "slug": slug,
            })
    return events


def load_schedule() -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    for url in (f"{BASE}/Streaming", f"{BASE}/LegislativeCalendar"):
        try:
            for e in parse_schedule_html(fetch(url)):
                if e["key"] in merged:
                    prev = merged[e["key"]]
                    if e["title"] not in prev["title"]:
                        prev["title"] += f" | {e['title']}"
                    prev["has_stream_badge"] |= e["has_stream_badge"]
                    prev["event_id"] = prev["event_id"] or e["event_id"]
                else:
                    merged[e["key"]] = e
        except Exception as ex:
            log(f"[warn] schedule fetch {url}: {ex}")
    return sorted(merged.values(), key=lambda x: x["start"])


def youtube_for_event(event_id: str) -> Optional[str]:
    if not event_id:
        return None
    try:
        body = fetch(f"{BASE}/LegislativeCalendarEvent/{event_id}")
    except Exception:
        return None
    m = re.search(r"(?:youtube\.com/(?:embed/|watch\?v=|live/)|youtu\.be/)([A-Za-z0-9_-]{11})", body)
    return f"https://www.youtube.com/watch?v={m.group(1)}" if m else None


def max_volume_tail(path: Path, seconds: int = 240) -> Optional[float]:
    if not path.exists() or path.stat().st_size < 20000:
        return None
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-sseof", f"-{seconds}", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120,
        )
        m = re.search(r"mean_volume:\s*(-?[\d.]+|-inf) dB", r.stderr)
        if m:
            return -120.0 if m.group(1) == "-inf" else float(m.group(1))
    except Exception:
        pass
    return None


class ChamberBoardLogger(threading.Thread):
    def __init__(self, chamber: str, t0: float, out: List[Dict[str, Any]], stop: threading.Event):
        super().__init__(daemon=True)
        self.url = f"https://dashboard.ncleg.gov/api/Services/ChamberDisplayText/{biennium(datetime.now(ET))}/{chamber}"
        self.t0, self.out, self.stop_ev, self.last = t0, out, stop, None

    def run(self) -> None:
        while not self.stop_ev.is_set():
            try:
                raw = fetch(self.url, timeout=20)
                raw = json.loads(raw) if raw.strip().startswith('"') else raw
                raw = re.sub(r"<style[\s\S]*?</style>", " ", raw, flags=re.I)
                raw = re.sub(r"^[\s\S]*?\}\s*(?=[A-Z])", "", raw) if "{" in raw[:200] and "<" not in raw[:5] else raw
                txt = clean(raw)
                if txt and txt != self.last:
                    self.last = txt
                    self.out.append({"t": round(time.time() - self.t0, 1), "wall": datetime.now(ET).isoformat(timespec="seconds"), "board": txt[:600]})
            except Exception:
                pass
            self.stop_ev.wait(30)


def record_event(ev: Dict[str, Any], out_dir: Path, hard_cap_sec: int, part: int = 1) -> Dict[str, Any]:
    start = datetime.fromisoformat(ev["start"])
    day_dir = out_dir / start.strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{ev['key']}_{ev['slug']}.part{part}"
    mp3 = day_dir / f"{stem}.mp3"
    meta_path = day_dir / f"{stem}.json"
    board: List[Dict[str, Any]] = []
    stop_ev = threading.Event()
    t0 = time.time()
    source = ev.get("stream_url")
    yt = None
    if not source:
        yt = youtube_for_event(ev.get("event_id", ""))
        source = yt
    if not source:
        log(f"[skip] {ev['key']} no stream resolvable ({ev['location']})")
        return {"status": "no_stream", **ev}

    if yt:
        cmd = ["yt-dlp", "-f", "bestaudio", "--no-part", "-o", str(mp3.with_suffix(".%(ext)s")), yt]
    else:
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-reconnect", "1", "-reconnect_streamed", "1",
               "-reconnect_delay_max", "30", "-i", source, "-c", "copy", "-f", "mp3", str(mp3)]
    log(f"[rec] {ev['key']} -> {mp3.name} via {source}")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if ev.get("room") in ("house", "senate"):
        ChamberBoardLogger("H" if ev["room"] == "house" else "S", t0, board, stop_ev).start()

    silent = 0
    status = "done"
    try:
        while True:
            time.sleep(15)
            if proc.poll() is not None:
                status = "stream_ended"
                break
            elapsed = time.time() - t0
            if elapsed >= hard_cap_sec:
                status = "capped"
                break
            if not yt and int(elapsed) // CHECK_EVERY_SEC != int(elapsed - 15) // CHECK_EVERY_SEC:
                since_start = (datetime.now(ET) - start).total_seconds()
                mv = max_volume_tail(mp3, CHECK_EVERY_SEC - 30)
                silent = silent + 1 if (mv is not None and mv < SILENCE_DB) else 0
                log(f"[chk] {ev['key']} {elapsed/60:.0f}m mean_vol={mv} silent_checks={silent}")
                if since_start > MIN_AFTER_START_SEC and silent >= SILENT_CHECKS_TO_STOP:
                    status = "done"
                    break
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
        stop_ev.set()

    produced = mp3 if mp3.exists() else next(iter(sorted(day_dir.glob(f"{stem}.*"))), mp3)
    meta = {
        **ev, "part": part, "status": status, "file": produced.name,
        "bytes": produced.stat().st_size if produced.exists() else 0,
        "recorded_from": datetime.fromtimestamp(t0, ET).isoformat(timespec="seconds"),
        "recorded_to": datetime.now(ET).isoformat(timespec="seconds"),
        "duration_sec": round(time.time() - t0), "source": source, "chamber_board_timeline": board,
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    log(f"[done] {ev['key']} status={status} {meta['bytes']/1e6:.1f} MB {meta['duration_sec']/60:.0f} min")
    return meta


# ---------------------------------------------------------------- GitHub release helpers
def gh_tag(dt: datetime) -> str:
    return f"ncga-audio-{dt.strftime('%Y-%m')}"


def gh(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=check)


def gh_assets(tag: str) -> Dict[str, str]:
    r = gh("release", "view", tag, "--json", "assets")
    if r.returncode != 0:
        gh("release", "create", tag, "--title", f"NCGA live audio {tag[-7:]}", "--notes",
           "Automated NC General Assembly room recordings (ncleg.gov Icecast). Private research archive.", "--prerelease")
        return {}
    return {a["name"]: a.get("url", "") for a in json.loads(r.stdout).get("assets", [])}


def gh_marker(tag: str, key: str, payload: Dict[str, Any], tmp: Path) -> None:
    p = tmp / f"{key}.marker.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    gh("release", "upload", tag, str(p), "--clobber")


def gh_read_marker(tag: str, key: str, tmp: Path) -> Optional[Dict[str, Any]]:
    r = gh("release", "download", tag, "-p", f"{key}.marker.json", "-D", str(tmp), "--clobber")
    p = tmp / f"{key}.marker.json"
    if r.returncode == 0 and p.exists():
        try:
            return json.loads(p.read_text())
        except Exception:
            return None
    return None


def run_once(out_dir: Path, upload: bool, hard_cap_sec: int) -> int:
    now = datetime.now(ET)
    sched = load_schedule()
    tmp = out_dir / ".markers"
    tmp.mkdir(parents=True, exist_ok=True)
    picks: List[tuple] = []
    for ev in sched:
        st = datetime.fromisoformat(ev["start"])
        if not (ev.get("stream_url") or ev.get("has_stream_badge")):
            continue
        in_window = now - timedelta(minutes=60) <= st <= now + timedelta(minutes=14)
        part = 1
        if upload:
            tag = gh_tag(st)
            assets = gh_assets(tag)
            if f"{ev['key']}.marker.json" in assets:
                mk = gh_read_marker(tag, ev["key"], tmp) or {}
                if mk.get("status") == "capped" and st >= now - timedelta(hours=14):
                    part = int(mk.get("part", 1)) + 1
                    in_window = True
                else:
                    continue
        if in_window:
            picks.append((ev, part))
    log(f"schedule: {len(sched)} events; picked {len(picks)} -> {[p[0]['key'] for p in picks]}")
    if not picks:
        return 0

    if upload:
        for ev, part in picks:
            gh_marker(gh_tag(datetime.fromisoformat(ev["start"])), ev["key"], {"status": "recording", "part": part,
                      "host": os.environ.get("GITHUB_RUN_ID", os.uname().nodename)}, tmp)

    earliest = min(datetime.fromisoformat(ev["start"]) for ev, _ in picks)
    wait = (earliest - timedelta(seconds=PRE_ROLL_SEC) - datetime.now(ET)).total_seconds()
    if wait > 0:
        log(f"waiting {wait/60:.1f} min for pre-roll")
        time.sleep(wait)

    results: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def worker(ev: Dict[str, Any], part: int) -> None:
        st = datetime.fromisoformat(ev["start"])
        delay = (st - timedelta(seconds=PRE_ROLL_SEC) - datetime.now(ET)).total_seconds()
        if delay > 0:
            time.sleep(delay)
        meta = record_event(ev, out_dir, hard_cap_sec, part)
        with lock:
            results.append(meta)
        if upload:
            tag = gh_tag(st)
            day_dir = out_dir / st.strftime("%Y-%m-%d")
            for f in sorted(day_dir.glob(f"{ev['key']}_*.part{part}.*")):
                r = gh("release", "upload", tag, str(f), "--clobber")
                log(f"[upload] {f.name} rc={r.returncode} {r.stderr.strip()[:200]}")
            gh_marker(tag, ev["key"], {"status": meta.get("status", "done"), "part": part,
                                       "file": meta.get("file"), "bytes": meta.get("bytes")}, tmp)

    threads = [threading.Thread(target=worker, args=p) for p in picks]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    (out_dir / "last_run.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


def probe_room_db(room: str, seconds: int = 4) -> Optional[float]:
    """Samples `seconds` from a live NCGA Icecast room and returns mean_volume in dB."""
    url = ROOM_STREAMS.get(room)
    if not url or not shutil.which("ffmpeg"):
        return None
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-t", str(seconds), "-i", url,
             "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, timeout=seconds + 15,
        )
        m = re.search(r"mean_volume:\s*([-\d.]+)\s*dB", r.stderr)
        return float(m.group(1)) if m else None
    except Exception:
        return None


def chamber_board_active(debug: bool = False) -> List[str]:
    """Checks dashboard.ncleg.gov ChamberDisplayText for active House/Senate floor sessions."""
    active: List[str] = []
    bi = biennium(datetime.now(ET))
    for ch, room in (("H", "house"), ("S", "senate")):
        try:
            raw = fetch(f"https://dashboard.ncleg.gov/api/Services/ChamberDisplayText/{bi}/{ch}", timeout=12)
            raw = json.loads(raw) if raw.strip().startswith('"') else raw
            raw = re.sub(r"<style[\s\S]*?</style>", " ", raw, flags=re.I)
            txt = clean(raw)
            if debug:
                log(f"[board:{room}] {txt[:220]}")
            # Only trigger on active floor business, NOT static adjournment / next-session notices
            is_idle = bool(re.search(r"not in session|adjourned|no session|next session|reconvene|convenes\s+on|will\s+convene", txt, re.I))
            has_business = bool(re.search(r"\b(HB|SB|HR|SR|HJR|SJR)\s*\d+|\b(2nd|3rd)\s+Reading|\bAmendment\b|\bConcurrence\b|\bVeto\b|\bIn Session\b", txt, re.I))
            if txt and has_business and not is_idle:
                active.append(room)
        except Exception:
            pass
    return active


def run_shift(out_dir: Path, upload: bool, shift_hours: float) -> int:
    """
    Adaptive shift recorder for GitHub Actions (~4.8h shift):
      - Refreshes ncleg.gov calendar every 3 min (catches pop-up committees & delayed starts)
      - Probes all 14 Icecast rooms every 3 min for unscheduled speech (> -45 dB)
      - Uploads each recording + marker to GitHub Releases immediately upon completion
    """
    t_end = time.time() + shift_hours * 3600.0
    tmp = out_dir / ".markers"
    tmp.mkdir(parents=True, exist_ok=True)
    active_rooms: Dict[str, threading.Thread] = {}
    recorded_keys: set = set()
    lock = threading.Lock()
    results: List[Dict[str, Any]] = []

    def launch_event(ev: Dict[str, Any], part: int = 1) -> None:
        st = datetime.fromisoformat(ev["start"])
        rem_cap = max(300, int(t_end - time.time()))
        if upload:
            gh_marker(gh_tag(st), ev["key"], {"status": "recording", "part": part,
                      "host": os.environ.get("GITHUB_RUN_ID", os.uname().nodename)}, tmp)

        def _run() -> None:
            meta = record_event(ev, out_dir, rem_cap, part)
            with lock:
                results.append(meta)
            if upload:
                tag = gh_tag(st)
                day_dir = out_dir / st.strftime("%Y-%m-%d")
                for f in sorted(day_dir.glob(f"{ev['key']}_*.part{part}.*")):
                    r = gh("release", "upload", tag, str(f), "--clobber")
                    log(f"[upload] {f.name} rc={r.returncode} {r.stderr.strip()[:200]}")
                gh_marker(tag, ev["key"], {"status": meta.get("status", "done"), "part": part,
                                           "file": meta.get("file"), "bytes": meta.get("bytes")}, tmp)

        t = threading.Thread(target=_run, daemon=False)
        room = ev.get("room") or ev["key"]
        active_rooms[room] = t
        recorded_keys.add(ev["key"])
        t.start()

    log(f"Starting NCGA adaptive shift ({shift_hours:.1f}h, monitoring calendar + all {len(ROOM_STREAMS)} Icecast rooms)")
    while time.time() < t_end - 120:
        # Clean finished room threads
        for rm in [r for r, th in active_rooms.items() if not th.is_alive()]:
            active_rooms.pop(rm, None)

        now = datetime.now(ET)
        # 1. Check live schedule for newly starting or pop-up scheduled meetings
        try:
            sched = load_schedule()
        except Exception as e:
            log(f"[warn] schedule refresh error: {e}")
            sched = []

        for ev in sched:
            if ev["key"] in recorded_keys:
                continue
            if not (ev.get("stream_url") or ev.get("has_stream_badge")):
                continue
            room = ev.get("room") or ev["key"]
            if room in active_rooms:
                continue
            st = datetime.fromisoformat(ev["start"])
            if now - timedelta(minutes=60) <= st <= now + timedelta(minutes=5):
                part = 1
                if upload:
                    tag = gh_tag(st)
                    assets = gh_assets(tag)
                    if f"{ev['key']}.marker.json" in assets:
                        mk = gh_read_marker(tag, ev["key"], tmp) or {}
                        if mk.get("status") == "capped" and st >= now - timedelta(hours=14):
                            part = int(mk.get("part", 1)) + 1
                        else:
                            recorded_keys.add(ev["key"])
                            continue
                launch_event(ev, part)

        # 2. Probe idle Icecast rooms for unscheduled / pop-up speech (> SPEECH_TRIGGER_DB)
        idle_rooms = [r for r in ROOM_STREAMS.keys() if r not in active_rooms]
        if idle_rooms and shutil.which("ffmpeg"):
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                futs = {ex.submit(probe_room_db, rm, 4): rm for rm in idle_rooms}
                for fut in concurrent.futures.as_completed(futs):
                    rm = futs[fut]
                    db = fut.result()
                    if db is not None and db > SPEECH_TRIGGER_DB and rm not in active_rooms:
                        log(f"[pop-up] Unscheduled speech detected in room={rm} ({db:.1f} dB > {SPEECH_TRIGGER_DB} dB) — starting recording!")
                        now_et = datetime.now(ET)
                        key = f"{now_et.strftime('%Y-%m-%d')}_{rm}_{now_et.strftime('%H%M')}"
                        ev = {
                            "key": key,
                            "start": now_et.isoformat(timespec="seconds"),
                            "title": f"Unscheduled Live Audio ({rm.upper()})",
                            "location": rm.upper(),
                            "room": rm,
                            "stream_url": ROOM_STREAMS[rm],
                            "event_id": "",
                            "has_stream_badge": True,
                            "slug": f"unscheduled-{rm}",
                        }
                        launch_event(ev, 1)

        # Sleep 3 min between polls (or until shift end)
        sleep_s = min(180.0, max(5.0, (t_end - 120) - time.time()))
        time.sleep(sleep_s)

    log(f"Shift window ended; waiting for {len(active_rooms)} active room(s) to finish & upload...")
    for th in list(active_rooms.values()):
        th.join(timeout=600)
    (out_dir / "last_run.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return 0


def run_daemon(out_dir: Path, hard_cap_sec: int) -> int:
    lock_p = out_dir / ".recorder.lock"
    import fcntl
    lf = open(lock_p, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another recorder daemon is running; exiting")
        return 0
    active: Dict[str, threading.Thread] = {}
    sched: List[Dict[str, Any]] = []
    last_refresh = 0.0
    while True:
        if time.time() - last_refresh > 600:
            sched = load_schedule() or sched
            last_refresh = time.time()
            log(f"schedule refreshed: {len(sched)} events")
        now = datetime.now(ET)
        for ev in sched:
            st = datetime.fromisoformat(ev["start"])
            if ev["key"] in active or not (ev.get("stream_url") or ev.get("has_stream_badge")):
                continue
            if st - timedelta(seconds=PRE_ROLL_SEC) <= now <= st + timedelta(minutes=90):
                day_dir = out_dir / st.strftime("%Y-%m-%d")
                if list(day_dir.glob(f"{ev['key']}_*.part1.json")):
                    continue
                t = threading.Thread(target=record_event, args=(ev, out_dir, hard_cap_sec, 1), daemon=True)
                active[ev["key"]] = t
                t.start()
        for k in [k for k, t in active.items() if not t.is_alive()]:
            pass  # keep key to avoid re-recording the same event in this process
        time.sleep(30)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schedule", action="store_true")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--shift-hours", type=float, default=0.0, help="Run adaptive shift (calendar + 14-room speech probe) for N hours")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--check-window-hours", type=float, default=5.5, help="Look-ahead hours for --check (default 5.5h for 4-shift cadence)")
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--upload-release", action="store_true")
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--hard-cap-min", type=int, default=0, help="default: 320 for --once, 600 for --daemon")
    ap.add_argument("--test-room")
    ap.add_argument("--seconds", type=int, default=30)
    a = ap.parse_args()
    out_dir = Path(a.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if not shutil.which("ffmpeg") and not a.check and not a.schedule:
        print("ffmpeg required", file=sys.stderr)
        return 1

    if a.schedule:
        for e in load_schedule():
            print(f"{e['start']}  room={str(e['room']):<10} stream={'Y' if e['stream_url'] else ('yt?' if e['has_stream_badge'] else '-')}  {e['title'][:70]}  @ {e['location']}")
        return 0
    if a.test_room:
        ev = {"key": f"{datetime.now(ET).strftime('%Y-%m-%d')}_{a.test_room}_test", "start": datetime.now(ET).isoformat(),
              "title": "smoke test", "location": a.test_room, "room": a.test_room,
              "stream_url": ROOM_STREAMS[a.test_room], "event_id": "", "has_stream_badge": True, "slug": "smoke-test"}
        meta = record_event(ev, out_dir, a.seconds, 1)
        print(json.dumps({k: v for k, v in meta.items() if k != "chamber_board_timeline"}, indent=2))
        print("board entries:", len(meta.get("chamber_board_timeline", [])))
        return 0
    if a.check:
        # Adaptive shift precheck: wake up if ANY meeting is scheduled within the next
        # `check_window_hours` (default 5.5h), OR chamber bill board is active, OR House/Senate room has live speech.
        now = datetime.now(ET)
        hits = []
        win_min = int(a.check_window_hours * 60)
        for e in load_schedule():
            if not (e.get("stream_url") or e.get("has_stream_badge")):
                continue
            mins = (datetime.fromisoformat(e["start"]) - now).total_seconds() / 60
            if -60 <= mins <= win_min:
                hits.append(e["key"])
        for ch in chamber_board_active(debug=True):
            hits.append(f"board_active:{ch}")
        if not hits and shutil.which("ffmpeg"):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                for rm, db in zip(("house", "senate"), ex.map(lambda r: probe_room_db(r, 4), ("house", "senate"))):
                    if db is not None and db > SPEECH_TRIGGER_DB:
                        hits.append(f"live_speech:{rm}:{db:.1f}dB")
        log(f"precheck hits (window={a.check_window_hours}h): {hits}")
        gh_out = os.environ.get("GITHUB_OUTPUT")
        if gh_out:
            with open(gh_out, "a") as fh:
                fh.write(f"should_run={'true' if hits else 'false'}\n")
                fh.write(f"events={' '.join(hits[:12])}\n")
        return 0
    if a.shift_hours > 0:
        return run_shift(out_dir, a.upload_release, a.shift_hours)
    if a.once:
        return run_once(out_dir, a.upload_release, (a.hard_cap_min or 320) * 60)
    if a.daemon:
        return run_daemon(out_dir, (a.hard_cap_min or 600) * 60)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
