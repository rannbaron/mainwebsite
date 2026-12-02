#!/usr/bin/env python3
"""
Cloud-Native Incremental Beta Site Updater (stdlib-only, zero 226 MB DB required).

Allows GitHub Actions (`durham_live_and_archive.yml`) to update `/durhampolitics/beta/`
directly when ANY Durham body's meeting completes — 24/7, with zero dependency on
any local machine being powered on.

Updates:
  - `durhampolitics/beta/data/term_<cohort_id>.json` (for the 7 core beta boards:
    city, bocc, dps, planning, jccpc, joint_cc, joint_bocc_boe — auto-creating new
    calendar-year term JSON + HTML when a new year begins)
  - `durhampolitics/beta/data/hub_index.json` (meeting search index, board KPIs, totals)
  - `durhampolitics/beta/data/clip_index.json` (timestamped vote & agenda video clips)
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import BODIES
from .stream_classifier import get_body_meta

CORE_BETA_BODIES = {"city", "bocc", "dps", "planning", "jccpc", "joint_cc", "joint_bocc_boe"}


def _extract_yt_id(url: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else ""


def _resolve_target_cohort(beta_dir: Path, hub: Dict[str, Any], body_id: str, date_str: str) -> Optional[str]:
    """Finds the matching active beta term cohort_id for (body_id, date_str)."""
    if body_id not in CORE_BETA_BODIES:
        return None
    yr = date_str[:4] if len(date_str) >= 4 and date_str[:4].isdigit() else str(datetime.now().year)
    data_dir = beta_dir / "data"

    # 1. Look up in hub["boards"] for an existing term covering `date_str`
    board_entry = next((b for b in hub.get("boards", []) if b.get("id") == body_id), None)
    if board_entry:
        terms = board_entry.get("terms", [])
        for t in terms:
            sd = t.get("start_date") or ""
            ed = t.get("end_date") or "9999-12-31"
            if sd and sd <= date_str <= ed:
                return t["id"]
        # For ongoing multi-year boards (city, bocc, dps), latest term with empty end_date or highest end_date
        if body_id in ("city", "bocc", "dps") and terms:
            return terms[0]["id"]

    # 2. Annual boards (planning, jccpc, joint_cc, joint_bocc_boe): exact `{body_id}_{yr}`
    cand = f"{body_id}_{yr}"
    if (data_dir / f"term_{cand}.json").exists():
        return cand

    # 3. Auto-bootstrap new calendar year term from the previous year's term template if available
    prev_files = sorted(data_dir.glob(f"term_{body_id}_*.json"), reverse=True)
    if prev_files:
        prev_payload = json.loads(prev_files[0].read_text(encoding="utf-8"))
        prev_cid = prev_payload["cohort"]["id"]
        meta = get_body_meta(body_id, BODIES)
        new_label = f"{yr} {meta['short_name']}"
        new_payload = {
            "cohort": {
                **prev_payload["cohort"],
                "id": cand,
                "label": new_label,
                "start_date": f"{yr}-01-01",
                "end_date": f"{yr}-12-31",
            },
            "kpis": {
                "meetings_count": 0,
                "pdfs_count": 0,
                "votes_count": 0,
                "split_votes_count": 0,
                "unanimous_pct": 100.0,
                "conflicts_count": 0,
                "earliest_meeting": date_str,
                "latest_meeting": date_str,
            },
            "roster": prev_payload.get("roster", []),
            "cohesion": prev_payload.get("cohesion", {"label": "Unanimous", "avg_agreement": 100.0}),
            "overall_blocs": [],
            "topic_blocs": {},
            "pairwise": {},
            "top_conflict_themes": [],
            "conflicts": [],
            "topics": [],
            "meetings": [],
            "sibling_terms": [
                {"id": cand, "label": new_label, "href": f"./{cand}.html"},
                *prev_payload.get("sibling_terms", []),
            ],
        }
        (data_dir / f"term_{cand}.json").write_text(json.dumps(new_payload, ensure_ascii=False), encoding="utf-8")
        # Clone term HTML wrapper pointing to the new cohort ID
        prev_html = beta_dir / "terms" / f"{prev_cid}.html"
        if prev_html.exists():
            html_txt = prev_html.read_text(encoding="utf-8").replace(prev_cid, cand)
            (beta_dir / "terms" / f"{cand}.html").write_text(html_txt, encoding="utf-8")
        return cand

    return None


def _build_beta_meeting_obj(meeting: Dict[str, Any], summaries_dir: Path) -> Dict[str, Any]:
    mid = meeting["id"]
    vurl = meeting.get("video_url") or ""
    pdf_exists = (summaries_dir / f"{mid}.pdf").exists()
    pdf_url = f"/durhampolitics/summaries/{mid}.pdf" if pdf_exists else ""

    agenda_items = []
    topics_set = set()
    for ag in (meeting.get("agenda_items") or []):
        cat = ag.get("category") or "Governance & Transparency"
        topics_set.add(cat)
        secs = ag.get("start_seconds")
        ts_url = f"{vurl}&t={int(secs)}s" if (vurl and secs is not None) else vurl
        agenda_items.append({
            "item_number": ag.get("item_number") or "",
            "title": ag.get("title") or "Agenda Item",
            "category": cat,
            "discussion_summary": ag.get("discussion_summary") or "",
            "timestamp_label": ag.get("timestamp_label") or "",
            "video_timestamp_url": ts_url,
            "vote_summary": ag.get("vote_summary") or "",
        })

    votes_out = []
    split_count = 0
    for vt in (meeting.get("votes") or []):
        cat = vt.get("category") or "Governance & Transparency"
        topics_set.add(cat)
        secs = vt.get("timestamp_seconds")
        ts_url = f"{vurl}&t={int(secs)}s" if (vurl and secs is not None) else vurl
        nays = vt.get("nays") or []
        absts = vt.get("abstentions") or []
        is_split = bool(nays or absts or vt.get("is_contested"))
        if is_split:
            split_count += 1
        votes_out.append({
            "id": vt.get("id") or "",
            "item_title": vt.get("item_title") or "Motion",
            "category": cat,
            "outcome": vt.get("outcome") or "Passed",
            "tally": vt.get("tally") or "",
            "is_split": is_split,
            "ayes": vt.get("ayes") or [],
            "nays": nays,
            "abstentions": absts,
            "timestamp_label": vt.get("timestamp_label") or "",
            "video_timestamp_url": ts_url,
            "discussion_detail": vt.get("discussion_detail") or "",
            "notes": vt.get("notes") or "",
        })

    for tag in (meeting.get("tags") or []):
        if isinstance(tag, str) and tag.strip():
            topics_set.add(tag.strip())
    topics = sorted(topics_set) or ["Governance & Transparency"]

    search_parts = [
        meeting.get("title") or "",
        meeting.get("presiding_chair") or "",
        meeting.get("executive_summary") or "",
        " ".join(topics),
        " ".join(a["title"] for a in agenda_items),
        " ".join(v["item_title"] for v in votes_out),
    ]
    search_blob = " ".join(p for p in search_parts if p).lower()[:1200]

    return {
        "id": mid,
        "date": meeting.get("date") or "",
        "title": meeting.get("title") or "",
        "meeting_type": meeting.get("meeting_type") or "Regular Meeting",
        "presiding_chair": meeting.get("presiding_chair") or "",
        "duration": meeting.get("duration") or "",
        "video_url": vurl,
        "pdf_url": pdf_url,
        "pdf_exists": pdf_exists,
        "executive_summary": meeting.get("executive_summary") or "",
        "topics": topics,
        "votes_count": len(votes_out),
        "split_votes_count": split_count,
        "debates_count": len(meeting.get("disagreements") or []),
        "agenda_items": agenda_items,
        "votes": votes_out,
        "disagreements": meeting.get("disagreements") or [],
        "development_cases": [],
        "boe_dae_events": [],
        "bocc_manager_events": [],
        "search_blob": search_blob,
    }


def update_beta_for_meeting(
    beta_dir: Path,
    meeting: Dict[str, Any],
    summaries_dir: Path,
) -> List[str]:
    """
    Incrementally patches `/durhampolitics/beta/data/` JSON files for a newly archived
    meeting so GitHub Actions updates `/beta/` 24/7 without needing the 226 MB local DB.
    Returns list of repo-relative modified paths under `durhampolitics/beta/`.
    """
    data_dir = beta_dir / "data"
    hub_path = data_dir / "hub_index.json"
    clip_path = data_dir / "clip_index.json"
    if not hub_path.exists():
        return []

    hub = json.loads(hub_path.read_text(encoding="utf-8"))
    body_id = meeting["body_id"]
    body_meta = get_body_meta(body_id, BODIES)
    date_str = meeting.get("date") or ""
    mid = meeting["id"]
    vid = _extract_yt_id(meeting.get("video_url") or "")
    beta_mtg = _build_beta_meeting_obj(meeting, summaries_dir)
    modified: List[str] = []

    cohort_id = _resolve_target_cohort(beta_dir, hub, body_id, date_str)
    cohort_label = f"{date_str[:4]} {body_meta['short_name']}" if date_str else body_meta["short_name"]

    # 1. Update term_<cohort_id>.json if this body has a beta term page
    if cohort_id:
        term_path = data_dir / f"term_{cohort_id}.json"
        if term_path.exists():
            tp = json.loads(term_path.read_text(encoding="utf-8"))
            cohort_label = tp.get("cohort", {}).get("label") or cohort_label
            meetings_list = [
                m for m in tp.get("meetings", [])
                if m.get("id") != mid and (not vid or _extract_yt_id(m.get("video_url") or "") != vid)
            ]
            meetings_list.append(beta_mtg)
            meetings_list.sort(key=lambda m: (m.get("date") or "", m.get("id") or ""), reverse=True)
            tp["meetings"] = meetings_list

            kpis = tp.setdefault("kpis", {})
            kpis["meetings_count"] = len(meetings_list)
            kpis["pdfs_count"] = sum(1 for m in meetings_list if m.get("pdf_exists") or m.get("pdf_url"))
            kpis["votes_count"] = sum(int(m.get("votes_count") or 0) for m in meetings_list)
            kpis["split_votes_count"] = sum(int(m.get("split_votes_count") or 0) for m in meetings_list)
            dates = sorted(m["date"] for m in meetings_list if m.get("date"))
            if dates:
                kpis["earliest_meeting"] = dates[0]
                kpis["latest_meeting"] = dates[-1]
            if kpis["votes_count"] > 0:
                kpis["unanimous_pct"] = round(
                    100.0 * (kpis["votes_count"] - kpis["split_votes_count"]) / kpis["votes_count"], 1
                )

            term_path.write_text(json.dumps(tp, ensure_ascii=False), encoding="utf-8")
            modified.append(f"durhampolitics/beta/data/term_{cohort_id}.json")
            term_html = beta_dir / "terms" / f"{cohort_id}.html"
            if term_html.exists():
                modified.append(f"durhampolitics/beta/terms/{cohort_id}.html")

            # Sync term KPIs inside hub_index.json -> boards
            for b in hub.get("boards", []):
                if b.get("id") == body_id:
                    term_card = next((t for t in b.get("terms", []) if t.get("id") == cohort_id), None)
                    if term_card:
                        term_card["kpis"] = dict(kpis)
                    else:
                        b.setdefault("terms", []).insert(0, {
                            "id": cohort_id,
                            "label": cohort_label,
                            "start_date": tp["cohort"].get("start_date", ""),
                            "end_date": tp["cohort"].get("end_date", ""),
                            "href": f"./terms/{cohort_id}.html",
                            "kpis": dict(kpis),
                            "cohesion": tp.get("cohesion", {"label": "Unanimous", "avg_agreement": 100.0}),
                        })
                    break

    # 2. Update hub_index.json -> search_meetings & totals
    search_meetings = [
        m for m in hub.get("search_meetings", [])
        if m.get("id") != mid and (not vid or _extract_yt_id(m.get("video_url") or "") != vid)
    ]
    search_meetings.append({
        "id": mid,
        "body_id": body_id,
        "body_short": body_meta["short_name"],
        "cohort_id": cohort_id or f"{body_id}_{date_str[:4]}",
        "cohort_label": cohort_label,
        "term_href": f"./terms/{cohort_id}.html" if cohort_id else f"../summaries/{mid}.pdf",
        "date": date_str,
        "title": beta_mtg["title"],
        "pdf_url": beta_mtg["pdf_url"],
        "video_url": beta_mtg["video_url"],
        "topics": beta_mtg["topics"],
        "votes_count": beta_mtg["votes_count"],
        "split_votes_count": beta_mtg["split_votes_count"],
        "summary": (beta_mtg["executive_summary"] or "")[:240],
        "q": beta_mtg["search_blob"][:900],
    })
    search_meetings.sort(key=lambda m: (m.get("date") or "", m.get("id") or ""), reverse=True)
    hub["search_meetings"] = search_meetings
    hub["generated_at"] = datetime.now().strftime("%b %d, %Y %I:%M %p")
    totals = hub.setdefault("totals", {})
    totals["meetings"] = len(search_meetings)
    totals["pdfs"] = sum(1 for m in search_meetings if m.get("pdf_url"))
    totals["split_votes"] = sum(int(m.get("split_votes_count") or 0) for m in search_meetings)

    # 3. Update clip_index.json with newly archived vote & agenda timestamp clips
    if clip_path.exists():
        ci = json.loads(clip_path.read_text(encoding="utf-8"))
        clips = [c for c in ci.get("clips", []) if c.get("mid") != mid]
        has_pdf = 1 if beta_mtg["pdf_exists"] else 0
        for vt in beta_mtg["votes"]:
            if not vt.get("video_timestamp_url"):
                continue
            clips.append({
                "k": "split_vote" if vt["is_split"] else "vote",
                "b": body_id,
                "cid": cohort_id or f"{body_id}_{date_str[:4]}",
                "mid": mid,
                "d": date_str,
                "mt": beta_mtg["title"],
                "t": vt["item_title"],
                "c": vt["category"],
                "s": (vt["discussion_detail"] or vt["notes"])[:260],
                "o": f"{vt['outcome']} ({vt['tally']})".strip(),
                "ts": vt["timestamp_label"],
                "u": vt["video_timestamp_url"],
                "hp": has_pdf,
                "ay": vt["ayes"],
                "ny": vt["nays"],
            })
        for ag in beta_mtg["agenda_items"]:
            if not ag.get("video_timestamp_url") or not ag.get("timestamp_label"):
                continue
            clips.append({
                "k": "agenda",
                "b": body_id,
                "cid": cohort_id or f"{body_id}_{date_str[:4]}",
                "mid": mid,
                "d": date_str,
                "mt": beta_mtg["title"],
                "t": ag["title"],
                "c": ag["category"],
                "s": ag["discussion_summary"][:240],
                "o": ag["vote_summary"],
                "ts": ag["timestamp_label"],
                "u": ag["video_timestamp_url"],
                "hp": has_pdf,
            })
        clips.sort(
            key=lambda x: (x.get("d") or "", 3 if x.get("k") == "justification" else (2 if x.get("k") in ("debate", "split_vote") else 1)),
            reverse=True,
        )
        ci["clips"] = clips
        ci["clips_count"] = len(clips)
        ci["generated_at"] = hub["generated_at"]
        clip_path.write_text(json.dumps(ci, ensure_ascii=False), encoding="utf-8")
        totals["clips"] = len(clips)
        modified.append("durhampolitics/beta/data/clip_index.json")

    hub_path.write_text(json.dumps(hub, ensure_ascii=False), encoding="utf-8")
    modified.append("durhampolitics/beta/data/hub_index.json")
    return modified
