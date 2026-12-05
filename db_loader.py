"""Load one camp from the database into the solver's Problem object.

fetch_camp_rows()   runs the SQL and returns plain dicts (needs a database)
problem_from_rows() turns those dicts into a Problem (pure Python, unit-tested)
"""
from __future__ import annotations

import copy
from collections import defaultdict
from datetime import timedelta

from teamer_scheduler import HARD, SOFT, Block, InputError, Job, Teamer, make_problem, norm

SQL = {
    "camp": "select id, name, start_date, end_date, status from public.camps where id = %s",
    "blocks": """select id, day, name, start_time, end_time, end_assumed, sort_order
                 from public.camp_blocks where camp_id = %s
                 order by day, start_time, end_time, sort_order""",
    "activities": """select a.id, a.block_id, a.name, a.teamers_needed, a.activity_type_id,
                            s.name as survey_item
                     from public.camp_activities a
                     left join public.activity_types t on t.id = a.activity_type_id
                     left join public.survey_items s on s.id = t.survey_item_id
                     where a.camp_id = %s order by a.name""",
    "requirements": """select r.camp_activity_id, q.code, r.group_no
                       from public.camp_activity_requirements r
                       join public.qualifications q on q.id = r.qualification_id
                       where r.camp_id = %s""",
    "members": """select m.person_id, m.camp_role, p.first_name, p.surname
                  from public.camp_members m join public.people p on p.id = m.person_id
                  where m.camp_id = %s and p.active""",
    "qualifications": """select pq.person_id, q.code
                         from public.person_qualifications pq
                         join public.qualifications q on q.id = pq.qualification_id
                         where pq.person_id = any(%s)
                           and (pq.valid_until is null or pq.valid_until >= %s)""",
    "ratings": """select r.person_id, s.name as item, r.rating
                  from public.ratings r join public.survey_items s on s.id = r.survey_item_id
                  where r.person_id = any(%s)""",
    "time_off": "select person_id, day, from_time, to_time, kind from public.camp_time_off where camp_id = %s",
    "unavailability": """select person_id, during from public.person_unavailability
                         where person_id = any(%s) and during && daterange(%s, %s, '[]')""",
    # pre-assignments: locked ones, and everything a person assigned by hand
    "locked": "select camp_activity_id, person_id from public.assignments "
              "where camp_id = %s and (locked or source = 'manual')",
    "assignments": "select camp_activity_id, person_id from public.assignments where camp_id = %s",
    "pins": """select person_id, camp_activity_id, block_id, activity_type_id
               from public.camp_pins where camp_id = %s""",
    "org_rules": "select rule_key, enabled, params from public.org_rule_defaults",
    "camp_rules": "select rule_key, enabled, params from public.camp_rule_settings where camp_id = %s",
}


def fetch_camp_rows(db, camp_id):
    camp = db.fetch(SQL["camp"], (camp_id,))
    if not camp:
        raise InputError(f"Camp {camp_id} not found.")
    camp = camp[0]
    members = db.fetch(SQL["members"], (camp_id,))
    pids = [m["person_id"] for m in members]
    return {
        "camp": camp,
        "blocks": db.fetch(SQL["blocks"], (camp_id,)),
        "activities": db.fetch(SQL["activities"], (camp_id,)),
        "requirements": db.fetch(SQL["requirements"], (camp_id,)),
        "members": members,
        # certifications must still be valid on the camp's last day
        "qualifications": db.fetch(SQL["qualifications"], (pids, camp["end_date"])) if pids else [],
        "ratings": db.fetch(SQL["ratings"], (pids,)) if pids else [],
        "time_off": db.fetch(SQL["time_off"], (camp_id,)),
        "unavailability": (db.fetch(SQL["unavailability"], (pids, camp["start_date"], camp["end_date"]))
                           if pids else []),
        "locked": db.fetch(SQL["locked"], (camp_id,)),
        "pins": db.fetch(SQL["pins"], (camp_id,)),
    }


def fetch_rules(db, camp_id):
    return db.fetch(SQL["org_rules"]), db.fetch(SQL["camp_rules"], (camp_id,))


def merge_rule_settings(base_cfg, org_rows, camp_rows):
    """config.toml is the fallback, then the organisation defaults, then the camp's own settings."""
    cfg, warnings = copy.deepcopy(base_cfg), []
    for rows in (org_rows, camp_rows):
        for r in rows:
            key = r["rule_key"]
            kind = "hard_rules" if key in HARD else "soft_rules" if key in SOFT else None
            if kind is None:
                warnings.append(f"Rule '{key}' in the database is unknown to the solver and was ignored.")
                continue
            sec = cfg.setdefault(kind, {}).setdefault(key, {})
            sec.update(r.get("params") or {})
            sec["enabled"] = bool(r["enabled"])
    return cfg, warnings


def day_label(d):
    return f"{d:%A} {d.isoformat()}"


def minutes(t):
    return t.hour * 60 + t.minute


def range_days(r, lo, hi):
    """Dates of a daterange (a psycopg Range, or an inclusive (first, last) tuple) within lo..hi."""
    if r is None:
        return []
    if isinstance(r, tuple):
        first, last = r
    else:
        if getattr(r, "isempty", False):
            return []
        first = r.lower if r.lower is not None else lo
        if r.lower is not None and not r.lower_inc:
            first += timedelta(days=1)
        last = r.upper if r.upper is not None else hi
        if r.upper is not None and not r.upper_inc:
            last -= timedelta(days=1)
    first, last = max(first, lo), min(last, hi)
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def problem_from_rows(rows, cfg):
    """Build a Problem from the dicts returned by fetch_camp_rows()."""
    warnings = []
    camp = rows["camp"]
    include_directors = bool(cfg.get("worker", {}).get("include_directors", False))

    # ---- blocks and activities (jobs) ----------------------------------------
    dates = sorted({b["day"] for b in rows["blocks"]})
    labels = {d: day_label(d) for d in dates}
    blocks, block_index = [], {}
    for b in sorted(rows["blocks"], key=lambda r: (r["day"], r["start_time"], r["end_time"], r["sort_order"])):
        blk = Block(len(blocks), labels[b["day"]], b["name"], minutes(b["start_time"]),
                    minutes(b["end_time"]), bool(b["end_assumed"]), ref=b["id"])
        block_index[b["id"]] = blk.id
        blocks.append(blk)

    reqs = defaultdict(lambda: defaultdict(list))
    for r in rows["requirements"]:
        reqs[r["camp_activity_id"]][r["group_no"]].append(r["code"])
    jobs = []
    for a in sorted(rows["activities"], key=lambda r: (block_index[r["block_id"]], r["name"].lower())):
        groups = reqs.get(a["id"], {})
        alts = [[c.lower() for c in sorted(groups[g])] for g in sorted(groups)]
        req_text = ", ".join("/".join(sorted(groups[g])) for g in sorted(groups))
        job = Job(len(jobs), block_index[a["block_id"]], a["name"], int(a["teamers_needed"]),
                  req_text, alts, ref=a["id"], type_ref=a.get("activity_type_id"))
        jobs.append(job)
        blocks[job.block].jobs.append(job.id)
    if not jobs:
        raise InputError("This camp has no activities yet.")

    # ---- teamers -----------------------------------------------------------------
    quals, ratings = defaultdict(list), defaultdict(dict)
    for r in rows["qualifications"]:
        quals[r["person_id"]].append(r["code"])
    for r in rows["ratings"]:
        ratings[r["person_id"]][r["item"]] = float(r["rating"])
    members = [m for m in rows["members"] if include_directors or m["camp_role"] == "teamer"]
    if not members:
        raise InputError("The camp roster has no teamers.")
    seen, teamers = {}, []
    for m in sorted(members, key=lambda m: (m["surname"].lower(), m["first_name"].lower())):
        base = f"{m['first_name']} {m['surname']}".strip()
        seen[base.lower()] = seen.get(base.lower(), 0) + 1
        name = base if seen[base.lower()] == 1 else f"{base} ({seen[base.lower()]})"
        codes = sorted(quals[m["person_id"]])
        teamers.append(Teamer(name, {c.lower() for c in codes}, ratings[m["person_id"]],
                              ", ".join(codes), ref=m["person_id"]))

    # ---- which survey item rates which activity ----------------------------------------
    act_col = {}
    for a in rows["activities"]:
        k, item = norm(a["name"]), a.get("survey_item")
        if act_col.get(k) is None:
            act_col[k] = item
        elif item is not None and act_col[k] != item:
            warnings.append(f"Activity '{a['name']}' is linked to two different survey items; "
                            f"'{act_col[k]}' is used.")
    for k, item in sorted(act_col.items()):
        if item is None:
            warnings.append(f"No survey item for '{k}' - everyone treated as neutral.")

    P = make_problem(camp["name"], [labels[d] for d in dates], blocks, jobs, teamers,
                     sorted({i for i in act_col.values() if i}), cfg, warnings, act_col=act_col)

    # ---- data that must hold: pre-assignments, forbids, night-offs ----------------------
    t_idx = {t.ref: i for i, t in enumerate(teamers)}
    job_by_ref = {j.ref: j for j in jobs}
    for r in rows["locked"]:
        t, j = t_idx.get(r["person_id"]), job_by_ref.get(r["camp_activity_id"])
        if t is None or j is None:
            warnings.append("A locked assignment for someone who is not in the solved roster was ignored.")
        else:
            P.fixed.add((t, j.id))
    for r in rows["pins"]:
        t = t_idx.get(r["person_id"])
        if t is None:
            continue
        for j in jobs:
            if r.get("camp_activity_id") is not None and j.ref != r["camp_activity_id"]:
                continue
            if r.get("block_id") is not None and blocks[j.block].ref != r["block_id"]:
                continue
            if r.get("activity_type_id") is not None and j.type_ref != r["activity_type_id"]:
                continue
            P.forbid.add((t, j.id))
    for r in rows["time_off"]:
        t = t_idx.get(r["person_id"])
        if t is not None:
            P.time_off.append((t, labels.get(r["day"]) or day_label(r["day"]),
                               minutes(r["from_time"]), minutes(r["to_time"])))
    for r in rows["unavailability"]:
        t = t_idx.get(r["person_id"])
        if t is None:
            continue
        for d in range_days(r["during"], camp["start_date"], camp["end_date"]):
            P.time_off.append((t, labels.get(d) or day_label(d), 0, 24 * 60))
    return P
