# Camp solver: database worker

The solver now works in two modes.

| Mode | Command | Input | Output |
|---|---|---|---|
| **Excel** (as before) | `python teamer_scheduler.py` | two Excel files | an Excel workbook. See `README_excel_mode.md` |
| **Database** (new) | `python worker.py` | a camp in your Supabase database | assignments written back to the database |

Both modes use the same solver. New in this version: **night-offs / time off** (a person is
kept out of every block overlapping the window) and **pre-assignments** (locked assignments
the solver must keep, e.g. the Profiles teamers).

## What was tested, and what was not

Tested here (`python -m unittest discover -s tests -v`):
* the Excel mode still gives the same schedule quality as before,
* a camp described by database-style rows produces the same problem and the same schedule quality,
* night-offs, locked pre-assignments and forbidden pairs are respected,
* an impossible camp (too many night-offs) is reported as infeasible, with the reason, and **nothing is written**,
* a published camp is refused,
* the importer creates the expected number of rows,
* the Excel export lists every activity's teamers and reports a manual double-booking.

**Not tested: the SQL itself.** There was no Postgres where this was written, so the queries were checked
only by reading them against the schema. Your first real run is the test. If PostgreSQL rejects a statement,
send me the error text.

## Setup (once)

1. `pip install -r requirements.txt`
2. Copy `.env.example` to `.env` and set `DATABASE_URL`. In the Supabase dashboard use **Connect** and copy the
   *direct connection* string, then replace the password placeholder with your database password. If it cannot
   connect (the direct connection can be IPv6-only), use the *session pooler* string from the same dialog.
   Keep `.env` private: it gives full access to the database. It belongs on your laptop and later on the server,
   never in a web page or phone app, and never in a chat.
3. The connection must use a role that bypasses row-level security. The `postgres` role in that string does.

## Try it on your test project

```
python import_excel.py --start 2026-07-06 --replace     # loads the two example Excel files as a draft camp
python worker.py --camp-id <the camp id it prints>      # queues a run and solves it
```

Look at the result in the Supabase SQL editor (use your camp id):

```sql
select b.day, b.start_time, b.name as block, act.name as activity,
       p.first_name, p.surname, a.source, a.locked
from public.assignments a
join public.camp_activities act on act.id = a.camp_activity_id
join public.camp_blocks b on b.id = act.block_id
join public.people p on p.id = a.person_id
where a.camp_id = '<camp id>'
order by b.day, b.start_time, act.name, p.surname;

select status, result from public.schedule_runs order by created_at desc limit 1;
```

(`result` holds the rule-by-rule score, warnings, and, if the run failed, the reason.)

Then try the two new features with plain SQL, and run the worker again:

```sql
-- night-off: Anna Bart is off on the Monday afternoon
insert into public.camp_time_off (camp_id, person_id, day, from_time, to_time)
select '<camp id>', id, '2026-07-06', '13:00', '17:00'
from public.people where external_id = 'import:anna-bart';

-- pre-assignment: Issac Jackson must do High Ropes
insert into public.assignments (camp_id, camp_activity_id, person_id, source, locked)
select '<camp id>', act.id, p.id, 'manual', true
from public.camp_activities act, public.people p
where act.camp_id = '<camp id>' and act.name = 'High Ropes' and p.external_id = 'import:issac-jackson';
```

```
python worker.py --camp-id <camp id>
```

## Web app

`app.py` is a small Streamlit web app (login, new camp, upload schedule, pick teamers, generate, download Excel).
Setup steps are in `APP_SETUP.md`. The app's Python logic is in `app_logic.py` and is tested; the Streamlit screens
themselves were only syntax-checked, because Streamlit could not be installed where this was written.

## Get the schedule as an Excel workbook

```
python export_excel.py --camp-id <camp id> --out schedule.xlsx
```

Creates the same workbook as Excel mode (global schedule, a grid per day, one sheet per teamer, run summary)
from what is **currently in the database**, so it includes manual edits. Rule problems in the stored schedule
(double-bookings, missing qualifications, under- or over-staffed activities) are printed and listed on the
"Run summary" sheet. In the Colab notebook this is the last step before the download.

## How the worker behaves

* It claims the oldest `queued` run in `schedule_runs`, so several workers can run safely side by side.
* It **only solves draft camps**. A published or archived camp is refused.
* It replaces only the assignments an earlier run generated. **Pre-assignments are kept**: rows marked `locked`, and
  every assignment made by hand (`source = 'manual'`, which is what the web app's Edit schedule tab creates). The solver
  treats them as fixed and fills the remaining spots, so you can pre-assign people before the first run and again before
  re-running.
* On success the run becomes `done`, with the score breakdown in `result`. If no schedule can satisfy the hard
  rules it becomes `infeasible` with a plain-language diagnosis, and no assignments are touched.
* A run left `running` for more than 30 minutes (worker crashed) is marked `failed` so the camp is not blocked.
* Rules and weights come from `org_rule_defaults`, overridden by `camp_rule_settings`. `config.toml` is the
  fallback. Certifications count only if still valid on the camp's last day. Directors are not given
  activities unless `worker.include_directors = true`.

Modes: `--once` (default) processes the queue and exits, `--loop` keeps polling (for a server),
`--camp-id` queues a run for a camp and processes it.

## Files

| File | What it is |
|---|---|
| `teamer_scheduler.py` | The solver and rules, plus Excel mode |
| `db_loader.py` | Reads one camp from the database into the solver |
| `worker.py` | Queue handling, writing results back |
| `import_excel.py` | Loads the Excel test files into the database |
| `export_excel.py` | Writes a camp's current schedule from the database to Excel |
| `db.py` | Thin database connection wrapper |
| `app.py`, `app_logic.py`, `schedule_import.py` | The web app (OM and teamer screens), the OM logic, and shared schedule-saving code |
| `permissions.py`, `director_logic.py` | Who may do what (one table), and the director/OM schedule editing, warnings and roster overview |
| `teamer_logic.py`, `supabase_client.py` | Teamer schedule/survey logic and the REST client that reads data with the teamer's own login |
| `config.toml` | Solver settings and fallback rules |
| `tests/` | Tests that run without a database |
