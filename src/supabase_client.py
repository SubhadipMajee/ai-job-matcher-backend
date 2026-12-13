"""
supabase_client.py — Supabase persistence helpers for digest settings and sent jobs.
"""

import base64
import datetime
import json
import os
import re
from supabase import create_client, Client
from supabase.lib.client_options import SyncClientOptions
from dotenv import load_dotenv

load_dotenv()

_CORE_DIGEST_FIELDS = {
    "email",
    "job_query",
    "location",
    "min_score",
    "skills",
    "active",
}


def _is_service_role_key(key: str) -> bool:
    """Return True if key is a Supabase secret/service_role key that bypasses RLS."""
    if key.startswith("sb_secret_"):
        return True
    if key.count(".") == 2:
        try:
            segment = key.split(".")[1]
            padded = segment + "=" * (-len(segment) % 4)
            claims = json.loads(base64.urlsafe_b64decode(padded))
            return claims.get("role") == "service_role"
        except Exception:
            return False
    return False


def _client(access_token: str | None = None) -> Client:
    """
    Create a fresh Supabase client from environment variables.

    When SUPABASE_SERVICE_KEY is a publishable/anon key instead of a secret
    service_role key, forward the authenticated user's JWT so RLS policies
    evaluating auth.uid() succeed.
    """
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_KEY")
    if not url or not key:
        raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set")
    if access_token and not _is_service_role_key(key):
        options = SyncClientOptions(headers={"Authorization": f"Bearer {access_token}"})
        return create_client(url, key, options=options)
    return create_client(url, key)


def _extract_missing_column(exc: Exception) -> str | None:
    """Detect missing PostgREST/Postgres column names from Supabase APIError."""
    msg = str(exc)
    patterns = [
        r"Could not find the '([^']+)' column",
        r'column "([^"]+)" of relation',
        r"column [a-zA-Z0-9_]+\.([a-zA-Z0-9_]+) does not exist",
    ]
    for pattern in patterns:
        match = re.search(pattern, msg)
        if match:
            return match.group(1)
    return None


def _strip_unsupported_columns_and_retry(query_fn, payload: dict) -> tuple[dict, bool]:
    """Execute write query, stripping unmigrated optional columns if Supabase lacks them."""
    current = dict(payload)
    stripped_any = False
    for _ in range(len(payload)):
        try:
            data = query_fn(current)
            return data, stripped_any
        except Exception as exc:
            missing_col = _extract_missing_column(exc)
            if missing_col and missing_col in current and missing_col not in _CORE_DIGEST_FIELDS:
                del current[missing_col]
                stripped_any = True
                continue
            raise
    raise RuntimeError("Failed to save digest preferences after column fallback.")


def get_active_settings() -> list[dict]:
    """Return all rows from digest_settings where active = true."""
    response = _client().table("digest_settings").select("*").eq("active", True).execute()
    return response.data or []


def get_user_digest_settings(user_email: str, access_token: str | None = None) -> dict | None:
    """Fetch digest settings for a user email."""
    response = (
        _client(access_token)
        .table("digest_settings")
        .select("*")
        .eq("email", user_email)
        .maybe_single()
        .execute()
    )
    return response.data


def upsert_user_digest_settings(
    lookup_email: str,
    payload: dict,
    access_token: str | None = None,
) -> tuple[dict, bool]:
    """
    Create or update digest settings for the authenticated user.
    Returns (saved_row, schema_migration_needed).
    """
    client = _client(access_token)
    existing = (
        client.table("digest_settings")
        .select("*")
        .eq("email", lookup_email)
        .maybe_single()
        .execute()
    ).data

    if existing and existing.get("id"):
        sid = existing["id"]

        def _do_update(data_dict):
            res = client.table("digest_settings").update(data_dict).eq("id", sid).execute()
            return res.data[0] if res.data else {**existing, **data_dict}

        return _strip_unsupported_columns_and_retry(_do_update, payload)

    def _do_insert(data_dict):
        res = client.table("digest_settings").insert([data_dict]).execute()
        return res.data[0] if res.data else data_dict

    return _strip_unsupported_columns_and_retry(_do_insert, payload)


def delete_user_digest_settings(user_email: str, access_token: str | None = None) -> None:
    """Delete digest settings and sent history for the user."""
    client = _client(access_token)
    existing = (
        client.table("digest_settings")
        .select("id")
        .eq("email", user_email)
        .maybe_single()
        .execute()
    ).data
    if existing and existing.get("id"):
        sid = existing["id"]
        try:
            client.table("sent_jobs").delete().eq("settings_id", sid).execute()
        except Exception:
            pass
        client.table("digest_settings").delete().eq("id", sid).execute()


def verify_digest_by_token(token: str) -> dict | None:
    """Mark digest subscription verified using verification_token."""
    client = _client()
    try:
        res = (
            client.table("digest_settings")
            .select("*")
            .eq("verification_token", token)
            .maybe_single()
            .execute()
        )
    except Exception:
        return None
    row = res.data
    if not row:
        return None
    updated, _ = _strip_unsupported_columns_and_retry(
        lambda d: client.table("digest_settings").update(d).eq("id", row["id"]).execute().data[0],
        {"verified": True, "verification_token": None},
    )
    return updated


def unsubscribe_digest_by_token(token: str) -> dict | None:
    """Pause/unsubscribe digest using unsubscribe_token."""
    client = _client()
    try:
        res = (
            client.table("digest_settings")
            .select("*")
            .eq("unsubscribe_token", token)
            .maybe_single()
            .execute()
        )
    except Exception:
        return None
    row = res.data
    if not row:
        return None
    updated, _ = _strip_unsupported_columns_and_retry(
        lambda d: client.table("digest_settings").update(d).eq("id", row["id"]).execute().data[0],
        {"active": False},
    )
    return updated


def record_digest_sent(settings_id: str, match_count: int) -> None:
    """Record last_sent_at and last_sent_count when supported by schema."""
    client = _client()
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        _strip_unsupported_columns_and_retry(
            lambda d: client.table("digest_settings").update(d).eq("id", settings_id).execute().data,
            {"last_sent_at": now_iso, "last_sent_count": int(match_count)},
        )
    except Exception:
        pass


def get_sent_job_ids(settings_id: str) -> set[str]:
    """Return the set of job_ids already recorded in sent_jobs for this setting."""
    response = (
        _client()
        .table("sent_jobs")
        .select("job_id")
        .eq("settings_id", settings_id)
        .execute()
    )
    return {row["job_id"] for row in (response.data or [])}


def insert_sent_jobs(settings_id: str, job_ids: list[str]) -> None:
    """Record that these job_ids have been emailed for the given setting."""
    if not job_ids:
        return
    rows = [{"settings_id": settings_id, "job_id": jid} for jid in job_ids]
    _client().table("sent_jobs").upsert(rows, on_conflict="settings_id,job_id").execute()
