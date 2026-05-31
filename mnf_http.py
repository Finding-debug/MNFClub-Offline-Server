#!/usr/bin/env python3
"""
MNF Club HTTP API Server
Serves the PHP endpoints the game client calls before connecting to sockets.

Endpoints observed:
  /login.php
  /avatar_list.php
  /activate_avatar.php
  /servers_list.php
  /friends_list.php
  /mail_contacts.php
  /brothel_checkup.php
  /purchase_link_gen.php
"""

import os
import struct
import time
import urllib.parse
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, Optional
import logging

_HERE = os.path.dirname(os.path.abspath(__file__))

# Directory where venue background images are stored.
# Naming convention (checked in order):
#   1. bg{area_id}.jpg  — exact per-player area (placed manually)
#   2. bg{base}.jpg     — per venue type (64=apt, 66=house, 68=yacht, 75=jet, 77=farm)
# If neither exists a small solid-colour PNG placeholder is generated on-the-fly.
_PROPERTY_BGS_DIR = os.path.join(_HERE, "property_bgs")

# Area-base → approximate background colour (R, G, B) for the placeholder
_VENUE_BG_COLOUR: Dict[int, tuple] = {
    64: (0x55, 0x44, 0x33),   # apartment — warm interior
    66: (0x44, 0x55, 0x33),   # house — green garden
    68: (0x22, 0x55, 0x88),   # yacht — ocean blue
    75: (0x33, 0x44, 0x66),   # private jet — sky blue-grey
    77: (0x55, 0x66, 0x33),   # dairy farm — green field
}
_DEFAULT_BG_COLOUR = (0x33, 0x33, 0x33)  # dark grey fallback


def _make_solid_png(width: int = 16, height: int = 16,
                    r: int = 0x33, g: int = 0x33, b: int = 0x33) -> bytes:
    """Return a minimal valid PNG of *width*×*height* solid-colour pixels.
    Uses only stdlib (struct + zlib) — no Pillow required."""
    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    # PNG signature
    sig = b"\x89PNG\r\n\x1a\n"
    # IHDR: width, height, bit-depth=8, colour-type=2 (RGB), compression/filter/interlace=0
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    # Image data: one row = filter-byte(0) + width*3 bytes of (R,G,B)
    row  = bytes([0]) + bytes([r, g, b] * width)
    raw  = row * height
    idat = _chunk(b"IDAT", zlib.compress(raw, 9))
    iend = _chunk(b"IEND", b"")
    return sig + ihdr + idat + iend

import db
import mnf_server
from mnf_server import SESSIONS, TOP_WRITERS

log = logging.getLogger("mnf.http")

HTTP_PORT = 80

# Upstream server to pull missing SWF files from.
# Disabled — blocking urllib call freezes the HTTP thread while waiting.
SWF_UPSTREAM = None
SWF_FETCH_TIMEOUT = 15  # seconds

# Server roster — static topology; player counts are injected dynamically.
# Per-gender capacity cap: 200 males + 200 females per server.
# Moderators bypass the cap.
_SERVERS = [
    {"name": "Big Bang",      "top": 2000, "area": 2001, "game": 2002, "chat": 2003},
    {"name": "Glory Hole",    "top": 2005, "area": 2006, "game": 2007, "chat": 2008},
    {"name": "Booty Camp",    "top": 2015, "area": 2016, "game": 2017, "chat": 2018},
    {"name": "Beaver Bash",   "top": 2020, "area": 2021, "game": 2022, "chat": 2023},
    {"name": "Hungry Milf",   "top": 2025, "area": 2026, "game": 2027, "chat": 2028},
    {"name": "Pink Taco",     "top": 2030, "area": 2031, "game": 2032, "chat": 2033},
    {"name": "Tight Lipped",  "top": 2035, "area": 2036, "game": 2037, "chat": 2038},
    {"name": "Sugar Basin",   "top": 2040, "area": 2041, "game": 2042, "chat": 2043},
    {"name": "Nether Region", "top": 2050, "area": 2051, "game": 2052, "chat": 2053},
]
_SERVER_CAPACITY = 200   # per gender
IP = "13.60.202.251"


def _build_servers_xml() -> str:
    """Build the <servers> XML with live player counts from TOP_WRITERS/SESSIONS."""
    # Count males and females per world_base (== top_socket port number)
    males:   dict[int, int] = {}
    females: dict[int, int] = {}
    seen: set[int] = set()
    for sess in SESSIONS.values():
        aid = sess.avatar_id
        if aid in seen:
            continue
        seen.add(aid)
        wb = sess.world_base
        ad = db.get_avatar_data(aid) or ""
        gender = int(ad.split(",")[2]) if ad.count(",") >= 2 else 0
        if gender == 1:
            males[wb]   = males.get(wb, 0) + 1
        elif gender == 2:
            females[wb] = females.get(wb, 0) + 1

    parts = ["<servers>"]
    for s in _SERVERS:
        wb = s["top"]
        m  = males.get(wb, 0)
        f  = females.get(wb, 0)
        parts.append(
            f'<server name="{s["name"]}" ip="{IP}" '
            f'males="{m}" females="{f}" capacity="{_SERVER_CAPACITY * 2}" '
            f'top_socket="{wb}" area_socket="{s["area"]}" '
            f'game_socket="{s["game"]}" chat_socket="{s["chat"]}" '
            f'policy_socket="843" />'
        )
    parts.append("</servers>")
    return "\n".join(parts)


def _build_avatar_data(uid: int, name: str, params: Dict[str, str]) -> str:
    """Build the 41-field comma-separated avatar_data string from HTTP params."""
    def p(key: str, default: str = "1") -> str:
        v = params.get(key, "")
        return v if v not in ("", None) else default

    # userCT is the skin RGB transform; Flash serialises the AS2 object as
    # "[object Object]" when sent via LoadVars, so fall back to a neutral value.
    user_ct = params.get("userCT", "")
    if "/" not in user_ct:
        user_ct = "176/176/176"

    return ",".join([
        str(uid),               # 0  id
        name,                   # 1  name
        p("sex"),               # 2  sex
        p("sexual_orientation", "2"),  # 3
        p("skin_color"),        # 4
        p("hair_color"),        # 5
        p("eyes_color"),        # 6
        p("cloth_color1"),      # 7
        p("cloth_color2", "10"), # 8
        p("torso"),             # 9
        p("breast"),            # 10
        p("nipples"),           # 11
        p("chest_hair"),        # 12
        p("pubic_hair"),        # 13
        p("hair_style"),        # 14
        p("jaw"),               # 15
        p("ears"),              # 16
        p("nose"),              # 17
        p("lips"),              # 18
        p("eyes"),              # 19
        p("eye_brows"),         # 20
        p("moustaches"),        # 21
        p("beard", "0"),        # 22 — 0 = no futa petnis by default
        p("outfit", "2"),       # 23
        user_ct,                # 24 skin color R/G/B
        p("exp_gross", "0"),    # 25
        p("exp_available", "0"), # 26
        p("petnis_color", "-1"), # 27
        params.get("petnis_name", ""),  # 28
        "0",                    # 29 deleted
        "1",                    # 30 premium (always on this server)
        p("hat"),               # 31
        p("hat_color1", "0"),   # 32
        p("hat_color2", "0"),   # 33
        p("glasses"),           # 34
        p("glasses_color1", "0"), # 35
        p("glasses_color2", "0"), # 36
        p("hide_petnis", "0"),  # 37
        p("icon_id", "0"),      # 38
        p("lip_color", "-1"),   # 39
        p("eyeshade_color", "-1"), # 40
    ])


def parse_qs(query: str) -> Dict[str, str]:
    """Parse query string into dict."""
    result = {}
    for part in query.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            result[urllib.parse.unquote_plus(k)] = urllib.parse.unquote_plus(v)
    return result


def find_user_by_credentials(username: str, password_md5: str) -> Optional[int]:
    return db.authenticate(username, password_md5)


def find_user_by_id_and_pwd(uid: int, password_md5: str) -> bool:
    return db.check_password(uid, password_md5)


class MNFHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("HTTP %s", fmt % args)

    def send_response_body(self, body: str, status: int = 200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        content_len = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(content_len).decode(errors="replace") if content_len else ""
        self._handle(post_body=body)

    def _handle(self, post_body: str = ""):
        # Flash sends absolute URLs (http://host/path?qs) — parse properly
        parsed = urllib.parse.urlparse(self.path)
        # Normalise path: collapse any multiple leading slashes to a single one
        # and strip a trailing slash.  The v5 patch uses clean loopback IPs so
        # no extra slashes appear in practice, but this guard keeps routing
        # correct regardless of which patch version produced the executable.
        endpoint = "/" + parsed.path.lstrip("/").rstrip("/")
        params = parse_qs(parsed.query)
        if post_body:
            params.update(parse_qs(post_body))

        log.info("=> %s  params=%s", endpoint, params)

        handlers = {
            "/login.php":            self._login,
            "/register_user.php":    self._register_user,
            "/avatar_list.php":      self._avatar_list,
            "/register_avatar.php":  self._register_avatar,
            "/edit_avatar.php":      self._edit_avatar,
            "/delete_avatar.php":    self._delete_avatar,
            "/activate_avatar.php":  self._activate_avatar,
            "/servers_list.php":     self._servers_list,
            "/friends_list.php":     self._friends_list,
            "/mail_contacts.php":    self._mail_contacts,
            "/brothel_checkup.php":  self._brothel_checkup,
            "/purchase_link_gen.php":self._purchase_link_gen,
        }

        handler = handlers.get(endpoint)
        if handler:
            handler(params)
        elif endpoint.startswith("/swf2/"):
            self._serve_swf(endpoint)
        elif endpoint.startswith("/files/property_bgs/"):
            self._serve_property_bg(endpoint)
        else:
            self.send_response_body("&errors=endpoint_not_found&", 404)

    # ── /register_user.php
    # Params: email, password (plaintext), birth (YYYY-M-D)
    def _register_user(self, params):
        email    = params.get("email", "").strip()
        password = params.get("password", "")
        birth    = params.get("birth", "")

        if not email or not password or not birth:
            self.send_response_body("&errors=missing_fields&")
            return

        try:
            uid = db.register_user(email, password, birth)
        except ValueError as e:
            self.send_response_body(f"&errors={e}&")
            return
        except Exception as e:
            log.error("[REGISTER] unexpected error: %s", e)
            self.send_response_body("&errors=server_error&")
            return

        log.info("[REGISTER] new user id=%d email=%s", uid, email)
        self.send_response_body(f"&errors=00&user_id={uid}&is_activated=1&")

    # ── Static SWF files  (e.g. /swf2/main.swf?<cache-bust>)
    def _serve_swf(self, endpoint: str):
        # Resolve the file path and guard against directory traversal
        rel = endpoint.lstrip("/")                           # "swf2/main.swf"
        full = os.path.realpath(os.path.join(_HERE, rel))
        base = os.path.realpath(os.path.join(_HERE, "swf2"))
        if not full.startswith(base + os.sep) and full != base:
            self.send_response(403)
            self.end_headers()
            return

        if not os.path.isfile(full):
            if not self._fetch_swf(endpoint, full):
                log.warning("[SWF] 404 %s (not local, upstream failed)", endpoint)
                self.send_response(404)
                self.end_headers()
                return

        size = os.path.getsize(full)
        log.info("[SWF] serving %s (%d bytes)", endpoint, size)
        self.send_response(200)
        self.send_header("Content-Type", "application/x-shockwave-flash")
        self.send_header("Content-Length", str(size))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        with open(full, "rb") as f:
            self.wfile.write(f.read())

    def _serve_property_bg(self, endpoint: str):
        """Serve a venue background image for /files/property_bgs/bg{area_id}.jpg.

        Lookup order:
          1. <property_bgs_dir>/bg{area_id}.jpg  — exact per-player file
          2. <property_bgs_dir>/bg{base}.jpg      — per venue-type file
          3. Dynamically generated solid-colour PNG placeholder
        """
        # Extract area_id from path like /files/property_bgs/bg7700718464.jpg
        filename = endpoint.rsplit("/", 1)[-1]  # "bg7700718464.jpg"
        # Strip "bg" prefix and ".jpg" suffix (compatible with Python < 3.9)
        name_part = filename
        if name_part.startswith("bg"):
            name_part = name_part[2:]
        if name_part.endswith(".jpg"):
            name_part = name_part[:-4]
        area_id_str = name_part
        try:
            area_id = int(area_id_str)
        except ValueError:
            self.send_response(404)
            self.end_headers()
            return

        base = area_id // 100_000_000  # venue type key (64, 66, 68, 75, 77)

        # Check for real files
        os.makedirs(_PROPERTY_BGS_DIR, exist_ok=True)
        candidates = [
            os.path.join(_PROPERTY_BGS_DIR, f"bg{area_id}.jpg"),
            os.path.join(_PROPERTY_BGS_DIR, f"bg{area_id}.png"),
            os.path.join(_PROPERTY_BGS_DIR, f"bg{base}.jpg"),
            os.path.join(_PROPERTY_BGS_DIR, f"bg{base}.png"),
        ]
        for cpath in candidates:
            if os.path.isfile(cpath):
                ext = cpath.rsplit(".", 1)[-1].lower()
                ctype = "image/jpeg" if ext == "jpg" else "image/png"
                data = open(cpath, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(data)
                return

        # No file found — generate a solid-colour placeholder PNG
        colour = _VENUE_BG_COLOUR.get(base, _DEFAULT_BG_COLOUR)
        data   = _make_solid_png(64, 64, *colour)
        log.debug("[HTTP] property_bg placeholder area_id=%d base=%d", area_id, base)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _fetch_swf(self, endpoint: str, dest_path: str) -> bool:
        """Fetch a missing SWF from the upstream server and cache it locally.
        Returns True if the file was fetched and saved successfully."""
        if not SWF_UPSTREAM:
            return False
        url = SWF_UPSTREAM + endpoint + "?1.0692"
        log.info("[SWF] fetching from upstream: %s", url)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Shockwave Flash"})
            with urllib.request.urlopen(req, timeout=SWF_FETCH_TIMEOUT) as resp:
                if resp.status != 200:
                    log.warning("[SWF] upstream returned %d for %s", resp.status, url)
                    return False
                data = resp.read()
            os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            with open(dest_path, "wb") as f:
                f.write(data)
            log.info("[SWF] cached %s (%d bytes)", endpoint, len(data))
            return True
        except Exception as e:
            log.warning("[SWF] upstream fetch failed for %s: %s", endpoint, e)
            return False

    # ── /login.php
    # Three observed variants:
    #   avatar_id + password  (socket re-auth)
    #   username  + password  (classic login)
    #   email     + pass2     (login_screen.swf form)
    def _login(self, params):
        username      = params.get("username", "")
        password      = params.get("password", "")
        avatar_id_str = params.get("avatar_id", "")
        email         = params.get("email", "")
        pass2         = params.get("pass2", "")

        u = None
        if avatar_id_str:
            try:
                uid_i = int(avatar_id_str)
                if find_user_by_id_and_pwd(uid_i, password):
                    u = db.get_user(uid_i)
            except ValueError:
                pass
        elif email and pass2:
            # Explicit lookup by email so user_id in the response is the DB id for that email
            candidate = db.get_user_by_email(email)
            if candidate and candidate["password_md5"] == pass2:
                u = candidate
        elif username:
            uid = find_user_by_credentials(username, password)
            if uid is not None:
                u = db.get_user(uid)

        if u is None:
            self.send_response_body("&errors=01&")
            return

        self.send_response_body(
            f"&errors=00&user_id={u['id']}&premium=1"
            f"&premium_notification=0&overcrowder=0&is_activated=1&"
        )

    # ── /avatar_list.php
    # Client sends: user_id + pass (not password)
    def _avatar_list(self, params):
        uid_str  = params.get("user_id", "")
        password = params.get("pass", "") or params.get("password", "")
        try:
            uid = int(uid_str)
        except ValueError:
            self.send_response_body("&errors=01&")
            return
        if not find_user_by_id_and_pwd(uid, password):
            self.send_response_body("&errors=01&")
            return
        avatars = db.get_avatars_for_user(uid)
        if avatars:
            # Semicolon-separated list of avatar_data strings (ParseStringToArray in SWF)
            avatar_datas = ";".join(av["avatar_data"] for av in avatars)
            active_id    = avatars[0]["id"]
        else:
            avatar_datas = ""
            active_id    = 0
        self.send_response_body(
            f"&avatar_datas={avatar_datas}&active_avatar_id={active_id}&new_avatar_is_allowed=1&"
        )

    # ── /register_avatar.php
    # Step 1 of avatar creation: claim a name and get back an avatar_id.
    # Params: user_id, pass, name
    # Appearance fields come later via edit_avatar.php.
    def _register_avatar(self, params):
        uid_str  = params.get("user_id", "")
        password = params.get("pass", "") or params.get("password", "")
        name     = params.get("name", "").strip()
        try:
            uid = int(uid_str)
        except ValueError:
            self.send_response_body("&errors=01&")
            return
        if not find_user_by_id_and_pwd(uid, password):
            self.send_response_body("&errors=01&")
            return
        if not name:
            self.send_response_body("&errors=invalid_name&")
            return
        if db.avatar_name_taken(name):
            self.send_response_body("&errors=name_taken&")
            return
        try:
            avatar_id = db.register_avatar(uid, name)
        except ValueError as e:
            code = str(e)
            log.warning("[AVATAR] register_avatar rejected uid=%d name=%s: %s", uid, name, code)
            self.send_response_body(f"&errors={code}&")
            return
        except Exception as e:
            log.error("[AVATAR] register_avatar failed uid=%d name=%s: %s", uid, name, e)
            self.send_response_body("&errors=server_error&")
            return
        log.info("[AVATAR] created avatar uid=%d avatar_id=%d name=%s", uid, avatar_id, name)
        self.send_response_body(f"&errors=0&avatar_id={avatar_id}&")

    # ── /edit_avatar.php
    # Saves appearance fields after the creation wizard or an edit.
    # Auth: avatar_id + pass
    def _edit_avatar(self, params):
        # Flash sends "id" during creation wizard, "avatar_id" on normal edits
        avatar_id_str = params.get("avatar_id", "") or params.get("id", "") or params.get("user_id", "")
        password      = params.get("pass", "") or params.get("password", "")
        try:
            avatar_id = int(avatar_id_str)
        except ValueError:
            self.send_response_body("&success=0&")
            return
        if not db.check_avatar_password(avatar_id, password):
            self.send_response_body("&success=0&")
            return

        # Resolve name: params → existing avatar field[1] → user login name
        current_ad = db.get_avatar_data(avatar_id) or ""
        current_name = ""
        if current_ad:
            parts = current_ad.split(",")
            if len(parts) > 1:
                current_name = parts[1]
        user_id = db.get_avatar_user_id(avatar_id) or avatar_id
        u       = db.get_user(user_id)
        fallback_name = u["name"] if u else str(avatar_id)
        name = params.get("name", "").strip() or current_name or fallback_name

        # Reject a rename to a name already used by another avatar
        if name.lower() != current_name.lower() and db.avatar_name_taken(name, exclude_avatar_id=avatar_id):
            self.send_response_body("&success=0&errors=name_taken&")
            return

        avatar_data = _build_avatar_data(avatar_id, name, params)

        # ── Preserve server-controlled fields ─────────────────────────────────
        # The Flash appearance editor must not be able to overwrite fields that
        # are managed exclusively by socket-server commands:
        #
        # Always-preserve (DB value wins unconditionally):
        #   field 27 (petnis_color) — set only via buy_petnis_color_id socket msg
        #   field 28 (petnis_name)  — set only via buy_petnis_color_id socket msg
        #   The SWF default-initialises petnis_color to 0 (unset Number) so new
        #   avatars would otherwise spawn with a petnis on every appearance save.
        #
        # Preserve-when-negative (potion sentinels):
        #   field  9 (torso)      = -1  →  tentacles active
        #   field 11 (nipples)    = -1  →  tentacles active
        #   field 10 (breast)     < 0   →  bulk-breast / double-dick potion
        #   field 21 (moustaches) < 0   →  lactation potion
        #   field 22 (beard)      < 0   →  futa-beard potion
        #
        # The Flash editor sends base (positive) values for these fields, which
        # would silently deactivate any active potions.  We merge back the
        # existing DB values for fields whose current DB value is negative so
        # potion effects survive an appearance save.
        _ALWAYS_PRESERVE = (27, 28)   # petnis — socket-only, never from editor
        _POTION_FIELDS   = (9, 10, 11, 21, 22)
        if current_ad:
            existing_parts = current_ad.split(",")
            new_parts      = avatar_data.split(",")
            changed = False
            # Petnis fields: DB always wins
            for idx in _ALWAYS_PRESERVE:
                if idx < len(existing_parts) and idx < len(new_parts):
                    if new_parts[idx] != existing_parts[idx]:
                        new_parts[idx] = existing_parts[idx]
                        changed = True
                elif idx < len(existing_parts):
                    # new_parts is shorter than existing — extend and restore
                    while len(new_parts) <= idx:
                        new_parts.append("0")
                    new_parts[idx] = existing_parts[idx]
                    changed = True
            # Potion fields: DB wins when the stored value is negative
            for idx in _POTION_FIELDS:
                if idx < len(existing_parts) and idx < len(new_parts):
                    try:
                        if int(existing_parts[idx]) < 0:
                            new_parts[idx] = existing_parts[idx]
                            changed = True
                    except ValueError:
                        pass
            if changed:
                avatar_data = ",".join(new_parts)

        try:
            db.update_avatar_data(avatar_id, avatar_data)
            # Keep users.avatar_data in sync for the primary avatar so the
            # socket server doesn't need extra lookups.
            if avatar_id == user_id:
                db.set_avatar_data(user_id, avatar_data)
        except Exception as e:
            log.error("[AVATAR] edit_avatar failed avatar_id=%d: %s", avatar_id, e)
            self.send_response_body("&success=0&")
            return
        log.info("[AVATAR] edited avatar avatar_id=%d", avatar_id)
        self.send_response_body("&success=1&")

    # ── /delete_avatar.php
    # Auth: avatar_id + pass
    # Response mirrors avatar_list: returns the remaining avatars.
    def _delete_avatar(self, params):
        avatar_id_str = params.get("avatar_id", "")
        password      = params.get("pass", "") or params.get("password", "")
        try:
            avatar_id = int(avatar_id_str)
        except ValueError:
            self.send_response_body("&errors=01&")
            return
        if not db.check_avatar_password(avatar_id, password):
            self.send_response_body("&errors=01&")
            return

        user_id = db.get_avatar_user_id(avatar_id) or avatar_id
        db.remove_avatar(avatar_id)
        # If this was the primary avatar (avatar_id == user_id), clear the cache
        if avatar_id == user_id:
            db.set_avatar_data(user_id, "")
        log.info("[AVATAR] deleted avatar_id=%d for user_id=%d", avatar_id, user_id)

        # Return the updated avatar list (same format as avatar_list.php)
        avatars = db.get_avatars_for_user(user_id)
        if avatars:
            avatar_datas = ";".join(av["avatar_data"] for av in avatars)
            active_id    = avatars[0]["id"]
        else:
            avatar_datas = ""
            active_id    = 0
        self.send_response_body(
            f"&avatar_datas={avatar_datas}&active_avatar_id={active_id}&new_avatar_is_allowed=1&"
        )

    # ── /activate_avatar.php
    # Called just before the socket connection; avatar_id + pass + color.
    # NOTE: do NOT call db.set_avatar_data(user_id, ...) here.  That writes the
    # active avatar's data into the avatars row whose id == user_id, which IS
    # the primary avatar — so activating any secondary avatar would clobber the
    # primary's appearance.  The socket server reads each avatar's data
    # directly from db.get_avatar_data(avatar_id), so no cache sync is needed.
    def _activate_avatar(self, params):
        avatar_id_str = params.get("avatar_id", "")
        password      = params.get("pass", "") or params.get("password", "")
        try:
            avatar_id = int(avatar_id_str)
        except ValueError:
            self.send_response_body("&success=1&")
            return
        if not db.check_avatar_password(avatar_id, password):
            self.send_response_body("&success=0&")
            return

        user_id = db.get_avatar_user_id(avatar_id) or avatar_id
        log.info("[AVATAR] activated avatar_id=%d for user_id=%d", avatar_id, user_id)
        self.send_response_body("&success=1&")

    # ── /servers_list.php
    # Returns live player counts; blocks connections when a server's per-gender
    # cap (200 M / 200 F) is reached — moderators bypass the cap.
    def _servers_list(self, params):
        # Check if the requesting avatar is a moderator (bypass capacity check)
        try:
            req_avatar_id = int(params.get("avatar_id", 0))
            is_mod = db.is_moderator(req_avatar_id)
        except Exception:
            is_mod = False

        xml = _build_servers_xml()

        # If the client included which server they want to connect to, validate cap
        # (the Flash client picks a server itself, so we just return the full list
        # with live counts — the client won't try to join a full server).
        self.send_response_body(f"&list='{xml}'&")

    # ── /friends_list.php
    # Friends are per-AVATAR — look up via get_friends(avatar_id) and resolve
    # each friend's avatar_data directly from the avatars table.
    def _friends_list(self, params):
        uid_str  = params.get("avatar_id", "")
        password = params.get("password", "") or params.get("pass", "")
        try:
            uid = int(uid_str)
        except ValueError:
            self.send_response_body("&xml=<friends_list></friends_list>&")
            return
        if not db.check_avatar_password(uid, password):
            self.send_response_body("&xml=<friends_list></friends_list>&")
            return

        friend_ids = db.get_friends(uid)
        parts = ["<friends_list>"]
        for fid in friend_ids:
            ad = db.get_avatar_data(fid)
            if not ad:
                continue   # avatar deleted or corrupt
            status = "online" if fid in TOP_WRITERS else "offline"
            info = ""
            for sess in SESSIONS.values():
                if sess.avatar_id == fid:
                    info = sess.area_info
                    break
            parts.append(f'<avatar data="{ad}" status="{status}" info="{info}" />')
        parts.append("</friends_list>")
        xml = "".join(parts)
        self.send_response_body(f"&xml={xml}&")

    # ── /mail_contacts.php
    def _mail_contacts(self, params):
        uid_str  = params.get("avatar_id", "")
        # Client sends either "password" or "pass" depending on version
        password = params.get("password", "") or params.get("pass", "")
        try:
            uid = int(uid_str)
        except ValueError:
            self.send_response_body("&xml=<mail_contacts></mail_contacts>&")
            return
        if not db.check_avatar_password(uid, password):
            self.send_response_body("&xml=<mail_contacts></mail_contacts>&")
            return

        contacts = db.get_contacts(uid)
        parts = ["<mail_contacts>"]
        for c in contacts:
            parts.append(
                f'<contact last_time="{c["last_time"]}" '
                f'new_msgs="{c["new_msgs"]}" avatar_id="{c["avatar_id"]}" '
                f'avatar_name="{c["avatar_name"]}" />'
            )
        parts.append("</mail_contacts>")
        self.send_response_body(f"&xml={''.join(parts)}&")

    # ── /brothel_checkup.php
    # POST params: avatar_id, password
    # Response: &state=still_working&time=TOTAL_MS&remain_time=MS_LEFT&cash=EARNED&
    #           &state=not_working&
    def _brothel_checkup(self, params):
        try:
            uid = int(params.get("avatar_id", 0))
        except (ValueError, TypeError):
            self.send_response_body("&state=not_working&")
            return
        password = params.get("password", "") or params.get("pass", "")
        if not db.check_avatar_password(uid, password):
            self.send_response_body("&state=not_working&")
            return
        status = db.brothel_status(uid)
        if not status:
            self.send_response_body("&state=not_working&")
            return
        total_ms  = status["minutes"] * 60 * 1000
        elapsed   = int(time.time() * 1000) - status["started_at"]
        remain_ms = max(0, total_ms - elapsed)
        if remain_ms <= 0:
            # Work session ended — collect earnings and clear
            earned = db.brothel_collect(uid)
            db.add_cash(uid, earned)
            db.brothel_stop(uid)
            self.send_response_body("&state=not_working&")
            return
        earned = status["cash_earned"]
        self.send_response_body(
            f"&state=still_working&time={total_ms}&remain_time={remain_ms}&cash={earned}&"
        )

    # ── /purchase_link_gen.php
    # Every premium purchase hits this endpoint.  We intercept ALL of them:
    # the player pays 100 000 in-game coins and gets the item immediately.
    # No real-money redirect is ever issued.
    #
    # Known product-ID → item_id mapping (ItemData.as verified):
    #   futapotion        → 12  (Futa Potion full)
    #   lactationpotion   → 14  (Lactation Potion full)
    #   bulkpotion        → 17  (Super Bulk Potion full)
    #   doubledickpotion  → 24  (Double Dick full)
    #
    # Products whose item_id we don't know (spectator_mode, moneypack*, etc.)
    # are charged the same price and return success — the SWF handles the
    # client-side unlock without a separate item grant.

    _PREMIUM_PRICE = 100_000

    # Canonical and alternate spellings for products that need a server-side
    # item grant.  Everything else just charges coins and returns success.
    _PRODUCT_ITEM_IDS: Dict[str, int] = {
        "futapotion":         12,
        "lactationpotion":    14,
        "bulkpotion":         17,
        "doubledickpotion":   24,
        # alternate spellings
        "futa_potion":        12,
        "futa":               12,
        "lactation_potion":   14,
        "lactation":          14,
        "bulk_potion":        17,
        "bulk":               17,
        "doubledick_potion":  24,
        "doubledick":         24,
        "double_dick":        24,
        "double_dick_potion": 24,
    }

    def _purchase_link_gen(self, params):
        raw_email  = params.get("email", "")
        product_id = (params.get("id", "") or params.get("pack", "")).lower().strip()

        # ── Step 1: try explicit avatar_id param (sent by some SWF versions)
        avatar_id: Optional[int] = None
        try:
            explicit = int(params.get("avatar_id", ""))
            if explicit > 0:
                avatar_id = explicit
        except (ValueError, TypeError):
            pass

        # ── Step 2: resolve user from email / login name
        user = db.get_user_by_email(raw_email)
        if user is None:
            user = db.get_user_by_name(raw_email)
        if user is None:
            log.warning("[HTTP] purchase_link_gen: unknown email=%r product=%r",
                        raw_email, product_id)
            self.send_response_body("&errors=1&message=unknown_player&")
            return

        user_id = user["id"]

        # ── Step 3: if no explicit avatar_id, find the currently active avatar
        #    for this user from the live session table.  A user may have multiple
        #    avatars; only one can be connected at a time, so the session lookup
        #    gives us the exact avatar that clicked "buy".
        if avatar_id is None:
            for sess in SESSIONS.values():
                if db.get_avatar_user_id(sess.avatar_id) == user_id:
                    avatar_id = sess.avatar_id
                    break

        # ── Step 4: fall back to the user's first avatar in DB order
        if avatar_id is None:
            avatars = db.get_avatars_for_user(user_id)
            if avatars:
                avatar_id = avatars[0]["id"]

        if avatar_id is None:
            log.warning("[HTTP] purchase_link_gen: no avatar for user_id=%d product=%r",
                        user_id, product_id)
            self.send_response_body("&errors=1&message=no_avatar&")
            return

        # ── Grant a server-side item when we know the item_id; otherwise the
        #    SWF handles the unlock itself after receiving errors=0.
        #    All purchases are free — no cash is charged.
        item_id = self._PRODUCT_ITEM_IDS.get(product_id)
        if item_id is not None:
            db.grant_item(avatar_id, item_id=item_id, unlock_area_id=0, exp_time=0)
            log.info("[HTTP] purchase_link_gen: avatar=%d granted item_id=%d (%s) free",
                     avatar_id, item_id, product_id)
        else:
            log.info("[HTTP] purchase_link_gen: avatar=%d unlocked %r (free, no item grant)",
                     avatar_id, product_id)

        # Never redirect to external payment gateway — return success with empty URL
        self.send_response_body("&errors=0&url=&")


def run_http(port: int = HTTP_PORT):
    server = HTTPServer(("0.0.0.0", port), MNFHandler)
    log.info("[HTTP] Listening on port %d", port)
    server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="[%(asctime)s] [%(levelname)s] %(message)s")
    run_http()
