"""Automatic schema migration runner — db/migrate.py (RHA-101; ADR 0059)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import db.db as db_module
import db.migrate as migrate_module
from db.migrate import MigrationError, run_migrations
from db.migrations import LATEST_VERSION, MIGRATIONS


@pytest.fixture()
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "husbandrytracker.db"
    monkeypatch.setattr(db_module, "DB_PATH", path)
    return path


def _query(path: Path, sql: str, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _version(path: Path) -> int:
    return _query(path, "PRAGMA user_version")[0][0]


def _columns(path: Path, table: str) -> set[str]:
    return {row[1] for row in _query(path, f"PRAGMA table_info({table})")}


def _backups(path: Path) -> list[Path]:
    return sorted((path.parent / "backups").glob("husbandrytracker-*-premigration*.db"))


def _execute(path: Path, *statements: str) -> None:
    conn = sqlite3.connect(path)
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _make_current_db(path: Path) -> None:
    run_migrations()
    assert _version(path) == LATEST_VERSION


def test_registry_is_numbered_one_to_n():
    assert [n for n, _, _ in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))
    assert LATEST_VERSION == len(MIGRATIONS)


def test_fresh_database_is_created_at_latest_version_without_running_migrations(db_path):
    assert run_migrations() == 0
    assert _version(db_path) == LATEST_VERSION
    assert "animal" in {r[0] for r in _query(db_path, "SELECT name FROM sqlite_master WHERE type='table'")}
    assert _backups(db_path) == []


def test_empty_file_counts_as_fresh(db_path):
    db_path.touch()
    assert run_migrations() == 0
    assert _version(db_path) == LATEST_VERSION


def test_current_database_is_a_no_op_with_no_backup(db_path):
    _make_current_db(db_path)
    assert run_migrations() == 0
    assert _backups(db_path) == []


def test_init_db_runs_migrations_first(db_path):
    db_module.init_db()
    assert _version(db_path) == LATEST_VERSION


def test_database_at_version_zero_missing_some_migrations_is_repaired(db_path):
    """Every existing database reports user_version 0. Simulate one that missed some of the old
    hand-run scripts (plug.always_on from 8, animal.species_profile from 16, room.sort_order from
    22, enclosure.image_filename from 23),
    with data in it, and check all 26 run, fill the gaps, and keep the data."""
    _make_current_db(db_path)
    _execute(
        db_path,
        "INSERT INTO room (id, name) VALUES (1, 'Reptile room')",
        "INSERT INTO enclosure (id, name, room_id) VALUES (1, 'Rack A', 1)",
        "INSERT INTO animal (id, enclosure_id, name) VALUES (1, 1, 'Ziggy')",
        "ALTER TABLE room DROP COLUMN sort_order",
        "ALTER TABLE animal DROP COLUMN species_profile",
        "ALTER TABLE enclosure DROP COLUMN image_filename",
        "ALTER TABLE plug DROP COLUMN always_on",
        "PRAGMA user_version = 0",
    )
    assert "sort_order" not in _columns(db_path, "room")

    assert run_migrations() == LATEST_VERSION

    assert _version(db_path) == LATEST_VERSION
    assert "sort_order" in _columns(db_path, "room")
    assert "species_profile" in _columns(db_path, "animal")
    assert "image_filename" in _columns(db_path, "enclosure")
    assert "always_on" in _columns(db_path, "plug")
    assert _query(db_path, "SELECT name FROM animal WHERE id = 1") == [("Ziggy",)]
    assert len(_backups(db_path)) == 1
    log = (db_path.parent / "logs" / "migrations.log").read_text(encoding="utf-8")
    assert "[22] room_sort_order" in log and "[done] room.sort_order" in log


def test_only_pending_migrations_run(db_path, monkeypatch):
    _make_current_db(db_path)
    _execute(db_path, "PRAGMA user_version = 24")
    ran = []
    monkeypatch.setattr(
        migrate_module,
        "MIGRATIONS",
        [(n, name, (lambda conn, n=n: ran.append(n))) for n, name, _ in MIGRATIONS],
    )
    assert run_migrations() == LATEST_VERSION - 24
    assert ran == list(range(25, LATEST_VERSION + 1))
    assert _version(db_path) == LATEST_VERSION


def test_failed_migration_restores_backup_and_raises(db_path, monkeypatch):
    _make_current_db(db_path)
    _execute(db_path, "INSERT INTO room (id, name) VALUES (1, 'Reptile room')")

    def good(conn):
        conn.execute("ALTER TABLE room ADD COLUMN good_column TEXT")

    def boom(conn):
        conn.execute("ALTER TABLE room ADD COLUMN half_done TEXT")  # DDL autocommits: really applied
        conn.execute("DELETE FROM room")
        raise RuntimeError("simulated failure")

    good_n, boom_n = LATEST_VERSION + 1, LATEST_VERSION + 2
    monkeypatch.setattr(migrate_module, "MIGRATIONS", MIGRATIONS + [(good_n, "good", good), (boom_n, "boom", boom)])
    monkeypatch.setattr(migrate_module, "LATEST_VERSION", boom_n)

    with pytest.raises(MigrationError) as excinfo:
        run_migrations()

    message = str(excinfo.value)
    assert f"migration {boom_n} (boom)" in message and "simulated failure" in message and "restored" in message
    # Everything from this run is undone, including the migration that succeeded before the failure.
    assert _version(db_path) == LATEST_VERSION
    assert {"good_column", "half_done"}.isdisjoint(_columns(db_path, "room"))
    assert _query(db_path, "SELECT name FROM room") == [("Reptile room",)]
    assert len(_backups(db_path)) == 1
    assert not (db_path.parent / "migrating.lock").exists()


def test_database_from_a_newer_version_is_refused_untouched(db_path):
    _make_current_db(db_path)
    _execute(db_path, f"PRAGMA user_version = {LATEST_VERSION + 5}")
    with pytest.raises(MigrationError, match="newer version"):
        run_migrations()
    assert _version(db_path) == LATEST_VERSION + 5
    assert _backups(db_path) == []


def test_stale_lock_from_a_dead_process_is_taken_over(db_path, monkeypatch):
    lock = db_path.parent / "migrating.lock"
    lock.write_text("12345")
    monkeypatch.setattr(migrate_module, "_STALE_LOCK_SECONDS", -1)
    assert run_migrations() == 0
    assert not lock.exists()


def test_live_lock_held_too_long_raises(db_path, monkeypatch):
    lock = db_path.parent / "migrating.lock"
    lock.write_text("12345")
    monkeypatch.setattr(migrate_module, "_LOCK_WAIT_SECONDS", 0)
    with pytest.raises(MigrationError, match="Another Husbandry Tracker process"):
        run_migrations()
    assert lock.exists()  # not ours to delete


def test_keeper_role_migration_renames_user_and_keeps_one_admin(tmp_path):
    """m0035 (RHA-131; ADR 0065): 'user' becomes 'keeper', and of several Admins only the earliest
    active one stays Admin. Sessions keep pointing at their user rows across the table rebuild."""
    from db.migrations import m0035_keeper_role
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript("""
        CREATE TABLE user (
            id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('admin', 'user')),
            is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            theme TEXT);
        CREATE TABLE session (token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE);
        INSERT INTO user (id, username, password_hash, role, is_active, created_at) VALUES
            (1, 'old_disabled_admin', 'h', 'admin', 0, '2026-01-01'),
            (2, 'first_admin', 'h', 'admin', 1, '2026-02-01'),
            (3, 'second_admin', 'h', 'admin', 1, '2026-03-01'),
            (4, 'helper', 'h', 'user', 1, '2026-04-01');
        INSERT INTO session VALUES ('tok', 4);
    """)
    with conn:
        m0035_keeper_role.migrate(conn)
    with conn:
        m0035_keeper_role.migrate(conn)  # idempotent
    roles = dict(conn.execute("SELECT username, role FROM user").fetchall())
    assert roles == {"old_disabled_admin": "keeper", "first_admin": "admin",
                     "second_admin": "keeper", "helper": "keeper"}
    assert conn.execute("SELECT user_id FROM session").fetchone() == (4,)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO user (username, password_hash, role) VALUES ('x', 'h', 'user')")
    conn.close()


def test_record_ownership_migration_gives_existing_enclosures_to_the_admin(tmp_path):
    """m0036 (RHA-132; ADR 0065): every existing Enclosure is the Admin's, and the logged tables
    gain logged_by_user_id, left NULL on existing rows. Idempotent."""
    from db.migrations import m0036_record_ownership
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript("""
        CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, role TEXT, is_active INTEGER DEFAULT 1);
        CREATE TABLE enclosure (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE care_event (id INTEGER PRIMARY KEY, enclosure_id INTEGER);
        CREATE TABLE animal_log (id INTEGER PRIMARY KEY);
        CREATE TABLE shed_log (id INTEGER PRIMARY KEY);
        CREATE TABLE enclosure_note (id INTEGER PRIMARY KEY);
        CREATE TABLE plant_health_log (id INTEGER PRIMARY KEY);
        CREATE TABLE sensor_reading (id INTEGER PRIMARY KEY);
        INSERT INTO user VALUES (1, 'helper', 'keeper', 1), (2, 'boss', 'admin', 1);
        INSERT INTO enclosure VALUES (1, 'Tank'), (2, 'Tub');
        INSERT INTO care_event VALUES (1, 1);
    """)
    with conn:
        m0036_record_ownership.migrate(conn)
    with conn:
        m0036_record_ownership.migrate(conn)  # idempotent
    assert conn.execute("SELECT owner_user_id FROM enclosure ORDER BY id").fetchall() == [(2,), (2,)]
    assert conn.execute("SELECT logged_by_user_id FROM care_event").fetchone() == (None,)
    for table in m0036_record_ownership.LOGGED_BY_TABLES:
        assert "logged_by_user_id" in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    conn.close()



def test_guest_accounts_migration_gives_each_admin_and_keeper_a_guest(tmp_path):
    """m0037 (RHA-133; ADR 0065): the user table gains the 'guest' Role, and every Admin and
    Keeper gets one Guest Account, off and with no password. Idempotent; sessions survive."""
    from db.migrations import m0037_guest_accounts
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript("""
        CREATE TABLE user (
            id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('admin', 'keeper')),
            is_active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT (datetime('now')),
            theme TEXT);
        CREATE TABLE session (token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES user(id) ON DELETE CASCADE);
        INSERT INTO user (id, username, password_hash, role) VALUES
            (1, 'boss', 'h', 'admin'), (2, 'sam', 'h', 'keeper'), (3, 'boss-guest', 'h', 'keeper');
        INSERT INTO session VALUES ('tok', 2);
    """)
    with conn:
        m0037_guest_accounts.migrate(conn)
    with conn:
        m0037_guest_accounts.migrate(conn)  # idempotent
    guests = conn.execute(
        "SELECT o.username, g.username, g.is_active, g.password_hash, g.guest_mode FROM user g "
        "JOIN user o ON o.id = g.guest_of_user_id ORDER BY o.id").fetchall()
    assert guests == [("boss", "boss-guest2", 0, "!", "read_only"), ("sam", "sam-guest", 0, "!", "read_only"),
                      ("boss-guest", "boss-guest-guest", 0, "!", "read_only")]
    assert conn.execute("SELECT user_id FROM session").fetchone() == (2,)
    with pytest.raises(sqlite3.IntegrityError):  # a guest must belong to someone
        conn.execute("INSERT INTO user (username, password_hash, role) VALUES ('x', 'h', 'guest')")
    with pytest.raises(sqlite3.IntegrityError):  # and only one per account
        conn.execute("INSERT INTO user (username, password_hash, role, guest_of_user_id) VALUES ('y', 'h', 'guest', 2)")
    conn.close()


def test_per_keeper_alerts_migration_moves_the_topic_to_the_admin(tmp_path):
    """m0038 (RHA-134; ADR 0065): each account gets its own ntfy topic, and the install-wide topic
    becomes the Admin's. Idempotent."""
    from db.migrations import m0038_per_keeper_alerts
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.executescript("""
        CREATE TABLE app_setting (id INTEGER PRIMARY KEY, ntfy_topic TEXT);
        INSERT INTO app_setting VALUES (1, 'house-topic');
        CREATE TABLE user (id INTEGER PRIMARY KEY, username TEXT, role TEXT, is_active INTEGER DEFAULT 1);
        INSERT INTO user VALUES (1, 'boss', 'admin', 1), (2, 'sam', 'keeper', 1), (3, 'boss-guest', 'guest', 0);
    """)
    with conn:
        m0038_per_keeper_alerts.migrate(conn)
    with conn:
        m0038_per_keeper_alerts.migrate(conn)  # idempotent
    rows = conn.execute("SELECT username, ntfy_topic, receive_all_alerts FROM user ORDER BY id").fetchall()
    assert rows == [("boss", "house-topic", 0), ("sam", None, 0), ("boss-guest", None, 0)]
    conn.close()


def test_a_real_version_34_database_upgrades_through_the_roles_migrations(db_path):
    """Regression: an install at schema version 34 (the last release before RHA-131) upgrades
    through m0035-m0038 in one go. schema.sql is replayed after every migration, so nothing in it
    may depend on a column a later migration adds; the first build of RHA-133 broke exactly that
    with an index on user.guest_of_user_id. tests/fixtures/schema_v34.sql is db/schema.sql as of
    that release, unchanged."""
    fixture = Path(__file__).parent / "fixtures" / "schema_v34.sql"
    conn = sqlite3.connect(db_path)
    conn.executescript(fixture.read_text(encoding="utf-8"))
    conn.executescript("""
        INSERT INTO user (id, username, password_hash, role) VALUES (1, 'boss', 'h', 'admin'), (2, 'sam', 'h', 'user');
        INSERT INTO session (token, user_id) VALUES ('tok', 2);
        UPDATE app_setting SET ntfy_topic = 'house-topic' WHERE id = 1;
        INSERT INTO room (id, name) VALUES (1, 'Rack');
        INSERT INTO enclosure (id, name, room_id) VALUES (1, 'Tank', 1);
        INSERT INTO care_event (enclosure_id, kind) VALUES (1, 'feeding');
        PRAGMA user_version = 34;
    """)
    conn.close()

    assert run_migrations() == LATEST_VERSION - 34

    assert _version(db_path) == LATEST_VERSION
    assert _query(db_path, "SELECT username, role, ntfy_topic FROM user WHERE role != 'guest' ORDER BY id") == [
        ("boss", "admin", "house-topic"), ("sam", "keeper", None)]
    assert _query(db_path, "SELECT username, is_active FROM user WHERE role = 'guest' ORDER BY id") == [
        ("boss-guest", 0), ("sam-guest", 0)]
    assert _query(db_path, "SELECT owner_user_id FROM enclosure") == [(1,)]
    assert _query(db_path, "SELECT logged_by_user_id FROM care_event") == [(None,)]
    assert _query(db_path, "SELECT user_id FROM session") == [(2,)]
    assert _query(db_path, "PRAGMA foreign_key_check") == []
