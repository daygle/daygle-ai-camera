from __future__ import annotations

from typing import Any

from app.auth import utc_now


# Where an enrolled face came from, read off ``person_faces.source_snapshot``:
# a photo uploaded on the People card (no source), a capture assigned from
# Review (``unknown-face:<id>``), or an embedding auto-enrichment learned from
# a confident live match (``auto-enrich:cam=...,track=...``).
_SOURCE_PREFIXES = {'review': 'unknown-face:', 'auto': 'auto-enrich:'}


def person_face_source(source_snapshot: Any) -> str:
    text = str(source_snapshot or '')
    for source, prefix in _SOURCE_PREFIXES.items():
        if text.startswith(prefix):
            return source
    return 'enrolled'


# A face's thumbnail; for one assigned from Review before the picture was
# copied across, fall back to that capture's own thumbnail while it is kept.
_FACE_THUMBNAIL_SQL = (
    "COALESCE(f.thumbnail, CASE WHEN f.source_snapshot LIKE 'unknown-face:%' THEN "
    "(SELECT u.thumbnail FROM unknown_faces u "
    "WHERE u.id = CAST(substr(f.source_snapshot, 14) AS INTEGER)) END)"
)

class PersonsMixin:
    """Face-recognition enrolment store (Stage 2).

    ``persons`` are named individuals; ``person_faces`` holds one or more face
    embeddings per person. An embedding row records the ``model`` id and vector
    ``dim`` it was produced with -- vectors from different embedding models are
    not comparable, so the matcher loads and compares only the rows for the
    active model (see :meth:`load_face_embeddings`).

    SQLite's ``foreign_keys`` PRAGMA is off on these connections (matching the
    rest of the schema), so ``person_faces`` rows are removed explicitly in
    :meth:`delete_person` rather than relying on the declared ON DELETE CASCADE.
    """

    def add_person(self, name: str, *, notes: str | None = None, created_at: str | None = None) -> int:
        timestamp = created_at or utc_now()
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                "INSERT INTO persons (name, notes, created_at, updated_at) VALUES (?, ?, ?, ?)",
                (name, notes, timestamp, timestamp),
            )
            return int(cursor.lastrowid)

    def get_person(self, person_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                """
                SELECT p.*, COUNT(f.id) AS face_count
                FROM persons p
                LEFT JOIN person_faces f ON f.person_id = p.id
                WHERE p.id = ?
                GROUP BY p.id
                """,
                (person_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_persons(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT p.*, COUNT(f.id) AS face_count
                FROM persons p
                LEFT JOIN person_faces f ON f.person_id = p.id
                GROUP BY p.id
                ORDER BY p.name COLLATE NOCASE ASC
                """
            ).fetchall()
            return [dict(row) for row in rows]

    def update_person(
        self,
        person_id: int,
        *,
        name: str | None = None,
        notes: str | None = None,
        updated_at: str | None = None,
    ) -> bool:
        """Update a person's name and/or notes. Returns True if a row changed.

        ``notes`` is only written when the caller passes the keyword (``None``
        means "leave unchanged"), so a rename never wipes existing notes.
        """
        fields: list[str] = []
        params: list[Any] = []
        if name is not None:
            fields.append("name = ?")
            params.append(name)
        if notes is not None:
            fields.append("notes = ?")
            params.append(notes)
        if not fields:
            return False
        fields.append("updated_at = ?")
        params.append(updated_at or utc_now())
        params.append(person_id)
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(f"UPDATE persons SET {', '.join(fields)} WHERE id = ?", params)
            return cursor.rowcount > 0

    def delete_person(self, person_id: int) -> bool:
        """Delete a person and all of their enrolled face embeddings.

        Reviewed unknown-face captures that were assigned to this person hold
        the same biometric data (embedding + face thumbnail); they go too, or
        deleting a person would leave their face data behind indefinitely
        under the default keep-forever retention.
        """
        with self.write_slot(), self.connect() as db:
            db.execute("DELETE FROM person_faces WHERE person_id = ?", (person_id,))
            db.execute("DELETE FROM unknown_faces WHERE assigned_person_id = ?", (person_id,))
            cursor = db.execute("DELETE FROM persons WHERE id = ?", (person_id,))
            return cursor.rowcount > 0

    def add_person_face(
        self,
        person_id: int,
        *,
        embedding: bytes,
        dim: int,
        model: str,
        source_snapshot: str | None = None,
        thumbnail: bytes | None = None,
        created_at: str | None = None,
    ) -> int:
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                """
                INSERT INTO person_faces (person_id, embedding, dim, model, source_snapshot, thumbnail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (person_id, embedding, int(dim), model, source_snapshot, thumbnail, created_at or utc_now()),
            )
            return int(cursor.lastrowid)

    def list_person_faces(self, person_id: int) -> list[dict[str, Any]]:
        """List a person's enrolled faces WITHOUT the raw embedding/thumbnail blobs.

        The vector bytes are only needed by the matcher (loaded in bulk via
        :meth:`load_face_embeddings`); the thumbnail is served on demand by
        :meth:`get_person_face_thumbnail`. Listing either for the UI would ship
        kilobytes of binary per row for no benefit, so the list only reports
        ``has_thumbnail`` and the UI fetches the image via its own endpoint.
        """
        with self.connect() as db:
            rows = db.execute(
                f"""
                SELECT f.id, f.person_id, f.dim, f.model, f.source_snapshot, f.created_at,
                       ({_FACE_THUMBNAIL_SQL} IS NOT NULL) AS has_thumbnail
                FROM person_faces f
                WHERE f.person_id = ?
                ORDER BY f.created_at ASC
                """,
                (person_id,),
            ).fetchall()
            faces: list[dict[str, Any]] = []
            for row in rows:
                face = dict(row)
                # SQLite returns 0/1 for the boolean expression; expose a real bool.
                face['has_thumbnail'] = bool(face.get('has_thumbnail'))
                face['source'] = person_face_source(face.get('source_snapshot'))
                faces.append(face)
            return faces

    def get_person_face_thumbnail(self, face_id: int) -> bytes | None:
        """Return the stored JPEG thumbnail bytes for a face, or ``None``.

        ``None`` covers both "no such face" and "face enrolled before thumbnails
        were captured" -- the caller (the API) turns either into a 404.
        """
        with self.connect() as db:
            row = db.execute(
                f"SELECT {_FACE_THUMBNAIL_SQL} AS thumbnail FROM person_faces f WHERE f.id = ?",
                (face_id,),
            ).fetchone()
        if row is None:
            return None
        blob = row['thumbnail']
        return bytes(blob) if blob is not None else None

    def delete_person_faces_by_source(self, person_id: int, source: str) -> int:
        """Delete one person's faces that came from ``source`` (see
        :func:`person_face_source`); returns how many were removed."""
        prefix = _SOURCE_PREFIXES.get(source)
        if prefix is None:
            raise ValueError(f'Unknown face source: {source!r}')
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                # substr, not LIKE: the prefixes are fixed strings, and LIKE
                # would treat any future ``_`` / ``%`` in one as a wildcard.
                "DELETE FROM person_faces WHERE person_id = ? AND substr(source_snapshot, 1, ?) = ?",
                (int(person_id), len(prefix), prefix),
            )
            return int(cursor.rowcount or 0)

    def delete_person_face(self, face_id: int) -> bool:
        with self.write_slot(), self.connect() as db:
            cursor = db.execute("DELETE FROM person_faces WHERE id = ?", (face_id,))
            return cursor.rowcount > 0

    def load_face_embeddings(self, model: str) -> list[dict[str, Any]]:
        """Return every enrolled face embedding for ``model``, with its owner.

        This is the matcher's input: one row per enrolled face carrying the
        owning ``person_id`` / ``name`` and the raw ``embedding`` bytes + ``dim``
        so the caller can rebuild the vector matrix. Filtered to a single model
        so vectors from a different embedder are never compared.
        """
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT f.id AS face_id, f.person_id, p.name AS person_name,
                       f.embedding, f.dim
                FROM person_faces f
                JOIN persons p ON p.id = f.person_id
                WHERE f.model = ?
                ORDER BY f.person_id ASC, f.id ASC
                """,
                (model,),
            ).fetchall()
            return [dict(row) for row in rows]

    def purge_face_identities(self, *, older_than: str) -> int:
        """Strip recognised-identity data from events older than ``older_than``.

        Enforces the face-recognition retention policy: the ``face_identities``
        block written onto an event's metadata (recognised people + unknown
        count) is removed once the event ages past the retention window, while
        the event itself and its detections are kept. Returns the number of
        events anonymised.

        One statement instead of a read-parse-write loop: a large library can
        hold many thousands of aged events, and the previous per-row UPDATE ran
        once per matching row inside a single write transaction. ``json_type``
        keeps the same two guards as before - a malformed metadata blob is left
        alone (``json_remove`` would raise on it) and only rows that actually
        carry a top-level ``face_identities`` key are rewritten.
        """
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                "UPDATE events SET metadata = json_remove(metadata, '$.face_identities') "
                "WHERE created_at < ? "
                "AND json_valid(metadata) "
                "AND json_type(metadata, '$.face_identities') IS NOT NULL",
                (older_than,),
            )
            return int(cursor.rowcount or 0)

    def count_person_faces(self, *, model: str | None = None) -> int:
        with self.connect() as db:
            if model is None:
                row = db.execute("SELECT COUNT(*) AS count FROM person_faces").fetchone()
            else:
                row = db.execute("SELECT COUNT(*) AS count FROM person_faces WHERE model = ?", (model,)).fetchone()
            return int(row['count'])

    def stored_face_embeddings_for_refresh(self, model: str) -> list[dict[str, Any]]:
        """Every stored face embedding for ``model`` with the picture it can be
        re-embedded from: enrolled faces (``table='person_faces'``, with
        ``source``) and Review captures (``table='unknown_faces'``)."""
        with self.connect() as db:
            faces = db.execute(
                f"""
                SELECT 'person_faces' AS tbl, f.id, f.source_snapshot, {_FACE_THUMBNAIL_SQL} AS thumbnail
                FROM person_faces f WHERE f.model = ?
                """,
                (model,),
            ).fetchall()
            captures = db.execute(
                "SELECT 'unknown_faces' AS tbl, id, NULL AS source_snapshot, thumbnail FROM unknown_faces WHERE model = ?",
                (model,),
            ).fetchall()
        rows: list[dict[str, Any]] = []
        for row in [*faces, *captures]:
            blob = row['thumbnail']
            rows.append({
                'table': row['tbl'],
                'id': int(row['id']),
                'source': person_face_source(row['source_snapshot']) if row['tbl'] == 'person_faces' else 'review',
                'thumbnail': bytes(blob) if blob is not None else None,
            })
        return rows

    def replace_face_embedding(self, table: str, row_id: int, *, embedding: bytes, dim: int) -> bool:
        """Overwrite one stored embedding (``table`` is ``person_faces`` or
        ``unknown_faces``) after it was re-computed from its picture."""
        if table not in ('person_faces', 'unknown_faces'):
            raise ValueError(f'Unknown face table: {table!r}')
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                f"UPDATE {table} SET embedding = ?, dim = ? WHERE id = ?",
                (embedding, int(dim), int(row_id)),
            )
            return cursor.rowcount > 0
