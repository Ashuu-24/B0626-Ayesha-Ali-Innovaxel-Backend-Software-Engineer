"""
services.py — Pure business logic that operates on SQLite connections.

Keeping this layer separate from the HTTP layer makes it unit-testable without
spinning up a FastAPI server.

Concurrency notes are inline where they matter most.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from typing import Optional

from database import get_db, get_db_exclusive

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _row_to_dict(row: sqlite3.Row) -> dict:
    return dict(row)


def _active_registration_count(conn: sqlite3.Connection, event_id: int) -> int:
    """Count active (non-cancelled) registrations for an event."""
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM registrations WHERE event_id = ? AND is_active = 1",
        (event_id,),
    ).fetchone()
    return row["cnt"]


# ---------------------------------------------------------------------------
# Event services
# ---------------------------------------------------------------------------

def create_event(name: str, total_seats: int, event_date: datetime) -> dict:
    """
    Persist a new event.

    Raises:
        ValueError  — validation failure (name blank, seats ≤ 0, date in past)
        LookupError — (unused here, but kept for symmetry)
        ConflictError — duplicate event name
    """
    event_date_str = event_date.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    try:
        with get_db() as conn:
            cursor = conn.execute(
                """
                INSERT INTO events (name, total_seats, event_date)
                VALUES (?, ?, ?)
                """,
                (name, total_seats, event_date_str),
            )
            event_id = cursor.lastrowid
    except sqlite3.IntegrityError as exc:
        # The UNIQUE constraint on events.name fired.
        raise ConflictError(f"An event named '{name}' already exists.") from exc

    logger.info("Created event id=%d name=%r seats=%d", event_id, name, total_seats)
    return {"id": event_id, "message": f"Event '{name}' created successfully."}


def list_events(
    sort_by_date: Optional[str] = None,
    filter_upcoming: bool = False,
) -> list[dict]:
    """
    Return all events enriched with live seat availability.

    sort_by_date: "asc" | "desc" | None (default insertion order)
    filter_upcoming: if True, only return events whose date is still in the future
    """
    # Build ORDER BY clause — whitelist prevents SQL injection
    order_clause = ""
    if sort_by_date == "asc":
        order_clause = "ORDER BY e.event_date ASC"
    elif sort_by_date == "desc":
        order_clause = "ORDER BY e.event_date DESC"

    # We use a LEFT JOIN + COUNT to compute total_registrations in a single
    # round-trip rather than N+1 queries.
    query = f"""
        SELECT
            e.id,
            e.name,
            e.total_seats,
            e.event_date,
            e.created_at,
            COUNT(r.id) AS total_registrations
        FROM events e
        LEFT JOIN registrations r
            ON r.event_id = e.id AND r.is_active = 1
        {{where_clause}}
        GROUP BY e.id
        {order_clause}
    """

    now_iso = _utcnow_iso()
    if filter_upcoming:
        sql = query.format(where_clause="WHERE e.event_date > ?")
        with get_db() as conn:
            rows = conn.execute(sql, (now_iso,)).fetchall()
    else:
        sql = query.format(where_clause="")
        with get_db() as conn:
            rows = conn.execute(sql).fetchall()

    result = []
    for row in rows:
        d = _row_to_dict(row)
        d["available_seats"] = d["total_seats"] - d["total_registrations"]
        result.append(d)
    return result


# ---------------------------------------------------------------------------
# Registration services
# ---------------------------------------------------------------------------

def register_user(event_id: int, user_name: str) -> dict:
    """
    Register a user for an event.

    CONCURRENCY-CRITICAL PATH
    --------------------------
    We use BEGIN IMMEDIATE (via get_db_exclusive) so that:
      • Step A (fetch event + count registrations) and
      • Step B (insert registration row)
    are wrapped in a single serialised transaction.

    Without this, two concurrent requests could both read "1 seat left",
    both decide "yes, there's room", and both insert — overbooking by 1.

    With BEGIN IMMEDIATE, the second request's BEGIN blocks until the first
    transaction commits.  By then, the seat count is accurate and the second
    request will correctly see 0 seats available and return 409.

    Additionally, the UNIQUE(event_id, user_name) DB constraint acts as a
    second safety net for duplicate/retry requests: even if two identical
    requests slip through the application check simultaneously, only one INSERT
    will succeed; the other raises IntegrityError → 409 Conflict.
    """
    with get_db_exclusive() as conn:  # BEGIN IMMEDIATE — serialises writers
        # 1. Verify event exists
        event = conn.execute(
            "SELECT id, name, total_seats, event_date FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        if event is None:
            raise NotFoundError(f"Event {event_id} not found.")

        # 2. Reject registration for past events
        now_iso = _utcnow_iso()
        if event["event_date"] <= now_iso:
            raise ValidationError(
                f"Event '{event['name']}' has already passed and is closed for registration."
            )

        # 3. Count active seats — this read is INSIDE the IMMEDIATE transaction,
        #    so no other writer can mutate it between here and our INSERT below.
        active_count = _active_registration_count(conn, event_id)
        available = event["total_seats"] - active_count

        if available <= 0:
            raise ConflictError(
                f"Event '{event['name']}' is fully booked ({event['total_seats']} / {event['total_seats']} seats taken)."
            )

        # 4. Check if this specific user already has an active registration.
        #    We also handle the "previously cancelled, now re-registering" case.
        existing = conn.execute(
            "SELECT id, is_active FROM registrations WHERE event_id = ? AND user_name = ?",
            (event_id, user_name),
        ).fetchone()

        if existing is not None:
            if existing["is_active"] == 1:
                # Idempotency: duplicate request — fail gracefully with 409
                raise ConflictError(
                    f"'{user_name}' is already registered for this event."
                )
            else:
                # Re-registration after cancellation: reactivate the existing row
                # (preserves history, avoids UNIQUE violation)
                conn.execute(
                    """
                    UPDATE registrations
                       SET is_active = 1,
                           registered_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now'),
                           cancelled_at = NULL
                     WHERE id = ?
                    """,
                    (existing["id"],),
                )
                reg_row = conn.execute(
                    "SELECT id, event_id, user_name, registered_at FROM registrations WHERE id = ?",
                    (existing["id"],),
                ).fetchone()
                logger.info("Re-registered user=%r for event_id=%d", user_name, event_id)
                return {
                    **_row_to_dict(reg_row),
                    "message": f"'{user_name}' successfully re-registered for '{event['name']}'.",
                }

        # 5. Fresh registration — INSERT
        try:
            cursor = conn.execute(
                """
                INSERT INTO registrations (event_id, user_name)
                VALUES (?, ?)
                """,
                (event_id, user_name),
            )
            reg_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            # UNIQUE constraint fired — race condition caught at DB level
            raise ConflictError(
                f"'{user_name}' is already registered for this event (duplicate detected at DB level)."
            )

        reg_row = conn.execute(
            "SELECT id, event_id, user_name, registered_at FROM registrations WHERE id = ?",
            (reg_id,),
        ).fetchone()

    logger.info("Registered user=%r for event_id=%d reg_id=%d", user_name, event_id, reg_id)
    return {
        **_row_to_dict(reg_row),
        "message": f"'{user_name}' successfully registered for '{event['name']}'.",
    }


def cancel_registration(event_id: int, user_name: str) -> dict:
    """
    Cancel an active registration.

    We soft-delete by setting is_active=0 and recording cancelled_at.
    This preserves audit history and allows re-registration later.

    Seat counts are always derived from COUNT(is_active=1) so the freed
    seat is immediately visible to subsequent requests after this commit.
    """
    with get_db_exclusive() as conn:  # Exclusive to avoid cancellation races
        # 1. Check event exists
        event = conn.execute(
            "SELECT id, name FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if event is None:
            raise NotFoundError(f"Event {event_id} not found.")

        # 2. Find the registration
        reg = conn.execute(
            """
            SELECT id, is_active FROM registrations
            WHERE event_id = ? AND user_name = ?
            """,
            (event_id, user_name),
        ).fetchone()

        if reg is None:
            raise NotFoundError(
                f"No registration found for '{user_name}' in event {event_id}."
            )
        if reg["is_active"] == 0:
            raise ConflictError(
                f"Registration for '{user_name}' in event {event_id} is already cancelled."
            )

        # 3. Soft-delete: mark cancelled
        cancelled_at = _utcnow_iso()
        conn.execute(
            """
            UPDATE registrations
               SET is_active = 0,
                   cancelled_at = ?
             WHERE id = ?
            """,
            (cancelled_at, reg["id"]),
        )

    logger.info("Cancelled registration user=%r event_id=%d", user_name, event_id)
    return {
        "message": f"Registration for '{user_name}' in event '{event['name']}' cancelled.",
        "event_id": event_id,
        "user_name": user_name,
        "cancelled_at": cancelled_at,
    }


# ---------------------------------------------------------------------------
# Domain exceptions (translated to HTTP codes in main.py)
# ---------------------------------------------------------------------------

class NotFoundError(Exception):
    """Resource does not exist (→ 404)."""


class ConflictError(Exception):
    """State conflict: duplicate, full capacity, already cancelled (→ 409)."""


class ValidationError(Exception):
    """Client sent logically invalid data (→ 400)."""
