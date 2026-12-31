"""Pre-dump PV anomaly detection for the PV Explorer.

This module is the server-side counterpart of the beamdump project's
``postdiagnosis.py`` window metrics.  It scans a curated PV set around an
event, compares a pre-dump window against a quiet baseline, and returns PVs
whose relative change (or 30-second rate of change) is above a threshold.

Design notes
------------
* The event timestamp is NOT the beam dump: ``resolve_t0()`` finds the actual
  beam-current drop.  All windows are relative to that t0.
* The archiver is queried per PV; the scan therefore runs in a worker thread
  (the FastAPI handler uses ``asyncio.to_thread``).
* Raw per-PV metrics are persisted under ``data/pv_detection/`` so a repeat
  request with a different threshold does not hit the archiver again.
* ``postdiagnosis`` used the event timestamp as t=0.  That is 10-50 s earlier
  than the actual dump, so results can differ; this module intentionally uses
  the same t0 as the PV Explorer charts.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import logging
import math
import os
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from ..alarm.event_link import KST, fetch_pv_range, is_valid_event_id
from ..db.schema import get_sync_connection

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
PRESET_PATH = PROJECT_ROOT / "config" / "pv_detection_beam160.json"
CACHE_DIR = PROJECT_ROOT / "data" / "pv_detection"

SCHEMA_VERSION = 2
DEFAULT_SCOPE = "default"
VALID_SCOPES = ("default", "beam160", "catalog")
DEFAULT_MODE = "both"
VALID_MODES = ("abrupt", "level", "both")

# Seconds relative to t0.  The pre window deliberately reaches -1 s: the
# user is looking for abrupt changes in the final seconds before the dump.
WINDOW = {
    "baseline_start": -600.0,
    "baseline_end": -300.0,
    "pre_start": -300.0,
    "pre_end": -1.0,
}
MIN_BASE = 20
MIN_PRE = 10
ZERO_BASELINE_EPS = 1e-6
DEFAULT_WORKERS = 10
DEFAULT_DEADLINE_S = 75.0
DEFAULT_MIN_REL_PCT = 3.0
DEFAULT_MIN_Z = 6.0
GROUP_CAP = 3
# Ignore a forced refresh for this many seconds (double-click / hammer guard).
REFRESH_COOLDOWN_S = 10.0

# Abrupt-change (sliding-window) settings.
JUMP_TAU_S = 20.0                 # exponential proximity weight to t0
JUMP_WINDOWS_S = (6.0, 10.0, 30.0)  # start at 6 s; widened for sparse PVs
T0_EDGE_MIN_S = 5.0               # last few seconds: dump-consequence risk
SPIKE_LOOKBACK_S = 15.0            # single-sample spikes only near the dump
SPIKE_MIN_Z = 20.0                 # single-sample spikes need stronger evidence
EDGE_TOP = 10                      # cap t0-edge rows so they do not flood the table

_scan_locks: dict[tuple[str, str], threading.Lock] = {}
_scan_locks_guard = threading.Lock()
_scan_semaphore = threading.Semaphore(1)

_preset_lock = threading.Lock()
_preset_cache: Optional[list[dict[str, Any]]] = None


# ── Candidate sets ───────────────────────────────────────────

def _load_preset() -> list[dict[str, Any]]:
    global _preset_cache
    with _preset_lock:
        if _preset_cache is not None:
            return _preset_cache
        try:
            doc = json.loads(PRESET_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("PV detection preset missing/invalid: %s", PRESET_PATH)
            _preset_cache = []
            return _preset_cache
        items: list[dict[str, Any]] = []
        for raw in doc.get("items", []):
            pv = str(raw.get("pv") or "").strip()
            if not pv:
                continue
            items.append({
                "pv": pv,
                "description": str(raw.get("description") or "").strip(),
                "group": str(raw.get("role") or "").strip() or _group_of(pv),
                "table": str(raw.get("table") or "").strip(),
                "source": "beam160",
            })
        _preset_cache = items
        return items


def _group_of(pv: str) -> str:
    """Best-effort subsystem label for a PV name."""
    parts = pv.split(":")
    if pv.startswith("SR:RF:"):
        if len(parts) >= 3:
            stem = parts[2].upper()
            for prefix, label in (("KSU", "KSU"), ("CRM", "CRM"),
                                  ("CRG", "CRG"), ("LRF", "LLRF")):
                if stem.startswith(prefix):
                    return label + (stem[len(prefix):] if stem[len(prefix):].isdigit() else "")
    if pv.startswith(("SR:G00", "SR:ENERGY", "LI:ENERGY")):
        return "BeamStatus"
    if pv.startswith(("SR:BPM", "BL:PBPM")):
        return "BPM"
    if pv.startswith("BL:"):
        return "Beamline"
    if pv.startswith(("LI:", "LR")):
        return "LINAC"
    if pv.startswith("SR:VA"):
        return "Vacuum"
    if pv.startswith("SR:MPS"):
        return "MPS"
    if pv.startswith(("SR:ID", "SR:GIR")):
        return "ID-Girder"
    return "Other"


def _catalog_graph_items() -> list[dict[str, Any]]:
    """Return the distinct graph PVs mapped by the alarm catalog.

    Some important PVs (e.g. CRM1:BCL03) only appear in ``graph_pv``; the
    alarm PV itself is not archived.  Using ``graph_pv`` is therefore
    essential for quench/cryo candidates.
    """
    conn = get_sync_connection()
    try:
        rows = conn.execute(
            """
            SELECT subsystem, graph_pv, graph_description
              FROM alarm_pv_catalog
             WHERE graph_pv <> ''
            """
        ).fetchall()
    finally:
        conn.close()

    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        names = [x.strip() for x in (row["graph_pv"] or "").split(";") if x.strip()]
        descs = [x.strip() for x in (row["graph_description"] or "").split(";") if x.strip()]
        group = str(row["subsystem"] or "").strip()
        for idx, pv in enumerate(names):
            desc = descs[idx] if idx < len(descs) else ""
            if pv not in out:
                out[pv] = {
                    "pv": pv,
                    "description": desc,
                    "group": group or _group_of(pv),
                    "table": "",
                    "source": "catalog",
                }
            elif desc and not out[pv]["description"]:
                out[pv]["description"] = desc
    return list(out.values())


def build_candidates(scope: str = DEFAULT_SCOPE) -> list[dict[str, Any]]:
    """Build the deduped candidate list for a scope."""
    if scope not in VALID_SCOPES:
        raise ValueError(f"unknown scope: {scope}")
    merged: dict[str, dict[str, Any]] = {}
    if scope in ("default", "beam160"):
        preset = _load_preset()
        if not preset:
            raise RuntimeError(f"PV detection preset missing/invalid: {PRESET_PATH}")
        for item in preset:
            merged[item["pv"]] = item
    if scope in ("default", "catalog"):
        for item in _catalog_graph_items():
            merged.setdefault(item["pv"], item)
    return sorted(merged.values(), key=lambda x: x["pv"])


def candidate_hash(items: list[dict[str, Any]]) -> str:
    h = hashlib.sha256()
    h.update(f"v{SCHEMA_VERSION}\n".encode())
    for item in sorted(items, key=lambda x: x["pv"]):
        h.update(
            f"{item['pv']}\t{item.get('table', '')}\t{item.get('group', '')}\n".encode()
        )
    return h.hexdigest()[:16]


# ── Cache (permanent sidecar) ────────────────────────────────

def cache_path(event_id: str, scope: str) -> Path:
    return CACHE_DIR / f"{event_id}_{scope}.json"


def _load_cached(event_id: str, scope: str, preset_hash: str) -> Optional[dict[str, Any]]:
    path = cache_path(event_id, scope)
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if doc.get("schema_version") != SCHEMA_VERSION:
        return None
    if doc.get("event_id") != event_id or doc.get("scope") != scope:
        return None
    if doc.get("preset_hash") != preset_hash:
        return None
    if doc.get("window") != WINDOW:
        return None
    if not isinstance(doc.get("metrics"), list):
        return None
    return doc


def _save_cached(doc: dict[str, Any]) -> None:
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = cache_path(doc["event_id"], doc["scope"])
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.warning("failed to persist PV detection sidecar", exc_info=True)


# ── Fetching ─────────────────────────────────────────────────

def _finite_points(points) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for t, v in points or []:
        try:
            tf = float(t)
            vf = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(tf) and math.isfinite(vf):
            out.append((tf, vf))
    out.sort(key=lambda x: x[0])
    return out


def _fetch_one(item: dict[str, Any], start: datetime, end: datetime,
               base: datetime):
    pv = item["pv"]
    try:
        pts, meta = fetch_pv_range(
            pv, start, end, ref=base,
            legacy_table=(item.get("table") or None),
        )
        return pv, _finite_points(pts), meta or {}, None
    except Exception as exc:  # noqa: BLE001 - per-PV failures are data
        return pv, [], {}, f"{type(exc).__name__}: {exc}"


# ── Metrics ──────────────────────────────────────────────────

def _median(values: list[float]) -> float:
    return float(statistics.median(values))


def _mad_sigma(values: list[float], med: float) -> float:
    if not values:
        return 0.0
    return float(statistics.median(abs(v - med) for v in values)) * 1.4826


def _binned(ts: list[float], vs: list[float], bin_s: float = 5.0):
    """Median-bin a series so 1 Hz and sparse PVs are comparable."""
    if not ts:
        return [], []
    t0 = ts[0]
    bins: dict[int, list[float]] = {}
    for t, v in zip(ts, vs):
        idx = int(math.floor((t - t0) / bin_s))
        bins.setdefault(idx, []).append(v)
    keys = sorted(bins)
    return ([t0 + (k + 0.5) * bin_s for k in keys],
            [float(statistics.median(bins[k])) for k in keys])


def _max_rate_pct(ts: list[float], vs: list[float], base_med: float,
                  span_s: float = 30.0) -> Optional[float]:
    """Largest percent change over a (roughly) 30 s interval."""
    if len(ts) < 2:
        return None
    bts, bvs = _binned(ts, vs)
    if len(bts) < 2:
        return None
    scale = max(abs(base_med), 1e-9)
    best = 0.0
    j = 0
    for i in range(len(bts)):
        while j < len(bts) and bts[j] < bts[i] + span_s:
            j += 1
        if j >= len(bts):
            break
        best = max(best, abs(bvs[j] - bvs[i]) / scale * 100.0)
    return min(best, 1e12)


def _series_dt(ts: list[float]) -> float:
    if len(ts) < 2:
        return 1.0
    gaps = [b - a for a, b in zip(ts, ts[1:]) if b > a]
    return float(statistics.median(gaps)) if gaps else 1.0


def _jump_windows(dt_med: float) -> list[float]:
    """Window sizes scaled up for sparse PVs (start at 6 s)."""
    return sorted(set(max(w, 3.0 * dt_med) for w in JUMP_WINDOWS_S))


def _baseline_jump_sigmas(ts: list[float], vs: list[float],
                          base_end_ts: float, windows: list[float],
                          mb: float, sigma_level: float) -> dict[float, float]:
    """Robust noise of the half-window jump statistic in the baseline.

    The level sigma is too optimistic for short windows: a 6 s window is a
    median of only ~3 samples.  Re-running the same statistic over baseline
    sliding windows gives the right scale for z_jump.
    """
    out: dict[float, float] = {}
    n = len(ts)
    for w in windows:
        jumps: list[float] = []
        for i in range(n):
            start = ts[i]
            if start + w > base_end_ts:
                break
            lo = i
            hi = bisect.bisect_left(ts, start + w, lo)
            if hi <= lo:
                continue
            mid = bisect.bisect_left(ts, start + w / 2.0, lo, hi)
            left = vs[lo:mid]
            right = vs[mid:hi]
            if left and right:
                jumps.append(_median(right) - _median(left))
        if len(jumps) >= 8:
            jm = _median(jumps)
            out[w] = max(_mad_sigma(jumps, jm), abs(mb) * 1e-6, 1e-9)
        else:
            out[w] = max(sigma_level, abs(mb) * 1e-6, 1e-9)
    return out


def _jump_metrics(pre_pairs: list[tuple[float, float]], t0_ts: float,
                  mb: float, sigma_level: float, signal: str,
                  dt_med: float, windows: list[float],
                  jump_sigmas: dict[float, float],
                  zero_baseline: bool) -> dict[str, Any]:
    """Find the strongest abrupt change, weighted toward t0.

    For each window size, compare the median of the first half with the second
    half at every sample position.  A jump close to t0 receives a larger
    exponential weight (tau = 20 s).  Changes inside the last sample interval
    are kept but flagged as ``t0_edge`` because they may be dump consequences.
    """
    empty = {
        "jump_pct": None, "jump_z": None, "jump_t": None,
        "jump_window_s": None, "jump_weight": 0.0, "jump_score": 0.0,
        "jump_edge": False, "jump_kind": None, "jump_low_sample": False,
    }
    if len(pre_pairs) < 3:
        return empty

    ts = [t for t, _ in pre_pairs]
    vs = [v for _, v in pre_pairs]
    scale = max(abs(mb), 1e-9)
    edge_limit = max(T0_EDGE_MIN_S, 2.0 * dt_med)

    best_reliable: Optional[dict[str, Any]] = None
    best_edge: Optional[dict[str, Any]] = None

    for w in windows:
        sigma = jump_sigmas.get(w, sigma_level)
        for i, end in enumerate(ts):
            lo = bisect.bisect_left(ts, end - w, 0, i + 1)
            mid = bisect.bisect_left(ts, end - w / 2.0, lo, i + 1)
            if mid <= lo or i + 1 <= mid:
                continue
            left = vs[lo:mid]
            right = vs[mid:i + 1]
            if not left or not right:
                continue
            jump = _median(right) - _median(left)
            pct = None if zero_baseline else jump / scale
            z = min(abs(jump) / sigma, 1e12)
            t_jump = ts[mid]
            dist = t0_ts - t_jump
            if dist < 0:
                continue
            weight = math.exp(-dist / JUMP_TAU_S)
            strength = math.log1p(min(z, 1e6))
            if pct is not None:
                strength += math.log1p(min(abs(pct) * 100.0, 1e4))
            cand = {
                "jump_pct": pct,
                "jump_z": z,
                "jump_t": round(t_jump - t0_ts, 3),
                "jump_window_s": w,
                "jump_weight": weight,
                "jump_score": weight * strength,
                "jump_edge": bool(dist <= edge_limit),
                "jump_kind": "step",
                "jump_low_sample": bool(len(left) < 2 or len(right) < 2),
            }
            bucket = best_edge if cand["jump_edge"] else best_reliable
            if bucket is None or cand["jump_score"] > bucket["jump_score"]:
                if cand["jump_edge"]:
                    best_edge = cand
                else:
                    best_reliable = cand

    # Single-sample spikes: a change in the final sample(s) cannot move a
    # half-window median, so score the raw deviation separately.  These are
    # filtered with a stricter z (SPIKE_MIN_Z) and flagged as single_sample.
    if signal != "digital":
        spike_reliable: Optional[dict[str, Any]] = None
        spike_edge: Optional[dict[str, Any]] = None
        for idx, (t, v) in enumerate(pre_pairs):
            dist = t0_ts - t
            if dist < 0 or dist > SPIKE_LOOKBACK_S:
                continue
            lo = bisect.bisect_left(ts, t - 3.0 * dt_med, 0, len(ts))
            hi = bisect.bisect_right(ts, t + 3.0 * dt_med, 0, len(ts))
            neighbors = [vs[k] for k in range(lo, hi) if k != idx]
            if not neighbors:
                continue
            local_med = _median(neighbors)
            z = min(abs(v - local_med) / sigma_level, 1e12)
            if z <= 0:
                continue
            pct = None if zero_baseline else (v - local_med) / scale
            weight = math.exp(-dist / JUMP_TAU_S)
            strength = math.log1p(min(z, 1e6))
            if pct is not None:
                strength += math.log1p(min(abs(pct) * 100.0, 1e4))
            cand = {
                "jump_pct": pct,
                "jump_z": z,
                "jump_t": round(t - t0_ts, 3),
                "jump_window_s": 0.0,
                "jump_weight": weight,
                "jump_score": weight * strength,
                "jump_edge": bool(dist <= edge_limit),
                "jump_kind": "spike",
                "jump_low_sample": False,
            }
            if cand["jump_edge"]:
                if spike_edge is None or cand["jump_score"] > spike_edge["jump_score"]:
                    spike_edge = cand
            elif spike_reliable is None or cand["jump_score"] > spike_reliable["jump_score"]:
                spike_reliable = cand
        spike_best = None
        for cand in (spike_reliable, spike_edge):
            if cand is not None and (spike_best is None or
                                     cand["jump_score"] > spike_best["jump_score"]):
                spike_best = cand
        step_best = None
        for cand in (best_reliable, best_edge):
            if cand is not None and (step_best is None or
                                     cand["jump_score"] > step_best["jump_score"]):
                step_best = cand
        if spike_best is not None and (step_best is None or
                                       spike_best["jump_score"] > step_best["jump_score"]):
            if spike_best["jump_edge"]:
                best_edge = spike_best
            else:
                best_reliable = spike_best

    # Report the strongest change; if it sits on the t0 edge, it is flagged
    # (and sorted after reliable jumps in _filter_candidates).
    best = None
    for cand in (best_reliable, best_edge):
        if cand is not None and (best is None or
                                 cand["jump_score"] > best["jump_score"]):
            best = cand
    return best or empty


def _signal_type(item: dict[str, Any], values: list[float]) -> str:
    uniq = {round(v, 6) for v in values}
    if len(uniq) <= 2 and uniq <= {0.0, 1.0}:
        return "digital"
    text = f"{item.get('pv', '')} {item.get('description', '')}".upper()
    if any(key in text for key in ("SETI", "GSET", "ISET", "QSET", "SETPOINT",
                                   " SET", "SET_")):
        return "setpoint"
    return "analog"


def _first_sustained(ts: list[float], vs: list[float], med: float,
                     sigma: float, digital_values: Optional[list[float]] = None
                     ) -> Optional[float]:
    if digital_values is not None:
        mode = max(set(digital_values), key=digital_values.count)
        for i in range(len(vs) - 1):
            if vs[i] != mode and vs[i + 1] == vs[i]:
                return ts[i]
        return None
    if sigma <= 0:
        return None
    limit = 6.0 * sigma
    for i in range(len(vs) - 1):
        if abs(vs[i] - med) > limit and abs(vs[i + 1] - med) > limit:
            return ts[i]
    return None


def analyze_series(item: dict[str, Any], points: list[tuple[float, float]],
                   t0_ts: float) -> Optional[dict[str, Any]]:
    """Compute pre-dump metrics for one PV."""
    lo = t0_ts + WINDOW["baseline_start"]
    hi = t0_ts + WINDOW["pre_end"]
    pts = [(t, v) for t, v in points if lo <= t <= hi]
    base = [v for t, v in pts if t < t0_ts + WINDOW["baseline_end"]]
    pre_pairs = [(t, v) for t, v in pts if t >= t0_ts + WINDOW["pre_start"]]
    pre = [v for _, v in pre_pairs]

    signal = _signal_type(item, [v for _, v in pts])
    quality: list[str] = []
    if len(base) < MIN_BASE or len(pre) < MIN_PRE:
        quality.append("insufficient")
        return {
            "pv": item["pv"],
            "description": item.get("description", ""),
            "group": item.get("group") or _group_of(item["pv"]),
            "source": item.get("source", ""),
            "unit": "",
            "signal_type": signal,
            "quality": quality,
            "n_base": len(base),
            "n_pre": len(pre),
        }

    mb = _median(base)
    raw_mad = _mad_sigma(base, mb)
    sigma = max(raw_mad, abs(mb) * 1e-6, 1e-9)
    # Near-zero relative to its own noise: percent change is meaningless.
    zero_baseline = abs(mb) <= max(ZERO_BASELINE_EPS, 10.0 * sigma)
    mt = _median(pre)
    dev = mt - mb
    rel = None if zero_baseline else dev / abs(mb)
    if rel is not None:
        rel = max(min(rel, 1e12), -1e12)
    z = min(abs(dev) / sigma, 1e12)

    ts = [t for t, _ in pre_pairs]
    ratio = _max_rate_pct(ts, pre, mb)
    digital_values = base if signal == "digital" else None
    first = _first_sustained(ts, pre, mb, sigma, digital_values)
    if first is not None and (first - t0_ts) <= WINDOW["pre_start"] + 5.0:
        quality.append("at_window_start")

    devs = [abs(v - mb) for v in pre]
    max_dev = max(devs) if devs else 0.0
    max_dev_t = ts[devs.index(max_dev)] if devs else None

    all_ts = [t for t, _ in pts]
    dt_med = _series_dt(all_ts)
    if len(all_ts) > 1:
        gaps = [b - a for a, b in zip(all_ts, all_ts[1:])]
        if any(g > 60 for g in gaps):
            quality.append("gap_>60s")
        if statistics.median(gaps) > 5:
            quality.append("sparse")
    if raw_mad <= 1e-12 and abs(dev) <= 1e-12:
        quality.append("constant")
    if zero_baseline:
        quality.append("zero_baseline")

    # Abrupt-change scan: multi-scale sliding windows with t0 proximity weight.
    windows = _jump_windows(dt_med)
    base_end_ts = t0_ts + WINDOW["baseline_end"]
    base_ts = [t for t, _ in pts if t < base_end_ts]
    base_vs = [v for t, v in pts if t < base_end_ts]
    jump_sigmas = _baseline_jump_sigmas(
        base_ts, base_vs, base_end_ts, windows, mb, sigma)
    jump = _jump_metrics(
        pre_pairs, t0_ts, mb, sigma, signal, dt_med, windows, jump_sigmas,
        zero_baseline)
    if signal == "digital":
        if first is None:
            jump = {
                "jump_pct": None, "jump_z": None, "jump_t": None,
                "jump_window_s": None, "jump_weight": 0.0,
                "jump_score": 0.0, "jump_edge": False,
                "jump_kind": "digital", "jump_low_sample": False,
            }
        else:
            dist = max(0.0, t0_ts - first)
            weight = math.exp(-dist / JUMP_TAU_S)
            jump = {
                "jump_pct": None, "jump_z": None,
                "jump_t": round(first - t0_ts, 3),
                "jump_window_s": 0.0,
                "jump_weight": weight,
                "jump_score": 50.0 * weight,
                "jump_edge": bool(dist <= max(T0_EDGE_MIN_S, dt_med)),
                "jump_kind": "digital",
                "jump_low_sample": False,
            }
    if jump.get("jump_edge"):
        quality.append("t0_edge")
    if jump.get("jump_low_sample"):
        quality.append("low_sample")
    if jump.get("jump_kind") == "spike":
        quality.append("single_sample")

    if signal == "digital":
        score = 50.0 if first is not None else 0.0
    elif zero_baseline:
        score = math.log1p(min(z, 1e6))
    else:
        zs = math.log1p(min(z, 1e6))
        rs = 0.0 if rel is None else math.log1p(min(abs(rel) * 100.0, 1e4))
        rate_s = 0.0 if ratio is None else math.log1p(min(abs(ratio), 1e4))
        score = zs + rs + 0.5 * rate_s

    return {
        "pv": item["pv"],
        "description": item.get("description", ""),
        "group": item.get("group") or _group_of(item["pv"]),
        "source": item.get("source", ""),
        "unit": "",
        "signal_type": signal,
        "base_med": mb,
        "pre_med": mt,
        "deviation": dev,
        "rel": rel,
        "z": z,
        "rate_pct": ratio,
        "first_change_t": None if first is None else round(first - t0_ts, 3),
        "max_dev": max_dev,
        "max_dev_t": None if max_dev_t is None else round(max_dev_t - t0_ts, 3),
        "n_base": len(base),
        "n_pre": len(pre),
        "zero_baseline": zero_baseline,
        "quality": quality,
        "score": score,
        "level_score": score,
        "dt_med": round(dt_med, 3),
        **jump,
    }


# ── Scan ─────────────────────────────────────────────────────

def _get_scan_lock(event_id: str, scope: str) -> threading.Lock:
    key = (event_id, scope)
    with _scan_locks_guard:
        lock = _scan_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _scan_locks[key] = lock
        return lock


def _scan(event_id: str, base: datetime, t0_offset: float,
          items: list[dict[str, Any]], scope: str, preset_hash: str,
          workers: int = DEFAULT_WORKERS,
          deadline_s: float = DEFAULT_DEADLINE_S) -> dict[str, Any]:
    t0_abs = base + timedelta(seconds=t0_offset)
    start = t0_abs + timedelta(seconds=WINDOW["baseline_start"])
    end = t0_abs + timedelta(seconds=WINDOW["pre_end"])

    started = time.time()
    deadline = started + deadline_s
    executor = ThreadPoolExecutor(max_workers=max(1, int(workers)))
    futures = {
        executor.submit(_fetch_one, item, start, end, base): item
        for item in items
    }
    fetched: dict[str, tuple[list[tuple[float, float]], dict[str, Any], Optional[str]]] = {}
    partial = False
    try:
        for future in as_completed(futures, timeout=max(0.1, deadline - time.time())):
            pv, pts, meta, error = future.result()
            fetched[pv] = (pts, meta, error)
    except FuturesTimeout:
        partial = True
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    metrics: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    no_data_pvs: list[str] = []
    no_data = 0
    scanned = 0
    for item in items:
        pv = item["pv"]
        if pv not in fetched:
            errors.append({"pv": pv, "error": "timeout"})
            continue
        pts, meta, error = fetched[pv]
        if error:
            errors.append({"pv": pv, "error": error})
            continue
        if not pts:
            no_data += 1
            no_data_pvs.append(pv)
            continue
        scanned += 1
        metric = analyze_series(item, pts, t0_abs.timestamp())
        if metric is not None:
            metric["unit"] = str(meta.get("unit") or "")
            metrics.append(metric)

    doc = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
        "generated_ts": time.time(),
        "event_id": event_id,
        "event_timestamp": base.isoformat(timespec="seconds"),
        "t0_offset_sec": round(float(t0_offset), 3),
        "scope": scope,
        "preset_hash": preset_hash,
        "window": WINDOW,
        "pv_count": len(items),
        "scanned": scanned,
        "no_data": no_data,
        "error_count": len(errors),
        "partial": partial,
        "elapsed_sec": round(time.time() - started, 2),
        "metrics": metrics,
        "errors": errors,
        "no_data_pvs": no_data_pvs,
    }
    _save_cached(doc)
    return doc


# ── Public API ───────────────────────────────────────────────

def _is_jump_candidate(m: dict[str, Any], min_rel_pct: float,
                       min_z: float) -> bool:
    signal = m.get("signal_type")
    if signal == "digital":
        return m.get("jump_t") is not None
    if m.get("jump_z") is None:
        return False
    jz = float(m.get("jump_z") or 0.0)
    if m.get("jump_kind") == "spike":
        if jz < max(min_z, SPIKE_MIN_Z):
            return False
    elif jz < min_z:
        return False
    if m.get("zero_baseline"):
        return True
    jp = m.get("jump_pct")
    return jp is not None and abs(jp) * 100.0 >= min_rel_pct


def _is_level_candidate(m: dict[str, Any], min_rel_pct: float,
                        min_z: float) -> bool:
    signal = m.get("signal_type")
    if signal == "digital":
        return m.get("first_change_t") is not None
    if m.get("zero_baseline"):
        return float(m.get("z") or 0.0) >= max(min_z, 20.0)
    rel = m.get("rel")
    rate = m.get("rate_pct")
    rel_ok = rel is not None and abs(rel) * 100.0 >= min_rel_pct
    rate_ok = rate is not None and abs(rate) >= min_rel_pct
    if not (rel_ok or rate_ok):
        return False
    return float(m.get("z") or 0.0) >= min_z


def _filter_candidates(doc: dict[str, Any], min_rel_pct: float,
                       min_z: float, top: int, mode: str = DEFAULT_MODE,
                       group_cap: int = GROUP_CAP) -> tuple[list[dict[str, Any]], int]:
    if mode not in VALID_MODES:
        raise ValueError(f"unknown mode: {mode}")

    picked: list[dict[str, Any]] = []
    for m in doc.get("metrics", []):
        quality = m.get("quality") or []
        if "insufficient" in quality:
            continue
        is_jump = _is_jump_candidate(m, min_rel_pct, min_z)
        is_level = _is_level_candidate(m, min_rel_pct, min_z)
        if mode == "abrupt":
            ok = is_jump
        elif mode == "level":
            ok = is_level
        else:
            ok = is_jump or is_level
        if not ok:
            continue
        m["match"] = ("both" if (is_jump and is_level)
                      else ("jump" if is_jump else "level"))
        picked.append(m)

    def sort_key(m: dict[str, Any]):
        has_jump = m.get("match") in ("jump", "both")
        edge = bool(m.get("jump_edge")) if has_jump else False
        return (
            1 if has_jump else 0,
            0 if edge else 1,          # reliable (non-edge) jumps first
            float(m.get("jump_score") or 0.0) if has_jump else 0.0,
            float(m.get("level_score") or m.get("score") or 0.0),
            abs(float(m.get("z") or 0.0)),
        )

    picked.sort(key=sort_key, reverse=True)

    out: list[dict[str, Any]] = []
    per_group: dict[str, int] = {}
    edge_shown = 0
    for m in picked:
        is_edge = (m.get("match") in ("jump", "both")
                   and bool(m.get("jump_edge")))
        if is_edge:
            if edge_shown >= EDGE_TOP:
                continue
            edge_shown += 1
        group = m.get("group") or "Other"
        if per_group.get(group, 0) >= group_cap:
            continue
        per_group[group] = per_group.get(group, 0) + 1
        out.append(m)
        if len(out) >= top:
            break
    return out, len(picked)


def detect_pv_candidates(event_id: str, base: datetime, t0_offset: float,
                         scope: str = DEFAULT_SCOPE,
                         mode: str = DEFAULT_MODE,
                         refresh: bool = False,
                         min_rel_pct: float = DEFAULT_MIN_REL_PCT,
                         min_z: float = DEFAULT_MIN_Z,
                         top: int = 30,
                         workers: int = DEFAULT_WORKERS,
                         deadline_s: float = DEFAULT_DEADLINE_S) -> dict[str, Any]:
    """Return filtered candidates, scanning the archiver if needed."""
    if not is_valid_event_id(event_id):
        raise ValueError(f"invalid event_id: {event_id}")
    if mode not in VALID_MODES:
        raise ValueError(f"unknown mode: {mode}")
    if base.tzinfo is None:
        base = base.replace(tzinfo=KST)
    items = build_candidates(scope)
    preset_hash = candidate_hash(items)
    lock = _get_scan_lock(event_id, scope)
    with lock:
        doc = None
        cached = False
        cached_doc = _load_cached(event_id, scope, preset_hash)
        if cached_doc is not None and cached_doc.get("event_timestamp") != base.isoformat(timespec="seconds"):
            cached_doc = None
        if cached_doc is not None:
            age = time.time() - float(cached_doc.get("generated_ts") or 0.0)
            if not refresh or age < REFRESH_COOLDOWN_S:
                doc = cached_doc
                cached = True
        if doc is None:
            with _scan_semaphore:
                doc = _scan(event_id, base, t0_offset, items, scope,
                            preset_hash, workers=workers, deadline_s=deadline_s)

    candidates, matched = _filter_candidates(
        doc, min_rel_pct=float(min_rel_pct), min_z=float(min_z),
        top=int(top), mode=mode)
    return {
        "available": True,
        "event_id": event_id,
        "scope": scope,
        "mode": mode,
        "cached": cached,
        "generated_at": doc.get("generated_at"),
        "t0_offset_sec": doc.get("t0_offset_sec"),
        "event_timestamp": doc.get("event_timestamp"),
        "window": doc.get("window"),
        "params": {
            "min_rel_pct": float(min_rel_pct),
            "min_z": float(min_z),
            "top": int(top),
            "mode": mode,
            "group_cap": GROUP_CAP,
            "jump_windows_s": list(JUMP_WINDOWS_S),
            "jump_tau_s": JUMP_TAU_S,
            "t0_edge_min_s": T0_EDGE_MIN_S,
            "spike_lookback_s": SPIKE_LOOKBACK_S,
        },
        "stats": {
            "pv_count": doc.get("pv_count", 0),
            "scanned": doc.get("scanned", 0),
            "no_data": doc.get("no_data", 0),
            "error_count": doc.get("error_count", 0),
            "partial": bool(doc.get("partial")),
            "elapsed_sec": doc.get("elapsed_sec"),
            "matched": matched,
            "shown": len(candidates),
            "edge_shown": sum(
                1 for m in candidates
                if m.get("match") in ("jump", "both") and m.get("jump_edge")
            ),
        },
        "candidates": candidates,
    }
