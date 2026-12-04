"""What a teamer sees and does: their camps, the schedule, and the survey.

All data comes through SupabaseClient (the user's own login), so row-level security applies:
a teamer only ever receives camps they are in, once published, and only their own survey answers.
Pure functions here are unit-tested without any network.
"""
from __future__ import annotations

from teamer_scheduler import InputError

MIN_RATING, MAX_RATING = 0, 5


def _minutes(t):
    """'07:45:00' -> minutes since midnight."""
    h, m = str(t).split(":")[:2]
    return int(h) * 60 + int(m)


def _hhmm(t):
    return str(t)[:5]


# ---- camps and schedule -------------------------------------------------------------------
def list_my_camps(client):
    """Camps this teamer may see (the database only returns published/archived camps they are in)."""
    return client.select("camps", select="id,name,start_date,end_date,status", order="start_date.desc")


def load_camp_schedule(client, camp_id):
    return client.select("camp_schedule", camp_id=f"eq.{camp_id}",
                         order="day.asc,start_time.asc,end_time.asc,sort_order.asc,activity_name.asc")


def _blocks(rows):
    blocks = {}
    for r in rows:
        b = blocks.setdefault(r["block_id"], {
            "id": r["block_id"], "day": r["day"], "start": _minutes(r["start_time"]), "end": _minutes(r["end_time"]),
            "start_text": _hhmm(r["start_time"]), "end_text": _hhmm(r["end_time"]),
            "name": r["block_name"], "order": r.get("sort_order") or 0, "activities": {}})
        if r.get("camp_activity_id"):
            a = b["activities"].setdefault(r["camp_activity_id"], {
                "name": r["activity_name"], "needed": r.get("teamers_needed"), "people": []})
            if r.get("person_id"):
                a["people"].append((r.get("surname") or "", r.get("first_name") or "", r["person_id"]))
    return sorted(blocks.values(), key=lambda b: (b["day"], b["start"], b["end"], b["order"]))


def my_timeline(rows, person_id):
    """The teamer's own day plan: [{day, items:[{time, block, what, kind}]}].

    kind: 'mine' (assigned), 'free', 'all' (meals etc., no teamers needed) or
    'covered' (inside a longer block they are already in, e.g. XXL 1 during Profiles)."""
    blocks = _blocks(rows)
    mine = {}
    for b in blocks:
        for a in b["activities"].values():
            if any(p[2] == person_id for p in a["people"]):
                mine[b["id"]] = a["name"]
    days = {}
    for b in blocks:
        if not b["activities"]:
            what, kind = "All camp", "all"
        elif b["id"] in mine:
            what, kind = mine[b["id"]], "mine"
        else:
            cover = next((o for o in blocks if o["id"] in mine and o["id"] != b["id"] and o["day"] == b["day"]
                          and o["start"] <= b["start"] and o["end"] >= b["end"]), None)
            if cover:
                what, kind = f"({mine[cover['id']]} - {cover['name']})", "covered"
            else:
                what, kind = "Free / break", "free"
        days.setdefault(b["day"], []).append(
            {"time": f"{b['start_text']}-{b['end_text']}", "block": b["name"], "what": what, "kind": kind})
    return [{"day": d, "items": items} for d, items in sorted(days.items())]


def camp_overview(rows):
    """The general schedule: [{day, rows:[{time, block, activity, needed, teamers}]}]."""
    days = {}
    for b in _blocks(rows):
        out = days.setdefault(b["day"], [])
        time = f"{b['start_text']}-{b['end_text']}"
        if not b["activities"]:
            out.append({"time": time, "block": b["name"], "activity": "", "needed": None, "teamers": "All camp"})
            continue
        for a in sorted(b["activities"].values(), key=lambda a: a["name"].lower()):
            people = ", ".join(f"{first} {sur}".strip() for sur, first, _ in sorted(a["people"]))
            out.append({"time": time, "block": b["name"], "activity": a["name"],
                        "needed": a["needed"], "teamers": people})
    return [{"day": d, "rows": r} for d, r in sorted(days.items())]


# ---- survey ------------------------------------------------------------------------------------
def load_survey(client, person_id):
    """Returns (items, answers): items = [{id, name}], answers = {item id: {rating, updated_at}}."""
    items = client.select("survey_items", select="id,name", order="name.asc")
    rows = client.select("ratings", select="survey_item_id,rating,updated_at", person_id=f"eq.{person_id}")
    return items, {r["survey_item_id"]: {"rating": r["rating"], "updated_at": r["updated_at"]} for r in rows}


def save_survey(client, person_id, items, selections, answers):
    """Store the teamer's choices. selections = {item id: rating 0..5, or None for 'no answer'}.

    Only changes are sent: new or changed ratings are upserted, cleared ones are deleted.
    Returns (saved, cleared)."""
    valid = {i["id"] for i in items}
    to_save, to_clear = [], []
    for item_id, rating in selections.items():
        if item_id not in valid:
            raise InputError("The survey has changed. Please reload the page.")
        before = answers.get(item_id, {}).get("rating")
        if rating is None:
            if before is not None:
                to_clear.append(item_id)
            continue
        if not isinstance(rating, int) or not MIN_RATING <= rating <= MAX_RATING:
            raise InputError(f"Ratings must be whole numbers from {MIN_RATING} to {MAX_RATING}.")
        if rating != before:
            to_save.append({"person_id": person_id, "survey_item_id": item_id, "rating": rating})
    client.upsert("ratings", to_save, on_conflict="person_id,survey_item_id")
    for item_id in to_clear:
        client.delete("ratings", person_id=f"eq.{person_id}", survey_item_id=f"eq.{item_id}")
    return len(to_save), len(to_clear)
