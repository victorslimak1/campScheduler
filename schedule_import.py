"""Saving a parsed schedule into a camp. Used by import_excel.py and by the web app."""
from __future__ import annotations

import os
import tempfile
from datetime import time, timedelta

from teamer_scheduler import InputError, norm, parse_schedule

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def to_time(m):
    return time(m // 60, m % 60)


def day_dates(days, start):
    """Map each day label of a schedule ('Monday', 'Day 1', ...) to a date, beginning at `start`."""
    out = {}
    for i, label in enumerate(days):
        if norm(label) in WEEKDAYS:
            out[label] = start + timedelta(days=(WEEKDAYS.index(norm(label)) - start.weekday()) % 7)
        else:
            out[label] = start + timedelta(days=i)
    return out


def parse_schedule_bytes(data: bytes, cfg):
    """Parse an uploaded schedule workbook. Returns (title, days, blocks, jobs, warnings)."""
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as f:
        f.write(data)
        path = f.name
    try:
        warnings = []
        try:
            title, days, blocks, jobs = parse_schedule(path, cfg, warnings)
        except InputError:
            raise
        except Exception as e:  # not an Excel file, corrupt file, ...
            raise InputError(f"Could not read the file as an Excel schedule ({type(e).__name__}: {e}).")
        return title, days, blocks, jobs, warnings
    finally:
        os.unlink(path)


class Catalogue:
    """Qualifications, activity types and survey items already in the database."""

    def __init__(self, db, create_missing_quals=False):
        self.db = db
        self.create_missing_quals = create_missing_quals
        self.quals = {r["code"].lower(): r["id"] for r in db.fetch("select id, code from public.qualifications")}
        self.types = {r["name"].lower(): r["id"] for r in db.fetch("select id, name from public.activity_types")}
        self.items = {r["name"]: r["id"] for r in db.fetch("select id, name from public.survey_items")}

    def qual_id(self, code):
        key = code.lower()
        if key not in self.quals:
            if not self.create_missing_quals:
                raise InputError(f"The schedule asks for the qualification '{code}', which does not exist. "
                                 f"Known qualifications: {', '.join(sorted(self.quals)) or 'none'}.")
            self.db.execute("insert into public.qualifications (code) values (%s)", (code,))
            self.quals[key] = self.db.fetch("select id from public.qualifications where code = %s", (code,))[0]["id"]
        return self.quals[key]

    def type_id(self, name, survey_item=None):
        key = name.lower()
        if key not in self.types:
            row = self.db.fetch(
                "insert into public.activity_types (name, survey_item_id) values (%s, %s) returning id",
                (name, self.items.get(survey_item) if survey_item else None))
            self.types[key] = row[0]["id"]
        return self.types[key]

    def survey_item_for(self, cfg, activity):
        """Survey item rating this activity: config mapping first, then an exact name match."""
        explicit = {norm(k): v for k, v in cfg.get("preferences", {}).get("activity_to_survey_column", {}).items()}
        k = norm(activity)
        if k in explicit:
            return explicit[k] or None
        return next((n for n in self.items if norm(n) == k), None)


def insert_schedule(db, camp_id, blocks, jobs, dates, type_id_for, qual_id_for):
    """Insert blocks, activities and their requirements into a camp. Returns (n_blocks, n_activities)."""
    block_ids = {}
    for i, b in enumerate(blocks):
        block_ids[b.id] = db.fetch(
            """insert into public.camp_blocks (camp_id, day, name, start_time, end_time, end_assumed, sort_order)
               values (%s, %s, %s, %s, %s, %s, %s) returning id""",
            (camp_id, dates[b.day], b.name, to_time(b.start), to_time(b.end), b.end_assumed, i))[0]["id"]
    for j in jobs:
        act_id = db.fetch(
            """insert into public.camp_activities (block_id, camp_id, activity_type_id, name, teamers_needed)
               values (%s, %s, %s, %s, %s) returning id""",
            (block_ids[blocks[j.block].id], camp_id, type_id_for(j.activity), j.activity, j.n))[0]["id"]
        for group_no, opts in enumerate(j.alts, 1):
            for code in opts:
                db.execute("""insert into public.camp_activity_requirements
                                (camp_activity_id, camp_id, qualification_id, group_no)
                              values (%s, %s, %s, %s) on conflict do nothing""",
                           (act_id, camp_id, qual_id_for(code), group_no))
    return len(blocks), len(jobs)
