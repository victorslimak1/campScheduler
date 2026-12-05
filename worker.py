#!/usr/bin/env python3
"""
Solver worker: picks up queued runs from the database, solves the camp, writes the assignments back.

    python worker.py --once                 # process everything queued, then stop
    python worker.py --loop                 # keep polling (run this on the server)
    python worker.py --camp-id <uuid>       # queue a run for a camp and process it now (handy for testing)

Needs DATABASE_URL (in the environment or a .env file). Connect with a role that bypasses
row-level security (Supabase's "postgres" role / direct connection string). Never put this
connection string in a web or phone app.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback

from db import DB, json_param
from db_loader import fetch_camp_rows, fetch_rules, merge_rule_settings, problem_from_rows
from teamer_scheduler import InputError, diagnose, solve, summarise, tomllib, verify

CLAIM_SQL = """
update public.schedule_runs
   set status = 'running', started_at = now()
 where id = (select id from public.schedule_runs
              where status = 'queued' order by created_at limit 1 for update skip locked)
returning id, camp_id"""

REAP_SQL = """
update public.schedule_runs
   set status = 'failed', finished_at = now(),
       result = jsonb_build_object('error', 'The worker stopped before this run finished.')
 where status = 'running' and started_at < now() - make_interval(mins => %s)"""

FINISH_SQL = """
update public.schedule_runs
   set status = %s, result = %s, rules_snapshot = %s, finished_at = now()
 where id = %s"""

DELETE_SQL = """
delete from public.assignments
 where camp_id = %s and source = 'solver' and not locked and person_id = any(%s)"""

INSERT_SQL = """
insert into public.assignments (camp_id, camp_activity_id, person_id, source, locked, run_id)
values (%s, %s, %s, 'solver', false, %s)
on conflict (camp_activity_id, person_id) do nothing"""


class RunError(Exception):
    """A problem that should be reported on the run (not a bug)."""


def write_assignments(db, P, assign, camp_id, run_id):
    """Replace the solver-made assignments of the solved teamers. Locked and hand-made ones are kept."""
    solved = [t.ref for t in P.teamers]
    rows = [(camp_id, P.jobs[j].ref, P.teamers[t].ref, run_id)
            for j, ts in assign.items() for t in ts if (t, j) not in P.fixed]
    with db.transaction():
        db.execute(DELETE_SQL, (camp_id, solved))
        db.executemany(INSERT_SQL, rows)
    return len(rows)


def rules_snapshot(cfg, P):
    return {"hard_rules": cfg.get("hard_rules", {}), "soft_rules": cfg.get("soft_rules", {}),
            "locked_assignments": len(P.fixed) if P else 0,
            "forbidden_pairs": len(P.forbid) if P else 0,
            "time_off_windows": len(P.time_off) if P else 0}


def finish(db, run_id, status, result, snapshot):
    db.execute(FINISH_SQL, (status, json_param(result), json_param(snapshot), run_id))


def process_run(db, run, base_cfg, log=print):
    run_id, camp_id = run["id"], run["camp_id"]
    cfg, P = base_cfg, None
    try:
        rows = fetch_camp_rows(db, camp_id)
        if rows["camp"]["status"] != "draft":
            raise RunError(f"The camp is '{rows['camp']['status']}'. The solver only runs on draft camps.")
        org_rules, camp_rules = fetch_rules(db, camp_id)
        cfg, rule_warnings = merge_rule_settings(base_cfg, org_rules, camp_rules)
        P = problem_from_rows(rows, cfg)
        P.warnings.extend(rule_warnings)
        log(f"[{run_id}] {P.title}: {len(P.jobs)} activities, {len(P.teamers)} teamers, "
            f"{len(P.fixed)} locked, {len(P.time_off)} time-off windows")

        t0 = time.time()
        assign, res = solve(P, cfg)
        if assign is None:
            lines = diagnose(P, cfg)
            log(f"[{run_id}] infeasible:\n" + "\n".join(lines))
            finish(db, run_id, "infeasible",
                   {"message": getattr(res, "message", "No schedule satisfies all hard rules."),
                    "diagnosis": lines, "warnings": P.warnings}, rules_snapshot(cfg, P))
            return "infeasible"

        problems = verify(P, cfg, assign)
        if problems:
            raise RunError("Internal check failed, nothing was written: " + "; ".join(problems[:5]))
        rows_, breakdown = summarise(P, cfg, assign)
        n_written = write_assignments(db, P, assign, camp_id, run_id)
        gap = getattr(res, "mip_gap", None)
        result = {
            "message": "Optimal." if res.status == 0 else
                       "Stopped at the time limit; the schedule is the best found.",
            "solve_seconds": round(time.time() - t0, 1),
            "gap": gap,
            "assignments_written": n_written,
            "warnings": P.warnings,
            "breakdown": [{"rule": n, "value": v, "unit": u, "weight": w, "penalty": p}
                          for n, v, u, w, p in breakdown],
            "teamers": [{"name": n, "minutes": m, "activities": k, "avg_rating": a, "low_rated": lo}
                        for n, m, k, a, lo in rows_],
        }
        finish(db, run_id, "done", result, rules_snapshot(cfg, P))
        log(f"[{run_id}] done: {n_written} assignments written")
        return "done"
    except (RunError, InputError) as e:
        log(f"[{run_id}] failed: {e}")
        finish(db, run_id, "failed", {"error": str(e)}, rules_snapshot(cfg, P))
        return "failed"
    except Exception as e:  # a bug or a database problem: record it, keep the worker alive
        log(f"[{run_id}] crashed:\n{traceback.format_exc()}")
        try:
            finish(db, run_id, "failed", {"error": f"{type(e).__name__}: {e}"}, rules_snapshot(cfg, P))
        except Exception:
            pass
        return "failed"


def drain(db, base_cfg, log=print):
    """Process queued runs until none are left. Returns how many were handled."""
    n = 0
    while True:
        claimed = db.fetch(CLAIM_SQL)
        if not claimed:
            return n
        process_run(db, claimed[0], base_cfg, log)
        n += 1


def reap_stale(db, minutes):
    db.execute(REAP_SQL, (minutes,))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Camp scheduler solver worker")
    ap.add_argument("--config", default="config.toml", help="solver settings (rules come from the database)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--once", action="store_true", help="process the queue once and exit (default)")
    g.add_argument("--loop", action="store_true", help="keep polling the queue")
    g.add_argument("--camp-id", help="queue a run for this camp and process it")
    ap.add_argument("--interval", type=float, help="seconds between polls in --loop mode")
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
    wcfg = base_cfg.get("worker", {})
    db = DB(url)
    try:
        reap_stale(db, wcfg.get("stale_run_minutes", 30))
        if args.camp_id:
            db.execute("insert into public.schedule_runs (camp_id) values (%s)", (args.camp_id,))
        if args.loop:
            interval = args.interval or wcfg.get("poll_interval_seconds", 5)
            print(f"Worker running; polling every {interval:g}s. Ctrl+C to stop.")
            while True:
                reap_stale(db, wcfg.get("stale_run_minutes", 30))
                drain(db, base_cfg)
                time.sleep(interval)
        else:
            n = drain(db, base_cfg)
            print(f"Processed {n} run(s).")
        return 0
    except KeyboardInterrupt:
        print("Stopped.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
