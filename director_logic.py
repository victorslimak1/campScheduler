"""Schedule editing for directors and OMs: move people, change activities and time blocks, warnings,
roster overview. Pure data in, plain data out; every change checks permissions first (permissions.py).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import time

from db_loader import SQL, fetch_rules, merge_rule_settings
from export_excel import load_state
from permissions import require
from schedule_import import Catalogue
from teamer_scheduler import InputError, parse_requirement


# ---- helpers --------------------------------------------------------------------------------
def _minutes(t):
    return t.hour * 60 + t.minute


def _open_camp(db, person, camp_id, action):
    """Check permission and return the camp row; archived camps are read-only."""
    require(db, person, camp_id, action)
    rows = db.fetch(SQL["camp"], (camp_id,))
    if not rows:
        raise InputError("That camp no longer exists.")
    if rows[0]["status"] == "archived":
        raise InputError("This camp is archived and cannot be changed.")
    return rows[0]


def _clean_name(name):
    name = (name or "").strip()
    if not name:
        raise InputError("Give it a name.")
    return name


def _clean_needed(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        raise InputError("The number of teamers must be a whole number.")
    if n < 1:
        raise InputError("An activity needs at least 1 teamer.")
    return n


def _check_times(start, end):
    if _minutes(end) <= _minutes(start):
        raise InputError("The end time must be after the start time.")


def _insert_requirements(db, cat, activity_id, camp_id, alts):
    for group_no, opts in enumerate(alts, 1):
        for code in opts:
            db.execute("""insert into public.camp_activity_requirements
                            (camp_activity_id, camp_id, qualification_id, group_no)
                          values (%s, %s, %s, %s) on conflict do nothing""",
                       (activity_id, camp_id, cat.qual_id(code), group_no))


# ---- reading the current state ----------------------------------------------------------------------
def edit_state(db, camp_id):
    camp = db.fetch(SQL["camp"], (camp_id,))
    if not camp:
        raise InputError("That camp no longer exists.")
    camp = camp[0]
    members = db.fetch(SQL["members"], (camp_id,))
    pids = [m["person_id"] for m in members]
    quals = defaultdict(list)
    if pids:
        for r in db.fetch(SQL["qualifications"], (pids, camp["end_date"])):
            quals[r["person_id"]].append(r["code"])
    return {"camp": camp, "members": members, "quals": dict(quals),
            "blocks": db.fetch(SQL["blocks"], (camp_id,)),
            "activities": db.fetch(SQL["activities"], (camp_id,)),
            "requirements": db.fetch(SQL["requirements"], (camp_id,)),
            "assignments": db.fetch(SQL["assignments"], (camp_id,))}


def teamers(state):
    return sorted((m for m in state["members"] if m["camp_role"] == "teamer"),
                  key=lambda m: (m["surname"].lower(), m["first_name"].lower()))


def person_name(state, person_id):
    m = next((m for m in state["members"] if m["person_id"] == person_id), None)
    return f"{m['first_name']} {m['surname']}" if m else "?"


def person_label(state, person_id):
    quals = ", ".join(sorted(state["quals"].get(person_id, [])))
    return person_name(state, person_id) + (f" [{quals}]" if quals else "")


def requirement_text(state, activity_id):
    """'LG, ELC/GLC' style text for an activity's requirements (same syntax as the Excel file)."""
    groups = defaultdict(list)
    for r in state["requirements"]:
        if r["camp_activity_id"] == activity_id:
            groups[r["group_no"]].append(r["code"])
    return ", ".join("/".join(sorted(groups[g])) for g in sorted(groups))


def assigned_map(state):
    out = defaultdict(list)
    for a in state["assignments"]:
        out[a["camp_activity_id"]].append(a["person_id"])
    return dict(out)


def block_label(b):
    return f"{b['day']:%a %d %b} · {b['start_time']:%H:%M}-{b['end_time']:%H:%M} · {b['name']}"


def busy_hints(state, block_id):
    """{person_id: 'Activity (Block)'} for people already assigned in a block that overlaps this one."""
    block = next(b for b in state["blocks"] if b["id"] == block_id)
    blocks = {b["id"]: b for b in state["blocks"]}
    act_of = {a["id"]: a for a in state["activities"]}
    hints = {}
    for asg in state["assignments"]:
        act = act_of.get(asg["camp_activity_id"])
        if not act or act["block_id"] == block_id:
            continue
        other = blocks[act["block_id"]]
        if (other["day"] == block["day"] and _minutes(other["start_time"]) < _minutes(block["end_time"])
                and _minutes(block["start_time"]) < _minutes(other["end_time"])):
            hints[asg["person_id"]] = f"{act['name']} ({other['name']})"
    return hints


# ---- warnings -----------------------------------------------------------------------------------------
def check_schedule(db, cfg, camp_id):
    """Rule problems in the schedule as it is stored now (double-bookings, missing qualifications,
    under- or over-staffed activities, work limits, night-offs). Never blocks anything."""
    try:
        _, _, _, problems = load_state(db, camp_id, cfg)
    except InputError as e:
        return [str(e)]
    # Locked pre-assignments are a solver input; moving such a person by hand is intended.
    return [p for p in problems if "was pre-assigned" not in p]


# ---- overview of the roster ----------------------------------------------------------------------------------
ROSTER_SQL = """
select p.id as person_id, p.first_name, p.surname, m.camp_role,
       coalesce((select string_agg(q.code, ', ' order by q.code)
                   from public.person_qualifications pq
                   join public.qualifications q on q.id = pq.qualification_id
                  where pq.person_id = p.id and (pq.valid_until is null or pq.valid_until >= c.end_date)), '') as quals,
       coalesce((select sum(extract(epoch from (b.end_time - b.start_time)) / 60)
                   from public.assignments a
                   join public.camp_activities act on act.id = a.camp_activity_id
                   join public.camp_blocks b on b.id = act.block_id
                  where a.camp_id = m.camp_id and a.person_id = p.id), 0) as minutes,
       (select count(*) from public.assignments a
         where a.camp_id = m.camp_id and a.person_id = p.id) as activities
  from public.camp_members m
  join public.people p on p.id = m.person_id
  join public.camps c on c.id = m.camp_id
 where m.camp_id = %s
 order by m.camp_role, p.surname, p.first_name"""

RATINGS_SQL = """
select r.person_id, s.name as item, r.rating
  from public.ratings r join public.survey_items s on s.id = r.survey_item_id
 where r.person_id in (select person_id from public.camp_members where camp_id = %s)"""


def roster_overview(db, person, camp_id):
    require(db, person, camp_id, "view")
    rows = db.fetch(ROSTER_SQL, (camp_id,))
    return [{"person_id": r["person_id"], "name": f"{r['first_name']} {r['surname']}", "role": r["camp_role"],
             "qualifications": r["quals"], "hours": round(float(r["minutes"]) / 60, 2),
             "activities": int(r["activities"])} for r in rows]


def ratings_matrix(db, person, camp_id):
    """{'name': {survey item: rating}} for the camp's roster (blank = no answer)."""
    require(db, person, camp_id, "view")
    names = {r["person_id"]: f"{r['first_name']} {r['surname']}" for r in db.fetch(SQL["members"], (camp_id,))}
    out = {n: {} for n in names.values()}
    for r in db.fetch(RATINGS_SQL, (camp_id,)):
        if r["person_id"] in names:
            out[names[r["person_id"]]][r["item"]] = r["rating"]
    return out


# ---- moving people around ----------------------------------------------------------------------------------
def set_block_assignments(db, person, camp_id, wanted):
    """wanted = {activity id: [person ids]}. Makes each listed activity's teamers exactly these people."""
    _open_camp(db, person, camp_id, "edit_schedule")
    known = {r["id"] for r in db.fetch("select id from public.camp_activities where camp_id = %s", (camp_id,))}
    if any(a not in known for a in wanted):
        raise InputError("An activity is not part of this camp. Reload the page.")
    added = removed = 0
    try:
        with db.transaction():
            for activity_id, people in wanted.items():
                people = list(dict.fromkeys(people))
                current = {r["person_id"] for r in db.fetch(
                    "select person_id from public.assignments where camp_activity_id = %s and camp_id = %s",
                    (activity_id, camp_id))}
                gone = current - set(people)
                new = [p for p in people if p not in current]
                if gone:
                    db.execute("delete from public.assignments where camp_activity_id = %s and camp_id = %s "
                               "and person_id = any(%s)", (activity_id, camp_id, list(gone)))
                if new:
                    db.executemany(
                        """insert into public.assignments (camp_id, camp_activity_id, person_id, source, locked)
                           values (%s, %s, %s, 'manual', false)
                           on conflict (camp_activity_id, person_id) do nothing""",
                        [(camp_id, activity_id, p) for p in new])
                added += len(new)
                removed += len(gone)
    except InputError:
        raise
    except Exception as e:
        if "foreign key" in str(e).lower():
            raise InputError("Someone you selected is not on this camp's roster.")
        raise
    return added, removed


# ---- changing activities ---------------------------------------------------------------------------------------
def update_activity(db, person, camp_id, activity_id, name, needed, requirement):
    _open_camp(db, person, camp_id, "edit_schedule")
    name, needed = _clean_name(name), _clean_needed(needed)
    alts = parse_requirement(requirement)
    with db.transaction():
        cat = Catalogue(db)
        row = db.fetch("update public.camp_activities set name = %s, teamers_needed = %s, activity_type_id = %s "
                       "where id = %s and camp_id = %s returning id",
                       (name, needed, cat.types.get(name.lower()), activity_id, camp_id))
        if not row:
            raise InputError("That activity is not part of this camp.")
        db.execute("delete from public.camp_activity_requirements where camp_activity_id = %s and camp_id = %s",
                   (activity_id, camp_id))
        _insert_requirements(db, cat, activity_id, camp_id, alts)


def add_activity(db, person, camp_id, block_id, name, needed, requirement):
    _open_camp(db, person, camp_id, "edit_schedule")
    name, needed = _clean_name(name), _clean_needed(needed)
    alts = parse_requirement(requirement)
    with db.transaction():
        if not db.fetch("select id from public.camp_blocks where id = %s and camp_id = %s", (block_id, camp_id)):
            raise InputError("That time block is not part of this camp.")
        cat = Catalogue(db)
        new_id = db.fetch("insert into public.camp_activities (block_id, camp_id, activity_type_id, name, teamers_needed) "
                          "values (%s, %s, %s, %s, %s) returning id",
                          (block_id, camp_id, cat.types.get(name.lower()), name, needed))[0]["id"]
        _insert_requirements(db, cat, new_id, camp_id, alts)
    return new_id


def delete_activity(db, person, camp_id, activity_id):
    """Also removes the people assigned to it."""
    _open_camp(db, person, camp_id, "edit_schedule")
    if not db.fetch("delete from public.camp_activities where id = %s and camp_id = %s returning id",
                    (activity_id, camp_id)):
        raise InputError("That activity is not part of this camp.")


# ---- changing time blocks -----------------------------------------------------------------------------------------
def update_block(db, person, camp_id, block_id, name, start, end):
    _open_camp(db, person, camp_id, "edit_schedule")
    name = _clean_name(name)
    _check_times(start, end)
    if not db.fetch("update public.camp_blocks set name = %s, start_time = %s, end_time = %s, end_assumed = false "
                    "where id = %s and camp_id = %s returning id", (name, start, end, block_id, camp_id)):
        raise InputError("That time block is not part of this camp.")


def add_block(db, person, camp_id, day, name, start, end):
    camp = _open_camp(db, person, camp_id, "edit_schedule")
    name = _clean_name(name)
    _check_times(start, end)
    if not camp["start_date"] <= day <= camp["end_date"]:
        raise InputError(f"The day must be between {camp['start_date']} and {camp['end_date']}.")
    return db.fetch(
        """insert into public.camp_blocks (camp_id, day, name, start_time, end_time, sort_order)
           values (%s, %s, %s, %s, %s,
                   coalesce((select max(sort_order) + 1 from public.camp_blocks where camp_id = %s), 0))
           returning id""", (camp_id, day, name, start, end, camp_id))[0]["id"]


def delete_block(db, person, camp_id, block_id):
    """Also removes the block's activities and the people assigned to them."""
    _open_camp(db, person, camp_id, "edit_schedule")
    if not db.fetch("delete from public.camp_blocks where id = %s and camp_id = %s returning id", (block_id, camp_id)):
        raise InputError("That time block is not part of this camp.")
