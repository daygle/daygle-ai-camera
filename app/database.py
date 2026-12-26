from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from collections.abc import Callable, Iterator

from app.db.alerts import AlertsMixin
from app.db.audit import AuditLogMixin
from app.db.descriptions import EventDescriptionsMixin
from app.db.diagnostics import CameraDiagnosticsMixin
from app.db.ai_diagnostics import AiDiagnosticsMixin
from app.db.events import EventsMixin
from app.db.false_positives import FalsePositivesMixin
from app.db.persons import PersonsMixin
from app.db.recordings import RecordingsMixin
from app.db.settings_repo import SettingsRepoMixin
from app.db.unknown_faces import UnknownFacesMixin

logger = logging.getLogger('daygle.ai.storage')


# How long a connection waits for a contended write lock before giving up with
# ``sqlite3.OperationalError: database is locked``. SQLite serialises writers
# even under WAL, so the many short-lived connections opened by the background
# live-alert threads (one per camera per detection interval) routinely queue
# behind one another. Python's default is only 5s, which the fan-out of
# concurrent cameras plus the odd WAL checkpoint can exceed, surfacing as
# "Background live alert check failed ...: database is locked". A 30s busy
# timeout lets those writers wait their turn instead of failing; it is a
# per-connection setting (not persisted in the file) so every ``connect()``
# must apply it. Chosen well above the longest expected single write yet short
# enough to still fail loudly if a connection is genuinely wedged.
SQLITE_BUSY_TIMEOUT_SECONDS = 30.0


# Immutable audit-log triggers, defined once so BOTH schema creation
# (``EventDatabase.init``) and the backup-restore validator
# (``app.backup.overwrite_database_from_file``) share a single source of
# truth. The restore validator allowlists these -- by exact (normalised)
# body, so a malicious backup cannot smuggle a payload under a trusted
# trigger name -- while still rejecting every other view/trigger. Keep the
# text here byte-for-byte identical to what ships in existing databases so
# the allowlist matches backups produced by any prior release.
AUDIT_LOG_IMMUTABLE_TRIGGERS: dict[str, str] = {
    'trg_audit_log_immutable_delete': """
                CREATE TRIGGER IF NOT EXISTS trg_audit_log_immutable_delete
                BEFORE DELETE ON audit_log
                WHEN OLD.immutable = 1
                BEGIN
                    SELECT RAISE(ABORT, 'Audit log is append-only - entries cannot be deleted.');
                END;
""",
    'trg_audit_log_immutable_update': """
                CREATE TRIGGER IF NOT EXISTS trg_audit_log_immutable_update
                BEFORE UPDATE OF created_at, user_id, username, action, resource,
                                       resource_id, details, ip_address, status
                ON audit_log
                WHEN OLD.immutable = 1
                BEGIN
                    SELECT RAISE(ABORT, 'Audit log is append-only - entries cannot be modified.');
                END;
""",
}


class EventDatabase(
    EventsMixin,
    RecordingsMixin,
    AlertsMixin,
    SettingsRepoMixin,
    AuditLogMixin,
    CameraDiagnosticsMixin,
    AiDiagnosticsMixin,
    PersonsMixin,
    UnknownFacesMixin,
    EventDescriptionsMixin,
    FalsePositivesMixin,
):
    def __init__(self, database_path: str) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._settings_cache_gen = 0
        self._settings_json_cache: dict[str, str | None] = {}
        # Keys already warned about corrupt JSON, so a hot-path read does not
        # repeat the warning on every camera cycle.
        self._settings_corrupt_keys: set[str] = set()
        self._settings_cache_lock = threading.Lock()
        # SQLite serialises writers, but an unbounded number of camera threads
        # can still queue on that lock. Keep a small admission gate so bursts
        # apply backpressure before they create an unbounded wait population.
        self._write_slots = threading.BoundedSemaphore(4)
        self._maintenance_stop = threading.Event()
        self._maintenance_thread: threading.Thread | None = None
        self.init()

    @contextmanager
    def write_slot(self) -> Iterator[None]:
        """Bound concurrent repository write transactions."""
        self._write_slots.acquire()
        try:
            yield
        finally:
            self._write_slots.release()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def maintain(self) -> None:
        """Run bounded SQLite maintenance without blocking normal readers."""
        with self.connect() as db:
            db.execute('PRAGMA wal_checkpoint(PASSIVE);')
            db.execute('PRAGMA optimize;')

    def start_maintenance(self, interval_seconds: float = 900.0, callback: Callable[[], None] | None = None) -> None:
        """Start the low-frequency WAL/query-plan maintenance loop."""
        if self._maintenance_thread and self._maintenance_thread.is_alive():
            return
        interval = max(60.0, float(interval_seconds))
        self._maintenance_stop.clear()

        def _run() -> None:
            while not self._maintenance_stop.wait(interval):
                try:
                    self.maintain()
                except Exception:
                    # Maintenance is best effort and must never take down the
                    # capture service; the next tick retries from a clean state.
                    logger.warning('Periodic database maintenance failed', exc_info=True)
                # Also after a failure: on a full drive the maintenance itself
                # fails, and the callback is the clean-up that frees space.
                if callback is not None:
                    try:
                        callback()
                    except Exception:
                        logger.warning('Periodic clean-up failed', exc_info=True)

        self._maintenance_thread = threading.Thread(
            target=_run, name='sqlite-maintenance', daemon=True,
        )
        self._maintenance_thread.start()

    def stop_maintenance(self) -> None:
        self._maintenance_stop.set()
        thread = self._maintenance_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._maintenance_thread = None

    def init(self) -> None:
        """Create / migrate the schema for every domain table.

        Kept on the host class (rather than split across mixins) because schema
        creation is a one-shot bootstrap step that's easier to reason about in
        one place. The migrations tighten the schema over time; new migrations
        append to the list here.

        ``self.backfill_recording_labels(db)`` is resolved through MRO to
        ``RecordingsMixin.backfill_recording_labels`` so the join-table
        migration runs on every fresh init() just like before.
        """
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL;')
            db.commit()  # flush PRAGMA before executescript issues its own implicit COMMIT
            # Migration: add recording_id to alert_history if upgrading from a
            # pre-video-link schema. New installs get it via the CREATE TABLE
            # block below, so use ALTER TABLE for the upgrade path and swallow
            # the "duplicate column" error that fires when the column exists.
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE alert_history ADD COLUMN recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL")
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE events ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0")
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE alert_history ADD COLUMN dismissed INTEGER NOT NULL DEFAULT 0")
            # Column already exists on upgrades from pre-zone-name schema
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE detections ADD COLUMN zone_name TEXT")
            # Migration: mark detections that fired a still-dwell alert (the
            # "still for N minutes" Objects page setting) so the UI can badge
            # them. New installs get the column via CREATE TABLE below.
            # Column already exists on upgrades from pre-still-alert schema
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE detections ADD COLUMN still_alert INTEGER NOT NULL DEFAULT 0")
            # Column already exists on upgrades from pre-still-alert schema
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE detections ADD COLUMN still_alert_minutes INTEGER")
            # Migration: the share of pixels that changed for a motion
            # detection (NULL for objects and older motion rows).
            # Column already exists on upgrades from pre-motion-fraction schema
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE detections ADD COLUMN motion_fraction REAL")
            # Migration: make "which clip this event belongs to" a first-class
            # link. A recording spans many events (a continuous clip accrues a
            # fresh event each time a new object/sound appears), so events carry
            # the recording_id rather than recordings pointing at a single
            # "primary" event. New installs get the column via the CREATE TABLE
            # block below; ALTER covers the upgrade path.
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE events ADD COLUMN recording_id INTEGER REFERENCES recordings(id) ON DELETE SET NULL")
            # Migration: track the best confidence seen for each recording label so
            # the recordings list can show a percentage for secondary objects that
            # were only detected after the trigger (their confidence otherwise lives
            # solely in the saved detection track, which the list does not load).
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE recording_labels ADD COLUMN confidence REAL")
            # Migration: add the immutable column to existing databases.
            # The CREATE TABLE below already includes it for fresh installs.
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE audit_log ADD COLUMN immutable INTEGER NOT NULL DEFAULT 1")
            # Migration: keep a small JPEG thumbnail of the enrolled face crop so
            # the People page can show what was enrolled (embeddings are opaque).
            # New installs get the column via the CREATE TABLE block below.
            # Column already exists on upgrades from older schemas.
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE person_faces ADD COLUMN thumbnail BLOB")
            # Migration: what kept each recording going past its first
            # post-event window (JSON; see app.recording_extension), drawn as
            # markers on the playback bar. New installs get it via CREATE TABLE.
            # Column already exists (or the table is created below).
            with contextlib.suppress(sqlite3.OperationalError):
                db.execute("ALTER TABLE recordings ADD COLUMN extensions TEXT")
            # Migration: false-positive marking (app.false_positives). NULL
            # means not judged yet, 1 a false positive, 0 a real detection;
            # ``false_positive_by`` says who decided ('ai' or 'user'). New
            # installs get the columns via the CREATE TABLE block below.
            for column_sql in (
                # One AI verdict per detection (app.db.false_positives): every
                # AI check (alert verification, the false-positive check)
                # writes here, so a detection reads confirmed / rejected /
                # reclassified / unsure in one place. ``original_label`` is
                # what the detector said before a reclassification.
                "ALTER TABLE detections ADD COLUMN ai_status TEXT",
                "ALTER TABLE detections ADD COLUMN ai_reason TEXT",
                "ALTER TABLE detections ADD COLUMN ai_source TEXT",
                "ALTER TABLE detections ADD COLUMN original_label TEXT",
                "ALTER TABLE events ADD COLUMN false_positive INTEGER",
                "ALTER TABLE events ADD COLUMN false_positive_by TEXT",
                "ALTER TABLE events ADD COLUMN false_positive_at TEXT",
                "ALTER TABLE events ADD COLUMN false_positive_reason TEXT",
                # Who marked it by hand (username, and their role then), so a
                # viewer's mark can be told apart and left out of the purge.
                "ALTER TABLE events ADD COLUMN false_positive_user TEXT",
                "ALTER TABLE events ADD COLUMN false_positive_role TEXT",
            ):
                # Column already exists (or the table is created below).
                with contextlib.suppress(sqlite3.OperationalError):
                    db.execute(column_sql)
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    snapshot_path TEXT,
                    thumbnail_path TEXT,
                    alert_triggered INTEGER DEFAULT 0,
                    dismissed INTEGER NOT NULL DEFAULT 0,
                    recording_id INTEGER,
                    metadata TEXT DEFAULT '{}',
                    false_positive INTEGER,
                    false_positive_by TEXT,
                    false_positive_at TEXT,
                    false_positive_reason TEXT,
                    false_positive_user TEXT,
                    false_positive_role TEXT,
                    FOREIGN KEY(recording_id) REFERENCES recordings(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS detections (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    x REAL NOT NULL,
                    y REAL NOT NULL,
                    width REAL NOT NULL,
                    height REAL NOT NULL,
                    zone_name TEXT,
                    still_alert INTEGER NOT NULL DEFAULT 0,
                    still_alert_minutes INTEGER,
                    motion_fraction REAL,
                    ai_status TEXT,
                    ai_reason TEXT,
                    ai_source TEXT,
                    original_label TEXT,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS alert_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    rule_name TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    message TEXT NOT NULL,
                    recording_id INTEGER,
                    dismissed INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE CASCADE,
                    FOREIGN KEY(recording_id) REFERENCES recordings(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at);
                CREATE INDEX IF NOT EXISTS idx_events_recording ON events(recording_id);
                CREATE INDEX IF NOT EXISTS idx_events_false_positive ON events(false_positive, created_at);
                CREATE INDEX IF NOT EXISTS idx_detections_label ON detections(label);
                CREATE INDEX IF NOT EXISTS idx_detections_event_label ON detections(event_id, label);
                CREATE INDEX IF NOT EXISTS idx_alert_history_event_id ON alert_history(event_id, id);
                CREATE INDEX IF NOT EXISTS idx_alert_history_recording ON alert_history(recording_id);
                -- The Alerts page lists the newest rows with no other predicate
                -- (``ORDER BY created_at DESC LIMIT n``). Without this the query
                -- sorted the whole history on every poll.
                CREATE INDEX IF NOT EXISTS idx_alert_history_created_at ON alert_history(created_at);

                -- Alert deliveries the transports could not hand over (mail
                -- relay or ntfy unreachable past their own retries). A
                -- background worker re-sends each row; success, a permanent
                -- failure or an exhausted attempt budget deletes it. The
                -- dedupe key keeps a re-dispatched event from queueing the
                -- same rule twice.
                CREATE TABLE IF NOT EXISTS alert_delivery_outbox (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    event_id INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    payload TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    next_attempt_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_alert_outbox_due ON alert_delivery_outbox(next_attempt_at);
                CREATE TABLE IF NOT EXISTS recordings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id INTEGER,
                    camera_id TEXT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL,
                    duration_seconds REAL NOT NULL,
                    file_path TEXT NOT NULL,
                    thumbnail_path TEXT,
                    source TEXT NOT NULL CHECK(source IN ('camera', 'upload', 'rtsp')),
                    trigger_type TEXT NOT NULL DEFAULT 'motion',
                    trigger_label TEXT,
                    created_at TEXT NOT NULL,
                    owner_user_id INTEGER,
                    extensions TEXT,
                    is_saved INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(event_id) REFERENCES events(id) ON DELETE SET NULL,
                    FOREIGN KEY(owner_user_id) REFERENCES users(id) ON DELETE SET NULL
                );

                CREATE INDEX IF NOT EXISTS idx_recordings_event ON recordings(event_id);
                CREATE INDEX IF NOT EXISTS idx_recordings_started_at ON recordings(started_at);
                CREATE INDEX IF NOT EXISTS idx_recordings_camera_started ON recordings(camera_id, started_at DESC, id DESC);
                CREATE INDEX IF NOT EXISTS idx_recordings_source ON recordings(source);

                CREATE TABLE IF NOT EXISTS recording_labels (
                    recording_id INTEGER NOT NULL,
                    label TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'detection',
                    created_at TEXT NOT NULL,
                    confidence REAL,
                    PRIMARY KEY (recording_id, label),
                    FOREIGN KEY(recording_id) REFERENCES recordings(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_recording_labels_label_recording ON recording_labels(label, recording_id);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    user_id INTEGER,
                    username TEXT NOT NULL,
                    action TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    resource_id TEXT,
                    details TEXT NOT NULL DEFAULT '{}',
                    ip_address TEXT,
                    status TEXT NOT NULL DEFAULT 'success',
                    immutable INTEGER NOT NULL DEFAULT 1
                );

                CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log(created_at);
                CREATE INDEX IF NOT EXISTS idx_audit_log_username ON audit_log(username);
                CREATE INDEX IF NOT EXISTS idx_audit_log_action ON audit_log(action);
                CREATE INDEX IF NOT EXISTS idx_audit_log_resource ON audit_log(resource);

                CREATE TABLE IF NOT EXISTS camera_diagnostics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    camera_id TEXT,
                    camera_name TEXT,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_camera_diag_created_at ON camera_diagnostics(created_at);
                CREATE INDEX IF NOT EXISTS idx_camera_diag_camera_id ON camera_diagnostics(camera_id);
                CREATE INDEX IF NOT EXISTS idx_camera_diag_event_type ON camera_diagnostics(event_type);
                CREATE INDEX IF NOT EXISTS idx_camera_diag_severity ON camera_diagnostics(severity);

                -- Dedicated AI activity log (app.diagnostics.log_ai_diagnostic):
                -- verification verdicts, descriptions and tag checks, relabels,
                -- face-review captures. camera_id is nullable because some AI
                -- jobs (search, catch-up descriptions) run without a camera.
                CREATE TABLE IF NOT EXISTS ai_diagnostics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    camera_id TEXT,
                    camera_name TEXT,
                    event_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    message TEXT NOT NULL DEFAULT '',
                    details TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_ai_diag_created_at ON ai_diagnostics(created_at);
                CREATE INDEX IF NOT EXISTS idx_ai_diag_camera_id ON ai_diagnostics(camera_id);
                CREATE INDEX IF NOT EXISTS idx_ai_diag_event_type ON ai_diagnostics(event_type);
                CREATE INDEX IF NOT EXISTS idx_ai_diag_severity ON ai_diagnostics(severity);

                -- Face recognition enrolment (Stage 2). ``persons`` names an
                -- enrolled individual; ``person_faces`` holds one or more face
                -- embeddings per person (the vectors matched against at runtime).
                -- Each embedding row records the ``model`` id and vector ``dim``
                -- it was produced with, because vectors from different embedding
                -- models are NOT comparable -- the matcher only compares within a
                -- single model/dim, so switching embedders can never silently
                -- match against stale, incompatible vectors.
                CREATE TABLE IF NOT EXISTS persons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    notes TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS person_faces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    person_id INTEGER NOT NULL,
                    embedding BLOB NOT NULL,
                    dim INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    source_snapshot TEXT,
                    thumbnail BLOB,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(person_id) REFERENCES persons(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_person_faces_person ON person_faces(person_id);
                CREATE INDEX IF NOT EXISTS idx_person_faces_model ON person_faces(model);

                -- Unknown face captures for the Review workflow.
                -- When a face is detected but not matched to any enrolled person,
                -- the crop + embedding + thumbnail are stored here so an admin can
                -- review and assign them.
                CREATE TABLE IF NOT EXISTS unknown_faces (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    camera_id TEXT NOT NULL,
                    zone_id TEXT,
                    track_id TEXT,
                    event_id INTEGER,
                    embedding BLOB NOT NULL,
                    dim INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    thumbnail BLOB,
                    confidence REAL,
                    frame_width INTEGER,
                    frame_height INTEGER,
                    box_x REAL,
                    box_y REAL,
                    box_width REAL,
                    box_height REAL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    assigned_person_id INTEGER,
                    created_at TEXT NOT NULL,
                    reviewed_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_unknown_faces_status_created ON unknown_faces(status, created_at);
                CREATE INDEX IF NOT EXISTS idx_unknown_faces_camera ON unknown_faces(camera_id);
                CREATE INDEX IF NOT EXISTS idx_unknown_faces_created ON unknown_faces(created_at);

                -- Created by earlier versions: each only repeats the leading
                -- column of another index or primary key, so it cost a write
                -- on every insert and never made a query faster.
                DROP INDEX IF EXISTS idx_detections_event;
                DROP INDEX IF EXISTS idx_recording_labels_label;
                DROP INDEX IF EXISTS idx_recording_labels_recording;
                DROP INDEX IF EXISTS idx_unknown_faces_status;
                """
            )

            if not any(row['name'] == 'is_saved' for row in db.execute('PRAGMA table_info(recordings)')):
                db.execute('ALTER TABLE recordings ADD COLUMN is_saved INTEGER NOT NULL DEFAULT 0')
            db.execute('CREATE INDEX IF NOT EXISTS idx_recordings_saved ON recordings(started_at, id) WHERE is_saved = 1')

            # Seed recording_labels for installs upgrading from a pre-multi-label schema.
            # Resolved through MRO: this method lives on RecordingsMixin, which
            # the host class inherits.
            self.backfill_recording_labels(db)

            # One-time cleanup of pending unknown-face captures that were flooded
            # by the pre-fix capture pruning (a lingering stranger was re-captured
            # every annotation cycle instead of once, filling the review queue
            # with duplicates and dropping genuinely new faces). Collapses each
            # flooded appearance to its earliest capture. Resolved through MRO
            # (UnknownFacesMixin); a no-op once the queue holds one row per face.
            self.dedupe_flooded_unknown_faces(db)

            # One-time cleanup of rows orphaned before the delete paths mirrored
            # the schema's referential actions. SQLite never enforced the declared
            # ON DELETE CASCADE / SET NULL (foreign_keys is off per connection),
            # so historical deletes left behind recording_labels / detections /
            # alert_history rows and dangling event/recording references. Each
            # statement only touches rows whose parent no longer exists, so it is
            # a safe no-op once the database is consistent (and on fresh installs).
            # ``id`` columns are PRIMARY KEYs and never NULL, so the ``NOT IN``
            # subqueries have no NULL-elimination pitfall.
            db.executescript(
                """
                DELETE FROM recording_labels
                    WHERE recording_id NOT IN (SELECT id FROM recordings);
                DELETE FROM detections
                    WHERE event_id NOT IN (SELECT id FROM events);
                DELETE FROM alert_history
                    WHERE event_id NOT IN (SELECT id FROM events);
                UPDATE recordings SET event_id = NULL
                    WHERE event_id IS NOT NULL
                      AND event_id NOT IN (SELECT id FROM events);
                UPDATE alert_history SET recording_id = NULL
                    WHERE recording_id IS NOT NULL
                      AND recording_id NOT IN (SELECT id FROM recordings);
                UPDATE events SET recording_id = NULL
                    WHERE recording_id IS NOT NULL
                      AND recording_id NOT IN (SELECT id FROM recordings);
                """
            )

            # Backfill events.recording_id for installs upgrading from the
            # pre-link schema. Runs after the orphan cleanup above so it only
            # links live rows. Resolved through MRO (EventsMixin).
            self.backfill_event_recording_links(db)
            # ── Immutable audit log triggers ────────────────────────────────
            # These SQLite triggers are the last line of defense for the
            # append-only audit log. They must be created AFTER the tables
            # exist (inside the executescript above), so this block runs *after*
            # the schema creation. ``CREATE TRIGGER IF NOT EXISTS`` makes them
            # idempotent on upgrades.
            #
            # The UPDATE trigger lists every content column but deliberately
            # OMITS ``immutable`` itself - this lets a future migration flip
            # immutable to 0 for a narrow exception (e.g. court-ordered
            # expungement) if ever needed. Without this carve-out, the only way
            # to ever delete a row would be to drop the trigger first.
            db.executescript('\n'.join(AUDIT_LOG_IMMUTABLE_TRIGGERS.values()))
            # Full-text index over AI event descriptions (app.db.descriptions).
            self.ensure_event_description_index(db)
            # AI false positives from before the check asked what a rejected
            # object really is may be misread animals: make them undecided
            # (never purged) again. Resolved through MRO (FalsePositivesMixin).
            self.reopen_unasked_ai_false_positives(db)

        # Run checkpoint/optimize on a fresh autocommit connection. Doing this
        # inside the schema/backfill transaction can make a passive checkpoint
        # observe the connection's own active write and return BUSY.
        self.maintain()
        # ``init()`` is also the post-restore migration entry point. Bump the
        # generation so merged config facades cannot retain snapshots built
        # from the database that was just replaced.
        self.invalidate_setting_cache()
