"""Reconnaissance script 1: schemas, 3 sample rows per table, 3 briefs, ID relations, and evidence_refs mapping."""
import csv
import glob
import json
import sqlite3
from pathlib import Path

DATASET = Path("dataset")


def main() -> None:
    print("=" * 80)
    print("1A. SQLITE SCHEMAS, ROW COUNTS, AND 3 SAMPLE ROWS")
    print("=" * 80)
    for db_path in sorted(DATASET.glob("*.sqlite")):
        print(f"\n--- {db_path.as_posix()} ---")
        con = sqlite3.connect(db_path)
        for name, sql in con.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' ORDER BY name"
        ):
            cnt = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
            print(f"Table `{name}` (rows={cnt}):\n{sql}")
            cols = [d[0] for d in con.execute(f'SELECT * FROM "{name}" LIMIT 1').description]
            print("  Columns:", cols)
            for idx, row in enumerate(con.execute(f'SELECT * FROM "{name}" LIMIT 3'), 1):
                print(f"  Row {idx}: {row}")
        con.close()

    print("\n" + "=" * 80)
    print("1B. THREE CAMPAIGN BRIEFS")
    print("=" * 80)
    for brief_path in sorted((DATASET / "campaign_briefs").glob("*.md"))[:3]:
        print(f"\n--- {brief_path.as_posix()} ---")
        print(brief_path.read_text(encoding="utf-8").strip())

    print("\n" + "=" * 80)
    print("1C. ID RELATIONSHIPS & NULL CASE_ID SCOPES")
    print("=" * 80)
    cs_con = sqlite3.connect(DATASET / "case_scopes.sqlite")
    dr_con = sqlite3.connect(DATASET / "delivery_report.sqlite")
    ads_con = sqlite3.connect(DATASET / "ads.sqlite")
    out_con = sqlite3.connect(DATASET / "outcome_reports.sqlite")
    sec_con = sqlite3.connect(DATASET / "secondary_reports.sqlite")
    ab_con = sqlite3.connect(DATASET / "ab_tests.sqlite")
    vsm_con = sqlite3.connect(DATASET / "video_segment_metrics.sqlite")
    al_con = sqlite3.connect(DATASET / "ad_limits.sqlite")

    with open(DATASET / "marketing_requests.csv", encoding="utf-8") as f:
        scored_cases = {r["case_id"] for r in csv.DictReader(f)}
    with open(DATASET / "sample_marketing_requests.csv", encoding="utf-8") as f:
        sample_cases = {r["case_id"] for r in csv.DictReader(f)}

    null_scopes = cs_con.execute(
        "SELECT scope_id, country, region, audience, platform, channel FROM case_scopes WHERE case_id IS NULL"
    ).fetchall()
    nonnull_scopes = cs_con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT case_id) FROM case_scopes WHERE case_id IS NOT NULL"
    ).fetchone()
    print(f"case_scopes non-null: {nonnull_scopes[0]} scopes across {nonnull_scopes[1]} distinct case_ids (scored={len(scored_cases)}, sample={len(sample_cases)})")
    print(f"case_scopes NULL case_id (peer/benchmark scopes): {len(null_scopes)}")
    for r in null_scopes[:5]:
        print("  null-case scope sample:", r)

    # Check join coverage
    all_scope_ids = {r[0] for r in cs_con.execute("SELECT scope_id FROM case_scopes")}
    dr_rows = dr_con.execute("SELECT delivery_id, scope_id, ad_id FROM delivery_report").fetchall()
    dr_scope_ids = {r[1] for r in dr_rows}
    dr_ad_ids = {r[2] for r in dr_rows}
    dr_del_ids = {r[0] for r in dr_rows}
    all_ad_ids = {r[0] for r in ads_con.execute("SELECT ad_id FROM ads")}

    print("delivery_report scopes missing in case_scopes:", len(dr_scope_ids - all_scope_ids))
    print("delivery_report ads missing in ads.sqlite:", len(dr_ad_ids - all_ad_ids))
    print("outcome_reports delivery_ids missing in delivery_report:", len({r[0] for r in out_con.execute("SELECT DISTINCT delivery_id FROM outcome_reports")} - dr_del_ids))
    print("secondary_reports delivery_ids missing in delivery_report:", len({r[0] for r in sec_con.execute("SELECT DISTINCT delivery_id FROM secondary_reports")} - dr_del_ids))
    print("ab_tests delivery_ids missing in delivery_report:", len({r[0] for r in ab_con.execute("SELECT DISTINCT delivery_id FROM ab_tests")} - dr_del_ids))
    print("video_segment_metrics delivery_ids missing in delivery_report:", len({r[0] for r in vsm_con.execute("SELECT DISTINCT delivery_id FROM video_segment_metrics")} - dr_del_ids))
    print("ad_limits scopes missing in case_scopes:", len({r[0] for r in al_con.execute("SELECT DISTINCT scope_id FROM ad_limits")} - all_scope_ids))
    print("ad_limits ads missing in ads:", len({r[0] for r in al_con.execute("SELECT DISTINCT ad_id FROM ad_limits")} - all_ad_ids))

    print("\n" + "=" * 80)
    print("2. EVIDENCE_REFS SOURCE_ID MAPPING TO DB PRIMARY KEYS")
    print("=" * 80)
    # Collect all primary keys from every table
    pk_sets = {
        "case_id (requests)": scored_cases | sample_cases,
        "scope_id (case_scopes)": all_scope_ids,
        "ad_id (ads)": all_ad_ids,
        "delivery_id (delivery_report)": dr_del_ids,
        "report_id (outcome_reports)": {r[0] for r in out_con.execute("SELECT report_id FROM outcome_reports")},
        "report_id (secondary_reports)": {r[0] for r in sec_con.execute("SELECT report_id FROM secondary_reports")},
        "comparison_id (ab_tests)": {r[0] for r in ab_con.execute("SELECT DISTINCT comparison_id FROM ab_tests")},
        "segment_report_id (video_segment_metrics)": {r[0] for r in vsm_con.execute("SELECT segment_report_id FROM video_segment_metrics")},
        "limit_id (ad_limits)": {r[0] for r in al_con.execute("SELECT limit_id FROM ad_limits")},
        "campaign_id (ads/briefs)": {r[0] for r in ads_con.execute("SELECT DISTINCT campaign_id FROM ads")},
    }
    # Also check arm_id in ab_tests
    arm_ids = {r[0] for r in ab_con.execute("SELECT DISTINCT arm_id FROM ab_tests")}
    pk_sets["arm_id (ab_tests)"] = arm_ids

    with open(DATASET / "sample_output.csv", encoding="utf-8") as f:
        sample_out = list(csv.DictReader(f))

    src_hits = {k: 0 for k in pk_sets}
    unmapped = []
    for row in sample_out:
        refs = json.loads(row["evidence_refs_json"])
        for ref in refs:
            sid = ref["source_id"]
            matched = [k for k, s in pk_sets.items() if sid in s]
            if matched:
                for m in matched:
                    src_hits[m] += 1
            else:
                unmapped.append((row["case_id"], sid, ref.get("detail", "")))

    print("Sample output evidence_refs source_id matches across all 37 sample cases:")
    for k, v in src_hits.items():
        print(f"  {k}: {v}")
    print(f"Unmapped source_ids ({len(unmapped)}): {unmapped[:10]}")

    print("\nProof on 5 sample cases (case_01, case_03, case_12, case_27, case_07):")
    by_case = {r["case_id"]: r for r in sample_out}
    for cid in ["case_01", "case_03", "case_12", "case_27", "case_07"]:
        if cid not in by_case:
            continue
        refs = json.loads(by_case[cid]["evidence_refs_json"])
        print(f"\n  Case {cid} ({len(refs)} refs):")
        for ref in refs:
            sid = ref["source_id"]
            matched = [k for k, s in pk_sets.items() if sid in s]
            print(f"    {sid} -> {matched} | detail={ref['detail'][:80]}")


if __name__ == "__main__":
    main()
