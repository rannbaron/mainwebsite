#!/usr/bin/env python3
"""
Standalone, stdlib-only GitHub Actions sync for the Durham Rezoning Explorer (ArcGIS).

Runs directly inside the `mainwebsite` repository on GitHub Actions (`ubuntu-slim`)
every 12 hours — zero local machine dependency, zero third-party packages, zero SQLite
required on the runner.

Data sources (City of Durham GIS MapServer backing Experience d96aee655e60439e9b46856fd5106c06):
  - Layer 0 (Zoning Change Cases + WGS84 centroids):
    https://webgis2.durhamnc.gov/server/rest/services/ProjectServices/Planning_ZoningCaseComments/MapServer/0
  - Layer 1 (Resident Public Comments):
    https://webgis2.durhamnc.gov/server/rest/services/ProjectServices/Planning_ZoningCaseComments/MapServer/1

Updates `durhampolitics/beta/data/development_cases.json` in place:
  - Refreshes `gis` blocks on all linked City Council (`cases`) and BOCC County (`extra_cases`)
    cases using canonical zero-padded Z <-> BDG Rosetta Stone + OnBase alias + project name
    matching, preserving 100% of votes, proffers, OnBase documents, and PC hearing clips.
  - Rebuilds `pipeline_cases` (active pre-Council/pre-BOCC cases) AND `gis_archived` standalone
    cards in `extra_cases` while preserving all BOCC votes and PC-only historical cases.
  - Only writes the file when substantive ArcGIS case data, lifecycle phases, statuses,
    linkages, or resident comments actually changed (unless `--force` is passed).

Usage:
  python3 durham_politics_tracker/scripts/sync_arcgis_rezoning_gh.py
  python3 durham_politics_tracker/scripts/sync_arcgis_rezoning_gh.py --dry-run
  python3 durham_politics_tracker/scripts/sync_arcgis_rezoning_gh.py --force
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

EXPERIENCE_ITEM_ID = "d96aee655e60439e9b46856fd5106c06"
EXPERIENCE_URL = f"https://experience.arcgis.com/experience/{EXPERIENCE_ITEM_ID}"
DS_LAYER_ID = "dataSource_1-18f6328ef3a-layer-14"
CASES_LAYER_URL = "https://webgis2.durhamnc.gov/server/rest/services/ProjectServices/Planning_ZoningCaseComments/MapServer/0"
COMMENTS_LAYER_URL = "https://webgis2.durhamnc.gov/server/rest/services/ProjectServices/Planning_ZoningCaseComments/MapServer/1"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

DEFAULT_JSON_PATH = Path("durhampolitics/beta/data/development_cases.json")
CASE_TOKEN_RE = re.compile(r"\b(BDG|TC|SC|Z|A|B|M|D)([0-2]\d)-?(\d{2,6})([A-Z])?\b", re.I)


def fetch_json(url: str, timeout: int = 45, retries: int = 3, retry_delay: int = 10) -> Dict[str, Any]:
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": UA, "Accept": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                print(
                    f"  [retry {attempt}/{retries}] fetch failed ({exc}); retrying in {retry_delay}s...",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(retry_delay)
    raise RuntimeError(f"Failed to fetch {url}: {last_err}")


def _query_all_features(
    layer_url: str, return_geometry: bool = False, out_sr: int = 4326
) -> List[Dict[str, Any]]:
    all_feats: List[Dict[str, Any]] = []
    offset = 0
    page_size = 500
    while True:
        params = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "true" if return_geometry else "false",
            "resultOffset": str(offset),
            "resultRecordCount": str(page_size),
            "orderByFields": "OBJECTID ASC",
            "f": "json",
        }
        if return_geometry:
            params["outSR"] = str(out_sr)
        url = f"{layer_url}/query?{urllib.parse.urlencode(params)}"
        res = fetch_json(url)
        if "error" in res:
            raise RuntimeError(f"ArcGIS API error on {layer_url}: {res['error']}")
        feats = res.get("features") or []
        if not feats:
            break
        all_feats.extend(feats)
        if len(feats) < page_size and not res.get("exceededTransferLimit"):
            break
        offset += len(feats)
    return all_feats


def _norm_case_num(cn: str) -> str:
    if not cn:
        return ""
    if "|" in cn:
        return re.sub(r"[^A-Z0-9]", "", cn.split("|")[0].upper())
    return re.sub(r"[^A-Z0-9]", "", cn.upper())


def _extract_case_tokens(text: str) -> List[str]:
    """Extract canonical zero-padded Durham Planning case codes (Z, BDG, TC, A, B, M, D)."""
    if not text:
        return []
    out: List[str] = []
    for m in CASE_TOKEN_RE.finditer(text.upper()):
        prefix, yy, num, suffix = m.group(1), m.group(2), m.group(3), m.group(4) or ""
        if prefix not in ("Z", "BDG", "TC") and len(num) < 4:
            continue
        if prefix in ("Z", "BDG", "TC") and len(num) < 3:
            continue
        num_int = int(num)
        if num_int <= 0 or num_int > 9999:
            continue
        padded = f"{prefix}{yy}{num_int:05d}"
        if suffix:
            full = f"{padded}{suffix}"
            if full not in out:
                out.append(full)
        if padded not in out:
            out.append(padded)
    return out


def _norm_project_name(name: str) -> str:
    if not name:
        return ""
    s = name.lower()
    s = re.sub(
        r"^(?:public\s+hearing\s+(?:to\s+consider\s+)?|item\s+[\w\-]+[:\s]+|"
        r"consolidated\s+annexation|zoning\s+map\s+change|unified\s+development\s+ordinance\s+text\s+amendment|"
        r"udo\s+(?:text|map)\s+amendment|annexation|rezoning\s+ordinance|rezoning)\s*[\-–—:]*\s*",
        "",
        s,
    )
    s = re.sub(r"\s*[\-–—]?\s*(?:rezoning\s+ordinance|rezoning|consistency\s+statement|statement\s+of\s+consistency|textual\s+development\s+plan|development\s+plan|ordinance).*$", "", s)
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\b(?:bdg|tc|sc|z|a|b|m|d)\d{2}-?\d{2,6}[a-z]?\b", " ", s)
    s = re.sub(r"\bi[\-\s]*(85|40|540|885)\b", r" \1 ", s)
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) >= 6 else ""


def _epoch_ms_to_date(val: Any) -> str:
    if val is None or val == "":
        return ""
    try:
        ms = int(val)
        dt = datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
        if 1990 <= dt.year <= 2035:
            return dt.strftime("%Y-%m-%d")
        return ""
    except Exception:
        s = str(val).strip()
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
        return m.group(0) if m else s[:20]


def _polygon_centroid(geom: Optional[Dict[str, Any]]) -> Tuple[Optional[float], Optional[float]]:
    if not isinstance(geom, dict):
        return None, None
    rings = geom.get("rings")
    if not rings:
        if "x" in geom and "y" in geom:
            return round(float(geom["y"]), 6), round(float(geom["x"]), 6)
        return None, None
    xs: List[float] = []
    ys: List[float] = []
    for ring in rings:
        for pt in ring:
            if len(pt) >= 2:
                xs.append(float(pt[0]))
                ys.append(float(pt[1]))
    if not xs:
        return None, None
    return round((min(ys) + max(ys)) / 2.0, 6), round((min(xs) + max(xs)) / 2.0, 6)


def _make_explorer_url(object_id: int) -> str:
    sel = urllib.parse.quote(f"id:{DS_LAYER_ID}:{object_id}", safe="")
    return f"{EXPERIENCE_URL}/#data_s={sel}"


def _substantive_fingerprint(payload: Dict[str, Any]) -> str:
    """Hash everything except volatile generation/sync timestamps."""
    snap = {
        "summary": {
            k: v
            for k, v in (payload.get("summary") or {}).items()
            if k not in ("gis_synced_at",)
        },
        "cases": payload.get("cases") or [],
        "pipeline_cases": payload.get("pipeline_cases") or [],
        "extra_cases": payload.get("extra_cases") or [],
    }
    blob = json.dumps(snap, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _write_gh_output(gh_output: Optional[str], pairs: Dict[str, str]) -> None:
    if not gh_output:
        return
    with open(gh_output, "a", encoding="utf-8") as fh:
        for k, v in pairs.items():
            safe_v = str(v).replace("\n", " ").strip()
            fh.write(f"{k}={safe_v}\n")


def _write_gh_summary(summary_path: Optional[str], lines: List[str]) -> None:
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def sync_development_json(json_path: Path, dry_run: bool = False, force: bool = False) -> Dict[str, Any]:
    if not json_path.exists():
        raise FileNotFoundError(f"Development cases JSON not found at {json_path}")

    existing = json.loads(json_path.read_text(encoding="utf-8"))
    before_fp = _substantive_fingerprint(existing)
    before_summary = dict(existing.get("summary") or {})
    before_pipe_by_oid = {
        p["oid"]: p for p in (existing.get("pipeline_cases") or []) if "oid" in p
    }

    print(f"Fetching ArcGIS Layer 0 (Zoning Change Cases) from {CASES_LAYER_URL} ...", flush=True)
    cases_feats = _query_all_features(CASES_LAYER_URL, return_geometry=True, out_sr=4326)
    print(f"  -> {len(cases_feats)} zoning cases fetched.", flush=True)

    print(f"Fetching ArcGIS Layer 1 (Public Comments) from {COMMENTS_LAYER_URL} ...", flush=True)
    comment_feats = _query_all_features(COMMENTS_LAYER_URL, return_geometry=False)
    print(f"  -> {len(comment_feats)} resident public comments fetched.", flush=True)

    if len(cases_feats) == 0:
        raise RuntimeError("ArcGIS Layer 0 returned 0 features — aborting to protect existing dataset.")

    # 1. Process & sort resident comments (matching beta_site_generator.py)
    raw_comments: List[Dict[str, Any]] = []
    for cf in comment_feats:
        a = cf.get("attributes") or {}
        oid = a.get("OBJECTID")
        if oid is None:
            continue
        zc_gid = (a.get("zcglobalid") or "").strip()
        raw_cid = (a.get("CASEID") or "").strip()
        cn_norm = _norm_case_num(raw_cid)
        pos_raw = (a.get("POSITION") or "").strip()
        pl = pos_raw.lower()
        if any(k in pl for k in ("support", "favor", "pro", "yes", "approve")):
            pos_norm = "Support"
        elif any(k in pl for k in ("oppose", "against", "con", "no", "deny")):
            pos_norm = "Oppose"
        elif pos_raw:
            pos_norm = "Neutral"
        else:
            pos_norm = "Unspecified"

        submit_date = _epoch_ms_to_date(a.get("SUBMITDT") or a.get("CreationDate"))
        raw_comments.append({
            "oid": int(oid),
            "zc_gid": zc_gid.upper(),
            "cn_norm": cn_norm,
            "submit_date": submit_date,
            "obj": {
                "n": ((a.get("NAME") or "").strip() or "Resident")[:45],
                "p": pos_norm,
                "d": submit_date,
                "z": str(a.get("HomeZip") or "").strip(),
                "t": (a.get("COMMENTS") or "").strip()[:360],
                "r": (a.get("REPLY") or "").strip()[:240],
            },
        })

    raw_comments.sort(key=lambda r: (r["submit_date"], r["oid"]), reverse=True)
    comm_by_gid: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    comm_by_cn: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for rc in raw_comments:
        if rc["zc_gid"]:
            comm_by_gid[rc["zc_gid"]].append(rc["obj"])
        if rc["cn_norm"]:
            comm_by_cn[rc["cn_norm"]].append(rc["obj"])

    # 2. Index existing City Council cases, BOCC cases, AND Planning Commission hearings
    updated = copy.deepcopy(existing)
    cases_list: List[Dict[str, Any]] = updated.get("cases") or []
    existing_extra: List[Dict[str, Any]] = updated.get("extra_cases") or []
    bocc_cases = [e for e in existing_extra if e.get("kind") == "bocc"]
    pc_only_cases = [e for e in existing_extra if e.get("kind") == "pc_only"]
    prev_gis_archived = [e for e in existing_extra if e.get("kind") == "gis_archived"]

    dev_by_tok: Dict[str, int] = {}
    dev_by_name: Dict[str, List[Tuple[int, int]]] = defaultdict(list)
    dev_by_oid: Dict[int, int] = {}
    bocc_by_oid: Dict[int, List[str]] = defaultdict(list)
    bocc_by_tok: Dict[str, str] = {}
    bocc_by_name: Dict[str, List[Tuple[str, int]]] = defaultdict(list)
    pc_by_tok: Dict[str, Dict[str, Any]] = {}
    pc_by_oid: Dict[int, Dict[str, Any]] = {}

    for c in cases_list:
        cid = c["id"]
        cyear = int(c["year"]) if c.get("year") else 2024
        gis_prev = c.get("gis") or {}
        if gis_prev.get("oid") is not None:
            dev_by_oid.setdefault(int(gis_prev["oid"]), cid)
        tok_sources = [
            c.get("case_num") or "",
            c.get("name") or "",
            " ".join(c.get("aliases") or []),
            gis_prev.get("case_num") or "",
        ]
        for ph in c.get("pc_hearings") or []:
            for pt in _extract_case_tokens(ph.get("case_num") or ""):
                pc_by_tok.setdefault(pt, ph)
        for tok in _extract_case_tokens(" ".join(tok_sources)):
            dev_by_tok.setdefault(tok, cid)
        nn = _norm_project_name(c.get("name") or "")
        if nn:
            dev_by_name[nn].append((cid, cyear))

    for b in bocc_cases:
        bid = b["id"]
        byear = int(b["year"]) if b.get("year") else 2024
        gis_prev = b.get("gis") or {}
        if gis_prev.get("oid") is not None:
            bocc_by_oid[int(gis_prev["oid"])].append(bid)
        for tok in _extract_case_tokens(f"{b.get('case_num') or ''} {b.get('name') or ''} {gis_prev.get('case_num') or ''}"):
            bocc_by_tok.setdefault(tok, bid)
        nn = _norm_project_name(b.get("name") or "")
        if nn:
            bocc_by_name[nn].append((bid, byear))
        for ph in b.get("pc_hearings") or []:
            for pt in _extract_case_tokens(ph.get("case_num") or ""):
                pc_by_tok.setdefault(pt, ph)

    for p in (existing.get("pipeline_cases") or []) + prev_gis_archived:
        ph = p.get("pc_hearing")
        if ph:
            if p.get("oid") is not None:
                pc_by_oid[int(p["oid"])] = ph
            for tok in _extract_case_tokens(f"{p.get('case_num') or ''} {ph.get('case_num') or ''}"):
                pc_by_tok.setdefault(tok, ph)

    for po in pc_only_cases:
        for ph in po.get("pc_hearings") or []:
            for pt in _extract_case_tokens(f"{ph.get('case_num') or ''} {ph.get('case_name') or ''}"):
                pc_by_tok.setdefault(pt, ph)

    # 3. Parse all ArcGIS Layer 0 features in exact DB export order
    parsed_arc: List[Dict[str, Any]] = []
    for feat in cases_feats:
        a = feat.get("attributes") or {}
        oid = a.get("OBJECTID")
        if oid is None:
            continue
        oid = int(oid)
        gid = (a.get("GlobalID") or "").strip()
        cn = (a.get("CASENO") or "").strip()
        cn_norm = _norm_case_num(cn)
        status = (a.get("CaseStatus") or "").strip()
        pname = (a.get("ProjectName") or "").strip()
        ctype = (a.get("CaseType") or "").strip()
        lat, lng = _polygon_centroid(feat.get("geometry"))
        st_area = a.get("Shape.STArea()")
        acres = round(float(st_area) / 43560.0, 2) if (st_area and float(st_area) > 0) else None

        c_list = comm_by_gid.get(gid.upper()) or comm_by_cn.get(cn_norm) or []
        c_sup = sum(1 for c in c_list if c["p"] == "Support")
        c_opp = sum(1 for c in c_list if c["p"] == "Oppose")
        c_neu = len(c_list) - c_sup - c_opp

        p_presub = str(a.get("PhasePreSub") or "").strip()
        p_neigh = str(a.get("PhaseNeighborhood") or "").strip()
        p_app = str(a.get("PhaseApplicationSubmit") or "").strip()
        p_pc = str(a.get("PhasePCDate") or "").strip()
        p_cc = str(a.get("PhaseCCDate") or "").strip()
        p_bocc = str(a.get("PhaseBOCCDate") or "").strip()
        dcc_appr = _epoch_ms_to_date(a.get("DCCDATEAPPR"))
        bocc_appr = _epoch_ms_to_date(a.get("BOCCDATEAPPR"))

        parsed_arc.append({
            "oid": oid,
            "gid": gid,
            "cn": cn,
            "cn_norm": cn_norm,
            "status": status,
            "pname": pname,
            "ctype": ctype,
            "ez": (a.get("CURNTZONING") or "").strip(),
            "pz": (a.get("ProposedUDO") or "").strip(),
            "annex": str(a.get("Annexation") or "").strip(),
            "ptm": str(a.get("PTMChange") or "").strip(),
            "reids": str(a.get("ParcelREIDs") or "").strip(),
            "desc": (a.get("ProjectDescription") or "").strip(),
            "docs_url": (a.get("ProjectDocumentsURL") or "").strip(),
            "explorer_url": _make_explorer_url(oid),
            "lat": lat,
            "lng": lng,
            "acres": acres,
            "phases": {
                "presub": p_presub,
                "neigh": p_neigh,
                "app": p_app,
                "pc": p_pc,
                "cc": p_cc or dcc_appr,
                "bocc": p_bocc or bocc_appr,
            },
            "comm_cnt": len(c_list),
            "comm_sup": c_sup,
            "comm_opp": c_opp,
            "comm_neu": c_neu,
            "top_comments": c_list[:6],
        })

    parsed_arc.sort(
        key=lambda r: (0 if r["status"].upper() == "ACTIVE" else 1, -r["oid"])
    )

    # 4. Link each ArcGIS record to City Council, BOCC, Active Pipeline, or Archived GIS
    gis_by_dev: Dict[int, Dict[str, Any]] = {}
    gis_by_bocc: Dict[str, Dict[str, Any]] = {}
    pipeline_cases: List[Dict[str, Any]] = []
    gis_archived_cases: List[Dict[str, Any]] = []
    status_counts: Counter = Counter()
    owned_dids = set(dev_by_oid.values())
    owned_bids = {bid for bids in bocc_by_oid.values() for bid in bids}
    claimed_pc_ids: set = set()

    for ar in parsed_arc:
        status_counts[ar["status"] or "Unknown"] += 1
        toks = _extract_case_tokens(f"{ar['cn']} {ar['pname']}")
        nn = _norm_project_name(ar["pname"])
        t_years = [2000 + int(m.group(1)) for t in toks for m in [re.match(r"^(?:BDG|TC|SC|Z|A|B|M|D)(\d{2})", t)] if m]
        ayear = max(t_years) if t_years else None

        # Match City Council case first (preserving existing DB-verified oid links + date window)
        did = dev_by_oid.get(ar["oid"])
        if did is None:
            cand = next((dev_by_tok[t] for t in toks if t in dev_by_tok), None)
            if cand is None and nn and nn in dev_by_name:
                for cand_did, cand_vy in dev_by_name[nn]:
                    if ayear is None or (ayear - 1 <= cand_vy <= ayear + 4):
                        cand = cand_did
                        break
            if cand is not None and cand not in owned_dids:
                did = cand

        # Match BOCC County case(s) (independent so shared oid across Council/BOCC is preserved)
        bids = list(bocc_by_oid.get(ar["oid"], []))
        if not bids and did is None:
            cand_b = next((bocc_by_tok[t] for t in toks if t in bocc_by_tok), None)
            if cand_b is None and nn and nn in bocc_by_name:
                for cand_bid, cand_by in bocc_by_name[nn]:
                    if ayear is None or (ayear - 1 <= cand_by <= ayear + 4):
                        cand_b = cand_bid
                        break
            if cand_b is not None and cand_b not in owned_bids:
                bids = [cand_b]

        g_obj = {
            "oid": ar["oid"],
            "case_num": ar["cn"],
            "status": ar["status"],
            "explorer_url": ar["explorer_url"],
            "docs_url": ar["docs_url"],
            "reids": ar["reids"],
            "desc": ar["desc"][:450],
            "lat": ar["lat"],
            "lng": ar["lng"],
            "acres": ar["acres"],
            "ez": ar["ez"],
            "pz": ar["pz"],
            "annex": ar["annex"],
            "ptm": ar["ptm"],
            "phases": ar["phases"],
            "comm_cnt": ar["comm_cnt"],
            "comm_sup": ar["comm_sup"],
            "comm_opp": ar["comm_opp"],
            "comm_neu": ar["comm_neu"],
            "top_comments": ar["top_comments"],
        }

        if did is not None and did not in gis_by_dev:
            gis_by_dev[did] = g_obj
        for bid in bids:
            if bid not in gis_by_bocc:
                gis_by_bocc[bid] = g_obj

        if did is not None or bids:
            continue

        # Skip placeholder Example row
        if ar["cn"].upper() == "Z8888888" or ar["pname"].strip().lower() == "example":
            continue

        if did is None and not bids:
            status_u = ar["status"].upper()
            cn_u = ar["cn"].upper()
            linked_pc = pc_by_oid.get(ar["oid"]) or next(
                (pc_by_tok[t] for t in toks if t in pc_by_tok), None
            )
            if linked_pc and linked_pc.get("id"):
                claimed_pc_ids.add(linked_pc["id"])
            q_pipe = " ".join(
                str(x or "")
                for x in [
                    ar["cn"],
                    ar["pname"],
                    ar["status"],
                    ar["ctype"],
                    ar["ez"],
                    ar["pz"],
                    ar["reids"],
                    ar["desc"],
                    linked_pc["case_num"] if linked_pc else "",
                ]
            ).lower()
            card_obj = {
                "oid": ar["oid"],
                "case_num": ar["cn"],
                "name": ar["pname"] or ar["cn"] or "Rezoning Case",
                "type": ar["ctype"] or ("Board of Adjustment" if status_u == "BOA" or cn_u.startswith("B2") else "Zoning Map Change"),
                "status": ar["status"] or "Active",
                "ez": ar["ez"],
                "pz": ar["pz"],
                "acres": ar["acres"],
                "reids": ar["reids"],
                "desc": ar["desc"][:500],
                "explorer_url": ar["explorer_url"],
                "docs_url": ar["docs_url"],
                "lat": ar["lat"],
                "lng": ar["lng"],
                "phases": ar["phases"],
                "comm_cnt": ar["comm_cnt"],
                "comm_sup": ar["comm_sup"],
                "comm_opp": ar["comm_opp"],
                "comm_neu": ar["comm_neu"],
                "top_comments": ar["top_comments"],
                "pc_hearing": linked_pc,
                "q": q_pipe[:750],
            }
            if status_u != "ARCHIVE":
                pipeline_cases.append(card_obj)
            else:
                card_obj["kind"] = "gis_archived"
                card_obj["id"] = f"gis_{ar['oid']}"
                gis_archived_cases.append(card_obj)

    # 5. Apply refreshed `gis` blocks onto City Council `cases_list` & BOCC `bocc_cases`
    for c in cases_list:
        g_obj = gis_by_dev.get(c["id"])
        c["gis"] = g_obj
        if g_obj:
            if not c.get("acres") and g_obj.get("acres") is not None:
                c["acres"] = g_obj["acres"]
            if not c.get("ez") and g_obj.get("ez"):
                c["ez"] = g_obj["ez"]
            if not c.get("pz") and g_obj.get("pz"):
                c["pz"] = g_obj["pz"]
        q_blob = " ".join(
            str(x or "")
            for x in [
                c.get("name"),
                c.get("case_num"),
                " ".join(c.get("aliases") or []),
                c.get("pr"),
                c.get("applicant"),
                c.get("firm"),
                c.get("ez"),
                c.get("pz"),
                c.get("tier"),
                c.get("place_type"),
                " ".join((c.get("proffers") or [])[:8]),
                " ".join(c.get("ayes") or []),
                " ".join(c.get("nays") or []),
                g_obj["case_num"] if g_obj else "",
                g_obj["reids"] if g_obj else "",
                g_obj["status"] if g_obj else "",
            ]
        ).lower()
        c["q"] = q_blob[:850]

    for b in bocc_cases:
        g_obj = gis_by_bocc.get(b["id"])
        b["gis"] = g_obj
        pc_list_b = b.get("pc_hearings") or []
        q_bocc = " ".join(
            str(x or "")
            for x in [
                b.get("name"),
                b.get("case_num"),
                "bocc county commissioners",
                b.get("outcome"),
                b.get("tally"),
                b.get("notes"),
                " ".join(b.get("ayes") or []),
                " ".join(b.get("nays") or []),
                g_obj["case_num"] if g_obj else "",
                g_obj["reids"] if g_obj else "",
                pc_list_b[0]["case_num"] if pc_list_b else "",
            ]
        ).lower()
        b["q"] = q_bocc[:800]

    # Drop any pc_only entry whose hearing just got claimed by a brand-new ArcGIS case
    kept_pc_only = [
        po for po in pc_only_cases
        if not any(ph.get("id") in claimed_pc_ids for ph in (po.get("pc_hearings") or []))
    ]
    extra_cases = bocc_cases + gis_archived_cases + kept_pc_only

    # 6. Update summary counters
    full_3way_count = (
        sum(1 for c in cases_list if c.get("gis") and c.get("pc_hearings"))
        + sum(1 for b in bocc_cases if b.get("gis") and b.get("pc_hearings"))
    )
    summary = updated.setdefault("summary", {})
    summary["gis_linked_count"] = len(gis_by_dev) + len(gis_by_bocc)
    summary["full_3way_count"] = full_3way_count
    summary["active_pipeline_count"] = len(pipeline_cases)
    summary["bocc_rezoning_count"] = len(bocc_cases)
    summary["gis_archived_count"] = len(gis_archived_cases)
    summary["pc_only_count"] = len(kept_pc_only)
    summary["total_unified_cases"] = len(cases_list) + len(pipeline_cases) + len(extra_cases)
    summary["gis_comments_count"] = len(raw_comments)
    summary["gis_explorer_url"] = EXPERIENCE_URL
    updated["pipeline_cases"] = pipeline_cases
    updated["extra_cases"] = extra_cases

    after_fp = _substantive_fingerprint(updated)
    changed = before_fp != after_fp

    after_pipe_by_oid = {p["oid"]: p for p in pipeline_cases}
    new_pipe = [
        f"{p['case_num']} ({p['name']})"
        for oid, p in after_pipe_by_oid.items()
        if oid not in before_pipe_by_oid
    ]
    removed_pipe = [
        f"{p['case_num']} ({p['name']})"
        for oid, p in before_pipe_by_oid.items()
        if oid not in after_pipe_by_oid
    ]
    comments_delta = len(raw_comments) - int(before_summary.get("gis_comments_count") or 0)
    linked_delta = (len(gis_by_dev) + len(gis_by_bocc)) - int(before_summary.get("gis_linked_count") or 0)
    pipe_delta = len(pipeline_cases) - int(before_summary.get("active_pipeline_count") or 0)

    diff_parts = []
    if pipe_delta:
        diff_parts.append(f"{pipe_delta:+d} active pipeline")
    if comments_delta:
        diff_parts.append(f"{comments_delta:+d} comments")
    if linked_delta:
        diff_parts.append(f"{linked_delta:+d} linked cases")
    if not diff_parts:
        diff_parts.append("case details/phases updated" if changed else "no changes")
    diff_summary = ", ".join(diff_parts)

    if (changed or force) and not dry_run:
        now_et = datetime.now(ZoneInfo("America/New_York"))
        updated["generated_at"] = now_et.strftime("%b %d, %Y %I:%M %p")
        updated["summary"]["gis_synced_at"] = datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        json_path.write_text(json.dumps(updated, ensure_ascii=False), encoding="utf-8")

    return {
        "changed": changed,
        "wrote": (changed or force) and not dry_run,
        "before_fp": before_fp[:16],
        "after_fp": after_fp[:16],
        "arcgis_total_cases": len(parsed_arc),
        "status_counts": dict(status_counts),
        "gis_linked_count": len(gis_by_dev) + len(gis_by_bocc),
        "full_3way_count": full_3way_count,
        "active_pipeline_count": len(pipeline_cases),
        "total_unified_cases": summary["total_unified_cases"],
        "gis_comments_count": len(raw_comments),
        "new_pipeline": new_pipe,
        "removed_pipeline": removed_pipe,
        "diff_summary": diff_summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sync Durham Rezoning Explorer (ArcGIS) directly into development_cases.json."
    )
    parser.add_argument(
        "--json-path",
        default=str(DEFAULT_JSON_PATH),
        help=f"Path to development_cases.json (default: {DEFAULT_JSON_PATH})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and compare without writing development_cases.json.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Write updated timestamps even if no substantive ArcGIS data changed.",
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Optional path to GitHub Actions GITHUB_OUTPUT file.",
    )
    parser.add_argument(
        "--github-summary",
        default=os.environ.get("GITHUB_STEP_SUMMARY", ""),
        help="Optional path to GitHub Actions GITHUB_STEP_SUMMARY file.",
    )
    args = parser.parse_args()

    res = sync_development_json(
        json_path=Path(args.json_path),
        dry_run=args.dry_run,
        force=args.force,
    )

    print("\n=== Durham Rezoning Explorer (GitHub Sync) ===")
    print(f"  ArcGIS Total Cases:   {res['arcgis_total_cases']} | {res['status_counts']}")
    print(f"  Linked Council/BOCC:  {res['gis_linked_count']} (Full 3-Way: {res['full_3way_count']})")
    print(f"  Active Pipeline:      {res['active_pipeline_count']}")
    print(f"  Unified Cases Total:  {res['total_unified_cases']}")
    print(f"  Resident Comments:    {res['gis_comments_count']}")
    print(f"  Fingerprint:          {res['before_fp']} -> {res['after_fp']}")
    print(f"  Changed:              {res['changed']} (wrote={res['wrote']}) | {res['diff_summary']}")
    if res["new_pipeline"]:
        print(f"  New Active Cases:     {res['new_pipeline'][:10]}")
    if res["removed_pipeline"]:
        print(f"  Removed/Moved Cases:  {res['removed_pipeline'][:10]}")

    _write_gh_output(
        args.github_output or None,
        {
            "changed": "true" if res["wrote"] else "false",
            "diff_summary": res["diff_summary"],
            "active_pipeline_count": str(res["active_pipeline_count"]),
            "gis_comments_count": str(res["gis_comments_count"]),
            "gis_linked_count": str(res["gis_linked_count"]),
        },
    )

    summary_lines = [
        "### Durham Rezoning Explorer (ArcGIS) 12-Hour Sync",
        "",
        f"- **Status:** {'Updated & deploying (`' + res['diff_summary'] + '`)' if res['wrote'] else 'No changes detected (skipped commit)'}",
        f"- **Unified Searchable Cases:** {res['total_unified_cases']}",
        f"- **ArcGIS Total Cases:** {res['arcgis_total_cases']} (`{json.dumps(res['status_counts'])}`)",
        f"- **Linked Council/BOCC Cases:** {res['gis_linked_count']} (**Full 3-Way:** {res['full_3way_count']})",
        f"- **Active Pre-Council Pipeline:** {res['active_pipeline_count']}",
        f"- **Resident Public Comments:** {res['gis_comments_count']}",
    ]
    if res["new_pipeline"]:
        summary_lines.append(f"- **New Pipeline Cases:** {', '.join(res['new_pipeline'][:10])}")
    if res["removed_pipeline"]:
        summary_lines.append(f"- **Closed/Moved Pipeline Cases:** {', '.join(res['removed_pipeline'][:10])}")
    _write_gh_summary(args.github_summary or None, summary_lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
