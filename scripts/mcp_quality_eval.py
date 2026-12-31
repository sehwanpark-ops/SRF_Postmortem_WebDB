#!/usr/bin/env python3
"""Golden checks for MCP answer-level behavior.

Run against a live JSON instance::

    python3 scripts/mcp_quality_eval.py --url http://127.0.0.1:8766/mcp

The checks are deliberately about evidence discipline, not prose similarity:
- class vs root cause
- first interlock vs downstream KSU
- tau_reliable handling
- image panel metadata
- curated example selection
- cohort/notes routing
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from typing import Any


EXTRA_HEADERS: dict[str, str] = {}


def call(url: str, tool: str, args: dict[str, Any], req_id: int = 1) -> dict[str, Any]:
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": args},
    }).encode()
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    headers.update(EXTRA_HEADERS)
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.load(resp)
    result = payload.get("result") or {}
    content = result.get("content") or []
    text = content[0].get("text") if content else "{}"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"_raw": text}


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(("PASS " if ok else "FAIL ") + name + (f" — {detail}" if detail else ""))
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8766/mcp")
    ap.add_argument(
        "--header",
        action="append",
        default=[],
        metavar="'Name: value'",
        help="extra HTTP header (repeatable), e.g. Cloudflare Access + Bearer",
    )
    args = ap.parse_args()
    url = args.url
    for raw in args.header:
        name, sep, value = raw.partition(":")
        if not sep or not name.strip():
            raise SystemExit(f"invalid --header (expected 'Name: value'): {raw!r}")
        EXTRA_HEADERS[name.strip()] = value.strip()
    failures = 0

    a = call(url, "postmortem_explain_event", {"event_id": "20261013_212628"})
    first = ((a.get("primary_interlock") or {}).get("channel") or "")
    failures += not check(
        "CM3 ARC is not called a quench",
        a.get("root_cause", {}).get("fault_family") == "cm_arc"
        and first.startswith("ARC_CM3"),
        f"family={a.get('root_cause', {}).get('fault_family')} first={first}",
    )
    claims = " ".join(c.get("claim", "") for c in a.get("claim_checks") or [])
    failures += not check(
        "CM3 ARC has no QUEN evidence",
        "quench" in claims.lower(),
        "expected a forbidden quench claim",
    )

    b = call(url, "postmortem_explain_event", {"event_id": "20251205_014253"})
    first_b = ((b.get("primary_interlock") or {}).get("channel") or "")
    seq = b.get("sequence") or {}
    failures += not check(
        "CM1 quench first digital is QUEN_CM1",
        first_b.startswith("QUEN_CM1"),
        first_b,
    )
    failures += not check(
        "CM1 quench tau is marked unreliable",
        seq.get("tau_reliable") is False,
        str(seq.get("tau_reliable")),
    )
    claims_b = " ".join(c.get("claim", "") for c in b.get("claim_checks") or [])
    failures += not check(
        "CM1 quench forbids a single tau and KSU root cause",
        ("tau" in claims_b.lower() and "ksu" in claims_b.lower()),
        claims_b[:200],
    )
    post = b.get("late_post_dump") or []
    post_names = [x.get("channel") for x in post]
    failures += not check(
        "CM1 quench VAC trips are after beam 50%",
        "VAC_CM3_FC3_d" in post_names and "VAC_CM2_FC2_d" in post_names,
        str(post_names),
    )
    failures += not check(
        "CM1 quench forbids VAC/MIS as the dump trigger",
        "VAC/MIS" in claims_b,
        claims_b[:300],
    )
    mech_b = " ".join(s.get("text", "") for s in b.get("mechanism") or [])
    failures += not check(
        "CM1 quench mechanism keeps remaining RF on after dump",
        "남은 RF" in mech_b and "VAC" in mech_b and "dump trigger" in mech_b,
        mech_b[-260:],
    )
    imgs = b.get("images") or []
    failures += not check(
        "image metadata carries event_id/visible_channels",
        bool(imgs) and all(
            i.get("event_id") == "20251205_014253"
            and i.get("visible_channels")
            and i.get("caption_ko")
            for i in imgs
        ),
        f"n={len(imgs)}",
    )

    m = call(url, "postmortem_explain_event", {"event_id": "20240603_183741"})
    mech_m = " ".join(x.get("text", "") for x in m.get("mechanism") or [])
    failures += not check(
        "MPS events use beam-loss-first mechanism",
        m.get("root_cause", {}).get("fault_family") == "mps"
        and "MPS" in mech_m and "빔 손실이 먼저" in mech_m
        and "수백 ms" in mech_m,
        f"family={m.get('root_cause', {}).get('fault_family')}",
    )

    ctl = call(url, "postmortem_explain_event", {"event_id": "20250703_041612"})
    mech_c = " ".join(x.get("text", "") for x in ctl.get("mechanism") or [])
    failures += not check(
        "FOFB events use CONTROL mechanism",
        ctl.get("root_cause", {}).get("fault_family") == "control"
        and "FOFB/TFS" in mech_c,
        f"family={ctl.get('root_cause', {}).get('fault_family')}",
    )

    f = call(url, "postmortem_explain_event", {"event_id": "20241002_171719"})
    fsum = f.get("summary") or {}
    fwarn = " ".join(fsum.get("warnings") or [])
    failures += not check(
        "post-dump first digital is flagged",
        fsum.get("primary_interlock_after_beam") is True
        and ("beam 50%" in fwarn or "post-dump" in fwarn),
        f"after_beam={fsum.get('primary_interlock_after_beam')}",
    )

    c = call(url, "postmortem_find_examples", {"topic": "cm_single_fault"})
    ids = [e.get("event_id") for e in c.get("examples") or []]
    failures += not check(
        "cm_single_fault uses ARC/flowmeter examples",
        "20261013_212628" in ids and "20260623_110438" in ids,
        str(ids),
    )

    d = call(url, "postmortem_analyze_cohort",
             {"fault_family": "cm_arc", "limit": 5})
    failures += not check(
        "cohort returns cm_arc events",
        d.get("available") is True and (d.get("total_filtered") or 0) > 0,
        f"total={d.get('total_filtered')}",
    )

    e = call(url, "postmortem_route_question",
             {"question": "CM 하나 fault로 빔덤프 메커니즘을 설명해줘"})
    failures += not check(
        "route recommends explain_event",
        "postmortem_explain_event" in (e.get("recommended_tools") or []),
        str(e.get("recommended_tools")),
    )

    g = call(url, "postmortem_get_glossary", {})
    phys = g.get("physics") or {}
    vt = (phys.get("pls2") or {}).get("vertical_test") or {}
    failures += not check(
        "vertical test is under pls2, not internal_test_notes",
        "internal_test_notes" not in phys and vt.get("date") == "2020-04-05",
        f"internal={'internal_test_notes' in phys} date={vt.get('date')}",
    )
    bc = call(url, "postmortem_get_glossary", {"topic": "beam_dump_causes"})
    cats = bc.get("categories") or []
    failures += not check(
        "beam_dump_causes has one interlock table",
        len(cats) == 13 and all(c.get("interlock_rows") for c in cats),
        f"n={len(cats)}",
    )
    ff = call(url, "postmortem_get_glossary", {"topic": "cavity_figures_of_merit"})
    exprs = " | ".join(e.get("expr", "") for e in ff.get("equations") or [])
    failures += not check(
        "U/Pc use R/Q without the factor-2 error",
        "U = V^2 / (omega*(R/Q))" in exprs
        and "Pc = V^2 / ((R/Q)*Q0)" in exprs,
        exprs[:220],
    )

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
