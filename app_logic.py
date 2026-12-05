"""Everything the web app does, without any Streamlit code, so it can be tested.

Every function takes the `db` wrapper (see db.py) and returns plain Python data. Problems the
user can fix are raised as InputError with a readable message.
"""
from __future__ import annotations

import os
import tempfile

import requests

from db_loader import SQL
from export_excel import export
from permissions import require, require_manager
from schedule_import import Catalogue, day_dates, insert_schedule, parse_schedule_bytes
from teamer_scheduler import InputError
import worker


# ---- login -------------------------------------------------------------------------
def sign_in(supabase_url, anon_key, email, password, post=requests.post):
    """Check email + password with Supabase Auth. Returns the Supabase user id."""
    return sign_in_full(supabase_url, anon_key, email, password, post)["user_id"]


def sign_in_full(supabase_url, anon_key, email, password, post=requests.post):
    """Like sign_in, but returns {user_id, access_token, refresh_token}."""
    if not supabase_url or not anon_key:
        raise InputError("The app is missing SUPABASE_URL or SUPABASE_ANON_KEY.")
    try:
        r = post(f"{supabase_url.rstrip('/')}/auth/v1/token?grant_type=password",
                 headers={"apikey": anon_key, "Content-Type": "application/json"},
                 json={"email": email.strip(), "password": password}, timeout=15)
    except requests.RequestException as e:
        raise InputError(f"Could not reach the login service: {e}")
    body = {}
    try:
        body = r.json()
    except ValueError:
        pass
    if r.status_code != 200:
        msg = body.get("error_description") or body.get("msg") or body.get("message") or "Login failed."
        raise InputError(msg)
    return {"user_id": body["user"]["id"], "access_token": body.get("access_token"),
            "refresh_token": body.get("refresh_token")}


def get_person(db, auth_user_id):
    """The people row of a logged-in user (any active person), or None if the login is not linked to one."""
    rows = db.fetch("select id, first_name, surname, org_role from public.people "
                    "where auth_user_id = %s and active", (auth_user_id,))
    return rows[0] if rows else None


def get_staff_person(db, auth_user_id):
    """The people row of a logged-in user, only if they are an OM or admin."""
    rows = db.fetch("select id, first_name, surname, org_role from public.people "
                    "where auth_user_id = %s and active and org_role in ('om', 'admin')", (auth_user_id,))
    return rows[0] if rows else None


# ---- camps --------------------------------------------------------------------------
def list_camps(db):
    return db.fetch("select id, name, start_date, end_date, status from public.camps "
                    "order by start_date desc, name")


def get_camp(db, camp_id):
    rows = db.fetch("select id, name, start_date, end_date, status from public.camps where id = %s", (camp_id,))
    if not rows:
        raise InputError("That camp no longer exists.")
    return rows[0]


def create_camp(db, name, start, end, person):
    require_manager(person, "create camps")
    name = (name or "").strip()
    if not name:
        raise InputError("Give the camp a name.")
    if end < start:
        raise InputError("The end date is before the start date.")
    return db.fetch("insert into public.camps (name, start_date, end_date, created_by) "
                    "values (%s, %s, %s, %s) returning id", (name, start, end, person["id"]))[0]["id"]


def require_draft(camp):
    if camp["status"] != "draft":
        raise InputError(f"This camp is '{camp['status']}'. Only draft camps can be changed.")


# ---- schedule -------------------------------------------------------------------------
def schedule_counts(db, camp_id):
    r = db.fetch("select (select count(*) from public.camp_blocks where camp_id = %s) as blocks, "
                 "(select count(*) from public.camp_activities where camp_id = %s) as activities",
                 (camp_id, camp_id))[0]
    return {"blocks": r["blocks"], "activities": r["activities"]}


def preview_schedule(data, cfg):
    """Parse an uploaded file without saving anything."""
    title, days, blocks, jobs, warnings = parse_schedule_bytes(data, cfg)
    return {"title": title, "days": days, "blocks": len(blocks), "activities": len(jobs),
            "staffed_blocks": sum(1 for b in blocks if b.jobs), "warnings": warnings}


def save_schedule(db, cfg, camp, data, person):
    """Replace the camp's schedule with the uploaded file. Existing assignments are removed with it."""
    require(db, person, camp["id"], "upload_schedule")
    require_draft(camp)
    title, days, blocks, jobs, warnings = parse_schedule_bytes(data, cfg)
    dates = day_dates(days, camp["start_date"])
    outside = [d for d, dt in dates.items() if not camp["start_date"] <= dt <= camp["end_date"]]
    if outside:
        raise InputError(f"These days fall outside the camp dates ({camp['start_date']} to {camp['end_date']}): "
                         f"{', '.join(outside)}. Change the camp dates or the schedule.")
    with db.transaction():
        db.execute("delete from public.camp_blocks where camp_id = %s", (camp["id"],))
        cat = Catalogue(db)
        type_ids = {}
        for j in jobs:
            type_ids.setdefault(j.activity.lower(),
                                cat.type_id(j.activity, cat.survey_item_for(cfg, j.activity)))
        n_blocks, n_acts = insert_schedule(db, camp["id"], blocks, jobs, dates,
                                           lambda name: type_ids[name.lower()], cat.qual_id)
    return {"blocks": n_blocks, "activities": n_acts, "warnings": warnings}


# ---- teamers ---------------------------------------------------------------------------
def list_people(db):
    return db.fetch(
        """select p.id, p.first_name, p.surname,
                  coalesce(string_agg(q.code, ', ' order by q.code), '') as quals
           from public.people p
           left join public.person_qualifications pq on pq.person_id = p.id
           left join public.qualifications q on q.id = pq.qualification_id
           where p.active
           group by p.id, p.first_name, p.surname
           order by p.surname, p.first_name""")


def busy_elsewhere(db, camp_id):
    """{person_id: other camp name} for people rostered in a camp overlapping this one."""
    rows = db.fetch(
        """select cm.person_id, c.name
           from public.camp_members cm
           join public.camps c on c.id = cm.camp_id
           join public.camps me on me.id = %s
           where cm.camp_id <> me.id
             and daterange(c.start_date, c.end_date, '[]') && daterange(me.start_date, me.end_date, '[]')""",
        (camp_id,))
    return {r["person_id"]: r["name"] for r in rows}


def get_roster(db, camp_id):
    return db.fetch("select person_id, camp_role from public.camp_members where camp_id = %s", (camp_id,))


def set_roster(db, camp, teamer_ids, director_ids, person):
    """Make the camp's roster exactly these people. Removed people lose their assignments."""
    require(db, person, camp["id"], "edit_roster")
    require_draft(camp)
    both = set(teamer_ids) & set(director_ids)
    if both:
        raise InputError("Someone is selected as both teamer and director.")
    wanted = [(p, "teamer") for p in teamer_ids] + [(p, "director") for p in director_ids]
    keep = [p for p, _ in wanted]
    try:
        with db.transaction():
            if keep:
                db.execute("delete from public.camp_members where camp_id = %s and not (person_id = any(%s))",
                           (camp["id"], keep))
            else:
                db.execute("delete from public.camp_members where camp_id = %s", (camp["id"],))
            db.executemany(
                """insert into public.camp_members (camp_id, person_id, camp_role) values (%s, %s, %s)
                   on conflict (camp_id, person_id) do update set camp_role = excluded.camp_role""",
                [(camp["id"], p, role) for p, role in wanted])
    except Exception as e:
        if "one_camp_at_a_time" in str(e):
            raise InputError("Someone you selected is already in another camp that overlaps these dates. "
                             "Reload the page and pick again.")
        raise
    return len(teamer_ids), len(director_ids)


# ---- generate -----------------------------------------------------------------------------
def can_generate(db, camp):
    """Returns a list of reasons why generating is not possible yet (empty = ready)."""
    problems = []
    if camp["status"] != "draft":
        problems.append(f"The camp is '{camp['status']}'. The solver only runs on draft camps.")
    if schedule_counts(db, camp["id"])["activities"] == 0:
        problems.append("Upload a schedule first.")
    if not [r for r in get_roster(db, camp["id"]) if r["camp_role"] == "teamer"]:
        problems.append("Pick the teamers first.")
    return problems


def latest_run(db, camp_id):
    rows = db.fetch("select id, status, result, created_at, finished_at from public.schedule_runs "
                    "where camp_id = %s order by created_at desc limit 1", (camp_id,))
    return rows[0] if rows else None


def generate(db, cfg, camp, person, log=lambda *a: None):
    """Queue a run and solve it right here. Returns the finished run row."""
    require(db, person, camp["id"], "generate")
    problems = can_generate(db, camp)
    if problems:
        raise InputError(" ".join(problems))
    try:
        db.execute("insert into public.schedule_runs (camp_id, requested_by) values (%s, %s)",
                   (camp["id"], person["id"]))
    except Exception as e:
        if "one_active_run_per_camp" in str(e):
            raise InputError("A run for this camp is already queued or running. Wait a minute and reload.")
        raise
    worker.drain(db, cfg, log)
    return latest_run(db, camp["id"])


def publish_camp(db, camp, person):
    """Make the camp visible to the teamers on its roster."""
    require(db, person, camp["id"], "publish")
    require_draft(camp)
    n = db.fetch("select count(*) as n from public.assignments where camp_id = %s", (camp["id"],))[0]["n"]
    if not n:
        raise InputError("Generate the assignments first. There is nothing to publish yet.")
    db.execute("update public.camps set status = 'published' where id = %s and status = 'draft'", (camp["id"],))
    return n


def schedule_table(db, camp_id):
    """The current schedule, one row per activity with its teamers."""
    return db.fetch(
        """select b.day, to_char(b.start_time, 'HH24:MI') || '-' || to_char(b.end_time, 'HH24:MI') as times,
                  b.name as block, act.name as activity, act.teamers_needed as needed,
                  coalesce(string_agg(p.first_name || ' ' || p.surname
                         || case when a.locked or a.source = 'manual' then ' 🔒' else '' end,
                         ', ' order by p.surname), '') as teamers
           from public.camp_blocks b
           left join public.camp_activities act on act.block_id = b.id
           left join public.assignments a on a.camp_activity_id = act.id
           left join public.people p on p.id = a.person_id
           where b.camp_id = %s
           group by b.id, b.day, b.start_time, b.end_time, b.name, act.id, act.name, act.teamers_needed
           order by b.day, b.start_time, b.end_time, act.name""", (camp_id,))


def excel_bytes(db, cfg, camp_id, person):
    """The camp's current schedule as an Excel workbook. Returns (bytes, rule warnings)."""
    require(db, person, camp_id, "export")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "schedule.xlsx")
        problems = export(db, camp_id, cfg, path)
        with open(path, "rb") as fh:
            return fh.read(), problems
