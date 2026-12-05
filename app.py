"""Camp scheduler web app (Streamlit).

OMs and admins: create a camp, upload a schedule, pick teamers, edit, generate, publish.
Directors: see their camp as soon as the OM adds them; see the teamers; edit the schedule (move people,
change activities and blocks); generate; publish; export to Excel.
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
import director_logic as D
import permissions as PM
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


# ---------------------------------------------------------------- staff screens (OMs, admins, directors)
def tab_upload(db, cfg, camp, person):
    counts = L.schedule_counts(db, camp["id"])
    if counts["activities"]:
        st.success(f"Saved: {counts['blocks']} time blocks and {counts['activities']} activities.")
    else:
        st.info("This camp has no schedule yet.")
    if camp["status"] != "draft":
        st.warning(f"This camp is '{camp['status']}', so its schedule can no longer be replaced by an upload. "
                   "Use the 'Edit schedule' tab to change it.")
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
        st.warning("Saving replaces the current schedule, including any edits and generated assignments.")
    if st.button("Save schedule to this camp", type="primary"):
        try:
            res = L.save_schedule(db, cfg, camp, data, person)
            flash(f"Schedule saved: {res['blocks']} blocks, {res['activities']} activities.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def roster_overview_table(db, person, camp):
    rows = D.roster_overview(db, person, camp["id"])
    if not rows:
        st.info("No one is on this camp yet.")
        return
    df = pd.DataFrame(rows)[["name", "role", "qualifications", "hours", "activities"]]
    st.dataframe(df.rename(columns={"hours": "hours assigned", "activities": "# activities"}), hide_index=True)
    with st.expander("Survey answers of the people on this camp (0 = can't or won't, 5 = most liked)"):
        matrix = D.ratings_matrix(db, person, camp["id"])
        items = sorted({i for r in matrix.values() for i in r})
        if not items:
            st.caption("Nobody has answered the survey yet.")
        else:
            st.dataframe(pd.DataFrame([{"name": n, **{i: r.get(i, "") for i in items}}
                                       for n, r in sorted(matrix.items())]), hide_index=True)


def roster_editor(db, person, camp):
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
        "Teamers", available,
        default=[r["person_id"] for r in roster if r["camp_role"] == "teamer" and r["person_id"] in by_id],
        format_func=label, key=f"teamers_{camp['id']}", disabled=disabled)
    director_options = [i for i in available if i not in teamers]
    directors = st.multiselect(
        "Directors (not given activities; they get access to the camp as soon as you save)", director_options,
        default=[r["person_id"] for r in roster if r["camp_role"] == "director" and r["person_id"] in director_options],
        format_func=label, key=f"directors_{camp['id']}", disabled=disabled)
    quals = Counter(q.strip() for i in teamers for q in by_id[i]["quals"].split(",") if q.strip())
    st.caption(f"{len(teamers)} teamers selected. Qualifications among them: "
               + (", ".join(f"{q} × {n}" for q, n in sorted(quals.items())) or "none"))
    if st.button("Save roster", type="primary", disabled=disabled):
        try:
            t, d = L.set_roster(db, camp, teamers, directors, person)
            flash(f"Saved: {t} teamers and {d} directors.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def tab_teamers(db, person, camp, level):
    roster_overview_table(db, person, camp)
    if level == "manager":
        with st.expander("Change the roster (teamers and directors)", expanded=not D.teamers(D.edit_state(db, camp["id"]))):
            roster_editor(db, person, camp)
    else:
        st.caption("Only the OM can change who is on the camp.")


# ---- edit schedule ----------------------------------------------------------------------------------
def edit_people(db, person, camp, state, block, acts):
    if not acts:
        st.info("This block has no activities (for example a meal). Add one under 'Change activities'.")
        return
    members = D.teamers(state) + [m for m in state["members"] if m["camp_role"] != "teamer"]
    if not members:
        st.info("There is nobody on the roster yet.")
        return
    ids = [m["person_id"] for m in members]
    hints = D.busy_hints(state, block["id"])
    assigned = D.assigned_map(state)

    def lab(pid):
        return D.person_label(state, pid) + (f" — busy: {hints[pid]}" if pid in hints else "")

    with st.form(f"people_{block['id']}"):
        picks = {}
        for a in acts:
            req = D.requirement_text(state, a["id"])
            st.markdown(f"**{a['name']}** · needs {a['teamers_needed']}" + (f" · requires {req}" if req else ""))
            picks[a["id"]] = st.multiselect(a["name"], ids, default=[p for p in assigned.get(a["id"], []) if p in ids],
                                            format_func=lab, key=f"pick_{a['id']}", label_visibility="collapsed")
        go = st.form_submit_button("Save people for this block", type="primary")
    st.caption("Moves are always allowed. Rule problems (double-bookings, missing qualifications, ...) "
               "show as warnings at the top of this tab. People you assign here are kept (🔒) when you "
               "generate: the solver only fills the remaining spots.")
    if go:
        try:
            added, removed = D.set_block_assignments(db, person, camp["id"], picks)
            flash(f"Saved: {added} added, {removed} removed.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def edit_activities(db, person, camp, block, acts, state):
    for a in acts:
        with st.expander(f"{a['name']} · needs {a['teamers_needed']}"):
            with st.form(f"act_{a['id']}"):
                name = st.text_input("Name", a["name"])
                needed = st.number_input("Teamers needed", min_value=1, value=int(a["teamers_needed"]), step=1)
                req = st.text_input("Required qualification(s)", D.requirement_text(state, a["id"]),
                                    help="LG  |  LG, ELC (both needed)  |  ELC/GLC (either one). Leave empty for none.")
                c1, c2 = st.columns(2)
                save = c1.form_submit_button("Save changes", type="primary")
                sure = c2.checkbox("Tick to confirm deleting")
                delete = c2.form_submit_button("Delete activity")
            try:
                if save:
                    D.update_activity(db, person, camp["id"], a["id"], name, needed, req)
                    flash("Activity saved.")
                    st.rerun()
                if delete:
                    if not sure:
                        st.error("Tick the box first. Deleting also removes the people assigned to it.")
                    else:
                        D.delete_activity(db, person, camp["id"], a["id"])
                        flash("Activity deleted.")
                        st.rerun()
            except InputError as e:
                st.error(str(e))
    with st.form(f"add_act_{block['id']}"):
        st.markdown("**Add an activity to this block**")
        name = st.text_input("Name")
        needed = st.number_input("Teamers needed", min_value=1, value=1, step=1)
        req = st.text_input("Required qualification(s)", help="LG  |  LG, ELC (both)  |  ELC/GLC (either)")
        add = st.form_submit_button("Add activity")
    if add:
        try:
            D.add_activity(db, person, camp["id"], block["id"], name, needed, req)
            flash("Activity added. Use 'Who does what' to give it teamers.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def edit_block(db, person, camp, block):
    with st.form(f"block_{block['id']}"):
        name = st.text_input("Name", block["name"])
        c1, c2 = st.columns(2)
        start = c1.time_input("Start", value=block["start_time"], step=300)
        end = c2.time_input("End", value=block["end_time"], step=300)
        c3, c4 = st.columns(2)
        save = c3.form_submit_button("Save block", type="primary")
        sure = c4.checkbox("Tick to confirm deleting")
        delete = c4.form_submit_button("Delete block")
    try:
        if save:
            D.update_block(db, person, camp["id"], block["id"], name, start, end)
            flash("Block saved.")
            st.rerun()
        if delete:
            if not sure:
                st.error("Tick the box first. Deleting a block also removes its activities and their assignments.")
            else:
                D.delete_block(db, person, camp["id"], block["id"])
                st.session_state.pop(f"edit_block_{camp['id']}", None)
                flash("Block deleted.")
                st.rerun()
    except InputError as e:
        st.error(str(e))


def add_block_form(db, person, camp):
    with st.form(f"add_block_{camp['id']}"):
        day = st.date_input("Day", value=camp["start_date"], min_value=camp["start_date"], max_value=camp["end_date"])
        name = st.text_input("Name", placeholder="Evening walk")
        c1, c2 = st.columns(2)
        start = c1.time_input("Start", step=300, key=f"nb_start_{camp['id']}")
        end = c2.time_input("End", step=300, key=f"nb_end_{camp['id']}")
        add = st.form_submit_button("Add time block")
    if add:
        try:
            D.add_block(db, person, camp["id"], day, name, start, end)
            flash("Block added. Select it above to add activities.")
            st.rerun()
        except InputError as e:
            st.error(str(e))


def tab_edit(db, cfg, person, camp):
    state = D.edit_state(db, camp["id"])
    if not state["blocks"]:
        st.info("This camp has no schedule yet. An OM needs to upload it first.")
        return
    warnings = D.check_schedule(db, cfg, camp["id"])
    if warnings:
        with st.expander(f"⚠ {len(warnings)} warning(s) about the current schedule", expanded=True):
            for w in warnings:
                st.write("• " + w)
    else:
        st.success("No rule problems in the current schedule.")
    if camp["status"] == "archived":
        st.info("This camp is archived, so it can no longer be changed.")
        return
    blocks = state["blocks"]
    ids = [b["id"] for b in blocks]
    labels = {b["id"]: D.block_label(b) for b in blocks}
    bid = st.selectbox("Time block", ids, format_func=labels.get, key=f"edit_block_{camp['id']}")
    block = next(b for b in blocks if b["id"] == bid)
    acts = [a for a in state["activities"] if a["block_id"] == bid]
    t_people, t_acts, t_block = st.tabs(["Who does what", "Change activities", "Change this block"])
    with t_people:
        edit_people(db, person, camp, state, block, acts)
    with t_acts:
        edit_activities(db, person, camp, block, acts, state)
    with t_block:
        edit_block(db, person, camp, block)
    with st.expander("➕ Add a new time block"):
        add_block_form(db, person, camp)


# ---- generate, publish, export ------------------------------------------------------------------------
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
    st.caption("Assignments you made by hand (🔒) are kept; the solver fills the remaining spots "
               "and replaces only what an earlier run generated.")
    if st.button("Generate assignments", type="primary", disabled=bool(problems)):
        with st.spinner(f"Solving… this takes up to {limit} seconds."):
            try:
                L.generate(db, cfg, camp, person, log=print)
                st.info("Done. You can adjust the result in the 'Edit schedule' tab before publishing.")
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
                data, warns = L.excel_bytes(db, cfg, camp["id"], person)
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
                     "You can still edit individual slots afterwards, but not regenerate or replace the schedule.")
            sure = st.checkbox("I'm sure I want to publish this schedule", key=f"sure_{camp['id']}")
            if st.button("Publish to teamers", disabled=not sure):
                try:
                    n = L.publish_camp(db, camp, person)
                    flash(f"Published. The {n} assignments are now visible to the teamers.")
                    st.rerun()
                except InputError as e:
                    st.error(str(e))
        elif camp["status"] == "published":
            st.success("This camp is published. The teamers on the roster can see their schedule. "
                       "Changes you make in 'Edit schedule' show up for them straight away.")
        else:
            st.caption("Generate assignments first; then you can publish.")


def camp_workspace(db, cfg, person, camp):
    level = PM.camp_level(db, person, camp["id"])
    st.title(camp["name"])
    st.caption(f"{camp['start_date']:%d %b %Y} to {camp['end_date']:%d %b %Y} · status: {camp['status']}")
    if "flash" in st.session_state:
        st.success(st.session_state.pop("flash"))
    if level == "manager":
        names = ["1 · Upload schedule", "2 · Teamers", "3 · Edit schedule", "4 · Generate & publish"]
    else:
        names = ["Teamers", "Edit schedule", "Generate & publish"]
    for name, tab in zip(names, st.tabs(names)):
        with tab:
            if name.endswith("Upload schedule"):
                tab_upload(db, cfg, camp, person)
            elif name.endswith("Teamers"):
                tab_teamers(db, person, camp, level)
            elif name.endswith("Edit schedule"):
                tab_edit(db, cfg, person, camp)
            else:
                tab_generate(db, cfg, camp, person)


def run_staff_app(db, cfg, person):
    manager = PM.is_manager(person)
    camps = PM.visible_camps(db, person)
    with st.sidebar:
        role = "OM / admin" if manager else "Director"
        st.markdown(f"Signed in as **{person['first_name']} {person['surname']}** ({role})")
        if st.button("Sign out"):
            st.session_state.clear()
            st.rerun()
        st.divider()
        st.header("Camps")
        ids = [c["id"] for c in camps]
        names = {c["id"]: f"{c['name']} · {c['start_date']:%d %b %Y} · {c['status']}" for c in camps}
        if ids:
            current = st.session_state.get("camp_id")
            st.session_state["camp_id"] = st.selectbox(
                "Open a camp", ids, index=ids.index(current) if current in ids else 0, format_func=names.get)
        if manager:
            with st.expander("➕ New camp", expanded=not ids):
                with st.form("new_camp"):
                    name = st.text_input("Name", placeholder="WAL 3 Juniors")
                    start = st.date_input("First day")
                    end = st.date_input("Last day")
                    if st.form_submit_button("Create camp"):
                        try:
                            st.session_state["camp_id"] = L.create_camp(db, name, start, end, person)
                            flash("Camp created. Upload its schedule in step 1.")
                            st.rerun()
                        except InputError as e:
                            st.error(str(e))
    if not ids:
        st.title("🏕️ Camp scheduler")
        st.info("Create your first camp in the sidebar." if manager else
                "You are not a director of any camp yet. An OM adds you to a camp's roster; it then appears here.")
        return
    camp = L.get_camp(db, st.session_state["camp_id"])
    camp_workspace(db, cfg, person, camp)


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
def main():
    url = secret("DATABASE_URL")
    if not url:
        st.error("The app is not configured: DATABASE_URL is missing.")
        st.stop()
    if "person" not in st.session_state:
        show_login(url)
        return
    person = st.session_state["person"]
    db = DB(url)
    try:
        manager = PM.is_manager(person)
        directs = manager or bool(PM.visible_camps(db, person))
        view = "staff" if directs else "teamer"
        if directs and not manager:  # a director can also be a teamer on other camps
            with st.sidebar:
                choice = st.radio("View", ["Director", "My schedule & survey"], key="view_choice")
            view = "staff" if choice == "Director" else "teamer"
        if view == "staff":
            run_staff_app(db, load_cfg(), person)
        else:
            run_teamer_app(st.session_state["client"], person)
    finally:
        db.close()


main()
