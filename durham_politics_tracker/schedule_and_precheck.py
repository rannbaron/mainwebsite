#!/usr/bin/env python3
"""
Lightweight Schedule Fetcher & Live Meeting Pre-Checker (Python stdlib only).

Designed to run in ~5 seconds on GitHub Actions `ubuntu-slim` ($0.002/min)
AND locally via systemd timer with ZERO `apt-get` or `pip install` dependencies:
  1. Fetches upcoming meeting schedules & agenda links from official Durham portals:
     - BOCC / County boards: Legistar OData REST API
     - Official YouTube `/streams` pages across ALL tracked Durham governing bodies
       and committees (`city`, `bocc`, `dps`, `planning`, `jccpc`, `joint_cc`,
       `joint_bocc_boe`, `bpac`, `boa`, `hpc`, `ahic`, `cac`, `city_procedures`, etc.).
  2. Detects if any tracked Durham body is currently LIVE right now, inside a
     scheduled meeting start window, or (when `--check-archive` is set) if a
     recent completed meeting video isn't yet in `durham_politics.db`.
  3. Writes `should_run=true/false`, `reason=...`, and `live_body=...` to
     `$GITHUB_OUTPUT` (and stdout) so the heavy ASR/diarization job ONLY boots
     when there is actually a live or newly finished meeting to process.
"""

import argparse
import html as html_lib
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from stream_classifier import CHANNEL_STREAMS, classify_stream, parse_date_from_title

DB_PATH = BASE_DIR / "durham_politics.db"
_REPO_SITE_DIR = BASE_DIR.parent / "durhampolitics"
_LOCAL_SITE_DIR = Path("/home/rann/src/website/mainwebsite/durhampolitics")
OUTPUT_DIR = Path(
    os.environ.get(
        "DURHAM_OUTPUT_DIR",
        str(_REPO_SITE_DIR if (_REPO_SITE_DIR.exists() or (BASE_DIR.parent / ".github").exists()) else _LOCAL_SITE_DIR),
    )
)
UPCOMING_PATH = OUTPUT_DIR / "upcoming_meetings.json"
ET = ZoneInfo("America/New_York")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"


def http_get(url: str, timeout: int = 15, accept: str = "*/*") -> Optional[str]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"[Precheck] HTTP warning for {url}: {e}")
        return None


def fetch_bocc_legistar_schedule() -> List[Dict[str, Any]]:
    """Queries Durham County's public Legistar OData API for upcoming County & Joint meetings."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    q = urllib.parse.quote(f"EventDate ge datetime'{today}'")
    url = f"https://webapi.legistar.com/v1/durhamcounty/events?$filter={q}&$orderby=EventDate%20asc&$top=30"
    raw = http_get(url, accept="application/json")
    if not raw:
        return []
    events = []
    try:
        data = json.loads(raw)
        for ev in data:
            body = (ev.get("EventBodyName") or "").strip()
            body_id = classify_stream("bocc_channel", body)
            if not body_id:
                continue
            date_part = (ev.get("EventDate") or "")[:10]
            time_part = (ev.get("EventTime") or "7:00 PM").strip()
            events.append({
                "body_id": body_id,
                "title": body,
                "date": date_part,
                "time_et": time_part,
                "agenda_url": ev.get("EventAgendaFile") or ev.get("EventInSiteURL") or "https://durhamcounty.legistar.com/Calendar.aspx",
                "source": "legistar_api",
            })
    except Exception as e:
        print(f"[Precheck] Legistar parse warning: {e}")
    return events


def fetch_city_rss_schedule() -> List[Dict[str, Any]]:
    """Queries Durham City's official CivicPlus Calendar RSS for upcoming Council & City board meetings."""
    url = "https://www.durhamnc.gov/RSSFeed.aspx?ModID=58&CID=All-calendar.xml"
    raw = http_get(url, accept="application/rss+xml,application/xml,text/xml")
    if not raw:
        return []
    today = datetime.now(ET).strftime("%Y-%m-%d")
    events = []
    for m in re.finditer(r"<item>([\s\S]*?)</item>", raw):
        blk = m.group(1)
        mt = re.search(r"<title>([\s\S]*?)</title>", blk)
        md = re.search(r"<description>([\s\S]*?)</description>", blk)
        ml = re.search(r"<link>([\s\S]*?)</link>", blk)
        if not mt:
            continue
        title = html_lib.unescape(re.sub(r"<[^>]+>|\s+", " ", mt.group(1))).strip()
        if title.lower().startswith("public hearing notice"):
            continue
        body_id = classify_stream("city_channel", title)
        if not body_id:
            continue
        desc = html_lib.unescape(md.group(1)) if md else ""
        # Example: <strong>Event date:</strong> December 7, 2026 <br><strong>Event Time: </strong>07:00 PM -
        m_dt = re.search(r"Event date:\s*</?[^>]*>\s*([A-Za-z]+\s+\d{1,2},\s+\d{4})", desc, re.I)
        m_tm = re.search(r"Event Time:\s*</?[^>]*>\s*(\d{1,2}:\d{2}\s*[AP]M)", desc, re.I)
        if not m_dt:
            continue
        try:
            dt_obj = datetime.strptime(m_dt.group(1).strip(), "%B %d, %Y")
            date_part = dt_obj.strftime("%Y-%m-%d")
        except ValueError:
            continue
        if date_part < today:
            continue
        time_part = m_tm.group(1).strip() if m_tm else "7:00 PM"
        link = html_lib.unescape(ml.group(1).strip()) if ml else "https://www.durhamnc.gov/Calendar.aspx"
        events.append({
            "body_id": body_id,
            "title": title,
            "date": date_part,
            "time_et": time_part,
            "agenda_url": link,
            "source": "city_rss_calendar",
        })
    return events


def fetch_dps_simbli_schedule() -> List[Dict[str, Any]]:
    """Queries DPS Board of Education's official Simbli meeting listing for upcoming Board meetings."""
    url = "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx?S=36030397"
    raw = http_get(url)
    if not raw:
        return []
    today = datetime.now(ET).strftime("%Y-%m-%d")
    events = []
    for row in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", raw, re.I):
        txt = html_lib.unescape(re.sub(r"<[^>]+>|\s+", " ", row)).strip()
        m = re.match(r"^(\d{1,2}/\d{1,2}/\d{4})\s*-\s*(\d{1,2}:\d{2}\s*[AP]M)\s+(.+?)(?:\s+(?:Published|UnPublished)\b|$)", txt, re.I)
        if not m:
            continue
        try:
            dt_obj = datetime.strptime(m.group(1), "%m/%d/%Y")
            date_part = dt_obj.strftime("%Y-%m-%d")
        except ValueError:
            continue
        if date_part < today:
            continue
        time_part = m.group(2).strip()
        title = m.group(3).strip()
        if not re.search(r"board|meeting|session|work|special|retreat|hearing", title, re.I):
            continue
        events.append({
            "body_id": "dps",
            "title": f"DPS {title}" if not title.lower().startswith("dps") else title,
            "date": date_part,
            "time_et": time_part,
            "agenda_url": url,
            "source": "dps_simbli",
        })
    return events


def parse_youtube_streams_page(channel_key: str, html: str) -> Dict[str, Any]:
    """
    Parses YouTube /streams page HTML (ytInitialData JSON) using stdlib only
    to detect live, upcoming, and recent completed streams across ALL Durham bodies.
    """
    result = {"live": [], "upcoming": [], "recent_completed": []}
    if not html:
        return result

    m = re.search(r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>", html, re.S)
    if not m:
        m = re.search(r"ytInitialData\"\s*:\s*(\{.*?\})\s*,\s*\"ytInitialPlayerResponse", html, re.S)
    if not m:
        return result

    try:
        data = json.loads(m.group(1))
    except Exception:
        return result

    stack = [data]
    seen = set()

    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if "lockupViewModel" in node and isinstance(node["lockupViewModel"], dict):
                lm = node["lockupViewModel"]
                vid = lm.get("contentId")
                if vid and vid not in seen:
                    seen.add(vid)
                    lm_str = json.dumps(lm)
                    title = (
                        lm.get("metadata", {})
                        .get("lockupMetadataViewModel", {})
                        .get("title", {})
                        .get("content", "")
                    )
                    if not title:
                        m_t = re.search(r'"title":\s*\{"content":\s*"([^"]+)"', lm_str)
                        title = m_t.group(1) if m_t else ""
                    body_id = classify_stream(channel_key, title)
                    if not body_id:
                        continue

                    is_upcoming = '"text": "Upcoming"' in lm_str or '"text":"Upcoming"' in lm_str or "Scheduled for" in lm_str
                    is_live = (
                        "BADGE_STYLE_LIVE" in lm_str
                        or '"text": "LIVE"' in lm_str
                        or '"text":"LIVE"' in lm_str
                        or "watching now" in lm_str.lower()
                    ) and not is_upcoming

                    if is_live:
                        result["live"].append({
                            "body_id": body_id,
                            "video_id": vid,
                            "title": title,
                            "video_url": f"https://www.youtube.com/watch?v={vid}",
                        })
                    elif is_upcoming:
                        date_str, time_str = "", ""
                        m_sch = re.search(r"Scheduled for\s+(\d{1,2})/(\d{1,2})/(\d{2,4}),?\s+(\d{1,2}:\d{2}\s*[AP]M)", lm_str, re.I)
                        if m_sch:
                            mo, dy, yr = int(m_sch.group(1)), int(m_sch.group(2)), int(m_sch.group(3))
                            if yr < 100:
                                yr += 2000
                            date_str = f"{yr:04d}-{mo:02d}-{dy:02d}"
                            time_str = m_sch.group(4).strip()
                        if not date_str:
                            date_str = parse_date_from_title(title)
                        result["upcoming"].append({
                            "body_id": body_id,
                            "video_id": vid,
                            "title": title,
                            "date": date_str,
                            "time_et": time_str,
                            "video_url": f"https://www.youtube.com/watch?v={vid}",
                            "source": "youtube_upcoming",
                        })
                    else:
                        if len(result["recent_completed"]) < 30:
                            result["recent_completed"].append({
                                "body_id": body_id,
                                "video_id": vid,
                                "title": title,
                                "date": parse_date_from_title(title),
                                "video_url": f"https://www.youtube.com/watch?v={vid}",
                            })
            elif "videoRenderer" in node and isinstance(node["videoRenderer"], dict):
                vr = node["videoRenderer"]
                vid = vr.get("videoId")
                if vid and vid not in seen:
                    seen.add(vid)
                    title_runs = vr.get("title", {}).get("runs", [])
                    title = "".join(r.get("text", "") for r in title_runs) or vr.get("title", {}).get("simpleText", "")
                    body_id = classify_stream(channel_key, title)
                    if not body_id:
                        continue

                    vr_str = json.dumps(vr)
                    is_upcoming = "upcomingEventData" in vr
                    is_live = (
                        '"style":"LIVE"' in vr_str
                        or '"iconType":"LIVE"' in vr_str
                        or '"label":"LIVE"' in vr_str
                    ) and not is_upcoming

                    if is_live:
                        result["live"].append({
                            "body_id": body_id,
                            "video_id": vid,
                            "title": title,
                            "video_url": f"https://www.youtube.com/watch?v={vid}",
                        })
                    elif is_upcoming:
                        start_ts = vr.get("upcomingEventData", {}).get("startTime")
                        date_str, time_str = "", ""
                        if start_ts and str(start_ts).isdigit():
                            dt_et = datetime.fromtimestamp(int(start_ts), tz=ET)
                            date_str = dt_et.strftime("%Y-%m-%d")
                            time_str = dt_et.strftime("%-I:%M %p")
                        if not date_str:
                            date_str = parse_date_from_title(title)
                        result["upcoming"].append({
                            "body_id": body_id,
                            "video_id": vid,
                            "title": title,
                            "date": date_str,
                            "time_et": time_str,
                            "start_epoch": int(start_ts) if (start_ts and str(start_ts).isdigit()) else None,
                            "video_url": f"https://www.youtube.com/watch?v={vid}",
                            "source": "youtube_upcoming",
                        })
                    else:
                        if len(result["recent_completed"]) < 30:
                            result["recent_completed"].append({
                                "body_id": body_id,
                                "video_id": vid,
                                "title": title,
                                "date": parse_date_from_title(title),
                                "video_url": f"https://www.youtube.com/watch?v={vid}",
                            })
            else:
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
        elif isinstance(node, list):
            for item in reversed(node):
                if isinstance(item, (dict, list)):
                    stack.append(item)
    return result


def parse_et_datetime(date_str: str, time_str: str) -> Optional[datetime]:
    if not date_str:
        return None
    t_clean = (time_str or "7:00 PM").strip().upper()
    for fmt in ("%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(f"{date_str} {t_clean}", fmt).replace(tzinfo=ET)
        except ValueError:
            continue
    return None


def find_upcoming_in_window(upcoming: List[Dict[str, Any]], now_et: datetime, window_hours: float = 0.0) -> Optional[tuple]:
    """
    Returns (event, wait_seconds) if a meeting is either:
      - currently inside [start - 10m, start + 45m] -> wait_seconds = 0
      - or starting within the next `window_hours` -> wait_seconds = max(0, (start - 3m) - now)
    Picks the earliest matching meeting.
    """
    best = None
    for ev in upcoming:
        dt = None
        if ev.get("start_epoch"):
            dt = datetime.fromtimestamp(ev["start_epoch"], tz=ET)
        elif ev.get("date") and ev.get("time_et"):
            dt = parse_et_datetime(ev.get("date", ""), ev.get("time_et", ""))
        if not dt:
            continue
        delta_sec = (dt - now_et).total_seconds()
        # Already started within last 45m, or starting within 10m
        if -45 * 60 <= delta_sec <= 10 * 60:
            cand = (0, dt, ev)
        elif window_hours > 0 and 10 * 60 < delta_sec <= window_hours * 3600:
            wait_sec = max(0, int(delta_sec - 180))  # wake 3 min before scheduled start
            cand = (wait_sec, dt, ev)
        else:
            continue
        if best is None or cand[1] < best[1]:
            best = cand
    return (best[2], best[0]) if best else None


def _extract_yt_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else ""


def load_existing_video_ids(db_path: Path = DB_PATH) -> Set[str]:
    if not db_path.exists():
        return set()
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        urls = [r[0] for r in conn.execute("SELECT video_url FROM meetings WHERE video_url IS NOT NULL").fetchall()]
        conn.close()
        ids = set()
        for u in urls:
            ids.add(u)
            vid = _extract_yt_id(u)
            if vid:
                ids.add(vid)
        return ids
    except Exception:
        return set()


def write_github_output(kv: Dict[str, str]):
    out_file = os.environ.get("GITHUB_OUTPUT")
    for k, v in kv.items():
        print(f"[Output] {k}={v}")
    if out_file:
        with open(out_file, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def main():
    parser = argparse.ArgumentParser(description="Lightweight schedule sync & live pre-checker across all Durham bodies")
    parser.add_argument("--sync-schedule", action="store_true", help="Refresh upcoming_meetings.json from official portals")
    parser.add_argument("--check-archive", action="store_true", help="Also trigger if a recent finished meeting isn't in DB")
    parser.add_argument("--lookback-days", type=int, default=21, help="Only flag unarchived completed videos from the last N days")
    parser.add_argument("--window-hours", type=float, default=0.0, help="Look ahead N hours for scheduled meetings and emit wait_seconds")
    args = parser.parse_args()

    now_et = datetime.now(ET)
    cutoff_date = (now_et - timedelta(days=args.lookback_days)).strftime("%Y-%m-%d")
    live_hits = []
    upcoming_all = []
    recent_completed = []

    # 1. Fast check all official Durham YouTube /streams pages via pure stdlib HTTP
    for channel_key, url in CHANNEL_STREAMS.items():
        html = http_get(url)
        parsed = parse_youtube_streams_page(channel_key, html or "")
        live_hits.extend(parsed["live"])
        upcoming_all.extend(parsed["upcoming"])
        recent_completed.extend(parsed["recent_completed"])

    # 2. Refresh official portal schedule when --sync-schedule or if cache missing/stale (>12h)
    cached_upcoming = []
    cache_stale = True
    if UPCOMING_PATH.exists():
        try:
            cached = json.loads(UPCOMING_PATH.read_text(encoding="utf-8"))
            cached_upcoming = cached.get("meetings", [])
            gen = cached.get("updated_at")
            if gen:
                age_hr = (datetime.now(timezone.utc) - datetime.fromisoformat(gen)).total_seconds() / 3600.0
                cache_stale = age_hr >= 12.0
        except Exception:
            pass

    if args.sync_schedule or cache_stale:
        bocc_sched = fetch_bocc_legistar_schedule()
        city_sched = fetch_city_rss_schedule()
        dps_sched = fetch_dps_simbli_schedule()
        print(f"[Precheck] Portal counts: BOCC={len(bocc_sched)}, City={len(city_sched)}, DPS={len(dps_sched)}, YouTube={len(upcoming_all)}")
        merged = []
        seen_keys = set()
        for ev in upcoming_all + bocc_sched + city_sched + dps_sched:
            key = (ev.get("body_id"), ev.get("date"), ev.get("time_et", "").strip().upper())
            if key not in seen_keys:
                seen_keys.add(key)
                merged.append(ev)
        merged.sort(key=lambda x: (x.get("date") or "9999-99-99", x.get("time_et") or ""))
        UPCOMING_PATH.parent.mkdir(parents=True, exist_ok=True)
        UPCOMING_PATH.write_text(json.dumps({
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "portals": {
                "bocc": "https://durhamcounty.legistar.com/Calendar.aspx",
                "city": "https://www.durhamnc.gov/Calendar.aspx",
                "city_onbase": "https://cityordinances.durhamnc.gov/OnBaseAgendaOnline",
                "dps": "https://simbli.eboardsolutions.com/SB_Meetings/SB_MeetingListing.aspx?S=36030397",
                "planning": "https://www.durhamnc.gov/361/Durham-Planning-Commission",
                "jccpc": "https://durhamnc.gov/368/Joint-City-County-Planning-Committee",
            },
            "meetings": merged,
        }, indent=2), encoding="utf-8")
        print(f"[Precheck] Updated {UPCOMING_PATH} with {len(merged)} upcoming meetings.")
        active_upcoming = merged
    else:
        active_upcoming = upcoming_all + cached_upcoming

    # 3. Decide whether to wake up the heavy ASR/diarization job
    should_run = False
    reason = "idle"
    live_body = ""
    wait_seconds = 0

    if live_hits:
        should_run = True
        live_body = live_hits[0]["body_id"]
        reason = f"live_stream_detected:{live_body}:{live_hits[0]['video_id']}"
    else:
        sched_match = find_upcoming_in_window(active_upcoming, now_et, window_hours=args.window_hours)
        if sched_match:
            sched_hit, wait_seconds = sched_match
            should_run = True
            live_body = sched_hit.get("body_id", "")
            reason = f"scheduled_meeting:{live_body}:{sched_hit.get('date')}_{sched_hit.get('time_et', '').replace(' ', '')}"
        elif args.check_archive:
            existing = load_existing_video_ids()
            unarchived = [
                v for v in recent_completed
                if v["video_url"] not in existing
                and v["video_id"] not in existing
                and (not v.get("date") or v["date"] >= cutoff_date)
            ]
            if unarchived:
                should_run = True
                live_body = unarchived[0]["body_id"]
                reason = f"unarchived_completed_meeting:{live_body}:{unarchived[0]['video_id']}"

    write_github_output({
        "should_run": "true" if should_run else "false",
        "reason": reason,
        "live_body": live_body,
        "wait_seconds": str(wait_seconds),
    })


if __name__ == "__main__":
    main()
