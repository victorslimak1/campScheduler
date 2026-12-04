"""A tiny client for Supabase's REST API (PostgREST), acting AS THE LOGGED-IN USER.

Every request carries the user's login token, so the database's row-level security decides what
that person may read or write. The app never needs the database password for teamer data.
"""
from __future__ import annotations

import requests

from teamer_scheduler import InputError


class AuthExpired(InputError):
    """The login token is no longer valid and could not be refreshed."""


def error_message(response, default="The request failed."):
    try:
        body = response.json()
    except ValueError:
        return default
    if isinstance(body, dict):
        return body.get("message") or body.get("msg") or body.get("error_description") or default
    return default


class SupabaseClient:
    def __init__(self, url, anon_key, access_token, refresh_token=None, http=requests):
        self.url = url.rstrip("/")
        self.anon_key = anon_key
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.http = http

    # ---- plumbing -------------------------------------------------------------------
    def _headers(self, extra=None):
        h = {"apikey": self.anon_key, "Authorization": f"Bearer {self.access_token}",
             "Accept": "application/json"}
        h.update(extra or {})
        return h

    def _refresh(self):
        if not self.refresh_token:
            return False
        try:
            r = self.http.post(f"{self.url}/auth/v1/token?grant_type=refresh_token",
                               headers={"apikey": self.anon_key, "Content-Type": "application/json"},
                               json={"refresh_token": self.refresh_token}, timeout=15)
        except requests.RequestException:
            return False
        if r.status_code != 200:
            return False
        body = r.json()
        self.access_token = body["access_token"]
        self.refresh_token = body.get("refresh_token", self.refresh_token)
        return True

    def _request(self, method, table, params=None, json=None, headers=None, _retry=True):
        try:
            r = self.http.request(method, f"{self.url}/rest/v1/{table}", params=params, json=json,
                                  headers=self._headers(headers), timeout=20)
        except requests.RequestException as e:
            raise InputError(f"Could not reach the database service: {e}")
        if r.status_code == 401:
            if _retry and self._refresh():
                return self._request(method, table, params, json, headers, _retry=False)
            raise AuthExpired("Your session has expired. Please sign in again.")
        if r.status_code >= 400:
            raise InputError(error_message(r))
        return r

    # ---- operations -----------------------------------------------------------------------
    def select(self, table, **filters):
        """GET rows. Filters use PostgREST syntax, e.g. select('camps', order='start_date.desc')."""
        return self._request("GET", table, params=filters).json()

    def upsert(self, table, rows, on_conflict):
        """Insert rows, or update them when the key already exists."""
        if not rows:
            return
        self._request("POST", table, params={"on_conflict": on_conflict}, json=rows,
                      headers={"Prefer": "resolution=merge-duplicates,return=minimal",
                               "Content-Type": "application/json"})

    def delete(self, table, **filters):
        self._request("DELETE", table, params=filters, headers={"Prefer": "return=minimal"})
