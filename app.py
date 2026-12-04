"""Camp scheduler web app (Streamlit).

OMs and admins: create a camp, upload a schedule, pick teamers, generate, publish.
Teamers: see their own and the whole-camp schedule, and fill in the survey.

Secrets needed (environment variables, or Streamlit secrets):
    DATABASE_URL        Supabase session-pooler connection string (with the database password)
    SUPABASE_URL        Project URL, e.g. https://abcdxyz.supabase.co
    SUPABASE_ANON_KEY   the project's public "anon" / "publishable" API key
"""
import os
from collections import Counter
from datetime import date

import pandas as pd
import streamlit as st

import app_logic as L
import teamer_logic as T
from db import DB
from supabase_client import AuthExpired, SupabaseClient
from teamer_scheduler import InputError, tomllib

st.set_page_config(page_title="Camp scheduler", page_icon="🏕️", layout="wide")


def secret(name):
    value = os.environ.get(name)
    if value:
        return value
    try:
        return st.secrets.get(name)
    except Exception:  # no secrets file
        return None


def load_cfg():
    with open("config.toml", "rb") as fh:
        return tomllib.load(fh)


def flash(message):
    st.session_state["flash"] = message


# ---------------------------------------------------------------- login
def show_login(url):
    st.title("🏕️ Camp scheduler")
    if "login_notice" in st.session_state:
        st.warning(st.session_state.pop("login_notice"))
    st.write("Sign in with your email and password.")
    with st.form("login"):
        email = st.text_input("Email")
        password = st.text_input("Password", type="password")
        submitted = st.form_submit_button("Sign in")
    if not submitted:
        return
    try:
        session = L.sign_in_full(secret("SUPABASE_URL"), secret("SUPABASE_ANON_KEY"), email, password)
        db = DB(url)
        try:
            person = L.get_person(db, session["user_id"])
        finally:
            db.close()
        if not person:
            st.error("You can sign in, but your login is not linked to a teamer profile yet. Ask an admin.")
            return
        st.session_state["person"] = person
        st.session_state["client"] = SupabaseClient(secret("SUPABASE_URL"), secret("SUPABASE_ANON_KEY"),
                                                    session["access_token"], session["refresh_token"])
        st.rerun()
    except InputError as e:
        st.error(str(e))


# ---------------------------------------------------------------- tabs
def tab_schedule(db, cfg, camp):
    counts = L.schedule_counts(db, camp["id"])
    if counts["activities"]:
        st.success(f"Saved: {counts['blocks']} time blocks and {counts['activities']} activities.")
    else:
        st.info("This camp has no schedule yet.")
    if camp["status"] != "draft":
        st.warning(f"This camp is '{camp['status']}', so its schedule can no longer be changed.")
        return
    up = st.file_uploader("Schedule file (.xlsx)", type=["xlsx"], key=f"sched_{camp['id']}")
    if not up:
        return
    data = up.getvalue()
    try:
        prev = L.preview_schedule(data, cfg)
    except InputError as e:
        st.error(str(e))
        return
    st.write(f"**{prev['title']}**: {len(prev['days'])} day(s) ({', '.join(prev['days'])}), "
             f"{prev['staffed_blocks']} blocks that need teamers, {prev['activities']} activities.")
    for w in prev["warnings"]:
        st.warning(w)
    if counts["activities"]:
        st.warning("Saving replaces the current schedule and any assignments already generated.")
    if st.button("Save schedule to this camp", type="primary"):
        try:
            res = L.save_schedule(db, cfg, camp, data)
            flash(f"Schedule saved: {res['blocks']} blocks, {res['activities']} activities.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def tab_teamers(db, camp):
    people = L.list_people(db)
    if not people:
        st.info("There are no people in the database yet.")
        return
    busy = L.busy_elsewhere(db, camp["id"])
    roster = L.get_roster(db, camp["id"])
    in_camp = {r["person_id"] for r in roster}
    by_id = {p["id"]: p for p in people}
    label = lambda i: f"{by_id[i]['first_name']} {by_id[i]['surname']}" + (
        f"  [{by_id[i]['quals']}]" if by_id[i]["quals"] else "")
    available = [p["id"] for p in people if p["id"] not in busy or p["id"] in in_camp]
    hidden = len([p for p in people if p["id"] in busy and p["id"] not in in_camp])
    if hidden:
        st.caption(f"{hidden} people are not listed because they are in another camp on the same dates.")
    disabled = camp["status"] != "draft"
    teamers = st.multiselect(
        "Teamers", available, default=[r["person_id"] for r in roster if r["camp_role"] == "teamer" and r["person_id"] in by_id],
        format_func=label, key=f"teamers_{camp['id']}", disabled=disabled)
    director_options = [i for i in available if i not in teamers]
    directors = st.multiselect(
        "Directors (not given activities)", director_options,
        default=[r["person_id"] for r in roster if r["camp_role"] == "director" and r["person_id"] in director_options],
        format_func=label, key=f"directors_{camp['id']}", disabled=disabled)
    quals = Counter(q.strip() for i in teamers for q in by_id[i]["quals"].split(",") if q.strip())
    st.caption(f"{len(teamers)} teamers selected. Qualifications among them: "
               + (", ".join(f"{q} × {n}" for q, n in sorted(quals.items())) or "none"))
    if st.button("Save teamers", type="primary", disabled=disabled):
        try:
            t, d = L.set_roster(db, camp, teamers, directors)
            flash(f"Saved: {t} teamers and {d} directors.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def show_run(run):
    if not run:
        return
    res = run["result"] or {}
    if run["status"] == "done":
        st.success(f"{res.get('message', 'Done.')} {res.get('assignments_written', 0)} assignments written.")
        with st.expander("How well did it do? (score breakdown and hours per teamer)"):
            if res.get("breakdown"):
                st.dataframe(pd.DataFrame(res["breakdown"]), hide_index=True)
            if res.get("teamers"):
                df = pd.DataFrame(res["teamers"])
                df["hours"] = (df["minutes"] / 60).round(2)
                st.dataframe(df[["name", "hours", "activities", "avg_rating", "low_rated"]], hide_index=True)
        for w in res.get("warnings", []):
            st.caption("⚠ " + w)
    elif run["status"] == "infeasible":
        st.error("No schedule satisfies all the rules. Reason:")
        st.code("\n".join(res.get("diagnosis", [])) or res.get("message", ""))
    elif run["status"] == "failed":
        st.error(res.get("error", "The run failed."))
    else:
        st.info(f"A run is {run['status']}. Reload the page in a moment.")


def tab_generate(db, cfg, camp, person):
    problems = L.can_generate(db, camp)
    for p in problems:
        st.warning(p)
    limit = cfg.get("solver", {}).get("time_limit_seconds", 30)
    if st.button("Generate assignments", type="primary", disabled=bool(problems)):
        with st.spinner(f"Solving… this takes up to {limit} seconds."):
            try:
                L.generate(db, cfg, camp, person["id"], log=print)
            except InputError as e:
                st.error(str(e))
    show_run(L.latest_run(db, camp["id"]))

    rows = L.schedule_table(db, camp["id"])
    if rows:
        st.subheader("Current schedule")
        df = pd.DataFrame(rows)
        st.dataframe(df.rename(columns={"times": "time", "needed": "# needed"}), hide_index=True)
        key = f"xlsx_{camp['id']}"
        if st.button("Prepare Excel file (global schedule + one sheet per teamer)"):
            try:
                data, warns = L.excel_bytes(db, cfg, camp["id"])
                st.session_state[key] = (data, warns)
            except InputError as e:
                st.error(str(e))
        if key in st.session_state:
            data, warns = st.session_state[key]
            for w in warns:
                st.caption("⚠ " + w)
            st.download_button("Download Excel file", data, file_name=f"{camp['name']}.xlsx",
                               mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.subheader("Publish")
        if camp["status"] == "draft" and any(r["teamers"] for r in rows):
            st.write("Publishing makes the schedule visible to the teamers on the roster. "
                     "After that it can no longer be regenerated or replaced here.")
            sure = st.checkbox("I'm sure I want to publish this schedule", key=f"sure_{camp['id']}")
            if st.button("Publish to teamers", disabled=not sure):
                try:
                    n = L.publish_camp(db, camp)
                    flash(f"Published. The {n} assignments are now visible to the teamers.")
                    st.rerun()
                except InputError as e:
                    st.error(str(e))
        elif camp["status"] == "published":
            st.success("This camp is published. The teamers on the roster can see their schedule.")
        else:
            st.caption("Generate assignments first; then you can publish.")


# ---------------------------------------------------------------- teamer screens
def fmt_day(iso):
    d = date.fromisoformat(iso)
    return f"{d:%A %d %B %Y}"


def teamer_schedule_tab(client, person):
    camps = T.list_my_camps(client)
    if not camps:
        st.info("You are not in a published camp yet. Your schedule appears here once your OM publishes it.")
        return
    ids = [c["id"] for c in camps]
    labels = {c["id"]: f"{c['name']} · {date.fromisoformat(c['start_date']):%d %b} to "
                       f"{date.fromisoformat(c['end_date']):%d %b %Y}" for c in camps}
    chosen = st.selectbox("Camp", ids, format_func=labels.get) if len(ids) > 1 else ids[0]
    if len(ids) == 1:
        st.subheader(labels[chosen])
    rows = T.load_camp_schedule(client, chosen)
    if not rows:
        st.info("There is no schedule for this camp yet.")
        return
    view = st.radio("Show", ["My schedule", "Whole camp"], horizontal=True)
    if view == "My schedule":
        for day in T.my_timeline(rows, str(person["id"])):
            st.markdown(f"**{fmt_day(day['day'])}**")
            df = pd.DataFrame(day["items"])
            df["what"] = [("✅ " if k == "mine" else "") + w for k, w in zip(df["kind"], df["what"])]
            st.dataframe(df[["time", "block", "what"]].rename(columns={"what": "your assignment"}), hide_index=True)
    else:
        for day in T.camp_overview(rows):
            st.markdown(f"**{fmt_day(day['day'])}**")
            df = pd.DataFrame(day["rows"]).rename(columns={"needed": "# needed"})
            st.dataframe(df, hide_index=True)


SURVEY_CHOICES = ["no answer", "0", "1", "2", "3", "4", "5"]


def teamer_survey_tab(client, person):
    pid = str(person["id"])
    items, answers = T.load_survey(client, pid)
    if not items:
        st.info("The survey has no questions yet.")
        return
    st.write("How much would you like to do each activity? Your answers help the OMs plan fair schedules.")
    st.caption("0 = I can't or won't do this, and I will not be given it · 1 = least liked · 5 = most liked. "
               "You can change your answers whenever you like.")
    if answers:
        last = max(a["updated_at"] for a in answers.values())
        st.caption(f"Last saved: {last[:16].replace('T', ' ')} UTC")
    with st.form("survey"):
        choices = {}
        for it in items:
            current = answers.get(it["id"], {}).get("rating")
            index = SURVEY_CHOICES.index(str(current)) if current is not None else 0
            choices[it["id"]] = st.radio(it["name"], SURVEY_CHOICES, index=index, horizontal=True,
                                         key=f"survey_{it['id']}")
        saved = st.form_submit_button("Save survey", type="primary")
    if saved:
        selections = {k: (None if v == "no answer" else int(v)) for k, v in choices.items()}
        try:
            n_saved, n_cleared = T.save_survey(client, pid, items, selections, answers)
            if n_saved or n_cleared:
                st.success(f"Saved. {n_saved} answer(s) saved" + (f", {n_cleared} cleared." if n_cleared else "."))
            else:
                st.info("Nothing changed.")
        except InputError as e:
            if isinstance(e, AuthExpired):
                raise
            st.error(str(e))


def run_teamer_app(client, person):
    with st.sidebar:
        st.markdown(f"Signed in as **{person['first_name']} {person['surname']}**")
        if st.button("Sign out"):
            st.session_state.clear()
            st.rerun()
    st.title("🏕️ My camp")
    try:
        t1, t2 = st.tabs(["📅 Schedule", "📝 Survey"])
        with t1:
            teamer_schedule_tab(client, person)
        with t2:
            teamer_survey_tab(client, person)
    except AuthExpired as e:
        st.session_state.clear()
        st.session_state["login_notice"] = str(e)
        st.rerun()


# ---------------------------------------------------------------- main
def run_app(db, cfg, person):
    camps = L.list_camps(db)
    with st.sidebar:
        st.markdown(f"Signed in as **{person['first_name']} {person['surname']}** ({person['org_role']})")
        if st.button("Sign out"):
            st.session_state.clear()
            st.rerun()
        st.divider()
        st.header("Camps")
        ids = [c["id"] for c in camps]
        names = {c["id"]: f"{c['name']} · {c['start_date']:%d %b %Y} · {c['status']}" for c in camps}
        if ids:
            current = st.session_state.get("camp_id")
            chosen = st.selectbox("Open a camp", ids, index=ids.index(current) if current in ids else 0,
                                  format_func=names.get)
            st.session_state["camp_id"] = chosen
        with st.expander("➕ New camp", expanded=not ids):
            with st.form("new_camp"):
                name = st.text_input("Name", placeholder="WAL 3 Juniors")
                start = st.date_input("First day")
                end = st.date_input("Last day")
                if st.form_submit_button("Create camp"):
                    try:
                        st.session_state["camp_id"] = L.create_camp(db, name, start, end, person["id"])
                        flash("Camp created. Upload its schedule in step 1.")
                        st.rerun()
                    except InputError as e:
                        st.error(str(e))
    if not ids:
        st.title("🏕️ Camp scheduler")
        st.info("Create your first camp in the sidebar.")
        return
    camp = L.get_camp(db, st.session_state["camp_id"])
    st.title(camp["name"])
    st.caption(f"{camp['start_date']:%d %b %Y} to {camp['end_date']:%d %b %Y} · status: {camp['status']}")
    if "flash" in st.session_state:
        st.success(st.session_state.pop("flash"))
    t1, t2, t3 = st.tabs(["1 · Schedule", "2 · Teamers", "3 · Generate"])
    with t1:
        tab_schedule(db, cfg, camp)
    with t2:
        tab_teamers(db, camp)
    with t3:
        tab_generate(db, cfg, camp, person)


def main():
    url = secret("DATABASE_URL")
    if not url:
        st.error("The app is not configured: DATABASE_URL is missing.")
        st.stop()
    if "person" not in st.session_state:
        show_login(url)
        return
    person = st.session_state["person"]
    if person["org_role"] not in ("om", "admin"):
        run_teamer_app(st.session_state["client"], person)
        return
    db = DB(url)
    try:
        run_app(db, load_cfg(), person)
    finally:
        db.close()


main()
