# Web app setup (free, all in the browser)

The app is a small Streamlit program: **login → create a camp → upload a schedule → pick teamers → generate**.
It runs on Streamlit Community Cloud (free) and talks to your Supabase database. The solver runs inside
the app, so there is no separate worker to host.

## 0. Before you start

* The earlier test camp ("WAL 1 Jun") has all 13 test teamers on its roster for 6-12 July 2026. A person can only be
  in one camp per week, so for a new test camp either use different dates or delete the old one in the Supabase SQL editor:
  `delete from public.camps where name = 'WAL 1 Jun';`

## 1. Create an OM login in Supabase

1. Supabase dashboard -> **Authentication** -> **Users** -> **Add user** -> create one with email + password
   (tick the option that confirms the email automatically, if there is one).
2. Copy the new user's **UID**.
3. In the **SQL editor** run (fill in your details):
   ```sql
   insert into public.people (auth_user_id, first_name, surname, email, org_role)
   values ('PASTE-THE-UID', 'Your', 'Name', 'your@email', 'om');   -- or 'admin'
   ```
   Only people with a row like this and the role `om` or `admin` can use the app.
4. Optional but sensible: in Authentication settings switch off public sign-ups, so only users you create exist.

## 2. Collect three values

| Secret name | Where to find it |
|---|---|
| `DATABASE_URL` | Supabase **Connect** -> *Session pooler* string (port 5432), with your database password filled in |
| `SUPABASE_URL` | Your project URL, `https://<project-ref>.supabase.co` (Project Settings -> API, or the Connect panel) |
| `SUPABASE_ANON_KEY` | The project's public key: the **anon** key or the **publishable** key under Project Settings -> API Keys |

The anon/publishable key is meant to be public. Never use the `service_role` / secret key here.

## 3. Put the files on GitHub (free, in the browser)

Streamlit Community Cloud runs apps from a GitHub repository.

1. Create a free account at github.com and a **New repository** (name it e.g. `camp-scheduler`). Choose **Private**. Streamlit's
   documentation says it can deploy from private repositories. If it refuses, use a public one: the code contains no secrets.
2. In the repository click **Add file** -> **Upload files**. Unzip `camp_scheduler_app.zip` and drag **all the files inside it**
   (not the folder) into the page. Click **Commit changes**. `app.py` and `requirements.txt` must be at the top level.

## 4. Deploy on Streamlit Community Cloud (free)

1. Go to share.streamlit.io and sign in with GitHub. Allow access to your repositories when asked.
2. **Create app** -> pick the repository, branch `main`, main file path `app.py`.
3. Open **Advanced settings** -> **Secrets** and paste (with your own values):
   ```toml
   DATABASE_URL = "postgresql://postgres.xxxx:YOUR-PASSWORD@aws-0-xx.pooler.supabase.com:5432/postgres"
   SUPABASE_URL = "https://your-project-ref.supabase.co"
   SUPABASE_ANON_KEY = "your-public-anon-or-publishable-key"
   ```
4. **Deploy.** The first start takes a few minutes while the packages install.

Note: Community Cloud hosts apps in the United States and this is not configurable. That is fine for test data; check it before
real teamer data goes in.

## 5. Use it

1. Sign in.
2. Sidebar -> **New camp**: name, first day, last day (the dates must include the weekdays used in the schedule file).
3. **1 Schedule**: upload the schedule .xlsx, check the preview, **Save schedule to this camp**.
4. **2 Teamers**: pick teamers (and directors), **Save teamers**.
5. **3 Generate**: **Generate assignments**. You see the result, the score breakdown, the schedule table, and can
   prepare and download the Excel workbook. If no schedule is possible you get the reason.

## Teamer logins (testing)

Teamers use the same web address and the same login page. After signing in, a teamer sees two tabs: **Schedule** (their own
plan and the whole-camp schedule, for every published camp they are on) and **Survey** (editable at any time; every save is
written straight to the database).

To try it with one of the test teamers:

1. Supabase -> **Authentication** -> **Users** -> **Add user** (email + password, confirmed). Copy the **UID**.
2. In the SQL editor link that login to an existing test teamer (here Anna Bart):
   ```sql
   update public.people set auth_user_id = 'PASTE-THE-UID' where external_id = 'import:anna-bart';
   ```
3. As OM, open the camp the teamer is on and use **Publish to teamers** on the Generate tab. Teamers never see draft camps.
   (SQL alternative: `update public.camps set status = 'published' where id = 'CAMP-ID';`. To undo a publish while testing:
   `update public.camps set status = 'draft' where id = 'CAMP-ID';`)
4. Open the app in a private/incognito window and sign in as the teamer.
5. After saving the survey you can check it in the SQL editor:
   ```sql
   select s.name, r.rating, r.updated_at
   from public.ratings r join public.survey_items s on s.id = r.survey_item_id
   join public.people p on p.id = r.person_id
   where p.external_id = 'import:anna-bart' order by s.name;
   ```

A teamer only receives their own survey answers and published camps they are on: the app reads this data with the teamer's own
login, so the database's access rules (row-level security) decide, not the app code.

## Director logins and permissions

**One-time database update (existing project):** run `director_permissions.sql` in the Supabase SQL editor. It lets directors start
the solver on their draft camp and publish it. (New installs get this from the schema file.)

**What a director can do** (a director is someone the OM adds under *Directors* in the camp's roster):
* sees the camp **as soon as the OM saves the roster**, draft or published: no publish needed;
* sees the list of teamers with qualifications, hours assigned, and survey answers;
* **Edit schedule**: moves people between activities, changes activities (name, number of teamers, required qualification,
  delete or add) and time blocks (name, times, add, delete), before or after generating. Moves are never blocked; rule problems
  (double-booking, missing qualification, too few/many teamers, work limits, night-offs) show as warnings;
* **Generate** assignments and **publish** the camp (an OM can also do both). **People you assign by hand are kept**
  (shown with 🔒): generating only fills the remaining spots and replaces what an earlier run generated. To let the solver decide
  an activity again, remove the person in *Who does what*;
* **Export**: one Excel file with the global schedule, a grid per day and one sheet for every teamer.

**What only OMs and admins can do:** create camps, upload (replace) the schedule file, change the roster, archive.
All of this is one table in `permissions.py` (`ACTIONS`); the database rules for anything that uses a person's own login are in
`director_permissions.sql` / the schema file.

**Setting up a test director:**
1. Create a login in Supabase Authentication -> Users and link it to a person, as for teamers:
   ```sql
   update public.people set auth_user_id = 'PASTE-THE-UID' where external_id = 'import:issac-jackson';
   ```
2. As OM: camp -> *Teamers* tab -> *Change the roster*: move that person from Teamers to Directors, **Save roster**.
   (Someone cannot be both. The camp must still be a draft to change the roster.)
3. Sign in as the director (private window). The camp is there immediately.

A person who is a director on one camp and a teamer on another sees a **View** switch in the sidebar: *Director* or *My schedule & survey*.
Edits are saved immediately and the last save wins, so two people editing the same block at once can overwrite each other.

## Troubleshooting

* *"DATABASE_URL is missing"*: the secret is missing, misspelled, or not valid TOML (values need quotation marks).
* *Login fails*: check the email and password in Supabase -> Authentication -> Users. "Not set up as an OM or admin":
  the `people` row from step 1 is missing or has the wrong UID.
* *Build or start error*: use **Manage app** -> logs on Streamlit Community Cloud; a missing package is fixed by adding it to requirements.txt.
* *First page load is slow*: apps that nobody has used for a while go to sleep and wake when someone visits.
* *A teamer is not in the list*: they are in another camp on overlapping dates.
* *A teamer signs in but sees "not in a published camp yet"*: the camp is still a draft, or the teamer is not on its roster.
* *Teamer sees an error about a missing table or permission*: send me the exact text; it usually means a grant or policy in the database differs from the schema file.
