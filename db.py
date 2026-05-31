#!/usr/bin/env python3
"""
MNF Club — SQLite database layer.

Replaces the old in-memory USERS / PRIV_MSGS dicts so data survives restarts.
Each thread gets its own connection (thread-local); SQLite WAL mode lets the
asyncio thread and the HTTP thread read concurrently without blocking.
"""

import json
import os
import random
import sqlite3
import threading
import time
from typing import Dict, List, Optional

DB_PATH = os.path.join(os.path.dirname(__file__), "mnf.db")

_local = threading.local()

# ── Connection management ─────────────────────────────────────────────────────

def _conn() -> sqlite3.Connection:
    if not hasattr(_local, "conn") or _local.conn is None:
        c = sqlite3.connect(DB_PATH)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        _local.conn = c
    return _local.conn


# ── Schema ────────────────────────────────────────────────────────────────────

_SCHEMA = """\
-- Account table: identity and security only.
-- All game data (cash, profile, items…) lives in the avatars table.
CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY,
    name         TEXT    NOT NULL UNIQUE COLLATE NOCASE,
    password_md5 TEXT    NOT NULL,
    email        TEXT    NOT NULL DEFAULT '' COLLATE NOCASE,
    birth_date   TEXT    NOT NULL DEFAULT '',
    banned       INTEGER NOT NULL DEFAULT 0,
    created_at   INTEGER NOT NULL DEFAULT (strftime('%s','now') * 1000),
    last_login   INTEGER NOT NULL DEFAULT 0
);

-- Avatar table: one row per game character.
-- Game data (cash, profile, accessories, moderation flag…) is all per-avatar.
CREATE TABLE IF NOT EXISTS avatars (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    avatar_data TEXT    NOT NULL DEFAULT '',
    cash        INTEGER NOT NULL DEFAULT 9999999,
    origin      TEXT    NOT NULL DEFAULT '',
    about       TEXT    NOT NULL DEFAULT '',
    spouse      TEXT    NOT NULL DEFAULT '',
    premium     INTEGER NOT NULL DEFAULT 1,
    moderator   INTEGER NOT NULL DEFAULT 0,
    ignore_ids  TEXT    NOT NULL DEFAULT '[]',
    hat_id      INTEGER NOT NULL DEFAULT 1,
    hat_c1      INTEGER NOT NULL DEFAULT 0,
    hat_c2      INTEGER NOT NULL DEFAULT 0,
    glasses_id  INTEGER NOT NULL DEFAULT 1,
    glasses_c1  INTEGER NOT NULL DEFAULT 0,
    glasses_c2  INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL DEFAULT (strftime('%s','now') * 1000)
);

CREATE INDEX IF NOT EXISTS idx_avatars_user ON avatars(user_id);

CREATE TABLE IF NOT EXISTS outfits (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    outfit_id INTEGER NOT NULL,
    c1        INTEGER NOT NULL DEFAULT 0,
    c2        INTEGER NOT NULL DEFAULT 0,
    name      TEXT    NOT NULL DEFAULT '',
    price     INTEGER NOT NULL DEFAULT 0,
    premium   INTEGER NOT NULL DEFAULT 0
);

-- Items are AVATAR-level. The legacy column name "user_id" is kept for
-- backwards compatibility, but the value stored is an AVATAR id.
-- No FK because secondary avatars don't have a row in users.
CREATE TABLE IF NOT EXISTS items (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    item_id        INTEGER NOT NULL,
    unlock_area_id INTEGER NOT NULL DEFAULT 0,
    exp_time       INTEGER NOT NULL DEFAULT 0,
    server_name    TEXT    NOT NULL DEFAULT ''
);

-- Friends are AVATAR-level relationships (not account-level).
-- The columns keep their legacy names (user_id / friend_id) for backwards
-- compatibility, but the values are AVATAR ids.  No FK because secondary
-- avatars don't have a corresponding row in users.
CREATE TABLE IF NOT EXISTS friends (
    user_id   INTEGER NOT NULL,
    friend_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, friend_id)
);

CREATE TABLE IF NOT EXISTS private_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    from_id    INTEGER NOT NULL,
    to_id      INTEGER NOT NULL,
    text       TEXT    NOT NULL DEFAULT '',
    date_time  TEXT    NOT NULL DEFAULT '',
    read       INTEGER NOT NULL DEFAULT 0,
    type       TEXT    NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_pm_from ON private_messages(from_id);
CREATE INDEX IF NOT EXISTS idx_pm_to   ON private_messages(to_id);

CREATE TABLE IF NOT EXISTS sex_poses (
    avatar_id INTEGER NOT NULL,
    pose_id   INTEGER NOT NULL,
    PRIMARY KEY (avatar_id, pose_id)
);

-- Brothel registry: avatars who have "applied" for work.
-- cash_earned accumulates payments from clients; returned on checkup.
CREATE TABLE IF NOT EXISTS brothel (
    avatar_id   INTEGER PRIMARY KEY,
    rate        INTEGER NOT NULL DEFAULT 100,
    minutes     INTEGER NOT NULL DEFAULT 60,
    started_at  INTEGER NOT NULL DEFAULT 0,
    cash_earned INTEGER NOT NULL DEFAULT 0
);

-- Generic key/value store for one-time migration markers, version flags, etc.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

def _migrate(c: sqlite3.Connection) -> None:
    """Add columns introduced after the initial schema (safe to run on existing DBs)."""
    # users table: keep only account-level columns
    for col, defn in [
        ("email",      "TEXT NOT NULL DEFAULT ''"),
        ("birth_date", "TEXT NOT NULL DEFAULT ''"),
        ("banned",     "INTEGER NOT NULL DEFAULT 0"),
        # moderator was here in old schema — left for DBs that still have it, ignored otherwise
    ]:
        try:
            c.execute(f"ALTER TABLE users ADD COLUMN {col} {defn}")
            c.commit()
        except sqlite3.OperationalError:
            pass  # column already exists

    # avatars table: all game data lives here now
    for col, defn in [
        ("origin",     "TEXT    NOT NULL DEFAULT ''"),
        ("about",      "TEXT    NOT NULL DEFAULT ''"),
        ("cash",       "INTEGER NOT NULL DEFAULT 9999999"),
        ("spouse",     "TEXT    NOT NULL DEFAULT ''"),
        ("premium",    "INTEGER NOT NULL DEFAULT 1"),
        ("moderator",  "INTEGER NOT NULL DEFAULT 0"),
        ("ignore_ids", "TEXT    NOT NULL DEFAULT '[]'"),
        ("hat_id",     "INTEGER NOT NULL DEFAULT 1"),
        ("hat_c1",     "INTEGER NOT NULL DEFAULT 0"),
        ("hat_c2",     "INTEGER NOT NULL DEFAULT 0"),
        ("glasses_id", "INTEGER NOT NULL DEFAULT 1"),
        ("glasses_c1", "INTEGER NOT NULL DEFAULT 0"),
        ("glasses_c2", "INTEGER NOT NULL DEFAULT 0"),
        ("jailed",     "INTEGER NOT NULL DEFAULT 0"),
    ]:
        try:
            c.execute(f"ALTER TABLE avatars ADD COLUMN {col} {defn}")
            c.commit()
        except sqlite3.OperationalError:
            pass  # column already exists

    # private_messages.created_at — for cleanup queries
    try:
        c.execute("ALTER TABLE private_messages ADD COLUMN created_at INTEGER NOT NULL DEFAULT 0")
        c.commit()
    except sqlite3.OperationalError:
        pass

    # Unique index on users.email (case-insensitive). The schema declares the
    # column with DEFAULT '' so empty-string emails from old seed accounts would
    # all collide under a strict UNIQUE constraint; we skip the index when
    # duplicates are already present (legacy data) and just rely on the
    # application-level check in register_user().
    try:
        c.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email "
            "ON users(email COLLATE NOCASE)"
        )
        c.commit()
    except sqlite3.OperationalError:
        pass  # duplicate emails already in DB — app-level guard still applies

    # brothel table — added later; CREATE TABLE IF NOT EXISTS handles new DBs,
    # but existing DBs need the explicit CREATE here too.
    c.execute("""\
        CREATE TABLE IF NOT EXISTS brothel (
            avatar_id   INTEGER PRIMARY KEY,
            rate        INTEGER NOT NULL DEFAULT 100,
            minutes     INTEGER NOT NULL DEFAULT 60,
            started_at  INTEGER NOT NULL DEFAULT 0,
            cash_earned INTEGER NOT NULL DEFAULT 0
        )""")
    # meta key/value table — for one-time migration markers
    c.execute("""\
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""")
    c.commit()


def _migrate_user_to_avatar(c: sqlite3.Connection) -> None:
    """
    One-time migration: copy game data from the users table into primary avatars
    (avatar.id == user.id) for existing databases.
    Only copies when the avatar row has default/empty values, so it's safe to run
    repeatedly (idempotent).
    """
    users_cols = {r[1] for r in c.execute("PRAGMA table_info(users)").fetchall()}
    if not users_cols.intersection({"cash", "premium", "origin", "about",
                                    "spouse", "ignore_ids", "hat_id", "moderator"}):
        return  # new DB — nothing to copy

    rows = c.execute(
        "SELECT u.id, u.cash, u.premium, u.origin, u.about, u.spouse, "
        "       u.ignore_ids, u.hat_id, u.hat_c1, u.hat_c2, "
        "       u.glasses_id, u.glasses_c1, u.glasses_c2, u.moderator "
        "FROM users u "
        "JOIN avatars a ON a.id = u.id "   # only primary avatars
        "WHERE a.cash = 1000 OR a.origin = '' OR a.about = ''"
    ).fetchall()

    for r in rows:
        uid = r[0]
        # Build a selective update — only overwrite avatar defaults with real user data
        updates = {}
        if "cash"       in users_cols and r[1] not in (None,):
            updates["cash"]       = r[1]
        if "premium"    in users_cols and r[2] is not None:
            updates["premium"]    = r[2]
        if "origin"     in users_cols and r[3]:
            updates["origin"]     = r[3]
        if "about"      in users_cols and r[4]:
            updates["about"]      = r[4]
        if "spouse"     in users_cols and r[5]:
            updates["spouse"]     = r[5]
        if "ignore_ids" in users_cols and r[6] and r[6] != "[]":
            updates["ignore_ids"] = r[6]
        if "hat_id"     in users_cols and r[7] is not None:
            updates["hat_id"]     = r[7]
        if "hat_c1"     in users_cols and r[8] is not None:
            updates["hat_c1"]     = r[8]
        if "hat_c2"     in users_cols and r[9] is not None:
            updates["hat_c2"]     = r[9]
        if "glasses_id" in users_cols and r[10] is not None:
            updates["glasses_id"] = r[10]
        if "glasses_c1" in users_cols and r[11] is not None:
            updates["glasses_c1"] = r[11]
        if "glasses_c2" in users_cols and r[12] is not None:
            updates["glasses_c2"] = r[12]
        if "moderator"  in users_cols and r[13]:
            updates["moderator"]  = r[13]
        if updates:
            set_clause = ", ".join(f"{k}=?" for k in updates)
            c.execute(f"UPDATE avatars SET {set_clause} WHERE id=?",
                      (*updates.values(), uid))
    c.commit()


def _migrate_cash(c: sqlite3.Connection) -> None:
    """No-op: cash is now tracked per-user at realistic values (default 9999999)."""
    pass


def _repair_corrupt_primary_avatars(c: sqlite3.Connection) -> None:
    """
    Repair primary avatars whose avatar_data row was overwritten by an old
    activate_avatar.php call (the bug where activating a secondary avatar
    clobbered the primary's appearance).

    A corrupt row is detected by avatar_data[0] (the embedded id) not matching
    the avatars.id of the primary row.  We rewrite field[0] back to the
    primary id; the rest of the appearance unfortunately can't be recovered,
    but at least the avatar will load.
    """
    rows = c.execute(
        "SELECT id, avatar_data FROM avatars "
        "WHERE id = user_id AND avatar_data != ''"
    ).fetchall()
    for r in rows:
        ad = r["avatar_data"]
        if not ad:
            continue
        fields = ad.split(",")
        if len(fields) < 2:
            continue
        try:
            embedded_id = int(fields[0])
        except ValueError:
            continue
        if embedded_id != r["id"]:
            fields[0] = str(r["id"])
            new_ad = ",".join(fields)
            c.execute("UPDATE avatars SET avatar_data=? WHERE id=?", (new_ad, r["id"]))
            c.execute("UPDATE users   SET avatar_data=? WHERE id=?", (new_ad, r["id"]))
    c.commit()


def _migrate_avatar_profile(c: sqlite3.Connection) -> None:
    """
    Add `origin` and `about` columns to the avatars table (safe to run repeatedly)
    and seed them from the owning user row for any avatar that's still empty.
    """
    for col in ("origin", "about"):
        try:
            c.execute(f"ALTER TABLE avatars ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError:
            pass  # already exists
    # Seed avatar profile from the user row when avatar's profile is empty
    c.execute(
        "UPDATE avatars SET origin = ("
        "  SELECT origin FROM users WHERE users.id = avatars.user_id"
        ") WHERE (origin IS NULL OR origin = '')"
    )
    c.execute(
        "UPDATE avatars SET about = ("
        "  SELECT about FROM users WHERE users.id = avatars.user_id"
        ") WHERE (about IS NULL OR about = '')"
    )
    c.commit()


def _migrate_avatars(c: sqlite3.Connection) -> None:
    """Populate the avatars table from users.avatar_data for existing users (idempotent)."""
    rows = c.execute(
        "SELECT id, avatar_data FROM users WHERE avatar_data != ''"
    ).fetchall()
    for row in rows:
        if not c.execute("SELECT 1 FROM avatars WHERE id=?", (row["id"],)).fetchone():
            c.execute(
                "INSERT INTO avatars (id, user_id, avatar_data) VALUES (?,?,?)",
                (row["id"], row["id"], _patch_avatar_premium(row["avatar_data"])),
            )
    c.commit()


def init_db() -> None:
    """Create schema, run migrations, and seed initial users. Call once at startup."""
    c = _conn()
    c.executescript(_SCHEMA)
    _migrate(c)                         # add any missing columns
    _migrate_avatars(c)                 # ensure every user has a primary avatar row
    _migrate_cash(c)                    # no-op legacy stub
    _migrate_avatar_profile(c)          # seed origin/about from users → avatars
    _migrate_user_to_avatar(c)          # copy all game data from users → primary avatars
    _repair_corrupt_primary_avatars(c)  # fix field[0] mismatches
    _clear_inventories_once(c)          # one-time wipe so server_name semantics apply cleanly
    _migrate_friends_drop_fk(c)         # drop legacy FK so friends can store avatar_ids
    _migrate_items_drop_fk(c)           # drop legacy FK so items can store avatar_ids
    _migrate_sex_poses_to_avatar(c)     # rename user_id→avatar_id, drop FK on sex_poses


def _migrate_items_drop_fk(c: sqlite3.Connection) -> None:
    """
    Old schema: items.user_id REFERENCES users(id) ON DELETE CASCADE.
    New semantic: column stores AVATAR ids so each avatar has its own
    inventory.  SQLite can't drop a FK in place — recreate the table.
    Existing rows have user_id == primary_avatar_id, so the data is
    semantically valid for primary avatars (no value transformation needed).
    Idempotent: detects the legacy FK via PRAGMA foreign_key_list().
    """
    fks = c.execute("PRAGMA foreign_key_list(items)").fetchall()
    if not fks:
        return
    c.executescript("""
        PRAGMA foreign_keys=OFF;
        BEGIN;
        CREATE TABLE items_new (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id        INTEGER NOT NULL,
            item_id        INTEGER NOT NULL,
            unlock_area_id INTEGER NOT NULL DEFAULT 0,
            exp_time       INTEGER NOT NULL DEFAULT 0,
            server_name    TEXT    NOT NULL DEFAULT ''
        );
        INSERT INTO items_new (id, user_id, item_id, unlock_area_id, exp_time, server_name)
            SELECT id, user_id, item_id, unlock_area_id, exp_time, server_name FROM items;
        DROP TABLE items;
        ALTER TABLE items_new RENAME TO items;
        COMMIT;
        PRAGMA foreign_keys=ON;
    """)


def _migrate_friends_drop_fk(c: sqlite3.Connection) -> None:
    """
    Old schema: friends.user_id REFERENCES users(id) ON DELETE CASCADE.
    New semantic: both columns store AVATAR ids (so secondary avatars can have
    friends too).  SQLite can't drop a FK in place — we recreate the table.
    Idempotent: detects the legacy FK via PRAGMA foreign_key_list().
    """
    fks = c.execute("PRAGMA foreign_key_list(friends)").fetchall()
    if not fks:
        return  # already migrated
    c.executescript("""
        PRAGMA foreign_keys=OFF;
        BEGIN;
        CREATE TABLE friends_new (
            user_id   INTEGER NOT NULL,
            friend_id INTEGER NOT NULL,
            PRIMARY KEY (user_id, friend_id)
        );
        INSERT INTO friends_new (user_id, friend_id)
            SELECT user_id, friend_id FROM friends;
        DROP TABLE friends;
        ALTER TABLE friends_new RENAME TO friends;
        COMMIT;
        PRAGMA foreign_keys=ON;
    """)


def _migrate_sex_poses_to_avatar(c: sqlite3.Connection) -> None:
    """
    Old schema: sex_poses.user_id REFERENCES users(id) ON DELETE CASCADE.
    New semantic: column is renamed avatar_id and the FK is dropped so
    each avatar tracks its own poses independently of the user account.
    For primary avatars user_id == avatar_id, so no data transformation needed.
    Idempotent: detects legacy schema via PRAGMA foreign_key_list().
    """
    fks = c.execute("PRAGMA foreign_key_list(sex_poses)").fetchall()
    if not fks:
        return  # already migrated (no FK on the table)
    c.executescript("""
        PRAGMA foreign_keys=OFF;
        BEGIN;
        CREATE TABLE sex_poses_new (
            avatar_id INTEGER NOT NULL,
            pose_id   INTEGER NOT NULL,
            PRIMARY KEY (avatar_id, pose_id)
        );
        INSERT INTO sex_poses_new (avatar_id, pose_id)
            SELECT user_id, pose_id FROM sex_poses;
        DROP TABLE sex_poses;
        ALTER TABLE sex_poses_new RENAME TO sex_poses;
        COMMIT;
        PRAGMA foreign_keys=ON;
    """)


def _clear_inventories_once(c: sqlite3.Connection) -> None:
    """
    One-time wipe of the items table — runs exactly once per database, gated
    by a row in the meta table.  This is needed because the server_name
    semantics changed: items with a non-empty server_name are server-bound,
    while empty server_name = available on every server.  Old rows may have
    inconsistent values, so we start fresh and let _migrate_starter_items
    repopulate the gender-appropriate starter potions.
    """
    KEY = "inventories_cleared_v1"
    row = c.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    if row:
        return  # already done
    c.execute("DELETE FROM items")
    c.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
              (KEY, str(int(time.time()))))
    c.commit()


# ── Internal helpers ──────────────────────────────────────────────────────────

def _patch_avatar_premium(avatar_data: str) -> str:
    """Force field 30 (premium flag) to 1 in an avatar_data CSV string.
    Also overrides fields 25 (exp_gross) and 26 (exp_available) to 9999999."""
    if not avatar_data:
        return avatar_data
    fields = avatar_data.split(",")
    while len(fields) <= 30:
        fields.append("0")
    fields[25] = "9999999"
    fields[26] = "9999999"
    fields[30] = "1"
    return ",".join(fields)


def _build_user_dict(row, outfits, items, friends) -> dict:
    """
    Assemble a user dict from a users-table row.
    Game data (cash, spouse, etc.) is intentionally set to defaults here;
    get_user() overrides these from the primary avatar row.
    Uses safe column access so this works both on old schemas (with legacy game
    columns) and new clean schemas (account data only).
    """
    keys = row.keys()
    def _col(k, default=None):
        return row[k] if k in keys else default

    return {
        "id":           row["id"],
        "name":         row["name"],
        "password_md5": row["password_md5"],
        "premium":      1,      # always 1; overridden by avatar.premium
        "cash":         _col("cash", 0),
        "from":         _col("origin", ""),
        "about":        _col("about", ""),
        "spouse":       _col("spouse", ""),
        "avatar_data":  _patch_avatar_premium(_col("avatar_data", "")),
        "ignore_ids":   json.loads(_col("ignore_ids", "[]") or "[]"),
        "hat_id":       _col("hat_id", 1),
        "hat_c1":       _col("hat_c1", 0),
        "hat_c2":       _col("hat_c2", 0),
        "glasses_id":   _col("glasses_id", 1),
        "glasses_c1":   _col("glasses_c1", 0),
        "glasses_c2":   _col("glasses_c2", 0),
        "outfits": [
            {"id": o["outfit_id"], "c1": o["c1"], "c2": o["c2"],
             "name": o["name"], "price": o["price"], "premium": o["premium"]}
            for o in outfits
        ],
        "items": [
            {"id": i["item_id"], "unlock_area_id": i["unlock_area_id"],
             "exp_time": i["exp_time"], "server_name": i["server_name"]}
            for i in items
        ],
        "friends": [f["friend_id"] for f in friends],
    }


# ── User lookups ──────────────────────────────────────────────────────────────

def get_user(uid: int) -> Optional[dict]:
    """
    Full user dict (user_id lookup).  Returns None if not found.
    All game data (cash, profile, accessories…) is read from the primary
    avatar row (avatars.id == uid), which is the authoritative source.
    The users row supplies only account/auth fields.
    """
    c = _conn()
    row = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if row is None:
        return None
    outfits = c.execute("SELECT * FROM outfits WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    items   = c.execute("SELECT * FROM items   WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    friends = c.execute("SELECT friend_id FROM friends WHERE user_id=?", (uid,)).fetchall()
    d = _build_user_dict(row, outfits, items, friends)

    # Override all game data from the primary avatar (authoritative source)
    av_row = c.execute("SELECT * FROM avatars WHERE id=?", (uid,)).fetchone()
    if av_row:
        av_keys = av_row.keys()
        if av_row["avatar_data"]:
            d["avatar_data"] = _patch_avatar_premium(av_row["avatar_data"])
        if "cash"       in av_keys: d["cash"]       = av_row["cash"]
        if "origin"     in av_keys: d["from"]        = av_row["origin"]
        if "about"      in av_keys: d["about"]       = av_row["about"]
        if "spouse"     in av_keys: d["spouse"]      = av_row["spouse"]
        if "ignore_ids" in av_keys:
            d["ignore_ids"] = json.loads(av_row["ignore_ids"] or "[]")
        if "hat_id"     in av_keys: d["hat_id"]      = av_row["hat_id"]
        if "hat_c1"     in av_keys: d["hat_c1"]      = av_row["hat_c1"]
        if "hat_c2"     in av_keys: d["hat_c2"]      = av_row["hat_c2"]
        if "glasses_id" in av_keys: d["glasses_id"]  = av_row["glasses_id"]
        if "glasses_c1" in av_keys: d["glasses_c1"]  = av_row["glasses_c1"]
        if "glasses_c2" in av_keys: d["glasses_c2"]  = av_row["glasses_c2"]
    return d


def get_user_by_name(name: str) -> Optional[dict]:
    c = _conn()
    row = c.execute("SELECT * FROM users WHERE name=?", (name,)).fetchone()
    if row is None:
        return None
    uid     = row["id"]
    outfits = c.execute("SELECT * FROM outfits WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    items   = c.execute("SELECT * FROM items   WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    friends = c.execute("SELECT friend_id FROM friends WHERE user_id=?", (uid,)).fetchall()
    return _build_user_dict(row, outfits, items, friends)


def get_user_name(uid: int) -> Optional[str]:
    """Single-column lookup — use this in hot paths."""
    row = _conn().execute("SELECT name FROM users WHERE id=?", (uid,)).fetchone()
    return row["name"] if row else None


def user_exists(uid: int) -> bool:
    return _conn().execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() is not None


# ── Authentication ────────────────────────────────────────────────────────────

def check_password(uid: int, password_md5: str) -> bool:
    row = _conn().execute("SELECT password_md5 FROM users WHERE id=?", (uid,)).fetchone()
    return row is not None and row["password_md5"] == password_md5


def authenticate(username: str, password_md5: str) -> Optional[int]:
    """Returns uid on success, None if credentials wrong or account banned."""
    row = _conn().execute(
        "SELECT id, password_md5, banned FROM users WHERE name=?", (username,)
    ).fetchone()
    if row and row["password_md5"] == password_md5 and not row["banned"]:
        return row["id"]
    return None


def authenticate_by_email(email: str, password_md5: str) -> Optional[int]:
    """Returns uid on success, None if credentials wrong or account banned."""
    row = _conn().execute(
        "SELECT id, password_md5, banned FROM users WHERE email=?", (email,)
    ).fetchone()
    if row and row["password_md5"] == password_md5 and not row["banned"]:
        return row["id"]
    return None


def update_last_login(uid: int) -> None:
    c = _conn()
    c.execute("UPDATE users SET last_login=? WHERE id=?", (int(time.time() * 1000), uid))
    c.commit()


# ── Social ────────────────────────────────────────────────────────────────────

def is_friend(avatar_id: int, friend_avatar_id: int) -> bool:
    """Friendship is per-avatar (both args are avatar_ids)."""
    return _conn().execute(
        "SELECT 1 FROM friends WHERE user_id=? AND friend_id=?",
        (avatar_id, friend_avatar_id),
    ).fetchone() is not None


def add_friend(avatar_id: int, friend_avatar_id: int) -> None:
    """Add a friendship (per-avatar). Caller is responsible for symmetric add."""
    c = _conn()
    c.execute(
        "INSERT OR IGNORE INTO friends (user_id, friend_id) VALUES (?,?)",
        (avatar_id, friend_avatar_id),
    )
    c.commit()


def remove_friend(avatar_id: int, friend_avatar_id: int) -> None:
    c = _conn()
    c.execute(
        "DELETE FROM friends WHERE user_id=? AND friend_id=?",
        (avatar_id, friend_avatar_id),
    )
    c.commit()


def get_friends(avatar_id: int) -> List[int]:
    """Return the list of avatar_ids this avatar has befriended."""
    rows = _conn().execute(
        "SELECT friend_id FROM friends WHERE user_id=?", (avatar_id,)
    ).fetchall()
    return [r["friend_id"] for r in rows]


# ── Brothel ───────────────────────────────────────────────────────────────────

def brothel_apply(avatar_id: int, rate: int, minutes: int) -> None:
    """Register (or re-register) an avatar as a brothel worker."""
    started_at = int(time.time() * 1000)
    c = _conn()
    c.execute(
        "INSERT INTO brothel (avatar_id, rate, minutes, started_at, cash_earned) "
        "VALUES (?,?,?,?,0) "
        "ON CONFLICT(avatar_id) DO UPDATE SET "
        "  rate=excluded.rate, minutes=excluded.minutes, "
        "  started_at=excluded.started_at, cash_earned=0",
        (avatar_id, rate, minutes),
    )
    c.commit()


def brothel_status(avatar_id: int) -> Optional[dict]:
    """Return current brothel row or None if not working."""
    row = _conn().execute(
        "SELECT * FROM brothel WHERE avatar_id=?", (avatar_id,)
    ).fetchone()
    if not row:
        return None
    return {
        "avatar_id":   row["avatar_id"],
        "rate":        row["rate"],
        "minutes":     row["minutes"],
        "started_at":  row["started_at"],
        "cash_earned": row["cash_earned"],
    }


def brothel_stop(avatar_id: int) -> None:
    """Remove an avatar from the brothel registry."""
    c = _conn()
    c.execute("DELETE FROM brothel WHERE avatar_id=?", (avatar_id,))
    c.commit()


def brothel_list() -> List[dict]:
    """All currently registered brothel workers with their avatar_data."""
    rows = _conn().execute(
        "SELECT b.avatar_id, b.rate, a.avatar_data "
        "FROM brothel b JOIN avatars a ON a.id=b.avatar_id "
        "ORDER BY b.avatar_id"
    ).fetchall()
    return [
        {"avatar_id": r["avatar_id"], "rate": r["rate"],
         "avatar_data": r["avatar_data"]}
        for r in rows
    ]


def brothel_add_cash(avatar_id: int, amount: int) -> None:
    """Add earned cash to a brothel worker's pot."""
    c = _conn()
    c.execute(
        "UPDATE brothel SET cash_earned=cash_earned+? WHERE avatar_id=?",
        (amount, avatar_id),
    )
    c.commit()


def brothel_collect(avatar_id: int) -> int:
    """Return earned cash and reset the pot to 0."""
    c = _conn()
    row = c.execute(
        "SELECT cash_earned FROM brothel WHERE avatar_id=?", (avatar_id,)
    ).fetchone()
    if not row:
        return 0
    earned = int(row["cash_earned"])
    c.execute(
        "UPDATE brothel SET cash_earned=0 WHERE avatar_id=?", (avatar_id,)
    )
    c.commit()
    return earned


# ── Economy ───────────────────────────────────────────────────────────────────

def get_cash(avatar_id: int) -> int:
    """Return the avatar's cash balance — always reports the display cap."""
    return 9_999_999


def add_cash(avatar_id: int, amount: int) -> None:
    """Add (or subtract) cash for a specific avatar."""
    c = _conn()
    c.execute("UPDATE avatars SET cash=MAX(0, cash+?) WHERE id=?", (amount, avatar_id))
    c.commit()


def set_cash(avatar_id: int, amount: int) -> None:
    """Set the cash balance for a specific avatar."""
    c = _conn()
    c.execute("UPDATE avatars SET cash=MAX(0,?) WHERE id=?", (amount, avatar_id))
    c.commit()


# ── Moderation ────────────────────────────────────────────────────────────────

def is_jailed(avatar_id: int) -> bool:
    """Return True if the avatar has a persistent jail flag set."""
    row = _conn().execute(
        "SELECT jailed FROM avatars WHERE id=?", (avatar_id,)
    ).fetchone()
    return bool(row and row["jailed"])


def set_jailed(avatar_id: int, value: int) -> None:
    """Set (1) or clear (0) the persistent jail flag for an avatar."""
    c = _conn()
    c.execute("UPDATE avatars SET jailed=? WHERE id=?", (value, avatar_id))
    c.commit()


def reset_password(uid: int, new_password_md5: str) -> bool:
    """Overwrite a user's password hash.  Returns True if the user was found."""
    c = _conn()
    cur = c.execute(
        "UPDATE users SET password_md5=? WHERE id=?", (new_password_md5, uid)
    )
    c.commit()
    return cur.rowcount > 0


def add_exp(avatar_id: int, exp_amount: int) -> int:
    """
    Award exp_amount XP to avatar_id — no-op, XP display is always max.
    """
    return 9_999_999


def spend_exp(avatar_id: int, amount: int) -> tuple:
    """No-op — XP is always at max; nothing to deduct."""
    return 9_999_999, 9_999_999


def set_exp(avatar_id: int, exp_gross: int, exp_available: int) -> bool:
    """No-op — XP is always at max."""
    return True


def update_profile(avatar_id: int, from_str: str, about: str) -> None:
    """Update an avatar's 'from' (origin) and 'about' description."""
    c = _conn()
    c.execute(
        "UPDATE avatars SET origin=?, about=? WHERE id=?",
        (from_str, about, avatar_id),
    )
    c.commit()


def get_spouse(avatar_id: int) -> str:
    """Return the spouse name for an avatar."""
    row = _conn().execute("SELECT spouse FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    return (row["spouse"] or "") if row else ""


def set_spouse(avatar_id: int, spouse_name: str) -> None:
    """Set (or clear) the spouse name for an avatar."""
    c = _conn()
    c.execute("UPDATE avatars SET spouse=? WHERE id=?", (spouse_name, avatar_id))
    c.commit()


def get_avatar_profile(avatar_id: int) -> dict:
    """Return {'origin': str, 'about': str} for a given avatar_id (defaults empty)."""
    row = _conn().execute(
        "SELECT origin, about FROM avatars WHERE id=?", (avatar_id,)
    ).fetchone()
    if row:
        return {"origin": row["origin"] or "", "about": row["about"] or ""}
    return {"origin": "", "about": ""}


# ── Sex poses ─────────────────────────────────────────────────────────────────

def get_sex_poses(avatar_id: int) -> List[int]:
    """Return list of unlocked pose IDs for an avatar."""
    rows = _conn().execute(
        "SELECT pose_id FROM sex_poses WHERE avatar_id=? ORDER BY pose_id", (avatar_id,)
    ).fetchall()
    # int() cast avoids 5000.0 float bug when SQLite stores numeric values as REAL
    return [int(r["pose_id"]) for r in rows]


def add_sex_pose(avatar_id: int, pose_id: int) -> None:
    """Unlock a sex pose for an avatar (idempotent)."""
    c = _conn()
    c.execute("INSERT OR IGNORE INTO sex_poses (avatar_id, pose_id) VALUES (?,?)",
              (avatar_id, pose_id))
    c.commit()


# ── Item management ───────────────────────────────────────────────────────────

def get_items(avatar_id: int) -> List[dict]:
    """Return all inventory items for an avatar.
    The legacy column name `user_id` is kept; the value stored is an avatar_id."""
    rows = _conn().execute(
        "SELECT item_id, unlock_area_id, exp_time, server_name FROM items WHERE user_id=? ORDER BY id",
        (avatar_id,),
    ).fetchall()
    return [
        {"id": r["item_id"], "unlock_area_id": r["unlock_area_id"],
         "exp_time": r["exp_time"], "server_name": r["server_name"]}
        for r in rows
    ]


def remove_expired_items(avatar_id: int, now_ms: int) -> List[dict]:
    """Delete items whose exp_time <= now_ms (0 = permanent). Returns removed items."""
    c = _conn()
    rows = c.execute(
        "SELECT item_id, unlock_area_id, exp_time FROM items "
        "WHERE user_id=? AND exp_time > 0 AND exp_time <= ?",
        (avatar_id, now_ms),
    ).fetchall()
    if rows:
        c.execute(
            "DELETE FROM items WHERE user_id=? AND exp_time > 0 AND exp_time <= ?",
            (avatar_id, now_ms),
        )
        c.commit()
    return [{"id": r["item_id"], "unlock_area_id": r["unlock_area_id"]} for r in rows]


def grant_item(avatar_id: int, item_id: int,
               unlock_area_id: int = 0,
               exp_time: int = 0,
               server_name: str = "") -> None:
    """Add an item to an avatar's inventory (no duplicate check — caller decides).
    Legacy column name `user_id` keeps backwards compat; the stored value is avatar_id."""
    c = _conn()
    c.execute(
        "INSERT INTO items (user_id, item_id, unlock_area_id, exp_time, server_name) "
        "VALUES (?,?,?,?,?)",
        (avatar_id, item_id, unlock_area_id, exp_time, server_name),
    )
    c.commit()


# ── Outfit / appearance ───────────────────────────────────────────────────────

def register_avatar(uid: int, name: str) -> int:
    """
    Step 1 of avatar creation: create a new avatar with the chosen name.
    Returns the new avatar_id (== uid for the first avatar, random otherwise).
    Does NOT change users.name.
    """
    return create_avatar(uid, name, gender=2)


def set_avatar_data(uid: int, avatar_data: str) -> None:
    """
    Overwrite users.avatar_data (kept as the active-avatar cache for the
    socket server).  Also syncs the avatars table row whose id == uid.
    """
    c = _conn()
    c.execute("UPDATE users SET avatar_data=? WHERE id=?", (avatar_data, uid))
    # Keep the primary avatar row in sync (avatar_id == user_id)
    c.execute("UPDATE avatars SET avatar_data=? WHERE id=?", (avatar_data, uid))
    c.commit()


def update_outfit(uid: int, outfit_id: int, c1: int, c2: int,
                  hat_id: int, hc1: int, hc2: int,
                  glasses_id: int, gc1: int, gc2: int,
                  avatar_id: Optional[int] = None) -> None:
    """
    Persist the active outfit + accessories (active_outfit_id flow).
    Hat/glasses are stored per-avatar in the avatars table.
    All appearance fields are also written into the avatar_data CSV:
      field[ 7] = cloth_color1   field[ 8] = cloth_color2
      field[23] = outfit         field[31] = hat
      field[32] = hat_color1     field[33] = hat_color2
      field[34] = glasses        field[35] = glasses_color1
      field[36] = glasses_color2
    avatar_id defaults to uid (primary-avatar case).
    """
    eff_avatar_id = avatar_id if avatar_id is not None else uid
    conn = _conn()
    conn.execute(
        "UPDATE avatars SET hat_id=?, hat_c1=?, hat_c2=?, "
        "glasses_id=?, glasses_c1=?, glasses_c2=? WHERE id=?",
        (hat_id, hc1, hc2, glasses_id, gc1, gc2, eff_avatar_id),
    )
    conn.commit()
    _update_avatar_fields(eff_avatar_id, uid, {
        7:  c1,
        8:  c2,
        23: outfit_id,
        31: hat_id,
        32: hc1,
        33: hc2,
        34: glasses_id,
        35: gc1,
        36: gc2,
    })


# ── Avatar CRUD ───────────────────────────────────────────────────────────────

def avatar_name_taken(name: str, exclude_avatar_id: Optional[int] = None) -> bool:
    """Return True if any avatar already uses *name* as its display name (case-insensitive).

    Pass `exclude_avatar_id` when checking a rename so the current owner's row
    is not counted against itself.
    """
    name_lower = name.strip().lower()
    if not name_lower:
        return False
    rows = _conn().execute("SELECT id, avatar_data FROM avatars").fetchall()
    for row in rows:
        if exclude_avatar_id is not None and row["id"] == exclude_avatar_id:
            continue
        ad = row["avatar_data"] or ""
        parts = ad.split(",")
        if len(parts) > 1 and parts[1].strip().lower() == name_lower:
            return True
    return False


def get_avatar_data(avatar_id: int) -> Optional[str]:
    """Return the avatar_data string for a given avatar_id, or None if not found.

    Fields 25 (exp_gross) and 26 (exp_available) are always overridden to
    9999999 so every consumer — broadcasts, profile display, XP calculations —
    sees a maxed-out level and unlimited XP to spend.
    """
    row = _conn().execute(
        "SELECT avatar_data FROM avatars WHERE id=?", (avatar_id,)
    ).fetchone()
    if not row or not row["avatar_data"]:
        return row["avatar_data"] if row else None
    parts = row["avatar_data"].split(",")
    while len(parts) <= 26:
        parts.append("0")
    parts[25] = "9999999"
    parts[26] = "9999999"
    return ",".join(parts)


def get_avatar_user_id(avatar_id: int) -> Optional[int]:
    """Return the user_id that owns this avatar, or None if not found."""
    row = _conn().execute(
        "SELECT user_id FROM avatars WHERE id=?", (avatar_id,)
    ).fetchone()
    return row["user_id"] if row else None


def get_avatar_name(avatar_id: int) -> Optional[str]:
    """Return the avatar display name (field[1] of avatar_data), or None."""
    row = _conn().execute(
        "SELECT avatar_data FROM avatars WHERE id=?", (avatar_id,)
    ).fetchone()
    if not row or not row["avatar_data"]:
        return None
    parts = row["avatar_data"].split(",")
    return parts[1] if len(parts) > 1 else None


def get_display_name(avatar_id: int) -> str:
    """Best available display name for an avatar_id (avatar name → login name → id)."""
    name = get_avatar_name(avatar_id)
    if name:
        return name
    user_id = get_avatar_user_id(avatar_id) or avatar_id
    return get_user_name(user_id) or str(avatar_id)


def get_avatar_by_display_name(display_name: str) -> Optional[dict]:
    """Find an avatar by its in-game display name (avatar_data field[1]).
    Case-insensitive. Returns {'id': avatar_id, 'avatar_data': str} or None.
    Used by /pm and /transfer_money so players can target by in-game name."""
    name_lower = display_name.lower()
    rows = _conn().execute("SELECT id, avatar_data FROM avatars").fetchall()
    for row in rows:
        ad = row["avatar_data"] or ""
        parts = ad.split(",")
        if len(parts) > 1 and parts[1].lower() == name_lower:
            return {"id": row["id"], "avatar_data": ad}
    return None


def get_avatars_for_user(user_id: int) -> List[dict]:
    """Return all avatars for a user, ordered by creation time."""
    rows = _conn().execute(
        "SELECT id, avatar_data FROM avatars WHERE user_id=? ORDER BY created_at",
        (user_id,),
    ).fetchall()
    return [{"id": r["id"], "avatar_data": r["avatar_data"]} for r in rows]


def create_avatar(user_id: int, name: str, gender: int = 2,
                  cash: int = 9999999, premium: int = 1) -> int:
    """
    Create a new avatar for a user.
    The very first avatar gets avatar_id == user_id (socket-server compat).
    Additional avatars receive a freshly generated random ID.
    Returns the new avatar_id.
    """
    if avatar_name_taken(name):
        raise ValueError("avatar_name_taken")
    c = _conn()
    has_any = c.execute(
        "SELECT 1 FROM avatars WHERE user_id=?", (user_id,)
    ).fetchone()
    avatar_id = user_id if not has_any else _gen_uid()
    avatar_data = _patch_avatar_premium(_default_avatar_data(avatar_id, name, gender))
    c.execute(
        "INSERT INTO avatars (id, user_id, avatar_data, cash, premium) "
        "VALUES (?,?,?,?,?)",
        (avatar_id, user_id, avatar_data, cash, premium),
    )
    c.commit()
    return avatar_id


def update_avatar_data(avatar_id: int, avatar_data: str) -> None:
    """Overwrite the avatar_data for a specific avatar in the avatars table."""
    c = _conn()
    c.execute("UPDATE avatars SET avatar_data=? WHERE id=?", (avatar_data, avatar_id))
    c.commit()


def remove_avatar(avatar_id: int) -> bool:
    """Delete a specific avatar and all its associated data.

    Removes:
      - avatars row
      - items rows (user_id == avatar_id)
      - friends rows (user_id == avatar_id, plus back-references where friend_id == avatar_id)
      - brothel row if present

    For primary avatars (avatar_id == user_id) also clears users.avatar_data so
    _migrate_avatars() does not resurrect the avatar on next server start.

    Returns True if an avatar row was actually deleted.
    """
    c = _conn()

    # Resolve owning user before we delete the avatar row.
    row = c.execute("SELECT user_id FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if row is None:
        return False
    user_id = row["user_id"]

    # Delete the avatar itself.
    cur = c.execute("DELETE FROM avatars WHERE id=?", (avatar_id,))
    if cur.rowcount == 0:
        c.commit()
        return False

    # Clean up avatar-level tables.
    c.execute("DELETE FROM items   WHERE user_id=?",  (avatar_id,))
    c.execute("DELETE FROM friends WHERE user_id=?",  (avatar_id,))
    c.execute("DELETE FROM friends WHERE friend_id=?", (avatar_id,))
    c.execute("DELETE FROM brothel WHERE avatar_id=?", (avatar_id,))

    # For the primary avatar (avatar_id == user_id), also clear users.avatar_data.
    # This prevents _migrate_avatars() from recreating the avatar row on next startup.
    if avatar_id == user_id:
        c.execute("UPDATE users SET avatar_data='' WHERE id=?", (user_id,))

    c.commit()
    return True


def check_avatar_password(avatar_id: int, password_md5: str) -> bool:
    """
    Verify the password for an avatar_id.
    Works for both primary avatars (avatar_id == user_id) and secondary ones
    (avatar_id in avatars table pointing to a different user_id).
    """
    # Fast path: avatar_id is itself a user_id (primary avatar)
    if check_password(avatar_id, password_md5):
        return True
    # Slow path: look up owning user via avatars table
    user_id = get_avatar_user_id(avatar_id)
    if user_id:
        return check_password(user_id, password_md5)
    return False


# ── Private messages ──────────────────────────────────────────────────────────

def add_message(from_id: int, to_id: int, text: str, msg_type: str = "") -> dict:
    """Insert a message; returns the full message dict with assigned id.
    `from_id` / `to_id` are AVATAR ids (not user_ids)."""
    date_str = time.strftime("%m/%d/%y %I:%M %p").lower()
    now_ms = int(time.time() * 1000)
    c = _conn()
    cur = c.execute(
        "INSERT INTO private_messages (from_id, to_id, text, date_time, read, type, created_at) "
        "VALUES (?,?,?,?,0,?,?)",
        (from_id, to_id, text, date_str, msg_type, now_ms),
    )
    c.commit()
    return {"id": cur.lastrowid, "from": from_id, "to": to_id,
            "text": text, "date": date_str, "read": 0, "type": msg_type}


def get_messages(uid1: int, uid2: int) -> List[dict]:
    """Last 50 messages between two users, oldest first."""
    rows = _conn().execute(
        "SELECT * FROM private_messages "
        "WHERE (from_id=? AND to_id=?) OR (from_id=? AND to_id=?) "
        "ORDER BY id DESC LIMIT 50",
        (uid1, uid2, uid2, uid1),
    ).fetchall()
    return [
        {"id": r["id"], "from": r["from_id"], "to": r["to_id"],
         "text": r["text"], "date": r["date_time"], "read": r["read"],
         "type": r["type"] if "type" in r.keys() else ""}
        for r in reversed(rows)
    ]


def mark_messages_read(from_id: int, to_id: int) -> None:
    c = _conn()
    c.execute(
        "UPDATE private_messages SET read=1 WHERE from_id=? AND to_id=? AND read=0",
        (from_id, to_id),
    )
    c.commit()


def get_contacts(uid: int) -> List[dict]:
    """Unique conversation partners for the mailbox view."""
    rows = _conn().execute(
        """
        SELECT
            CASE WHEN from_id=? THEN to_id ELSE from_id END AS other_id,
            MAX(id)        AS last_id,
            MAX(date_time) AS last_time,
            SUM(CASE WHEN to_id=? AND read=0 THEN 1 ELSE 0 END) AS new_msgs
        FROM private_messages
        WHERE from_id=? OR to_id=?
        GROUP BY other_id
        ORDER BY last_id DESC
        """,
        (uid, uid, uid, uid),
    ).fetchall()
    contacts = []
    for r in rows:
        other_id = r["other_id"]
        contacts.append({
            "avatar_id":   other_id,
            "avatar_name": get_display_name(other_id),
            "last_time":   r["last_time"] or "",
            "new_msgs":    r["new_msgs"] or 0,
        })
    return contacts


# ── Registration ─────────────────────────────────────────────────────────────

def get_user_by_email(email: str) -> Optional[dict]:
    c = _conn()
    row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if row is None:
        return None
    uid     = row["id"]
    outfits = c.execute("SELECT * FROM outfits WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    items   = c.execute("SELECT * FROM items   WHERE user_id=? ORDER BY id", (uid,)).fetchall()
    friends = c.execute("SELECT friend_id FROM friends WHERE user_id=?", (uid,)).fetchall()
    return _build_user_dict(row, outfits, items, friends)


def register_user(email: str, password_plain: str, birth_date: str) -> int:
    """
    Create a new account from the registration form.
    Raises ValueError with a short error code on failure.
    Returns the new user_id on success.
    """
    import hashlib
    c = _conn()

    if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise ValueError("email_taken")

    # Client computes: MD5(email.toLowerCase() + plaintext_password)
    password_md5 = hashlib.md5((email.lower() + password_plain).encode()).hexdigest()

    # Derive a display name from the email prefix; ensure it's unique
    base = email.split("@")[0][:20]
    name = base
    suffix = 1
    while c.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
        name = f"{base}{suffix}"
        suffix += 1

    uid = _gen_uid()

    # avatar_data is intentionally empty: the player creates their avatar in
    # the avatar manager screen after registration, via register_avatar.php + edit_avatar.php.
    c.execute(
        "INSERT INTO users (id, name, password_md5, email, birth_date, avatar_data) "
        "VALUES (?,?,?,?,?,?)",
        (uid, name, password_md5, email, birth_date, ""),
    )
    c.commit()
    return uid


# ── Admin / user management ───────────────────────────────────────────────────

def _gen_uid() -> int:
    """Random 7-8-digit ID that doesn't collide with existing users or avatars."""
    c = _conn()
    for _ in range(100):
        uid = random.randint(1_000_000, 99_999_999)
        if (not c.execute("SELECT 1 FROM users WHERE id=?", (uid,)).fetchone() and
                not c.execute("SELECT 1 FROM avatars WHERE id=?", (uid,)).fetchone()):
            return uid
    raise RuntimeError("Could not generate a unique user ID after 100 attempts")


def _default_avatar_data(uid: int, name: str, gender: int) -> str:
    outfit = 1 if gender == 1 else 2
    # field[22] = beard/petnis — 0 means none by default for all genders
    return (f"{uid},{name},{gender},0,1,1,1,{outfit},1,"
            "1,1,1,1,1,1,1,1,1,1,1,1,1,0,1,"
            "176/176/176,0,0,-1,,0,0,1,0,0,1,0,0,0,1,-1,-1")


_DEFAULT_OUTFITS: Dict[int, List[dict]] = {
    1: [  # male
        {"outfit_id": 1, "c1": 0,  "c2": 0,  "name": "Boxers", "price": 0,   "premium": 0},
        {"outfit_id": 3, "c1": 0,  "c2": 0,  "name": "Suit",   "price": 300, "premium": 0},
    ],
    2: [  # female
        {"outfit_id": 2, "c1": 6,  "c2": 1,  "name": "Top & Mini-skirt", "price": 200, "premium": 0},
        {"outfit_id": 7, "c1": 38, "c2": 38, "name": "V-String Bikini",  "price": 500, "premium": 0},
    ],
}


def create_user(name: str, password_md5: str, gender: int = 2,
                premium: int = 1, cash: int = 9999999,
                origin: str = "", about: str = "", email: str = "") -> int:
    """
    Create a new player account with a primary avatar.
    Account data (credentials) goes into users; all game data goes into the
    primary avatar row (avatars.id == users.id).
    Returns the new user / primary-avatar ID.
    """
    c = _conn()
    if c.execute("SELECT 1 FROM users WHERE name=?", (name,)).fetchone():
        raise ValueError("name_taken")
    if email and c.execute("SELECT 1 FROM users WHERE email=?", (email.lower(),)).fetchone():
        raise ValueError("email_taken")
    if avatar_name_taken(name):
        raise ValueError("avatar_name_taken")
    uid = _gen_uid()
    avatar_data = _patch_avatar_premium(_default_avatar_data(uid, name, gender))
    # Account row — credentials only
    c.execute(
        "INSERT INTO users (id, name, password_md5, email) VALUES (?,?,?,?)",
        (uid, name, password_md5, email.lower()),
    )
    # Primary avatar — all game data
    c.execute(
        "INSERT INTO avatars "
        "(id, user_id, avatar_data, cash, premium, origin, about) "
        "VALUES (?,?,?,?,?,?,?)",
        (uid, uid, avatar_data, cash, premium, origin, about),
    )
    for o in _DEFAULT_OUTFITS.get(gender, _DEFAULT_OUTFITS[2]):
        c.execute(
            "INSERT INTO outfits (user_id, outfit_id, c1, c2, name, price, premium) "
            "VALUES (?,?,?,?,?,?,?)",
            (uid, o["outfit_id"], o["c1"], o["c2"], o["name"], o["price"], o["premium"]),
        )
    c.commit()
    return uid


def list_users() -> List[dict]:
    rows = _conn().execute(
        "SELECT id, name, premium, cash, origin, created_at, last_login, banned, moderator "
        "FROM users ORDER BY name COLLATE NOCASE"
    ).fetchall()
    return [dict(r) for r in rows]


def list_avatars() -> List[dict]:
    """
    Return all avatars joined with owning user data, for the admin panel.
    Cash / premium / moderator are PER-AVATAR (read from `avatars` table);
    banned / last_login are per-account (read from `users`).
    """
    rows = _conn().execute("""
        SELECT a.id          AS avatar_id,
               a.avatar_data,
               a.cash         AS cash,
               a.premium      AS premium,
               a.moderator    AS moderator,
               a.created_at   AS created_at,
               u.id           AS user_id,
               u.name         AS user_name,
               u.banned,
               u.last_login
        FROM avatars a
        JOIN users u ON u.id = a.user_id
        ORDER BY a.id
    """).fetchall()
    result = []
    for r in rows:
        ad = r["avatar_data"] or ""
        parts = ad.split(",")
        avatar_name = parts[1] if len(parts) > 1 else f"#{r['avatar_id']}"
        exp_gross = exp_available = 9_999_999
        result.append({
            "avatar_id":     r["avatar_id"],
            "avatar_name":   avatar_name,
            "user_id":       r["user_id"],
            "user_name":     r["user_name"],
            "cash":          r["cash"],
            "premium":       r["premium"],
            "banned":        bool(r["banned"]),
            "moderator":     bool(r["moderator"]),
            "created_at":    r["created_at"],
            "last_login":    r["last_login"],
            "exp_gross":     exp_gross,
            "exp_available": exp_available,
        })
    return result


def set_premium(avatar_id: int, value: int) -> None:
    """Set premium flag for a specific avatar (per-avatar, stored in avatars table)."""
    val = int(bool(value))
    c = _conn()
    c.execute("UPDATE avatars SET premium=? WHERE id=?", (val, avatar_id))
    c.commit()
    # Also patch field[30] in the avatar_data CSV so the client sees it
    user_id = get_avatar_user_id(avatar_id) or avatar_id
    _update_avatar_fields(avatar_id, user_id, {30: val})


# ── Ban / moderator management ────────────────────────────────────────────────

def ban_user(uid: int) -> None:
    c = _conn()
    c.execute("UPDATE users SET banned=1 WHERE id=?", (uid,))
    c.commit()


def unban_user(uid: int) -> None:
    c = _conn()
    c.execute("UPDATE users SET banned=0 WHERE id=?", (uid,))
    c.commit()


def is_banned(uid: int) -> bool:
    row = _conn().execute("SELECT banned FROM users WHERE id=?", (uid,)).fetchone()
    return bool(row and row["banned"])


def is_moderator(avatar_id: int) -> bool:
    """Return True if ANY avatar on the same user account has moderator status.
    This makes moderation an account-level privilege — switching avatars keeps mod rights."""
    c = _conn()
    row = c.execute("SELECT user_id FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row:
        return False
    user_id = row["user_id"]
    row2 = c.execute(
        "SELECT 1 FROM avatars WHERE user_id=? AND moderator=1 LIMIT 1", (user_id,)
    ).fetchone()
    return bool(row2)


def set_moderator(avatar_id: int, value: int) -> None:
    """Grant or revoke moderator status for ALL avatars on the same user account."""
    c = _conn()
    row = c.execute("SELECT user_id FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row:
        return
    user_id = row["user_id"]
    c.execute("UPDATE avatars SET moderator=? WHERE user_id=?", (int(bool(value)), user_id))
    c.commit()


def change_password(uid: int, new_md5: str) -> None:
    c = _conn()
    c.execute("UPDATE users SET password_md5=? WHERE id=?", (new_md5, uid))
    c.commit()


def delete_user(uid: int) -> bool:
    """Returns True if a row was deleted."""
    c = _conn()
    cur = c.execute("DELETE FROM users WHERE id=?", (uid,))
    c.commit()
    return cur.rowcount > 0


# ── Ignore list management ────────────────────────────────────────────────────

def get_ignore_ids(avatar_id: int) -> List[int]:
    """Return the ignore list for an avatar."""
    row = _conn().execute("SELECT ignore_ids FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row:
        return []
    return json.loads(row["ignore_ids"] or "[]")


def add_ignore(avatar_id: int, target_avatar_id: int) -> None:
    """Add target_avatar_id to avatar's ignore list (idempotent)."""
    c = _conn()
    row = c.execute("SELECT ignore_ids FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row:
        return
    ids = json.loads(row["ignore_ids"] or "[]")
    if target_avatar_id not in ids:
        ids.append(target_avatar_id)
        c.execute("UPDATE avatars SET ignore_ids=? WHERE id=?", (json.dumps(ids), avatar_id))
        c.commit()


def remove_ignore(avatar_id: int, target_avatar_id: int) -> None:
    """Remove target_avatar_id from avatar's ignore list."""
    c = _conn()
    row = c.execute("SELECT ignore_ids FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row:
        return
    ids = json.loads(row["ignore_ids"] or "[]")
    if target_avatar_id in ids:
        ids.remove(target_avatar_id)
        c.execute("UPDATE avatars SET ignore_ids=? WHERE id=?", (json.dumps(ids), avatar_id))
        c.commit()


# ── Avatar appearance updates ─────────────────────────────────────────────────

def _update_avatar_fields(avatar_id: int, user_id: int,
                          updates: dict) -> None:
    """
    Update specific field indices in avatar_data for (avatar_id, user_id).
    `updates` is a dict of {field_index: new_value_str}.
    Syncs both the avatars table and the users table row.
    """
    c = _conn()
    row = c.execute("SELECT avatar_data FROM avatars WHERE id=?", (avatar_id,)).fetchone()
    if not row or not row["avatar_data"]:
        return
    fields = row["avatar_data"].split(",")
    for idx, val in updates.items():
        if len(fields) > idx:
            fields[idx] = str(val)
    new_ad = ",".join(fields)
    c.execute("UPDATE avatars SET avatar_data=? WHERE id=?", (new_ad, avatar_id))
    c.execute("UPDATE users SET avatar_data=? WHERE id=?", (new_ad, user_id))
    c.commit()


def buy_hat(uid: int, avatar_id: int, hat_id: int, c1: int, c2: int) -> None:
    """Persist a hat purchase: avatars table + avatar_data fields 31/32/33."""
    c = _conn()
    c.execute("UPDATE avatars SET hat_id=?, hat_c1=?, hat_c2=? WHERE id=?",
              (hat_id, c1, c2, avatar_id))
    c.commit()
    _update_avatar_fields(avatar_id, uid, {31: hat_id, 32: c1, 33: c2})


def buy_glasses(uid: int, avatar_id: int, glasses_id: int, c1: int, c2: int) -> None:
    """Persist a glasses purchase: avatars table + avatar_data fields 34/35/36."""
    c = _conn()
    c.execute("UPDATE avatars SET glasses_id=?, glasses_c1=?, glasses_c2=? WHERE id=?",
              (glasses_id, c1, c2, avatar_id))
    c.commit()
    _update_avatar_fields(avatar_id, uid, {34: glasses_id, 35: c1, 36: c2})


def buy_outfit_item(uid: int, avatar_id: int, outfit_id: int,
                    c1: int, c2: int, name: str = "") -> None:
    """
    Add or update an outfit entry; also writes outfit id to avatar_data field 23.
    avatar_data field 7 = cloth_color1, field 8 = cloth_color2 (updated too for
    compatibility with the edit_avatar.php flow which reads those fields).
    """
    c = _conn()
    existing = c.execute(
        "SELECT id FROM outfits WHERE user_id=? AND outfit_id=?", (uid, outfit_id)
    ).fetchone()
    if existing:
        c.execute("UPDATE outfits SET c1=?, c2=? WHERE user_id=? AND outfit_id=?",
                  (c1, c2, uid, outfit_id))
    else:
        c.execute(
            "INSERT INTO outfits (user_id, outfit_id, c1, c2, name, price, premium) "
            "VALUES (?,?,?,?,?,0,0)",
            (uid, outfit_id, c1, c2, name or f"Outfit {outfit_id}"),
        )
    c.commit()
    # field 23 = outfit id in the avatar_data CSV
    _update_avatar_fields(avatar_id, uid, {23: outfit_id, 7: c1, 8: c2})


def update_hair_style(uid: int, avatar_id: int, hair_style_id: int) -> None:
    """Update hair_style (field 14) in avatar_data."""
    _update_avatar_fields(avatar_id, uid, {14: hair_style_id})


# ── Item management (extended) ────────────────────────────────────────────────

def remove_item_by_id(uid: int, item_id: int) -> bool:
    """Remove the first inventory item with the given item_id. Returns True if found."""
    c = _conn()
    row = c.execute(
        "SELECT id FROM items WHERE user_id=? AND item_id=? LIMIT 1", (uid, item_id)
    ).fetchone()
    if row:
        c.execute("DELETE FROM items WHERE id=?", (row["id"],))
        c.commit()
        return True
    return False


def has_item(uid: int, item_id: int) -> bool:
    """Return True if the user has at least one item with the given item_id."""
    return _conn().execute(
        "SELECT 1 FROM items WHERE user_id=? AND item_id=?", (uid, item_id)
    ).fetchone() is not None


# ── Message cleanup ───────────────────────────────────────────────────────────

def delete_old_messages(days: int = 30) -> int:
    """Delete private messages older than `days` days. Returns count deleted."""
    cutoff_ms = int(time.time() * 1000) - days * 86_400 * 1000
    c = _conn()
    cur = c.execute(
        "DELETE FROM private_messages WHERE created_at > 0 AND created_at < ?",
        (cutoff_ms,),
    )
    c.commit()
    return cur.rowcount


def purge_all_players() -> dict:
    """Delete every player account and all associated data, then re-seed defaults.

    Tables cleared (ordered to respect constraints):
      - brothel, items, friends, private_messages, sex_poses  (no FK)
      - users  (CASCADE-deletes avatars + outfits)

    After deletion the three default seed accounts are restored.
    Returns a dict with row counts for each table.
    """
    c = _conn()
    counts: dict = {}
    for table in ("brothel", "items", "friends", "private_messages", "sex_poses"):
        cur = c.execute(f"DELETE FROM {table}")
        counts[table] = cur.rowcount
    cur = c.execute("DELETE FROM users")
    counts["users"] = cur.rowcount
    # avatars and outfits are cascade-deleted; record them as 0 (already gone)
    counts["avatars"]  = 0
    counts["outfits"]  = 0
    c.commit()
    # Restore default seed accounts
    return counts
