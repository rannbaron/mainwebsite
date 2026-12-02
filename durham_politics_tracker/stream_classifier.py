#!/usr/bin/env python3
"""
Stdlib-only Durham YouTube stream classifier, body registry, and title date parser.

Shared by:
  - `schedule_and_precheck.py` (lightweight GitHub Actions `ubuntu-slim` + local precheck)
  - `live_meeting_daemon.py` (real-time live capture + auto-archiver across ALL Durham bodies)

Routes streams from Durham's official YouTube channels into exact `durham_politics.db`
`body_id` values:
  Core 7 boards (in `config.BODIES` & `/durhampolitics/beta/`):
    - city, bocc, dps, planning, jccpc, joint_cc, joint_bocc_boe
  Additional committees, commissions, boards & task forces:
    - city_procedures, city_legislative, ahic, scad, cac, boa, hpc,
      cswtf, rrtf, bpac, city_housing_committees,
      bocc_boer, bocc_boelections, bocc_dss
"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional

# Official Durham YouTube /streams tabs monitored for live & newly completed meetings
CHANNEL_STREAMS: Dict[str, str] = {
    "city_channel": "https://www.youtube.com/@CityofDurhamNC/streams",
    "bocc_channel": "https://www.youtube.com/@DCoWebmaster/streams",
    "dps_channel": "https://www.youtube.com/@durhampublicschoolsboardof2290/streams",
    "dps_main_channel": "https://www.youtube.com/@durhampublicschools/streams",
}

# Metadata for all Durham boards & committees (fallback when config.BODIES has only legacy 3 bodies)
EXTRA_BODIES: Dict[str, Dict[str, Any]] = {
    "planning": {
        "id": "planning",
        "name": "Durham Planning Commission",
        "short_name": "Planning Commission",
        "acronym": "PC",
        "badge_color": "#8b5cf6",
        "text_color": "#c4b5fd",
        "portal_url": "https://www.durhamnc.gov/361/Durham-Planning-Commission",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "The 14-member City-County advisory planning board reviewing zoning map changes, Comprehensive Plan amendments, UDO text changes, and major development proffers.",
        "regular_schedule": "2nd Tuesday monthly at 5:30 PM",
        "total_seats": 14,
    },
    "jccpc": {
        "id": "jccpc",
        "name": "Durham Joint City-County Planning Committee (JCCPC)",
        "short_name": "JCCPC",
        "acronym": "JCCPC",
        "badge_color": "#06b6d4",
        "text_color": "#67e8f9",
        "portal_url": "https://durhamnc.gov/368/Joint-City-County-Planning-Committee",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Joint City Council and Board of County Commissioners planning committee reviewing Comprehensive Plan amendments, UDO text changes, and regional growth policy.",
        "regular_schedule": "1st Wednesday monthly",
        "total_seats": 6,
    },
    "joint_cc": {
        "id": "joint_cc",
        "name": "Durham Joint City-County Committee",
        "short_name": "Joint City-County",
        "acronym": "Joint CC",
        "badge_color": "#a855f7",
        "text_color": "#d8b4fe",
        "portal_url": "https://durhamnc.gov/1321/City-Council-Meetings",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Joint sessions of Durham City Council and the Board of County Commissioners (including combined City/County/School Board sessions).",
        "regular_schedule": "Quarterly & special joint sessions",
        "total_seats": 12,
    },
    "joint_bocc_boe": {
        "id": "joint_bocc_boe",
        "name": "Joint BOCC & DPS Board of Education",
        "short_name": "Joint BOCC–BOE",
        "acronym": "BOCC–BOE",
        "badge_color": "#ec4899",
        "text_color": "#f9a8d4",
        "portal_url": "https://www.dconc.gov/county-departments/departments-a-e/board-of-commissioners/commissioners-meetings",
        "youtube_channel": "https://www.youtube.com/@DCoWebmaster",
        "description": "Joint meetings of the Durham Board of County Commissioners and the Durham Public Schools Board of Education on school funding, facilities, and capital bonds.",
        "regular_schedule": "Quarterly & special joint sessions",
        "total_seats": 12,
    },
    "city_procedures": {
        "id": "city_procedures",
        "name": "Durham City Council Procedures Committee",
        "short_name": "Council Procedures Committee",
        "acronym": "CPC",
        "badge_color": "#14b8a6",
        "text_color": "#5eead4",
        "portal_url": "https://www.durhamnc.gov/AgendaCenter/City-Council-4",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Durham City Council subcommittee governing council rules, procedures, and governance structures.",
        "regular_schedule": "As scheduled",
        "total_seats": 4,
    },
    "city_legislative": {
        "id": "city_legislative",
        "name": "Durham City Council Legislative Committee",
        "short_name": "Council Legislative Committee",
        "acronym": "CLC",
        "badge_color": "#0ea5e9",
        "text_color": "#7dd3fc",
        "portal_url": "https://www.durhamnc.gov/AgendaCenter/City-Council-4",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Durham City Council subcommittee coordinating state legislative agenda and delegation meetings.",
        "regular_schedule": "As scheduled",
        "total_seats": 4,
    },
    "ahic": {
        "id": "ahic",
        "name": "Durham Affordable Housing Implementation Committee (AHIC)",
        "short_name": "Affordable Housing Implementation Committee",
        "acronym": "AHIC",
        "badge_color": "#ec4899",
        "text_color": "#f9a8d4",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Oversight committee tracking Durham's affordable housing bond and implementation priorities.",
        "regular_schedule": "Quarterly / as scheduled",
        "total_seats": 11,
    },
    "scad": {
        "id": "scad",
        "name": "Durham SCAD Task Force (Simplifying Codes for Affordable Development)",
        "short_name": "SCAD Task Force",
        "acronym": "SCAD",
        "badge_color": "#8b5cf6",
        "text_color": "#c4b5fd",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Task force reviewing Unified Development Ordinance (UDO) text amendments for affordable development.",
        "regular_schedule": "Special task force",
        "total_seats": 10,
    },
    "cac": {
        "id": "cac",
        "name": "Durham Citizens Advisory Committee (CAC)",
        "short_name": "Citizens Advisory Committee",
        "acronym": "CAC",
        "badge_color": "#6366f1",
        "text_color": "#a5b4fc",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Citizen oversight body advising Durham City Council on HUD/CDBG grants and housing & neighborhood priorities.",
        "regular_schedule": "4th Monday monthly at 6:00 PM",
        "total_seats": 15,
    },
    "boa": {
        "id": "boa",
        "name": "Durham Board of Adjustment (BOA)",
        "short_name": "Board of Adjustment",
        "acronym": "BOA",
        "badge_color": "#a855f7",
        "text_color": "#d8b4fe",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Quasi-judicial City-County board hearing zoning variances, special use permits, and appeals.",
        "regular_schedule": "4th Tuesday monthly",
        "total_seats": 7,
    },
    "hpc": {
        "id": "hpc",
        "name": "Durham Historic Preservation Commission (HPC)",
        "short_name": "Historic Preservation Commission",
        "acronym": "HPC",
        "badge_color": "#d97706",
        "text_color": "#fcd34d",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Quasi-judicial City-County commission ruling on Certificates of Appropriateness and historic landmarks.",
        "regular_schedule": "1st Tuesday monthly",
        "total_seats": 9,
    },
    "cswtf": {
        "id": "cswtf",
        "name": "Durham Community Safety & Wellness Task Force",
        "short_name": "Community Safety & Wellness Task Force",
        "acronym": "CSWTF",
        "badge_color": "#ef4444",
        "text_color": "#fca5a5",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Joint City-County-DPS task force recommending community safety and alternative response reforms.",
        "regular_schedule": "Monthly / as scheduled",
        "total_seats": 19,
    },
    "rrtf": {
        "id": "rrtf",
        "name": "Durham Recovery & Renewal Task Force",
        "short_name": "Recovery & Renewal Task Force",
        "acronym": "RRTF",
        "badge_color": "#64748b",
        "text_color": "#cbd5e1",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Joint City-County task force coordinating recovery, ARPA priorities, and economic renewal.",
        "regular_schedule": "As scheduled",
        "total_seats": 15,
    },
    "bpac": {
        "id": "bpac",
        "name": "Durham Bicycle & Pedestrian Advisory Commission (BPAC)",
        "short_name": "Bicycle & Pedestrian Advisory Commission",
        "acronym": "BPAC",
        "badge_color": "#22c55e",
        "text_color": "#86efac",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Joint City-County advisory commission reviewing bicycle, pedestrian, greenway, and Vision Zero policy.",
        "regular_schedule": "3rd Tuesday monthly at 7:00 PM",
        "total_seats": 19,
    },
    "city_housing_committees": {
        "id": "city_housing_committees",
        "name": "Durham City & Joint Special Committees",
        "short_name": "City Special Committees",
        "acronym": "CSC",
        "badge_color": "#64748b",
        "text_color": "#cbd5e1",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "https://www.youtube.com/@CityofDurhamNC",
        "description": "Special committees, subcommittees, and advisory boards (Audit Services, Parks & Recreation, Workforce Development, Housing).",
        "regular_schedule": "As scheduled",
        "total_seats": 9,
    },
    "bocc_boer": {
        "id": "bocc_boer",
        "name": "Durham County Board of Equalization & Review",
        "short_name": "Board of Equalization & Review",
        "acronym": "BOER",
        "badge_color": "#f59e0b",
        "text_color": "#fcd34d",
        "portal_url": "https://www.dconc.gov/",
        "youtube_channel": "https://www.youtube.com/@DCoWebmaster",
        "description": "County quasi-judicial board hearing property tax valuation appeals.",
        "regular_schedule": "Seasonal / as scheduled",
        "total_seats": 5,
    },
    "bocc_boelections": {
        "id": "bocc_boelections",
        "name": "Durham County Board of Elections",
        "short_name": "Board of Elections",
        "acronym": "BOE-Elec",
        "badge_color": "#f97316",
        "text_color": "#fdba74",
        "portal_url": "https://www.dconc.gov/",
        "youtube_channel": "https://www.youtube.com/@DCoWebmaster",
        "description": "Durham County Board of Elections meetings, canvasses, and hearings.",
        "regular_schedule": "Monthly & election periods",
        "total_seats": 5,
    },
    "bocc_dss": {
        "id": "bocc_dss",
        "name": "Durham County Department of Social Services Board",
        "short_name": "DSS Board",
        "acronym": "DSS",
        "badge_color": "#eab308",
        "text_color": "#fde047",
        "portal_url": "https://www.dconc.gov/",
        "youtube_channel": "https://www.youtube.com/@DCoWebmaster",
        "description": "Durham County Social Services Board meetings and public briefings.",
        "regular_schedule": "Monthly",
        "total_seats": 5,
    },
}

_EXCLUDED_TITLE_SUBSTRINGS = (
    "español", "espanol", "spanish", "en vivo", "graduation", "family academy",
    "kindergarten", "lunch and learn", "press conference", "durham answers",
    "farewell celebration", "youth summit", "awards ceremony", "orientation",
    "state of the city", "state of the county", "citylife", "in touch with durham",
    "dc tv", "timelapse", "promo", "psa", "how to ", "welcome to ",
    "teacher of the year", "convocation", "spelling bee", "black history",
    "ribbon cutting", "groundbreaking", "memorial day", "mlk ", "veterans day",
)

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}


def get_body_meta(body_id: str, core_bodies: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Returns display metadata for any Durham body_id without raising KeyError."""
    if core_bodies and body_id in core_bodies:
        return core_bodies[body_id]
    if body_id in EXTRA_BODIES:
        return EXTRA_BODIES[body_id]
    return {
        "id": body_id,
        "name": f"Durham {body_id.replace('_', ' ').title()}",
        "short_name": body_id.replace("_", " ").title(),
        "acronym": body_id.upper()[:8],
        "badge_color": "#64748b",
        "text_color": "#cbd5e1",
        "portal_url": "https://www.durhamnc.gov/",
        "youtube_channel": "",
        "description": "Durham public body meeting.",
        "regular_schedule": "As scheduled",
        "total_seats": 7,
    }


def parse_date_from_title(title: str, upload_date: str = "") -> str:
    """Extracts YYYY-MM-DD meeting date from a YouTube title, falling back to upload_date."""
    t = title or ""
    # YYYY-MM-DD or YYYY/MM/DD
    m = re.search(r"\b(20\d{2})[-/](\d{1,2})[-/](\d{1,2})\b", t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # Month DD, YYYY
    m = re.search(
        r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
        r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
        r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s*(20\d{2})\b",
        t,
        re.I,
    )
    if m:
        mo = _MONTHS[m.group(1).lower().rstrip(".")]
        d, y = int(m.group(2)), int(m.group(3))
        if 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # MM/DD/YYYY or MM/DD/YY or MM-DD-YY
    m = re.search(r"\b(\d{1,2})[./-](\d{1,2})[./-](20\d{2}|\d{2})\b", t)
    if m:
        mo, d, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        if 1 <= mo <= 12 and 1 <= d <= 31 and 2006 <= y <= 2035:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    if upload_date and len(upload_date) == 8 and upload_date.isdigit():
        return f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}"
    return ""


def classify_stream(channel_key: str, title: str) -> Optional[str]:
    """
    Classifies a YouTube stream title from one of Durham's official channels into its
    canonical `body_id`, or returns None if it is not a tracked governing/advisory meeting.
    """
    tl = (title or "").lower().strip()
    if not tl:
        return None
    if any(k in tl for k in _EXCLUDED_TITLE_SUBSTRINGS):
        return None

    # 1. Explicit cross-channel & committee / commission / joint board routing (highest priority)
    if "jccpc" in tl or "joint city-county planning" in tl or "joint city county planning" in tl:
        return "jccpc"
    if "planning commission" in tl:
        return "planning"
    if ("joint" in tl or "combined" in tl) and ("boe" in tl or "education" in tl or "school board" in tl) and ("bocc" in tl or "commissioner" in tl or "county" in tl):
        if "cod" in tl or "city" in tl:
            return "joint_cc"
        return "joint_bocc_boe"
    if ("joint city" in tl or "joint city-county" in tl or "joint city county" in tl or "combined bocc" in tl) and ("county" in tl or "city" in tl):
        return "joint_cc"

    if "procedures committee" in tl:
        return "city_procedures"
    if "legislative committee" in tl:
        return "city_legislative"
    if "affordable housing implementation" in tl or re.search(r"\bahic\b", tl):
        return "ahic"
    if "scad" in tl or "simplifying codes" in tl:
        return "scad"
    if "citizens advisory" in tl or "citizen's advisory" in tl or re.search(r"\bcac\b", tl):
        return "cac"
    if "board of adjustment" in tl or re.search(r"\bboa\b", tl):
        return "boa"
    if "historic preservation" in tl or re.search(r"\bhpc\b", tl):
        return "hpc"
    if "community safety" in tl and ("task force" in tl or "wellness" in tl):
        return "cswtf"
    if "recovery" in tl and "renewal" in tl and "task force" in tl:
        return "rrtf"
    if ("bicycle" in tl and "pedestrian" in tl) or re.search(r"\bbpac\b", tl):
        return "bpac"
    if "equalization" in tl or "board of e&r" in tl or "board of e& r" in tl:
        return "bocc_boer"
    if "board of elections" in tl:
        return "bocc_boelections"
    if "social services" in tl and any(w in tl for w in ("board", "meeting", "hearing", "session")):
        return "bocc_dss"
    if any(k in tl for k in (
        "drar", "realtors", "confederate monuments", "joint durham housing",
        "expanding housing choices", "workforce development board", "audit services oversight",
    )):
        return "city_housing_committees"
    if "parks and recreation" in tl and any(w in tl for w in ("board", "commission", "committee", "meeting")):
        return "city_housing_committees"

    # 2. Primary board routing by official channel
    if channel_key in ("city_channel", "city"):
        if any(k in tl for k in (
            "city council", "council meeting", "work session", "budget retreat",
            "budget hearing", "council vacancy", "city manager search",
            "police chief search", "legislative breakfast", "special meeting",
        )):
            return "city"
        return None

    if channel_key in ("bocc_channel", "bocc"):
        if any(k in tl for k in (
            "bocc", "county commissioners", "board of commissioners",
            "work session", "regular session", "special session", "budget",
        )):
            return "bocc"
        return None

    if channel_key in ("dps_channel", "dps"):
        if any(k in tl for k in (
            "board of education", "school board", "boe", "work session",
            "monthly", "special", "meeting", "meet & confer", "meet and confer",
            "negotiation", "retreat", "budget",
        )):
            return "dps"
        return None

    if channel_key == "dps_main_channel":
        # Main DPS channel sometimes streams Meet & Confer negotiations or special BOE hearings
        if any(k in tl for k in (
            "meet & confer", "meet and confer", "public negotiation",
            "board of education", "boe ", "school board",
        )):
            return "dps"
        return None

    return None
