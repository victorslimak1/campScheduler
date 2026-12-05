#!/usr/bin/env python3
"""
Export a camp's CURRENT schedule from the database to an Excel workbook
(global schedule, per-day grids, one sheet per teamer, run summary).

    python export_excel.py --camp-id <uuid> [--out schedule.xlsx]

It reads whatever is in the assignments table, so it also shows manual edits.
Rule problems in the stored schedule (double-bookings, missing qualifications, understaffed
activities, ...) are listed as warnings on the 'Run summary' sheet and printed.
"""
from __future__ import annotations

import argparse
import os
import sys

from db import DB
from db_loader import SQL, fetch_camp_rows, fetch_rules, merge_rule_settings, problem_from_rows
from teamer_scheduler import InputError, summarise, tomllib, verify, write_workbook


def load_state(db, camp_id, base_cfg):
    """The camp as stored now: (problem, merged config, assignment dict, rule problems)."""
    rows = fetch_camp_rows(db, camp_id)
    org_rules, camp_rules = fetch_rules(db, camp_id)
    cfg, rule_warnings = merge_rule_settings(base_cfg, org_rules, camp_rules)
    P = problem_from_rows(rows, cfg)
    P.warnings.extend(rule_warnings)

    job_by_ref = {j.ref: j for j in P.jobs}
    t_idx = {t.ref: i for i, t in enumerate(P.teamers)}
    assign, ignored = {j.id: [] for j in P.jobs}, 0
    for r in db.fetch(SQL["assignments"], (camp_id,)):
        j, t = job_by_ref.get(r["camp_activity_id"]), t_idx.get(r["person_id"])
        if j is None or t is None:
            ignored += 1  # e.g. a director who is not part of the solved roster
            continue
        assign[j.id].append(t)
    problems = verify(P, cfg, assign)
    P.warnings.extend("Rule check: " + p for p in problems)
    if ignored:
        P.warnings.append(f"{ignored} assignment(s) for people outside the teamer roster are not shown.")
    return P, cfg, assign, problems


def export(db, camp_id, base_cfg, out_path):
    P, cfg, assign, problems = load_state(db, camp_id, base_cfg)
    team_rows, breakdown = summarise(P, cfg, assign)
    note = (f"Exported from the database (camp status: {P_status(db, camp_id)}). "
            f"{len(problems)} rule warning(s) in the stored schedule.")
    write_workbook(P, cfg, assign, team_rows, breakdown, out_path, note)
    return problems


def P_status(db, camp_id):
    return db.fetch(SQL["camp"], (camp_id,))[0]["status"]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Export a camp's schedule from the database to Excel")
    ap.add_argument("--camp-id", required=True)
    ap.add_argument("--out", default="schedule.xlsx")
    ap.add_argument("--config", default="config.toml")
    args = ap.parse_args(argv)
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set. Put it in a .env file (see .env.example).", file=sys.stderr)
        return 1
    with open(args.config, "rb") as fh:
        base_cfg = tomllib.load(fh)
    db = DB(url)
    try:
        problems = export(db, args.camp_id, base_cfg, args.out)
    except InputError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(f"Wrote {args.out}")
    if problems:
        print(f"{len(problems)} rule warning(s) in the stored schedule:")
        for p in problems:
            print("  -", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
