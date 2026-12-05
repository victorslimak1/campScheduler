#!/usr/bin/env python3
"""
Teamer scheduler
================
Reads a camp schedule (Excel) and a list of teamers with qualifications and
activity ratings (Excel), assigns teamers to activities, and writes an Excel
workbook with the global schedule, a per-block overview and one sheet per teamer.

    python teamer_scheduler.py                       # uses config.toml
    python teamer_scheduler.py --schedule S.xlsx --teamers T.xlsx --out out.xlsx
    python teamer_scheduler.py --set soft_rules.workload_balance.weight=15
    python teamer_scheduler.py --set hard_rules.max_daily_minutes.enabled=false

Hard rules (must hold) and soft rules (weighted preferences) are switched on/off
and tuned in config.toml. To add a new rule, see "ADDING A RULE" near the
bottom of the rule section and in README.md.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib

import numpy as np
import pandas as pd
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as col_letter
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

INF = float("inf")


class InputError(Exception):
    """Problem with the input files or config (message is shown to the user)."""


# =============================================================================
# Data model
# =============================================================================
@dataclass
class Job:
    id: int
    block: int
    activity: str
    n: int
    req: str
    alts: list  # AND of ORs, lower-case: [["lg"], ["elc", "glc"]]
    ref: object = None  # database id (database mode)
    type_ref: object = None  # activity-type id (database mode)


@dataclass
class Block:
    id: int
    day: str
    name: str
    start: int
    end: int
    end_assumed: bool = False
    jobs: list = field(default_factory=list)  # job ids
    ref: object = None  # database id

    @property
    def dur(self) -> int:
        return self.end - self.start


@dataclass
class Teamer:
    name: str
    quals: set  # lower-case, for matching
    ratings: dict
    qual_text: str = ""  # as written in the file, for display
    ref: object = None  # database id


@dataclass
class Problem:
    title: str
    days: list
    blocks: list
    jobs: list
    teamers: list
    act_col: dict  # activity (lower) -> survey column or None
    R: np.ndarray  # rating matrix [teamer, job]  (neutral where unrated)
    rated: list  # per job: has a survey column?
    neutral: float
    max_rating: float
    warnings: list
    forbid: set = field(default_factory=set)  # {(teamer, job)} that must NOT happen
    fixed: set = field(default_factory=set)  # {(teamer, job)} pre-assignments that MUST happen
    time_off: list = field(default_factory=list)  # [(teamer, day, from_min, to_min)]

    def hours(self, j: int) -> float:
        return self.blocks[self.jobs[j].block].dur / 60.0

    def block_of(self, j: int) -> Block:
        return self.blocks[self.jobs[j].block]

    def meets(self, t: int, j: int) -> bool:
        q = self.teamers[t].quals
        return all(any(o in q for o in opts) for opts in self.jobs[j].alts)

    @property
    def ablocks(self):  # blocks that need teamers
        return [b for b in self.blocks if b.jobs]


def fmt_time(m: int) -> str:
    return f"{m // 60}:{m % 60:02d}"


def norm(s) -> str:
    return re.sub(r"\s+", " ", str(s).strip().lower())


# =============================================================================
# Input parsing
# =============================================================================
_T = r"(\d{1,2})[:.](\d{2})"
RANGE_RE = re.compile(rf"^\s*{_T}\s*(?:-|–|—|to)\s*{_T}\s*(.*)$", re.I)
START_RE = re.compile(rf"^\s*{_T}\s+(.*)$")


def parse_requirement(text: str) -> list:
    """'LG' -> [['lg']];  'LG, ELC' -> both needed;  'ELC/GLC' -> either."""
    alts = []
    for part in re.split(r"[,;&+]", text or ""):
        opts = [o.strip().lower() for o in re.split(r"[/|]", part) if o.strip()]
        if opts:
            alts.append(opts)
    return alts


def parse_schedule(path, cfg, warnings):
    inp = cfg["input"]
    wb = load_workbook(path, data_only=True)
    ws = wb[inp["schedule_sheet"]] if inp.get("schedule_sheet") else wb.worksheets[0]
    day_names = {norm(d) for d in inp.get("day_names", [])}
    default_len = int(inp.get("default_block_minutes", 90))
    default_day = inp.get("default_day_name", "Day 1")

    title, days, blocks, jobs = None, [], [], []
    cur_day, cur_block = None, None
    for rown, row in enumerate(ws.iter_rows(values_only=True), 1):
        row = list(row) + [None] * 3
        a = "" if row[0] is None else str(row[0]).strip()
        b, c = row[1], row[2]
        if not a or norm(a) == "activity":
            continue
        if norm(a) in day_names:
            cur_day, cur_block = a, None
            days.append(a)
            continue
        m = RANGE_RE.match(a)
        s = None if m else START_RE.match(a)
        if m or s:
            if cur_day is None:
                cur_day = default_day
                days.append(cur_day)
            if m:
                h1, m1, h2, m2, name = m.groups()
                start, end, assumed = int(h1) * 60 + int(m1), int(h2) * 60 + int(m2), False
            else:
                h1, m1, name = s.groups()
                start = int(h1) * 60 + int(m1)
                end, assumed = start + default_len, True
                warnings.append(
                    f"Row {rown}: '{a}' has no end time; assumed {default_len} min "
                    f"(change input.default_block_minutes)."
                )
            if end <= start:
                raise InputError(f"Row {rown}: block '{a}' ends before it starts.")
            cur_block = Block(len(blocks), cur_day, name.strip() or a, start, end, assumed)
            blocks.append(cur_block)
            continue
        if cur_block is None:
            if title is None:
                title = a
            else:
                warnings.append(f"Row {rown}: '{a}' ignored (not inside a time block).")
            continue
        # activity row
        if b is None or str(b).strip() == "":
            warnings.append(f"Row {rown}: '{a}' has no teamer count; assumed 1.")
            n = 1
        else:
            try:
                n = int(float(b))
            except ValueError:
                raise InputError(f"Row {rown}: teamer count '{b}' for '{a}' is not a number.")
        if n < 1:
            continue
        req = "" if c is None else str(c).strip()
        job = Job(len(jobs), cur_block.id, a, n, req, parse_requirement(req))
        jobs.append(job)
        cur_block.jobs.append(job.id)
    if not jobs:
        raise InputError("No activities found in the schedule file (see README for the layout).")
    return title or Path(path).stem, days, blocks, jobs


def parse_teamers(path, cfg, warnings):
    tc = cfg.get("teamer_columns", {})
    c_first = tc.get("first_name", "First name")
    c_sur = tc.get("surname", "Surname")
    c_qual = tc.get("qualifications", "Qualifications")
    df = pd.read_excel(path, sheet_name=cfg["input"].get("teamers_sheet") or 0)
    df.columns = [str(c).strip() for c in df.columns]
    for need in (c_first, c_sur):
        if need not in df.columns:
            raise InputError(f"Teamer file has no column '{need}' (columns: {list(df.columns)}). "
                             f"Adjust [teamer_columns] in config.toml.")
    rating_cols = [c for c in df.columns if c not in (c_first, c_sur, c_qual)
                   and not c.startswith("Unnamed")]
    maxr = float(cfg["preferences"].get("max_rating", 5))
    teamers, seen = [], set()
    for i, r in df.iterrows():
        first = "" if pd.isna(r[c_first]) else str(r[c_first]).strip()
        sur = "" if pd.isna(r[c_sur]) else str(r[c_sur]).strip()
        name = f"{first} {sur}".strip()
        if not name:
            continue
        if name.lower() in seen:
            raise InputError(f"Duplicate teamer name '{name}' - names must be unique.")
        seen.add(name.lower())
        quals, qual_text = set(), ""
        if c_qual in df.columns and not pd.isna(r[c_qual]):
            parts = [q.strip() for q in re.split(r"[,;]", str(r[c_qual])) if q.strip()]
            quals, qual_text = {q.lower() for q in parts}, ", ".join(parts)
        ratings = {}
        for c in rating_cols:
            v = pd.to_numeric(r[c], errors="coerce")
            if pd.isna(v):
                continue
            if not 0 <= v <= maxr:
                warnings.append(f"{name}: rating {v} for '{c}' is outside 0..{maxr:g}.")
            ratings[c] = float(v)
        teamers.append(Teamer(name, quals, ratings, qual_text))
    if not teamers:
        raise InputError("No teamers found in the teamer file.")
    return teamers, rating_cols


def parse_hhmm(text, what="time"):
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})\s*$", str(text))
    if not m:
        raise InputError(f"Cannot read {what} '{text}' (use HH:MM).")
    return int(m.group(1)) * 60 + int(m.group(2))


def resolve_day(P, name):
    if not name:
        if len(P.days) == 1:
            return P.days[0]
        raise InputError("A [[time_off]] entry needs a 'day' because the schedule has several days.")
    for d in P.days:
        if norm(d) == norm(name):
            return d
    raise InputError(f"Unknown day '{name}' in config (days: {', '.join(P.days)}).")


def make_problem(title, days, blocks, jobs, teamers, rating_cols, cfg, warnings, act_col=None):
    """Turn a parsed schedule + teamers into a Problem.

    `act_col` (normalised activity name -> survey column or None) can be passed in directly
    (database mode); otherwise it is derived from config.toml and the column names."""
    pref = cfg.get("preferences", {})
    neutral, maxr = float(pref.get("neutral_rating", 3)), float(pref.get("max_rating", 5))
    first_spelling = {}
    for j in jobs:
        first_spelling.setdefault(norm(j.activity), j.activity)
    if act_col is None:
        explicit = {norm(k): v for k, v in pref.get("activity_to_survey_column", {}).items()}
        by_norm = {norm(c): c for c in rating_cols}
        act_col, unmapped = {}, []
        for k, act in sorted(first_spelling.items()):
            if k in explicit:
                col = explicit[k] or None
                if col and col not in rating_cols:
                    raise InputError(f"config maps '{act}' to survey column '{col}', which does not exist "
                                     f"in the teamer file (columns: {rating_cols}).")
            else:
                col = by_norm.get(k)
            act_col[k] = col
            if col is None and k not in explicit:
                unmapped.append(act)
        for act in unmapped:
            close = [c for c in rating_cols if norm(c) in norm(act) or norm(act) in norm(c)]
            close += difflib.get_close_matches(act, rating_cols, n=1, cutoff=0.7)
            hint = f" (did you mean survey column '{close[0]}'? add it to activity_to_survey_column)" if close else ""
            warnings.append(f"No survey column for '{act}' - everyone treated as neutral ({neutral:g}){hint}.")

    R = np.full((len(teamers), len(jobs)), neutral)
    rated = []
    for j in jobs:
        col = act_col.get(norm(j.activity))
        rated.append(col is not None)
        if col:
            for ti, t in enumerate(teamers):
                if col in t.ratings:
                    R[ti, j.id] = t.ratings[col]
    all_quals = set().union(*(t.quals for t in teamers)) if teamers else set()
    for j in jobs:
        for opts in j.alts:
            if not any(o in all_quals for o in opts):
                warnings.append(f"'{j.activity}' requires '{'/'.join(opts)}' but nobody has it.")
    return Problem(title, days, blocks, jobs, teamers, act_col, R, rated, neutral, maxr, warnings)


def build_problem(cfg):
    """Excel mode: read the schedule and teamer files named in the config."""
    warnings = []
    sch = Path(cfg["input"]["schedule_file"])
    tmr = Path(cfg["input"]["teamers_file"])
    for p in (sch, tmr):
        if not p.exists():
            raise InputError(f"File not found: {p}")
    title, days, blocks, jobs = parse_schedule(sch, cfg, warnings)
    teamers, rating_cols = parse_teamers(tmr, cfg, warnings)
    P = make_problem(title, days, blocks, jobs, teamers, rating_cols, cfg, warnings)
    for e in cfg.get("time_off", []):
        t = find_teamer(P, e["teamer"])
        P.time_off.append((t, resolve_day(P, e.get("day")),
                           parse_hhmm(e["from"], "time_off.from"), parse_hhmm(e["to"], "time_off.to")))
    return P


# =============================================================================
# Small MIP builder around scipy/HiGHS
# =============================================================================
class MIP:
    def __init__(self):
        self.lb, self.ub, self.integ, self.cost = [], [], [], []
        self.r, self.c, self.v, self.lo, self.hi = [], [], [], [], []

    def var(self, lb=0.0, ub=1.0, integer=True) -> int:
        self.lb.append(lb); self.ub.append(ub); self.integ.append(1 if integer else 0)
        self.cost.append(0.0)
        return len(self.lb) - 1

    def add(self, coeffs: dict, lo=-INF, hi=INF):
        row = len(self.lo)
        for k, val in coeffs.items():
            self.r.append(row); self.c.append(k); self.v.append(val)
        self.lo.append(lo); self.hi.append(hi)

    def solve(self, time_limit, gap, feasibility_only=False):
        n = len(self.lb)
        c = np.zeros(n) if feasibility_only else np.array(self.cost)
        A = coo_matrix((self.v, (self.r, self.c)), shape=(len(self.lo), n)).tocsr()
        return milp(c, constraints=LinearConstraint(A, self.lo, self.hi),
                    integrality=np.array(self.integ), bounds=Bounds(self.lb, self.ub),
                    options={"time_limit": float(time_limit), "mip_rel_gap": float(gap), "disp": False})


class Model:
    """Decision variables x[t,j] (teamer t does job j) and z[t,b] (teamer t is busy in block b)."""

    def __init__(self, P: Problem, cfg: dict):
        self.P, self.cfg, self.mip = P, cfg, MIP()
        self.x = {(t, j.id): self.mip.var() for t in range(len(P.teamers)) for j in P.jobs}
        self.z = {(t, b.id): self.mip.var() for t in range(len(P.teamers)) for b in P.ablocks}

    def ban(self, t, j):
        self.mip.ub[self.x[t, j]] = 0

    def add_cost(self, var, coef):
        self.mip.cost[var] += coef

    def core_rules(self):
        """Always-on physical rules: exact staffing, one job per block, no double-booking."""
        P, m = self.P, self.mip
        T = range(len(P.teamers))
        for j in P.jobs:
            m.add({self.x[t, j.id]: 1 for t in T}, j.n, j.n)
        for t in T:
            for b in P.ablocks:
                d = {self.x[t, j]: 1 for j in b.jobs}
                d[self.z[t, b.id]] = -1
                m.add(d, 0, 0)
        for a in P.ablocks:
            for b in P.ablocks:
                if a.id < b.id and a.day == b.day and a.start < b.end and b.start < a.end:
                    for t in T:
                        m.add({self.z[t, a.id]: 1, self.z[t, b.id]: 1}, -INF, 1)


def assigned_by_teamer(P, assign):
    per = {t: [] for t in range(len(P.teamers))}
    for j, ts in assign.items():
        for t in ts:
            per[t].append(j)
    return per


# =============================================================================
# RULES
# =============================================================================
# ADDING A RULE
# -------------
# 1. Write a class below with  build(M, c)  that adds constraints (hard rule) or
#    costs (soft rule) to the model, and  check(...)/evaluate(...)  that verify the
#    finished schedule independently (so mistakes in build() are caught).
# 2. Register it with @hard("my_rule") or @soft("my_rule").
# 3. Add a [hard_rules.my_rule] / [soft_rules.my_rule] section to config.toml.
#    Everything in that section is passed to your class as the dict `c`.
# Helpers: M.ban(t, j) forbids teamer t for job j; M.mip.add({var: coeff}, lo, hi)
# adds a linear constraint; M.x[t, j] and M.z[t, block] are the 0/1 variables.
HARD, SOFT = {}, {}


def hard(name):
    def deco(cls):
        HARD[name] = cls()
        return cls
    return deco


def soft(name):
    def deco(cls):
        SOFT[name] = cls()
        return cls
    return deco


def violating_chains(blocks, cap, gap):
    """Minimal sets of blocks forming continuous work longer than `cap` (gaps < `gap` count as continuous)."""
    order = sorted(blocks, key=lambda b: (b.start, b.end))
    out = []

    def dfs(chain):
        last = chain[-1]
        for nb in order:
            if nb.start >= last.end and nb.start - last.end < gap:
                new = chain + [nb]
                if nb.end - chain[0].start > cap:
                    if last.end - chain[0].start <= cap:
                        out.append(new)
                else:
                    dfs(new)

    for b in order:
        if b.dur > cap:
            out.append([b])
        else:
            dfs([b])
    return out


@hard("qualifications")
class Qualifications:
    desc = "Required qualification (LG, ELC, ...) must be held"

    def build(self, M, c):
        P = M.P
        mode = c.get("mode", "all")
        for j in P.jobs:
            if not j.alts:
                continue
            ok = [t for t in range(len(P.teamers)) if P.meets(t, j.id)]
            if mode == "all":
                for t in range(len(P.teamers)):
                    if t not in ok:
                        M.ban(t, j.id)
            else:
                M.mip.add({M.x[t, j.id]: 1 for t in ok}, 1, INF)

    def check(self, P, assign, c):
        out = []
        for j in P.jobs:
            if not j.alts:
                continue
            who = assign[j.id]
            if c.get("mode", "all") == "all":
                out += [f"{P.teamers[t].name} lacks '{j.req}' for {j.activity}" for t in who if not P.meets(t, j.id)]
            elif not any(P.meets(t, j.id) for t in who):
                out.append(f"nobody on {j.activity} holds '{j.req}'")
        return out


@hard("zero_rating_excluded")
class ZeroRating:
    desc = "A rating of 0 means the teamer is never given that activity"

    def build(self, M, c):
        P = M.P
        for t in range(len(P.teamers)):
            for j in P.jobs:
                if P.rated[j.id] and P.R[t, j.id] == 0:
                    M.ban(t, j.id)

    def check(self, P, assign, c):
        return [f"{P.teamers[t].name} has rating 0 for {P.jobs[j].activity}"
                for j, ts in assign.items() for t in ts if P.rated[j] and P.R[t, j] == 0]


@hard("max_continuous_work")
class MaxContinuous:
    desc = "No more than max_minutes of continuous work (gaps shorter than gap_minutes count as continuous)"

    def build(self, M, c):
        cap, gap = c.get("max_minutes", 210), c.get("gap_minutes", 30)
        for day in M.P.days:
            blocks = [b for b in M.P.ablocks if b.day == day]
            for chain in violating_chains(blocks, cap, gap):
                for t in range(len(M.P.teamers)):
                    M.mip.add({M.z[t, b.id]: 1 for b in chain}, -INF, len(chain) - 1)

    def check(self, P, assign, c):
        cap, gap, out = c.get("max_minutes", 210), c.get("gap_minutes", 30), []
        for t, js in assigned_by_teamer(P, assign).items():
            for day in P.days:
                iv = sorted((P.block_of(j).start, P.block_of(j).end) for j in js if P.block_of(j).day == day)
                runs = []
                for s, e in iv:
                    if runs and s - runs[-1][1] < gap:
                        runs[-1][1] = max(runs[-1][1], e)
                    else:
                        runs.append([s, e])
                for s, e in runs:
                    if e - s > cap:
                        out.append(f"{P.teamers[t].name} works {e - s} min straight on {day} ({fmt_time(s)}-{fmt_time(e)})")
        return out


def _daily_minutes(P, js, day):
    return sum(P.block_of(j).dur for j in js if P.block_of(j).day == day)


@hard("max_daily_minutes")
class MaxDaily:
    desc = "No more than max_minutes of assigned time per teamer per day"

    def build(self, M, c):
        for t in range(len(M.P.teamers)):
            for day in M.P.days:
                d = {M.x[t, j.id]: M.P.blocks[j.block].dur for j in M.P.jobs if M.P.blocks[j.block].day == day}
                if d:
                    M.mip.add(d, -INF, c.get("max_minutes", 360))

    def check(self, P, assign, c):
        return [f"{P.teamers[t].name} has {_daily_minutes(P, js, d)} min on {d}"
                for t, js in assigned_by_teamer(P, assign).items() for d in P.days
                if _daily_minutes(P, js, d) > c.get("max_minutes", 360)]


@hard("min_daily_minutes")
class MinDaily:
    desc = "Every teamer gets at least min_minutes of assigned time per day"

    def build(self, M, c):
        for t in range(len(M.P.teamers)):
            for day in M.P.days:
                d = {M.x[t, j.id]: M.P.blocks[j.block].dur for j in M.P.jobs if M.P.blocks[j.block].day == day}
                if d:
                    M.mip.add(d, c.get("min_minutes", 60), INF)

    def check(self, P, assign, c):
        return [f"{P.teamers[t].name} has only {_daily_minutes(P, js, d)} min on {d}"
                for t, js in assigned_by_teamer(P, assign).items() for d in P.days
                if _daily_minutes(P, js, d) < c.get("min_minutes", 60)]


def _same_day_groups(P):
    g = {}
    for j in P.jobs:
        g.setdefault((P.block_of(j.id).day, norm(j.activity)), []).append(j.id)
    return g


@hard("no_repeat_same_day")
class NoRepeat:
    desc = "A teamer does the same activity at most max_times per day"

    def build(self, M, c):
        mx = c.get("max_times", 1)
        for (day, act), js in _same_day_groups(M.P).items():
            if len(js) > mx:
                for t in range(len(M.P.teamers)):
                    M.mip.add({M.x[t, j]: 1 for j in js}, -INF, mx)

    def check(self, P, assign, c):
        mx, out = c.get("max_times", 1), []
        per = assigned_by_teamer(P, assign)
        for (day, act), js in _same_day_groups(P).items():
            for t, mine in per.items():
                if len(set(mine) & set(js)) > mx:
                    out.append(f"{P.teamers[t].name} repeats '{act}' on {day}")
        return out


# ---- manual per-teamer rules: [[force]] and [[forbid]] in config.toml -------
def match_jobs(P, entry):
    """Jobs matching the filters of a [[force]]/[[forbid]] entry (day, block, activity)."""
    out = []
    for j in P.jobs:
        b = P.block_of(j.id)
        if entry.get("day") and norm(entry["day"]) != norm(b.day):
            continue
        if entry.get("block") and norm(entry["block"]) not in norm(b.name):
            continue
        if entry.get("activity") and norm(entry["activity"]) not in norm(j.activity):
            continue
        out.append(j.id)
    return out


def find_teamer(P, name):
    for i, t in enumerate(P.teamers):
        if norm(t.name) == norm(name):
            return i
    close = difflib.get_close_matches(name, [t.name for t in P.teamers], n=1)
    raise InputError(f"Unknown teamer '{name}' in config" + (f" (did you mean '{close[0]}'?)" if close else "") + ".")


def apply_pins(M, disabled):
    P, cfg = M.P, M.cfg
    for i, e in enumerate(cfg.get("forbid", [])):
        if f"forbid[{i}]" in disabled:
            continue
        t = find_teamer(P, e["teamer"])
        for j in match_jobs(P, e):
            M.ban(t, j)
    for i, e in enumerate(cfg.get("force", [])):
        if f"force[{i}]" in disabled:
            continue
        t = find_teamer(P, e["teamer"])
        js = match_jobs(P, e)
        if not js:
            raise InputError(f"[[force]] entry {i + 1} for {e['teamer']} matches no activity in the schedule.")
        M.mip.add({M.x[t, j]: 1 for j in js}, 1, INF)


def check_pins(P, cfg, assign):
    out = []
    for e in cfg.get("forbid", []):
        t = find_teamer(P, e["teamer"])
        out += [f"{e['teamer']} is on forbidden {P.jobs[j].activity}" for j in match_jobs(P, e) if t in assign[j]]
    for e in cfg.get("force", []):
        t = find_teamer(P, e["teamer"])
        if not any(t in assign[j] for j in match_jobs(P, e)):
            out.append(f"{e['teamer']} was not given the forced assignment {e}")
    return out


# ---- soft rules -------------------------------------------------------------
def _dislike_units(P, t, j):
    return (P.max_rating - P.R[t, j]) * P.hours(j)


@soft("dislike")
class Dislike:
    unit = "rating-steps x hours below the best rating"
    desc = "Give people activities they rated highly (penalty grows with how far below the max rating, per hour)"

    def build(self, M, c):
        P = M.P
        for t in range(len(P.teamers)):
            for j in P.jobs:
                M.add_cost(M.x[t, j.id], c["weight"] * _dislike_units(P, t, j.id))

    def evaluate(self, P, assign, c):
        return sum(_dislike_units(P, t, j) for j, ts in assign.items() for t in ts)


@soft("strong_dislike")
class StrongDislike:
    unit = "hours at a rating <= threshold"
    desc = "Extra penalty when someone gets an activity they rated at or below `threshold`"

    def build(self, M, c):
        P, thr = M.P, c.get("threshold", 1)
        for t in range(len(P.teamers)):
            for j in P.jobs:
                if P.rated[j.id] and P.R[t, j.id] <= thr:
                    M.add_cost(M.x[t, j.id], c["weight"] * P.hours(j.id))

    def evaluate(self, P, assign, c):
        thr = c.get("threshold", 1)
        return sum(P.hours(j) for j, ts in assign.items() for t in ts if P.rated[j] and P.R[t, j] <= thr)


@soft("dislike_fairness")
class DislikeFairness:
    unit = "dislike units of the worst-off teamer"
    desc = "Avoid one person carrying most of the unwanted activities (penalises the worst-off teamer)"

    def build(self, M, c):
        P = M.P
        big = float(P.max_rating * sum(P.hours(j.id) * j.n for j in P.jobs)) + 1
        d = M.mip.var(0, big, integer=False)
        M.add_cost(d, c["weight"])
        for t in range(len(P.teamers)):
            row = {M.x[t, j.id]: _dislike_units(P, t, j.id) for j in P.jobs}
            row[d] = -1
            M.mip.add(row, -INF, 0)

    def evaluate(self, P, assign, c):
        per = assigned_by_teamer(P, assign)
        return max(sum(_dislike_units(P, t, j) for j in js) for t, js in per.items())


@soft("workload_balance")
class Balance:
    unit = "hours between the busiest and the least busy teamer"
    desc = "Spread total assigned time evenly (penalises the gap between busiest and least busy teamer)"

    def build(self, M, c):
        P = M.P
        top = float(sum(b.dur * len(b.jobs) for b in P.ablocks)) + 1
        hi, lo = M.mip.var(0, top, integer=False), M.mip.var(0, top, integer=False)
        M.add_cost(hi, c["weight"] / 60.0)
        M.add_cost(lo, -c["weight"] / 60.0)
        for t in range(len(P.teamers)):
            load = {M.x[t, j.id]: P.block_of(j.id).dur for j in P.jobs}
            a = dict(load); a[hi] = -1; M.mip.add(a, -INF, 0)
            b = dict(load); b[lo] = -1; M.mip.add(b, 0, INF)

    def evaluate(self, P, assign, c):
        loads = [sum(P.block_of(j).dur for j in js) for js in assigned_by_teamer(P, assign).values()]
        return (max(loads) - min(loads)) / 60.0


@soft("variety_same_day")
class VarietyDay:
    unit = "repeats of an activity by the same person on the same day"
    desc = "Avoid giving someone the same activity twice on one day"

    def build(self, M, c):
        for (day, act), js in _same_day_groups(M.P).items():
            if len(js) < 2:
                continue
            for t in range(len(M.P.teamers)):
                r = M.mip.var(0, len(js) - 1, integer=False)
                M.add_cost(r, c["weight"])
                row = {M.x[t, j]: 1 for j in js}
                row[r] = -1
                M.mip.add(row, -INF, 1)

    def evaluate(self, P, assign, c):
        per, tot = assigned_by_teamer(P, assign), 0
        for js in _same_day_groups(P).values():
            for t, mine in per.items():
                tot += max(0, len(set(mine) & set(js)) - 1)
        return tot


@soft("variety_across_days")
class VarietyWeek:
    unit = "extra days on which a person repeats the same activity"
    desc = "Rotate activities across the week (only matters for multi-day schedules)"

    def _groups(self, P):
        g = {}
        for j in P.jobs:
            g.setdefault(norm(j.activity), {}).setdefault(P.block_of(j.id).day, []).append(j.id)
        return {a: d for a, d in g.items() if len(d) > 1}

    def build(self, M, c):
        for act, bydays in self._groups(M.P).items():
            for t in range(len(M.P.teamers)):
                dvars = []
                for day, js in bydays.items():
                    d = M.mip.var(0, 1, integer=False)
                    for j in js:
                        M.mip.add({M.x[t, j]: 1, d: -1}, -INF, 0)
                    dvars.append(d)
                r = M.mip.var(0, len(dvars) - 1, integer=False)
                M.add_cost(r, c["weight"])
                row = {d: 1 for d in dvars}
                row[r] = -1
                M.mip.add(row, -INF, 1)

    def evaluate(self, P, assign, c):
        per, tot = assigned_by_teamer(P, assign), 0
        for act, bydays in self._groups(P).items():
            for t, mine in per.items():
                n = sum(1 for js in bydays.values() if set(mine) & set(js))
                tot += max(0, n - 1)
        return tot


def time_off_jobs(P, entry):
    """Jobs whose block overlaps a time-off window (teamer, day, from_min, to_min)."""
    _, day, f, to = entry
    return [j.id for j in P.jobs
            if P.block_of(j.id).day == day and P.block_of(j.id).start < to and f < P.block_of(j.id).end]


def apply_problem_constraints(M, disabled):
    """Rules that come with the data rather than the config: locked pre-assignments,
    forbidden pairs and time off (night-offs)."""
    P = M.P
    if "locked_assignments" not in disabled:
        for t, j in P.fixed:
            M.mip.lb[M.x[t, j]] = 1
    if "forbidden_pairs" not in disabled:
        for t, j in P.forbid:
            M.ban(t, j)
    if "time_off" not in disabled:
        for e in P.time_off:
            for j in time_off_jobs(P, e):
                M.ban(e[0], j)


def rule_cfg(cfg, kind, name):
    sec = cfg.get(kind, {}).get(name)
    return sec if sec and sec.get("enabled", False) else None


def enabled_rule_ids(cfg, P=None):
    ids = [f"hard_rules.{n}" for n in HARD if rule_cfg(cfg, "hard_rules", n)]
    ids += [f"forbid[{i}]" for i in range(len(cfg.get("forbid", [])))]
    ids += [f"force[{i}]" for i in range(len(cfg.get("force", [])))]
    if P is not None:
        if P.fixed:
            ids.append("locked_assignments")
        if P.forbid:
            ids.append("forbidden_pairs")
        if P.time_off:
            ids.append("time_off")
    return ids


# =============================================================================
# Solve, verify, diagnose
# =============================================================================
class _NoSolution:
    x = None
    status = 2

    def __init__(self, message):
        self.message = message


def solve(P, cfg, disabled=frozenset(), feasibility_only=False, time_limit=None):
    M = Model(P, cfg)
    M.core_rules()
    for name, rule in HARD.items():
        c = rule_cfg(cfg, "hard_rules", name)
        if c and f"hard_rules.{name}" not in disabled:
            rule.build(M, c)
    apply_pins(M, disabled)
    apply_problem_constraints(M, disabled)
    if any(lo > hi for lo, hi in zip(M.mip.lb, M.mip.ub)):
        return None, _NoSolution("A pre-assigned teamer is excluded by another rule "
                                 "(missing qualification, rating 0, forbidden, or time off).")
    if not feasibility_only:
        for name, term in SOFT.items():
            c = rule_cfg(cfg, "soft_rules", name)
            if c and c.get("weight", 0) != 0:
                term.build(M, c)
    s = cfg.get("solver", {})
    res = M.mip.solve(time_limit or s.get("time_limit_seconds", 60), s.get("mip_gap", 0.01), feasibility_only)
    if res.x is None:
        return None, res
    assign = {j.id: [t for t in range(len(P.teamers)) if res.x[M.x[t, j.id]] > 0.5] for j in P.jobs}
    return assign, res


def verify(P, cfg, assign):
    """Independent re-check of every enabled hard rule + the core rules."""
    bad = []
    per = assigned_by_teamer(P, assign)
    for j in P.jobs:
        if len(assign[j.id]) != j.n:
            bad.append(f"{P.block_of(j.id).name} / {j.activity}: {len(assign[j.id])} assigned, {j.n} needed")
    for t, js in per.items():
        for a in js:
            for b in js:
                A, B = P.block_of(a), P.block_of(b)
                if a < b and A.day == B.day and A.start < B.end and B.start < A.end:
                    bad.append(f"{P.teamers[t].name} double-booked: {P.jobs[a].activity} / {P.jobs[b].activity}")
    for name, rule in HARD.items():
        c = rule_cfg(cfg, "hard_rules", name)
        if c:
            bad += rule.check(P, assign, c)
    bad += check_pins(P, cfg, assign)
    for t, j in P.fixed:
        if t not in assign[j]:
            bad.append(f"{P.teamers[t].name} was pre-assigned to {P.jobs[j].activity} but is not on it")
    for t, j in P.forbid:
        if t in assign[j]:
            bad.append(f"{P.teamers[t].name} is on forbidden {P.jobs[j].activity}")
    for e in P.time_off:
        for j in time_off_jobs(P, e):
            if e[0] in assign[j]:
                bad.append(f"{P.teamers[e[0]].name} is on {P.jobs[j].activity} during time off")
    return bad


FRIENDLY_RULE = {
    "locked_assignments": "the pre-assignments (locked assignments)",
    "forbidden_pairs": "the forbidden assignments",
    "time_off": "the night-offs / time off",
}


def banned_pairs(P, cfg):
    banned = set(P.forbid)
    for e in cfg.get("forbid", []):
        t = find_teamer(P, e["teamer"])
        banned |= {(t, j) for j in match_jobs(P, e)}
    for e in P.time_off:
        banned |= {(e[0], j) for j in time_off_jobs(P, e)}
    return banned


def diagnose(P, cfg):
    """Explain why no schedule exists. Returns a list of text lines."""
    out = []
    say = out.append
    say("No schedule satisfies all hard rules. Looking for the cause...")
    T = len(P.teamers)
    qual_on = rule_cfg(cfg, "hard_rules", "qualifications")
    zero_on = rule_cfg(cfg, "hard_rules", "zero_rating_excluded")
    banned = banned_pairs(P, cfg)

    def eligible(t, j):
        return (not (qual_on and qual_on.get("mode", "all") == "all" and not P.meets(t, j))
                and not (zero_on and P.rated[j] and P.R[t, j] == 0)
                and (t, j) not in banned)

    def where(j):
        b = P.block_of(j)
        return f"{b.day} {b.name} / {P.jobs[j].activity}"

    found = False
    for j in P.jobs:
        elig = [t for t in range(T) if eligible(t, j.id)]
        if len(elig) < j.n:
            say(f"  * {where(j.id)}: needs {j.n} teamers but only {len(elig)} are eligible"
                f"{' (requires ' + j.req + ')' if j.req else ''}.")
            found = True
    counts = {}
    for t, j in P.fixed:
        counts[j] = counts.get(j, 0) + 1
        if not eligible(t, j):
            say(f"  * {P.teamers[t].name} is pre-assigned to {where(j)} but is not eligible "
                f"(missing qualification, rating 0, forbidden, or time off).")
            found = True
    for j, n in counts.items():
        if n > P.jobs[j].n:
            say(f"  * {where(j)}: {n} teamers are pre-assigned but only {P.jobs[j].n} are needed.")
            found = True
    for day in P.days:
        for s_ in sorted({b.start for b in P.ablocks if b.day == day}):
            need = sum(P.jobs[i].n for b in P.ablocks if b.day == day and b.start <= s_ < b.end for i in b.jobs)
            off = {e[0] for e in P.time_off if e[1] == day and e[2] <= s_ < e[3]}
            if need > T - len(off):
                extra = f" ({len(off)} of them on time off)" if off else ""
                say(f"  * {day} at {fmt_time(s_)}: {need} teamers needed at the same time but only "
                    f"{T - len(off)} are available{extra}.")
                found = True
    say("Trying each hard rule on its own to see which one blocks a solution:")
    fixes = []
    for rid in enabled_rule_ids(cfg, P):
        a, _ = solve(P, cfg, disabled={rid}, feasibility_only=True, time_limit=20)
        if a is not None:
            fixes.append(rid)
            say(f"  * A schedule exists if you disable or relax: {FRIENDLY_RULE.get(rid, rid)}")
    if not fixes and not found:
        say("  * No single rule explains it - several rules together are too strict.")
    if not fixes and found:
        say("  * Disabling a single rule is not enough; fix the shortages above first.")
    return out


# =============================================================================
# Reporting
# =============================================================================
def summarise(P, cfg, assign):
    per = assigned_by_teamer(P, assign)
    rows = []
    for t, js in per.items():
        mins = sum(P.block_of(j).dur for j in js)
        rt = [P.R[t, j] for j in js if P.rated[j]]
        rows.append((P.teamers[t].name, mins, len(js), (sum(rt) / len(rt)) if rt else None,
                     sum(1 for j in js if P.rated[j] and P.R[t, j] <= 1)))
    breakdown = []
    for name, term in SOFT.items():
        c = rule_cfg(cfg, "soft_rules", name)
        if c and c.get("weight", 0) != 0:
            v = term.evaluate(P, assign, c)
            breakdown.append((name, v, term.unit, c["weight"], v * c["weight"]))
    return rows, breakdown


def print_summary(P, rows, breakdown):
    print(f"\n{'Teamer':<22}{'Hours':>7}{'Jobs':>6}{'Avg rating':>12}{'Rated <=1':>11}")
    for name, mins, n, avg, low in sorted(rows):
        print(f"{name:<22}{mins / 60:>7.2f}{n:>6}{'-' if avg is None else f'{avg:.2f}':>12}{low:>11}")
    print("\nSoft-rule breakdown (lower is better; penalty = value x weight):")
    for name, v, unit, w, pen in breakdown:
        print(f"  {name:<22} value {v:>7.2f}  x weight {w:<5g} = {pen:>7.2f}   [{unit}]")


# =============================================================================
# Excel output
# =============================================================================
F = "Arial"
f_norm, f_bold = Font(name=F, size=10), Font(name=F, size=10, bold=True)
f_hdr = Font(name=F, size=10, bold=True, color="FFFFFF")
f_title = Font(name=F, size=14, bold=True)
f_grey = Font(name=F, size=10, color="808080", italic=True)
fill_hdr = PatternFill("solid", fgColor="1F3864")
fill_day = PatternFill("solid", fgColor="2F5597")
fill_slot = PatternFill("solid", fgColor="D9E2F3")
fill_free = PatternFill("solid", fgColor="E2EFDA")
fill_all = PatternFill("solid", fgColor="EDEDED")
fill_inp = PatternFill("solid", fgColor="FFF2CC")
_thin = Side(style="thin", color="BFBFBF")
box = Border(left=_thin, right=_thin, top=_thin, bottom=_thin)
wrap = Alignment(wrap_text=True, vertical="top")
ctr = Alignment(horizontal="center", vertical="center", wrap_text=True)


def safe_sheet(name, used):
    s = re.sub(r"[\[\]:*?/\\]", "", name)[:31] or "Sheet"
    base, i = s, 2
    while s in used:
        s = f"{base[:28]}_{i}"
        i += 1
    used.add(s)
    return s


def block_label(b, nl=False):
    star = "*" if b.end_assumed else ""
    sep = "\n" if nl else "  "
    return f"{fmt_time(b.start)} - {fmt_time(b.end)}{star}{sep}{b.name}"


def is_time_off(P, t, b):
    """Is block b inside a time-off window of teamer t?"""
    return any(e[0] == t and e[1] == b.day and b.start < e[3] and e[2] < b.end for e in P.time_off)


def covering(P, per_t, b):
    """Another block this teamer is assigned to that fully contains block b (e.g. Profiles over XXL 1)."""
    for j in per_t:
        o = P.block_of(j)
        if o.id != b.id and o.day == b.day and o.start <= b.start and o.end >= b.end:
            return j
    return None


def write_workbook(P, cfg, assign, rows, breakdown, path, solve_note):
    wb = Workbook()
    used = set()
    names = sorted(range(len(P.teamers)), key=lambda t: P.teamers[t].name)
    per = assigned_by_teamer(P, assign)
    names_of = lambda j: ", ".join(P.teamers[t].name for t in sorted(assign[j], key=lambda t: P.teamers[t].name))
    multi = len(P.days) > 1

    # ---- Global schedule ----
    ws = wb.active
    ws.title = safe_sheet("Global schedule", used)
    ws["A1"] = f"{P.title} - teamer assignment"
    ws["A1"].font = f_title
    for i, h in enumerate(["Activity", "# needed", "Requirement", "Assigned teamers", "Staffing check"], 1):
        c = ws.cell(3, i, h); c.font, c.fill, c.alignment = f_hdr, fill_hdr, ctr
    r = 4
    for day in P.days:
        if multi:
            ws.cell(r, 1, day).font = f_hdr
            for c in range(1, 6):
                ws.cell(r, c).fill = fill_day
            r += 1
        for b in [b for b in P.blocks if b.day == day]:
            ws.cell(r, 1, block_label(b)).font = f_bold if b.jobs else f_grey
            for c in range(1, 6):
                ws.cell(r, c).fill = fill_slot if b.jobs else fill_all
                ws.cell(r, c).border = box
            if not b.jobs:
                ws.cell(r, 4, "All camp - no teamer assignment").font = f_grey
            r += 1
            for jid in b.jobs:
                j = P.jobs[jid]
                ws.cell(r, 1, j.activity); ws.cell(r, 2, j.n); ws.cell(r, 3, j.req)
                ws.cell(r, 4, names_of(jid))
                ws.cell(r, 5, f'=IF(LEN(D{r})-LEN(SUBSTITUTE(D{r},",",""))+1=B{r},"OK","CHECK")')
                for c in range(1, 6):
                    cell = ws.cell(r, c); cell.font, cell.border, cell.alignment = f_norm, box, wrap
                ws.cell(r, 2).alignment = ctr; ws.cell(r, 5).alignment = ctr
                r += 1
    if any(b.end_assumed for b in P.blocks):
        ws.cell(r + 1, 1, "* end time not given in the schedule file; default block length assumed.").font = f_grey
    for col, w in zip("ABCDE", [36, 10, 16, 70, 14]):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A4"
    ws.page_setup.orientation = "landscape"; ws.page_setup.fitToWidth = 1; ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    # ---- Grid sheets (one per day) ----
    grid_total_col, first_row, grid_names = {}, 5, {}
    for day in P.days:
        blocks = [b for b in P.ablocks if b.day == day]
        if not blocks:
            continue
        wg = wb.create_sheet(safe_sheet(f"Grid {day}", used))
        grid_names[day] = wg.title
        wg["A1"] = f"{day}: who does what, per time block"; wg["A1"].font = f_title
        heads = ["Teamer", "Qualifications"] + [block_label(b, True) for b in blocks]
        tc = len(heads) + 1
        heads += ["Total assigned (min)", "Total assigned (h)"]
        for i, h in enumerate(heads, 1):
            c = wg.cell(3, i, h); c.font, c.fill, c.alignment, c.border = f_hdr, fill_hdr, ctr, box
        wg.row_dimensions[3].height = 44
        wg.cell(4, 1, "Minutes per block (input)").font = f_bold
        for i, b in enumerate(blocks):
            c = wg.cell(4, 3 + i, b.dur); c.fill, c.font, c.alignment, c.border = fill_inp, f_bold, ctr, box
        a1, a2 = col_letter(3), col_letter(2 + len(blocks))
        for k, t in enumerate(names):
            rr = first_row + k
            wg.cell(rr, 1, P.teamers[t].name).font = f_bold
            wg.cell(rr, 2, P.teamers[t].qual_text)
            mine = {P.jobs[j].block: j for j in per[t]}
            for i, b in enumerate(blocks):
                c = wg.cell(rr, 3 + i); c.alignment = ctr
                if b.id in mine:
                    c.value = P.jobs[mine[b.id]].activity
                else:
                    cov = covering(P, per[t], b)
                    if cov is not None:
                        c.value = f"({P.jobs[cov].activity} - {P.block_of(cov).name})"
                        c.font = f_grey
                    elif is_time_off(P, t, b):
                        c.value = "(Time off)"
                        c.font = f_grey
                        c.fill = fill_all
                    else:
                        c.fill = fill_free
            wg.cell(rr, tc, f'=SUMPRODUCT((LEFT({a1}{rr}:{a2}{rr},1)<>"(")*({a1}{rr}:{a2}{rr}<>"")*{a1}$4:{a2}$4)')
            wg.cell(rr, tc + 1, f"={col_letter(tc)}{rr}/60").number_format = "0.00"
        last = first_row + len(names) - 1
        for rr in range(first_row, last + 1):
            for c in range(1, tc + 2):
                cell = wg.cell(rr, c); cell.border = box
                if cell.font.name != F or cell.font == Font():
                    cell.font = f_norm
                if c <= 2:
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
        sr = last + 2
        for i, (lab, fn) in enumerate([("Min", "MIN"), ("Max", "MAX"), ("Average", "AVERAGE")]):
            wg.cell(sr + i, tc - 1, lab).font = f_norm
            c = wg.cell(sr + i, tc, f"={fn}({col_letter(tc)}{first_row}:{col_letter(tc)}{last})")
            c.font = f_norm; c.number_format = "0"
        wg.cell(sr + 4, 1, "Green = free. Grey in brackets = covered by a longer block the teamer is already in. "
                           "Yellow cells (minutes per block) can be edited and totals recalculate."
                + (" * end time assumed." if any(b.end_assumed for b in blocks) else "")).font = f_grey
        wg.column_dimensions["A"].width = 20; wg.column_dimensions["B"].width = 18
        for i in range(len(blocks)):
            wg.column_dimensions[col_letter(3 + i)].width = 17
        wg.column_dimensions[col_letter(tc)].width = 14; wg.column_dimensions[col_letter(tc + 1)].width = 12
        wg.freeze_panes = "C5"
        wg.page_setup.orientation = "landscape"; wg.page_setup.fitToWidth = 1; wg.page_setup.fitToHeight = 0
        wg.sheet_properties.pageSetUpPr.fitToPage = True
        grid_total_col[day] = col_letter(tc)

    # ---- Weekly workload (multi-day only) ----
    if multi and grid_names:
        wl = wb.create_sheet(safe_sheet("Weekly workload", used))
        wl["A1"] = "Assigned minutes per day"; wl["A1"].font = f_title
        days = [d for d in P.days if d in grid_names]
        for i, h in enumerate(["Teamer"] + days + ["Week total (min)", "Week total (h)"], 1):
            c = wl.cell(3, i, h); c.font, c.fill, c.alignment, c.border = f_hdr, fill_hdr, ctr, box
        for k, t in enumerate(names):
            rr = 4 + k
            wl.cell(rr, 1, P.teamers[t].name).font = f_bold
            for i, d in enumerate(days):
                wl.cell(rr, 2 + i, f"='{grid_names[d]}'!{grid_total_col[d]}{first_row + k}")
            tcol = 2 + len(days)
            wl.cell(rr, tcol, f"=SUM({col_letter(2)}{rr}:{col_letter(1 + len(days))}{rr})")
            wl.cell(rr, tcol + 1, f"={col_letter(tcol)}{rr}/60").number_format = "0.00"
            for c in range(1, tcol + 2):
                wl.cell(rr, c).border = box
                if c > 1:
                    wl.cell(rr, c).font = f_norm
        wl.column_dimensions["A"].width = 22
        for i in range(2, len(days) + 5):
            wl.column_dimensions[col_letter(i)].width = 16

    # ---- Individual sheets ----
    for t in names:
        w = wb.create_sheet(safe_sheet(P.teamers[t].name, used))
        w["A1"] = P.teamers[t].name; w["A1"].font = f_title
        w["A2"] = P.title; w["A2"].font = f_bold
        w["A3"] = "Qualifications: " + (P.teamers[t].qual_text or "none listed"); w["A3"].font = f_norm
        for i, h in enumerate(["Time", "Block", "Your assignment"], 1):
            c = w.cell(5, i, h); c.font, c.fill, c.alignment, c.border = f_hdr, fill_hdr, ctr, box
        r = 6
        mine = {P.jobs[j].block: j for j in per[t]}
        for day in P.days:
            if multi:
                w.cell(r, 1, day).font = f_hdr
                for c in range(1, 4):
                    w.cell(r, c).fill = fill_day
                r += 1
            for b in [b for b in P.blocks if b.day == day]:
                tm = f"{fmt_time(b.start)} - {fmt_time(b.end)}{'*' if b.end_assumed else ''}"
                fill, fnt = None, f_norm
                if not b.jobs:
                    txt, fill, fnt = "All camp", fill_all, f_grey
                elif b.id in mine:
                    txt, fnt = P.jobs[mine[b.id]].activity, f_bold
                else:
                    cov = covering(P, per[t], b)
                    if cov is not None:
                        txt, fnt = f"({P.jobs[cov].activity} - {P.block_of(cov).name})", f_grey
                    elif is_time_off(P, t, b):
                        txt, fnt, fill = "Time off", f_grey, fill_all
                    else:
                        txt, fill = "Free / break", fill_free
                for i, v in enumerate([tm, b.name, txt], 1):
                    c = w.cell(r, i, v); c.font, c.border = fnt, box
                    c.alignment = Alignment(vertical="center", wrap_text=True)
                    if fill:
                        c.fill = fill
                r += 1
        w.cell(r + 1, 1, "Changes: ask your Director or the OM.").font = f_grey
        w.column_dimensions["A"].width = 22; w.column_dimensions["B"].width = 22; w.column_dimensions["C"].width = 34
        w.page_setup.orientation = "portrait"; w.page_setup.fitToWidth = 1; w.page_setup.fitToHeight = 0
        w.sheet_properties.pageSetUpPr.fitToPage = True

    # ---- Run summary ----
    wn = wb.create_sheet(safe_sheet("Run summary", used))
    wn["A1"] = "How this schedule was made"; wn["A1"].font = f_title
    lines = [("Result", solve_note)]
    lines.append(("Core rules (always on)", "Exact staffing for every activity; nobody is in two overlapping blocks."))
    for name, rule in HARD.items():
        c = rule_cfg(cfg, "hard_rules", name)
        if c:
            params = ", ".join(f"{k}={v}" for k, v in c.items() if k != "enabled")
            lines.append((f"Hard rule: {name}", rule.desc + (f"  [{params}]" if params else "")))
    for i, e in enumerate(cfg.get("forbid", [])):
        lines.append((f"Hard rule: forbid[{i}]", json.dumps(e)))
    for i, e in enumerate(cfg.get("force", [])):
        lines.append((f"Hard rule: force[{i}]", json.dumps(e)))
    if P.fixed:
        lines.append(("Hard rule: pre-assignments", f"{len(P.fixed)} locked assignment(s) kept exactly as given"))
    if P.forbid:
        lines.append(("Hard rule: forbidden", f"{len(P.forbid)} forbidden teamer/activity pair(s)"))
    if P.time_off:
        lines.append(("Hard rule: time off", f"{len(P.time_off)} night-off / time-off window(s) respected"))
    for name, v, unit, w, pen in breakdown:
        lines.append((f"Soft rule: {name}", f"weight {w:g}; value achieved {v:.2f} ({unit}); penalty {pen:.2f}"))
    for wmsg in P.warnings:
        lines.append(("Warning", wmsg))
    for i, (k, v) in enumerate(lines):
        wn.cell(3 + i, 1, k).font = f_bold
        c = wn.cell(3 + i, 2, v); c.font = f_norm; c.alignment = wrap
        wn.cell(3 + i, 1).alignment = wrap
    wn.column_dimensions["A"].width = 34; wn.column_dimensions["B"].width = 110

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)


# =============================================================================
# CLI
# =============================================================================
def set_path(cfg, dotted, raw):
    try:
        val = json.loads(raw)
    except json.JSONDecodeError:
        val = raw
    keys = dotted.split(".")
    d = cfg
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = val


def load_config(args):
    with open(args.config, "rb") as fh:
        cfg = tomllib.load(fh)
    cfg.setdefault("input", {})
    if args.schedule: cfg["input"]["schedule_file"] = args.schedule
    if args.teamers: cfg["input"]["teamers_file"] = args.teamers
    if args.out: cfg["input"]["output_file"] = args.out
    for s in args.set or []:
        if "=" not in s:
            raise InputError(f"--set expects key=value, got '{s}'")
        k, v = s.split("=", 1)
        set_path(cfg, k.strip(), v.strip())
    for kind, reg in (("hard_rules", HARD), ("soft_rules", SOFT)):
        for name in cfg.get(kind, {}):
            if name not in reg:
                print(f"Warning: config has [{kind}.{name}] but no such rule exists "
                      f"(available: {', '.join(reg)})", file=sys.stderr)
    for need in ("schedule_file", "teamers_file"):
        if need not in cfg["input"]:
            raise InputError(f"input.{need} missing (set it in config.toml or on the command line).")
    cfg["input"].setdefault("output_file", "output/schedule.xlsx")
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description="Assign teamers to camp activities.")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--schedule", help="schedule .xlsx (overrides config)")
    ap.add_argument("--teamers", help="teamers .xlsx (overrides config)")
    ap.add_argument("--out", help="output .xlsx (overrides config)")
    ap.add_argument("--set", action="append", metavar="KEY=VALUE",
                    help="override any config value, e.g. soft_rules.workload_balance.weight=12")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args)
        P = build_problem(cfg)
        print(f"{P.title}: {len(P.days)} day(s), {len(P.ablocks)} staffed blocks, "
              f"{len(P.jobs)} activities, {len(P.teamers)} teamers.")
        for w in P.warnings:
            print("  note:", w)
        t0 = time.time()
        assign, res = solve(P, cfg)
        if assign is None:
            print("\n" + "\n".join(diagnose(P, cfg)) + "\n")
            return 2
        bad = verify(P, cfg, assign)
        if bad:
            print("INTERNAL ERROR - solution breaks rules:", *bad, sep="\n  ")
            return 3
        gap = getattr(res, "mip_gap", None)
        note = (f"Solved in {time.time() - t0:.1f}s. "
                + ("Optimal." if res.status == 0 else
                   f"Stopped at the time limit; within {100 * gap:.1f}% of the best possible score." if gap is not None
                   else "Stopped at the time limit (best found)."))
        print(note, "All hard rules independently verified.")
        rows, breakdown = summarise(P, cfg, assign)
        print_summary(P, rows, breakdown)
        write_workbook(P, cfg, assign, rows, breakdown, cfg["input"]["output_file"], note)
        print(f"\nWrote {cfg['input']['output_file']}")
        return 0
    except InputError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
