"""CLI to assemble and print the full evidence packet and ledger for a case_id."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Ensure flat imports work when invoked as `python code/tools/cli.py <case_id>`
CODE_ROOT = Path(__file__).resolve().parents[1]
if str(CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(CODE_ROOT))

from tools import (  # noqa: E402
    EvidenceLedger,
    ToolContext,
    get_ab_tests,
    get_brief,
    get_deliveries,
    get_limits,
    get_outcomes,
    get_peers,
    get_request,
    get_secondary,
    get_video_segments,
    list_ads,
    list_scopes,
)


def build_evidence_packet(case_id: str, ctx: ToolContext | None = None) -> dict[str, Any]:
    """Retrieve the full cutoff-enforced evidence packet and ledger for case_id."""
    c = ctx or ToolContext(ledger=EvidenceLedger(case_id=case_id))
    req = get_request(case_id, ctx=c)
    as_of = req["as_of"]
    brief = get_brief(req["campaign_id"], ctx=c)
    scopes = list_scopes(case_id, ctx=c)
    ads = list_ads(case_id, source="campaign", ctx=c)
    deliveries = get_deliveries(case_id, as_of, ctx=c)
    delivery_ids = [d["delivery_id"] for d in deliveries["deliveries"]]
    outcomes = get_outcomes(delivery_ids, as_of, event=req["success_event"], ctx=c)
    secondary = get_secondary(delivery_ids, as_of, metric=req["secondary_metric"], ctx=c)
    limits = get_limits(case_id, as_of, ctx=c)
    ab_tests = get_ab_tests(case_id, as_of, ctx=c)

    video_segments: list[dict[str, Any]] = []
    for did in delivery_ids:
        vseg = get_video_segments(did, as_of=as_of, ctx=c)
        if vseg["segments"]:
            video_segments.append(vseg)

    peers = get_peers(case_id, as_of=as_of, ctx=c)
    return {
        "case_id": case_id,
        "as_of": as_of,
        "request": req,
        "brief": brief,
        "scopes": scopes,
        "ads": ads,
        "deliveries": deliveries,
        "outcomes": outcomes,
        "secondary": secondary,
        "limits": limits,
        "ab_tests": ab_tests,
        "video_segments": video_segments,
        "peers": peers,
        "ledger": c.ledger.to_dict(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print full evidence packet and ledger for a case_id.")
    parser.add_argument("case_id", help="Case ID, e.g. case_01")
    args = parser.parse_args(argv)

    ctx = ToolContext(ledger=EvidenceLedger(case_id=args.case_id))
    try:
        packet = build_evidence_packet(args.case_id, ctx=ctx)
    finally:
        ctx.close()
    print(json.dumps(packet, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
