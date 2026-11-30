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

## Troubleshooting

* *"DATABASE_URL is missing"*: the secret is missing, misspelled, or not valid TOML (values need quotation marks).
* *Login fails*: check the email and password in Supabase -> Authentication -> Users. "Not set up as an OM or admin":
  the `people` row from step 1 is missing or has the wrong UID.
* *Build or start error*: use **Manage app** -> logs on Streamlit Community Cloud; a missing package is fixed by adding it to requirements.txt.
* *First page load is slow*: apps that nobody has used for a while go to sleep and wake when someone visits.
* *A teamer is not in the list*: they are in another camp on overlapping dates.
