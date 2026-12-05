"""Who may do what on a camp. ONE table to change.

Levels:
  manager   OMs and admins: every camp.
  director  a person whose camp_role is 'director' on that camp, from the moment the OM adds them
            (draft camps included).
  (teamers use a separate, read-mostly screen and never reach these functions.)

The database enforces similar rules for anything that reads it with a user's own login (row-level
security, see camp_scheduler_schema.sql and director_permissions.sql). The web app talks to the database
with its own connection, so THESE checks are what protect the staff screens; every change function
calls require() first.
"""
from __future__ import annotations

from teamer_scheduler import InputError

MANAGER_ROLES = ("om", "admin")

ACTIONS = {
    "view": ("manager", "director"),
    "edit_schedule": ("manager", "director"),   # move people, change activities and blocks
    "generate": ("manager", "director"),
    "publish": ("manager", "director"),
    "export": ("manager", "director"),
    "upload_schedule": ("manager",),
    "edit_roster": ("manager",),
    "archive": ("manager",),
}

ACTION_TEXT = {
    "view": "see this camp", "edit_schedule": "edit this schedule", "generate": "generate assignments",
    "publish": "publish this camp", "export": "export this camp", "upload_schedule": "upload a schedule",
    "edit_roster": "change the roster", "archive": "archive this camp",
}


def is_manager(person):
    return person.get("org_role") in MANAGER_ROLES


def camp_level(db, person, camp_id):
    """'manager', 'director' or None for this person on this camp."""
    if is_manager(person):
        return "manager"
    rows = db.fetch("select camp_role from public.camp_members where camp_id = %s and person_id = %s",
                    (camp_id, person["id"]))
    return "director" if rows and rows[0]["camp_role"] == "director" else None


def require(db, person, camp_id, action):
    level = camp_level(db, person, camp_id)
    if level not in ACTIONS[action]:
        raise InputError(f"You do not have permission to {ACTION_TEXT[action]}.")
    return level


def require_manager(person, action="do this"):
    if not is_manager(person):
        raise InputError(f"Only OMs and admins can {action}.")


def visible_camps(db, person):
    """Camps shown in the staff screens: all of them for OMs/admins, the camps they direct for directors
    (draft camps included, so a director has access as soon as the OM adds them)."""
    if is_manager(person):
        return db.fetch("select id, name, start_date, end_date, status from public.camps "
                        "order by start_date desc, name")
    return db.fetch(
        """select c.id, c.name, c.start_date, c.end_date, c.status
           from public.camps c join public.camp_members m on m.camp_id = c.id
           where m.person_id = %s and m.camp_role = 'director'
           order by c.start_date desc, c.name""", (person["id"],))
