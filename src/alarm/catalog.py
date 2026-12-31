"""Alarm PV catalog: seed from CSV, query current state, update mapping.

The CSV under data/alarm/ is a one-time seed.  After the first import the
SQLite table `alarm_pv_catalog` is the source of truth; the dashboard edits it.
"""

from __future__ import annotations

import csv
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .event_link import apply_event_alarm_backfill_queue
from .polarity import normalize_rules

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
SEED_PATH = PROJECT_ROOT / "data" / "alarm" / "alarm_pv_catalog_seed.csv"
POLARITY_PATH = PROJECT_ROOT / "data" / "alarm" / "alarm_polarity.csv"

SOURCE_BY_SUBSYSTEM = {
    "KSU1": "KSU/KSU1_Status.opi",
    "KSU2": "KSU/KSU2_Status.opi",
    "KSU3": "KSU/KSU3_Status.opi",
    "CRM1": "cryo_module/Readychain1.opi",
    "CRM2": "cryo_module/Readychain2.opi",
    "CRM3": "cryo_module/Readychain3.opi",
    "CRG": "cryogenic/CRG_Status.opi",
}


def _severity(confidence: str) -> str:
    return {"high": "high", "medium": "medium", "low": "low"}.get(
        (confidence or "").lower(), "medium"
    )


def load_polarity() -> dict[str, dict[str, str]]:
    """Load data/alarm/alarm_polarity.csv (generated from the OPI rules)."""
    if not POLARITY_PATH.exists():
        return {}
    out: dict[str, dict[str, str]] = {}
    with open(POLARITY_PATH, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            pv = (r.get("pv") or "").strip()
            if pv:
                out[pv] = r
    return out


log = logging.getLogger(__name__)

# ── 2026-12-28 KSU alarm catalog update (192.0.2.10-only operation) ──
# Labels verified against the PAL-III Signal List (LfdNr -> Signal list) and
# the live IOC records on 192.0.2.10.  These migrations are idempotent:
# label fixes only trigger on the known legacy strings, and new PV rows use
# INSERT OR IGNORE so operator edits are not overwritten.
_KSU_DESC_FIXES = {
    "AI_LOW_FAULT38": (
        ("Anode Voltage  Requlation too low", "Anode Voltage Regulation too low"),
        "Circulator inlet temp too low",
    ),
    "AI_HIGH_FAULT38": (
        ("Anode Voltage Regulation too high",),
        "Circulator inlet temp too high",
    ),
    "AI_LOW_FAULT39": (
        ("Cathode Volage  Requlation too low", "Cathode Voltage Regulation too low"),
        "Circulator outlet temp too low",
    ),
    "AI_HIGH_FAULT39": (
        ("Cathode Voltage Regulation too high",),
        "Circulator outlet temp too high",
    ),
    "AI_HIGH_FAULT40": (
        ("KSH Water Flow too high",),
        "KSU Water Flow too high",
    ),
}

# suffix: (description, analog AI index, match_type, confidence, severity)
_KSU_NEW_ALARMS = {
    "AI_LOW_FAULT62": ("HVPS Water inlet temp too low", "46", "analog", "high", "high"),
    "AI_HIGH_FAULT62": ("HVPS Water inlet temp too high", "46", "analog", "high", "high"),
    "AI_LOW_FAULT63": ("HVPS Water outlet temp too low", "47", "analog", "high", "high"),
    "AI_HIGH_FAULT63": ("HVPS Water outlet temp too high", "47", "analog", "high", "high"),
    "AI_LOW_FAULT64": ("Circulator water flow too low", "48", "analog", "high", "high"),
    "AI_HIGH_FAULT64": ("Circulator water flow too high", "48", "analog", "high", "high"),
    "ICS_FAULT_M3_14": ("RF Drive incident Power too high", "3", "semantic", "high", "high"),
    "ICS_FAULT_M1_11": ("HVPS Arc2", "", "none", "none", "medium"),
    "ICS_FAULT_M1_9": ("RF to BEAM by PAL", "", "none", "none", "medium"),
    "ICS_FAULT_M1_10": ("High Voltage OFF by PAL", "", "none", "none", "medium"),
}
_KSU_ANALOG_DESC = {
    "3": "D40W.RFPi",
    "46": "HVPS.WatTin",
    "47": "HVPS.WatTout",
    "48": "CIR.WatFlow",
}


def apply_ksu_alarm_catalog_update(conn) -> int:
    """Fix KSU AI labels and add the missing KSU alarm PVs.

    Covers the 2026-12-28 dashboard update needed before removing the
    198.51.100.x PLC network: AI 38/39 label corrections, the KSU High/AI
    40 typo, and the 10 PVs/KSU that exist on the IOC but were not yet in
    the catalog (AI_LOW/HIGH 62-64, ICS M3_14, ICS M1_9/10/11).
    """
    changed = 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for ksu in (1, 2, 3):
        subsystem = f"KSU{ksu}"
        for suffix, (old_values, new_desc) in _KSU_DESC_FIXES.items():
            pv = f"SR:RF:{subsystem}:{suffix}"
            marks = ",".join("?" for _ in old_values)
            cur = conn.execute(
                f"""
                UPDATE alarm_pv_catalog
                   SET description = ?, updated_by = ?, updated_at = ?
                 WHERE pv = ? AND description IN ({marks})
                """,
                (new_desc, "catalog_20261228", now, pv, *old_values),
            )
            changed += cur.rowcount

        rows = []
        for suffix, (desc, ai_idx, match_type, confidence, severity) in _KSU_NEW_ALARMS.items():
            pv = f"SR:RF:{subsystem}:{suffix}"
            graph_pv = f"SR:RF:{subsystem}:AI{ai_idx}" if ai_idx else ""
            graph_desc = (
                f"KSU#{ksu}-{_KSU_ANALOG_DESC[ai_idx]}" if ai_idx else ""
            )
            rows.append((
                pv, desc, subsystem, SOURCE_BY_SUBSYSTEM[subsystem],
                graph_pv, graph_desc, match_type, confidence,
                "0", "1", 1, severity, "catalog_20261228", now,
                '["pv0==1"]', '["pv0==0"]', "normal", "expr",
            ))
        cur = conn.executemany(
            """
            INSERT OR IGNORE INTO alarm_pv_catalog
                (pv, description, subsystem, source_file, graph_pv,
                 graph_description, match_type, confidence, alarm_state,
                 normal_state, enabled, severity, updated_by, updated_at,
                 alarm_expr, normal_expr, default_state, state_mode)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        changed += cur.rowcount
    if changed:
        conn.commit()
    return changed


def migrate_alarm_ca_addr(config_path: Path | None = None) -> bool:
    """Drop 198.51.100.x IOC addresses and leave only 192.0.2.10.

    One-way cleanup for the PLC-network decommissioning.  It only touches a
    config that still lists a 198.51.100.x address, preserves the rest of the
    YAML text, and writes a timestamped backup on first change.
    """
    path = config_path or (PROJECT_ROOT / "config" / "config.yaml")
    if not path.exists():
        return False
    try:
        import yaml

        text = path.read_text(encoding="utf-8")
        cfg = yaml.safe_load(text) or {}
        alarm = cfg.get("alarm")
        if not isinstance(alarm, dict):
            return False
        tokens = str(alarm.get("ca_addr_list") or "").split()
        if not any(t.startswith("198.51.100.") for t in tokens):
            return False
        m = re.search(r"(?m)^(\s*ca_addr_list\s*:\s*)(.*?)\s*$", text)
        if not m:
            return False
        new_text = text[:m.start()] + f"{m.group(1)}192.0.2.10" + text[m.end():]
        new_text = re.sub(
            r"(?m)^(\s*ca_auto_addr_list\s*:\s*).*$", r'\g<1>"NO"', new_text
        )
        new_cfg = yaml.safe_load(new_text) or {}
        new_alarm = new_cfg.get("alarm") or {}
        if (str(new_alarm.get("ca_addr_list") or "").strip() != "192.0.2.10"
                or str(new_alarm.get("ca_auto_addr_list") or "").strip() != "NO"):
            return False
        bak = path.with_name(path.name + ".bak.20261228_alarm_ca")
        if not bak.exists():
            try:
                bak.write_text(text, encoding="utf-8")
            except OSError:
                pass
        path.write_text(new_text, encoding="utf-8")
        log.warning("alarm.ca_addr_list migrated to 192.0.2.10 (backup: %s)", bak)
        return True
    except Exception:
        log.exception("alarm.ca_addr_list migration failed")
        return False


def apply_ksu_polarity_fix(conn) -> int:
    """Rewrite legacy KSU -1/1 rules to the live enum 0=normal/1=alarm rules.

    Idempotent: only rows still carrying the legacy expressions are touched.
    Runs on startup so existing databases are repaired without a CSV refresh.
    """
    rows = conn.execute(
        """
        SELECT pv, alarm_expr, normal_expr
          FROM alarm_pv_catalog
         WHERE pv LIKE 'SR:RF:KSU%'
        """
    ).fetchall()
    fixed = 0
    for row in rows:
        try:
            alarm = json.loads(row["alarm_expr"] or "[]")
            normal = json.loads(row["normal_expr"] or "[]")
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if not isinstance(alarm, list) or not isinstance(normal, list):
            continue
        new_alarm, new_normal = normalize_rules(row["pv"], alarm, normal)
        if new_alarm == alarm and new_normal == normal:
            continue
        conn.execute(
            """
            UPDATE alarm_pv_catalog
               SET alarm_expr = ?, normal_expr = ?, state_mode = 'expr'
             WHERE pv = ?
            """,
            (
                json.dumps(new_alarm, ensure_ascii=False),
                json.dumps(new_normal, ensure_ascii=False),
                row["pv"],
            ),
        )
        fixed += 1
    if fixed:
        conn.commit()
    return fixed


def apply_alarm_polarity(conn, refresh: bool = False) -> int:
    """Fill polarity columns from the OPI rules.

    Existing user edits are preserved by default: only rows with an empty
    state_mode are updated, and `enabled` is only forced to 0 for multi-state
    summary PVs.  ``refresh=True`` re-applies the rules to every row (used by
    scripts/refresh_alarm_polarity.py after the extractor changes); graph-PV
    mappings and updated_by are never touched.

    Also runs the idempotent startup alarm migrations: the KSU polarity fix
    and any pending event-alarm backfill queue.
    """
    polarity = load_polarity()
    updated = 0
    if polarity:
        where = "pv = ?" if refresh else "pv = ? AND (state_mode IS NULL OR state_mode = '')"
        for pv, p in polarity.items():
            cur = conn.execute(
                f"""
                UPDATE alarm_pv_catalog
                   SET alarm_expr = ?, normal_expr = ?, default_state = ?, state_mode = ?,
                       enabled = CASE WHEN ? = 0 THEN 0 ELSE enabled END
                 WHERE {where}
                """,
                (
                    p.get("alarm_expr", ""),
                    p.get("normal_expr", ""),
                    p.get("default_state", ""),
                    p.get("state_mode", ""),
                    int(p.get("enabled", 1)),
                    pv,
                ),
            )
            updated += cur.rowcount
        conn.commit()
    # Always run after the CSV pass so legacy rows are repaired even when
    # refresh=True was called with an older CSV.  Also apply the one-way KSU
    # catalog/config migrations for 192.0.2.10-only operation.
    migrate_alarm_ca_addr()
    return (updated + apply_ksu_polarity_fix(conn)
            + apply_ksu_alarm_catalog_update(conn)
            + apply_event_alarm_backfill_queue(conn))


def monitor_catalog(conn) -> list[dict[str, Any]]:
    """Rows the CA monitor should subscribe to."""
    rows = conn.execute(
        """
        SELECT pv, description, subsystem, alarm_expr, normal_expr,
               default_state, state_mode
          FROM alarm_pv_catalog
         WHERE enabled = 1
         ORDER BY subsystem, pv
        """
    ).fetchall()
    return [dict(r) for r in rows]


def seed_alarm_catalog(conn) -> int:
    """Import the seed CSV once, when the catalog table is empty.

    Returns the number of inserted rows (0 if already seeded / no seed file).
    """
    count = conn.execute("SELECT COUNT(*) FROM alarm_pv_catalog").fetchone()[0]
    if count:
        return 0
    if not SEED_PATH.exists():
        return 0

    polarity = load_polarity()
    rows: list[tuple] = []
    with open(SEED_PATH, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            pv = (r.get("alarm_pv") or "").strip()
            if not pv:
                continue
            subsystem = (r.get("alarm_file") or "").strip()
            pol = polarity.get(pv, {})
            rows.append((
                pv,
                (r.get("description") or "").strip(),
                subsystem,
                SOURCE_BY_SUBSYSTEM.get(subsystem, ""),
                (r.get("graph_pv") or "").strip(),
                (r.get("graph_description") or "").strip(),
                (r.get("match_type") or "").strip(),
                (r.get("confidence") or "").strip(),
                "0",                      # legacy polarity defaults
                "1",
                pol.get("alarm_expr", ""),
                pol.get("normal_expr", ""),
                pol.get("default_state", ""),
                pol.get("state_mode", ""),
                int(pol.get("enabled", 1)),
                _severity(r.get("confidence") or ""),
                "seed",
            ))
    if not rows:
        return 0
    conn.executemany(
        """
        INSERT OR IGNORE INTO alarm_pv_catalog
            (pv, description, subsystem, source_file, graph_pv, graph_description,
             match_type, confidence, alarm_state, normal_state,
             alarm_expr, normal_expr, default_state, state_mode,
             enabled, severity, updated_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def _split_multi(value: Optional[str]) -> list[str]:
    if not value:
        return []
    return [x.strip() for x in value.split(";") if x.strip()]


def _row_to_item(row) -> dict[str, Any]:
    d = dict(row)
    d["graph_pv_list"] = _split_multi(d.get("graph_pv"))
    d["graph_description_list"] = _split_multi(d.get("graph_description"))
    d["live_state"] = d.get("live_state") or "unknown"
    d["mapped"] = bool(d.get("graph_pv_list"))
    return d


def list_alarm_states(
    conn,
    subsystem: Optional[str] = None,
    state: Optional[str] = None,
    mapping: Optional[str] = None,
    enabled: Optional[str] = None,
    q: Optional[str] = None,
) -> list[dict[str, Any]]:
    sql = """
        SELECT c.pv, c.description, c.subsystem, c.source_file,
               c.graph_pv, c.graph_description, c.match_type, c.confidence,
               c.alarm_state, c.normal_state, c.enabled, c.severity,
               c.updated_by, c.updated_at,
               s.value AS live_value, s.state AS live_state, s.ts_utc AS live_ts
        FROM alarm_pv_catalog c
        LEFT JOIN alarm_last_state s ON s.pv = c.pv
        WHERE 1=1
    """
    params: list[Any] = []
    if subsystem:
        sql += " AND c.subsystem = ?"
        params.append(subsystem)
    if state:
        if state == "unknown":
            sql += " AND (s.state IS NULL OR s.state = 'unknown')"
        else:
            sql += " AND s.state = ?"
            params.append(state)
    if mapping == "mapped":
        sql += " AND TRIM(COALESCE(c.graph_pv, '')) <> ''"
    elif mapping == "unmapped":
        sql += " AND TRIM(COALESCE(c.graph_pv, '')) = ''"
    if enabled in ("0", "1"):
        sql += " AND c.enabled = ?"
        params.append(int(enabled))
    if q:
        sql += " AND (c.pv LIKE ? OR c.description LIKE ?)"
        like = f"%{q}%"
        params.extend([like, like])
    sql += " ORDER BY c.subsystem, c.pv"
    return [_row_to_item(r) for r in conn.execute(sql, params).fetchall()]


def alarm_summary(conn) -> dict[str, int]:
    """Counts for the dashboard.

    State counts are over enabled alarms only; disabled rows (multi-state
    summaries such as ACTUAL_STATE) are reported separately.
    """
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN c.enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled,
            COALESCE(SUM(CASE WHEN c.enabled = 1 AND s.state = 'alarm' THEN 1 ELSE 0 END), 0) AS alarm,
            COALESCE(SUM(CASE WHEN c.enabled = 1 AND s.state = 'normal' THEN 1 ELSE 0 END), 0) AS normal,
            COALESCE(SUM(CASE WHEN c.enabled = 1 AND s.state = 'complex' THEN 1 ELSE 0 END), 0) AS complex,
            COALESCE(SUM(CASE WHEN c.enabled = 1
                               AND (s.state IS NULL OR s.state = 'unknown') THEN 1 ELSE 0 END), 0) AS unknown,
            COALESCE(SUM(CASE WHEN c.enabled = 1
                               AND TRIM(COALESCE(c.graph_pv, '')) = '' THEN 1 ELSE 0 END), 0) AS unmapped,
            COALESCE(SUM(CASE WHEN c.enabled = 0 THEN 1 ELSE 0 END), 0) AS disabled
        FROM alarm_pv_catalog c
        LEFT JOIN alarm_last_state s ON s.pv = c.pv
        """
    ).fetchone()
    return {k: int(row[k] or 0) for k in row.keys()}


def live_states(conn) -> dict[str, dict[str, Any]]:
    """Compact current-state map used by the 1-second dashboard poll."""
    rows = conn.execute(
        "SELECT pv, value, state, ts_utc FROM alarm_last_state"
    ).fetchall()
    return {
        r["pv"]: {
            "state": r["state"] or "unknown",
            "value": r["value"],
            "ts": r["ts_utc"],
        }
        for r in rows
    }


def get_monitor_status(conn) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM alarm_monitor_status WHERE id = 1").fetchone()
    if not row:
        return {
            "running": False, "pid": None, "started_at": None,
            "last_heartbeat": None, "pv_count": 0, "connected_count": 0,
            "transition_count": 0, "error": "",
        }
    d = dict(row)
    d["running"] = bool(d.get("running"))
    return d


def update_alarm_catalog(conn, pv: str, data: dict[str, Any], changed_by: str = "web"):
    """Update one catalog row and append a mapping-history entry."""
    old = conn.execute(
        "SELECT graph_pv, enabled FROM alarm_pv_catalog WHERE pv = ?", (pv,)
    ).fetchone()
    if not old:
        return None

    fields: list[str] = []
    params: list[Any] = []

    if "graph_pv" in data:
        gp = data.get("graph_pv")
        if isinstance(gp, (list, tuple)):
            gp = ";".join(str(x).strip() for x in gp if str(x).strip())
        else:
            gp = ";".join(_split_multi(str(gp or "")))
        fields.append("graph_pv = ?")
        params.append(gp)

    if "graph_description" in data:
        gd = data.get("graph_description")
        if isinstance(gd, (list, tuple)):
            gd = ";".join(str(x).strip() for x in gd if str(x).strip())
        else:
            gd = ";".join(x.strip() for x in str(gd or "").split(";") if x.strip())
        fields.append("graph_description = ?")
        params.append(gd)

    if "enabled" in data:
        fields.append("enabled = ?")
        params.append(1 if int(data.get("enabled") or 0) else 0)

    if "severity" in data:
        sev = str(data.get("severity") or "medium")
        if sev not in ("low", "medium", "high"):
            sev = "medium"
        fields.append("severity = ?")
        params.append(sev)

    if "alarm_state" in data:
        fields.append("alarm_state = ?")
        params.append(str(data.get("alarm_state") or ""))
    if "normal_state" in data:
        fields.append("normal_state = ?")
        params.append(str(data.get("normal_state") or ""))

    if not fields:
        return None

    fields.append("updated_by = ?")
    params.append(changed_by)
    fields.append("updated_at = ?")
    params.append(datetime.now(timezone.utc).isoformat(timespec="seconds"))
    params.append(pv)

    conn.execute(f"UPDATE alarm_pv_catalog SET {', '.join(fields)} WHERE pv = ?", params)

    new_graph = data.get("graph_pv", old["graph_pv"])
    if isinstance(new_graph, (list, tuple)):
        new_graph = ";".join(str(x).strip() for x in new_graph if str(x).strip())
    new_enabled = data.get("enabled", old["enabled"])
    conn.execute(
        """
        INSERT INTO alarm_mapping_history
            (pv, old_graph_pv, new_graph_pv, old_enabled, new_enabled, changed_by)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (pv, old["graph_pv"], new_graph, old["enabled"],
         1 if int(new_enabled or 0) else 0, changed_by),
    )
    conn.commit()
    return conn.execute(
        "SELECT * FROM alarm_pv_catalog WHERE pv = ?", (pv,)
    ).fetchone()
