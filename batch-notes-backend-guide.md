# Batch notes: backend implementation guide

Source: `batches-backend-contract.md` §7 on `feature/batches-page`. Commit `ee64c46` added the notes UI and `c4d3c94` added the contract. The frontend is already built and mocked (`services/batches.ts`, `services/mockBatches.ts`). Only the backend is missing. The code below was run against PostgreSQL 16 with FastAPI 0.165, Pydantic 2.13 and SQLAlchemy 2.1, and all 18 checks passed (§7).

## At a glance

| Area | Change |
|---|---|
| New table | `batch_notes` (FK to `batches`, `ON DELETE CASCADE`) |
| New endpoints | `GET`, `POST`, `PATCH`, `DELETE` under `/batches/{batch_id}/notes` |
| `GET /batches/{id}` | Add `note_count: int` |
| `DELETE /batches/{id}` | No code change if the FK cascades |
| Error handlers | Must return `{code, message}` (skip if already added for batches) |
| Unchanged | `GET /batches` list, polling, `has_active`, WebSocket, pipeline engine |

## 1. What the frontend does

- The Notes section is collapsed by default. Its header reads "Notes (N)" from `BatchDetail.note_count`, so the notes themselves aren't fetched yet.
- When the section is expanded, the frontend calls `GET …/notes` once. Notes are **not polled**. The frontend fetches them again after each add, edit or delete.
- Notes are listed oldest first. Each one shows the author, the relative `created_at`, and "· edited" when `updated_at` is not null. Line breaks are preserved.
- Adding a note takes a "Your name" field and a body. The frontend trims both before sending.
- Only the body can be edited.
- Today anyone can edit or delete any note, because there are no users yet.

## 2. Table: `002_batch_notes.sql`

```sql
CREATE TABLE IF NOT EXISTS batch_notes (
    id          TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
    batch_id    TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    author      TEXT NOT NULL CHECK (length(btrim(author)) BETWEEN 1 AND 100),
    body        TEXT NOT NULL CHECK (length(btrim(body))   BETWEEN 1 AND 5000),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NULL          -- null until the first edit
);

CREATE INDEX IF NOT EXISTS batch_notes_batch_created
    ON batch_notes (batch_id, created_at);
```

## 3. Endpoints

| Method & path | Body | Success | Errors |
|---|---|---|---|
| `GET /batches/{batch_id}/notes` | none | `200` `BatchNote[]` (plain array, oldest first, `[]` if none) | `404` batch |
| `POST /batches/{batch_id}/notes` | `{"author", "body"}` | `201` created `BatchNote` | `404` batch, `422` empty or too long |
| `PATCH /batches/{batch_id}/notes/{note_id}` | `{"body"}` | `200` updated `BatchNote`, `updated_at = now()` | `404` note (or note on another batch), `422` |
| `DELETE /batches/{batch_id}/notes/{note_id}` | none | `204` empty | `404` |

The `BatchNote` shape:

```json
{
  "id": "3f2c…",
  "batch_id": "batch-0417",
  "author": "alice",
  "body": "edge-03 and edge-09 are from the old sensor firmware.",
  "created_at": "2026-11-10T07:40:00Z",
  "updated_at": null
}
```

Limits: `author` is 1–100 characters and `body` is 1–5000, both counted after trimming.

## 4. Router: `batch_notes.py`

```python
from datetime import datetime
from typing import Annotated, Iterator

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, StringConstraints
from sqlalchemy import text
from sqlalchemy.engine import Connection

from db import engine  # your existing SQLAlchemy engine

# Strip BEFORE checking length, so "   " is rejected with 422
Author = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Body = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


class BatchNote(BaseModel):
    id: str
    batch_id: str
    author: str
    body: str
    created_at: datetime
    updated_at: datetime | None


class NewBatchNote(BaseModel):
    author: Author
    body: Body


class UpdateBatchNote(BaseModel):
    body: Body


def get_conn() -> Iterator[Connection]:
    with engine.begin() as conn:  # one transaction per request
        yield conn


Conn = Annotated[Connection, Depends(get_conn)]
COLS = "id, batch_id, author, body, created_at, updated_at"

notes = APIRouter(prefix="/batches/{batch_id}/notes", tags=["batch-notes"])


def _batch_or_404(conn: Connection, batch_id: str) -> None:
    found = conn.execute(
        text("SELECT 1 FROM batches WHERE batch_id = :b"), {"b": batch_id}
    ).first()
    if not found:
        raise HTTPException(404, f"Batch {batch_id} not found")


@notes.get("", response_model=list[BatchNote])
def list_notes(batch_id: str, conn: Conn):
    _batch_or_404(conn, batch_id)
    rows = conn.execute(
        text(f"SELECT {COLS} FROM batch_notes WHERE batch_id = :b ORDER BY created_at, id"),
        {"b": batch_id},
    ).mappings().all()
    return rows  # plain array, oldest first, [] if none


@notes.post("", response_model=BatchNote, status_code=201)
def add_note(batch_id: str, payload: NewBatchNote, conn: Conn):
    # Inserts only if the batch exists: 0 rows back -> 404
    row = conn.execute(
        text(f"""
            INSERT INTO batch_notes (batch_id, author, body)
            SELECT batch_id, :author, :body FROM batches WHERE batch_id = :b
            RETURNING {COLS}
        """),
        {"b": batch_id, "author": payload.author, "body": payload.body},
    ).mappings().first()
    if row is None:
        raise HTTPException(404, f"Batch {batch_id} not found")
    return row


@notes.patch("/{note_id}", response_model=BatchNote)
def edit_note(batch_id: str, note_id: str, payload: UpdateBatchNote, conn: Conn):
    row = conn.execute(
        text(f"""
            UPDATE batch_notes SET body = :body, updated_at = now()
            WHERE batch_id = :b AND id = :n
            RETURNING {COLS}
        """),
        {"b": batch_id, "n": note_id, "body": payload.body},
    ).mappings().first()
    if row is None:  # unknown note, or note belongs to another batch
        raise HTTPException(404, "Note not found")
    return row


@notes.delete("/{note_id}", status_code=204)
def delete_note(batch_id: str, note_id: str, conn: Conn):
    result = conn.execute(
        text("DELETE FROM batch_notes WHERE batch_id = :b AND id = :n"),
        {"b": batch_id, "n": note_id},
    )
    if result.rowcount == 0:
        raise HTTPException(404, "Note not found")
    return Response(status_code=204)
```

Mount it with `app.include_router(notes)`.

## 5. Changes to existing code

1. **`GET /batches/{id}`: add `note_count`.** In the detail query (the `json_build_object` query), add:
   ```sql
   'note_count', (SELECT count(*) FROM batch_notes n WHERE n.batch_id = b.batch_id)
   ```
   Add `note_count: int` to the `BatchDetail` model. It's **not** needed on `GET /batches` (`BatchSummary`).
2. **`DELETE /batches/{id}`:** the FK's `ON DELETE CASCADE` removes the notes, so no code change is needed. Delete notes explicitly only if you skip the FK.
3. **Error handlers** (contract §1.6): FastAPI's default `{"detail": …}` makes the toast say "Request failed with status 404". Register the `HTTPException` and `RequestValidationError` handlers so errors return `{"code": "SERVER_ERROR", "status": …, "message": …}`.
4. **Timestamps:** set `TimeZone=UTC` on every connection, for example `connect_args={"options": "-c TimeZone=UTC"}`. Then `created_at` serializes with its timezone (`…Z`).

## 6. Gotchas

- **`POST` and `PATCH` must return a JSON body.** A `204` or an empty `200` is shown to the user as "Unable to connect to the server". `DELETE` should return `204`.
- **Strip before validating.** The contract's sketch uses `Field(min_length=1)`, which accepts `"   "`. The `StringConstraints(strip_whitespace=True, …)` above rejects it with `422`. The frontend trims its input, but other API clients may not.
- **Scope note lookups by both `batch_id` and `id`.** Otherwise `PATCH /batches/A/notes/<note of B>` would succeed.
- **The list is a bare array**, not `{"notes": [...]}`.
- **No `lock_batch()` is needed.** Notes don't touch pipeline state, so plain CRUD is enough.
- Ordering is `created_at, id`. The `id` breaks ties between notes created at the same moment.

## 7. Test checklist (all pass)

- `GET` on a batch with no notes returns `[]`. `GET` on an unknown batch returns `404` with a readable `message`.
- `POST` returns `201`. Author and body are trimmed, line breaks are kept, and `updated_at` is `null`.
- `created_at` includes the UTC timezone, and `id` is a string.
- Notes are listed oldest first.
- A whitespace-only author, an empty body, or a body over 5000 characters returns `422` with `code: "SERVER_ERROR"`.
- `POST` to an unknown batch returns `404`.
- `note_count` on `GET /batches/{id}` matches the number of notes.
- `PATCH` returns `200`, sets `updated_at`, and leaves `created_at` unchanged.
- `PATCH` with a blank body returns `422`.
- `PATCH` or `DELETE` through the wrong batch returns `404`.
- `DELETE` returns `204` with an empty body. Deleting the same note again returns `404`.
- Deleting the batch also deletes its notes.

## 8. Later, once there are users (contract §11)

- Take `author` from the session and ignore the one in the body. Keep accepting the field, because the frontend will still send it.
- Allow edit and delete only for the note's author or an admin. Otherwise return `403` with a readable `message`.
- Optionally add an `author_id` column next to `author`.
