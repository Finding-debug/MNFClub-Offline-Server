#!/usr/bin/env python3
"""
MNF Club Admin Panel
Dark-themed web interface for managing the private server.

Default URL  : http://127.0.0.1:8888/
Credentials  : admin / mnfadmin  (override with env MNF_ADMIN_USER / MNF_ADMIN_PASS)
Alt port     : set MNF_ADMIN_PORT or pass --admin-port to run_server.py

Moderators (flagged in DB) may also log in here to access the dashboard and
player management; only the super-admin account can promote/demote moderators.
"""

import datetime
import json
import os
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict, List, Optional

import db
import mnf_server

# ─── Config ──────────────────────────────────────────────────────────────────

ADMIN_USER  = os.environ.get("MNF_ADMIN_USER",  "admin")
ADMIN_PASS  = os.environ.get("MNF_ADMIN_PASS",  "mnfadmin")
ADMIN_PORT  = int(os.environ.get("MNF_ADMIN_PORT", "8888"))
SESSION_TTL = 3600 * 8   # 8-hour cookie lifetime

import logging
log = logging.getLogger("mnf.admin")

# ─── Admin session store ─────────────────────────────────────────────────────

# token -> {"expires": float, "superadmin": bool, "uid": int|None}
_ADMIN_SESSIONS: Dict[str, dict] = {}

# ─── Recurrent broadcast ──────────────────────────────────────────────────────
# Stores the active recurring announcement config:
# {"message": str, "interval": int (seconds), "next": float, "timer": Timer}
_RECURRENT: Dict = {}
_RECURRENT_LOCK = threading.Lock()


def _new_session(superadmin: bool, uid: Optional[int] = None) -> str:
    token = secrets.token_hex(32)
    _ADMIN_SESSIONS[token] = {
        "expires":    time.time() + SESSION_TTL,
        "superadmin": superadmin,
        "uid":        uid,
    }
    return token


def _get_session(token: Optional[str]) -> Optional[dict]:
    if not token:
        return None
    s = _ADMIN_SESSIONS.get(token)
    if s and time.time() < s["expires"]:
        s["expires"] = time.time() + SESSION_TTL   # sliding expiry
        return s
    _ADMIN_SESSIONS.pop(token, None)
    return None


# ─── Thread-safe asyncio helpers ─────────────────────────────────────────────

def _schedule(fn):
    """Run fn() on the asyncio event loop from this non-asyncio thread."""
    loop = getattr(mnf_server, "_LOOP", None)
    if loop and loop.is_running():
        loop.call_soon_threadsafe(fn)


def _xml_esc(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;")
             .replace(">", "&gt;").replace('"', "&quot;"))


def _broadcast(text: str) -> int:
    """Send an admin announcement to all online avatars. Returns player count.

    Strategy:
    - TOP socket: <system_message> + <private_message type="admin"> (tried first,
      in case the SWF version responds to either of those on the top socket).
    - CHAT socket: <message id="0" name="Admin" …> — this is the element the
      SWF's chat overlay *actually* renders for every known version we've seen in
      the logs. Iterating CHAT_ROOMS ensures the message appears in-world.
    """
    top_snap  = list(mnf_server.TOP_WRITERS.items())
    # Flatten CHAT_ROOMS: world_base -> area_id -> uid -> writer
    chat_writers: list = []
    for world_areas in mnf_server.CHAT_ROOMS.values():
        for area_users in world_areas.values():
            chat_writers.extend(area_users.values())

    esc = _xml_esc(text)
    top_xml  = (
        f'<system_message text="{esc}" />'
        f'<private_message id_from="-4" id_to="0" type="admin" text="{esc}" />'
    )
    chat_xml = f'<message id="0" name="Admin" text="{esc}" color="255/50/50" />'

    def _do():
        for aid, w in top_snap:
            try:
                mnf_server._xml_send(w, top_xml)
            except Exception:
                pass
        for w in chat_writers:
            try:
                mnf_server._xml_send(w, chat_xml)
            except Exception:
                pass
    _schedule(_do)
    return len(top_snap)


def _recurrent_fire():
    """Called by threading.Timer — broadcast and reschedule."""
    with _RECURRENT_LOCK:
        if not _RECURRENT:
            return
        msg      = _RECURRENT.get("message", "")
        interval = _RECURRENT.get("interval", 600)
    if msg:
        _broadcast(msg)
        log.info("[ADMIN] recurrent broadcast: %s", msg[:80])
    _recurrent_restart(msg, interval)


def _recurrent_restart(message: str, interval: int):
    with _RECURRENT_LOCK:
        old = _RECURRENT.get("timer")
        if old:
            old.cancel()
        t = threading.Timer(interval, _recurrent_fire)
        t.daemon = True
        t.start()
        _RECURRENT["message"]  = message
        _RECURRENT["interval"] = interval
        _RECURRENT["timer"]    = t
        _RECURRENT["next"]     = time.time() + interval


def _recurrent_stop():
    with _RECURRENT_LOCK:
        old = _RECURRENT.pop("timer", None)
        if old:
            old.cancel()
        _RECURRENT.clear()


def _kick(avatar_id: int) -> bool:
    writer = mnf_server.TOP_WRITERS.get(int(avatar_id))
    if not writer:
        return False
    def _do():
        try:
            mnf_server._xml_send(writer, '<disconnect reason="0"/>')
            writer.close()
        except Exception:
            pass
    _schedule(_do)
    return True


def _kick_all() -> int:
    snap = list(mnf_server.TOP_WRITERS.items())
    def _do():
        for _, w in snap:
            try:
                mnf_server._xml_send(w, '<disconnect reason="0"/>')
                w.close()
            except Exception:
                pass
    _schedule(_do)
    return len(snap)


# ─── Data helpers ─────────────────────────────────────────────────────────────

def _online_players() -> List[dict]:
    """Snapshot of currently connected players."""
    result, seen = [], set()
    for sess in list(mnf_server.SESSIONS.values()):
        aid = sess.avatar_id
        if aid in seen:
            continue
        seen.add(aid)
        result.append({
            "avatar_id":  aid,
            "name":       db.get_avatar_name(aid) or f"#{aid}",
            "area_info":  sess.area_info or "—",
            "world_base": sess.world_base,
        })
    return sorted(result, key=lambda x: x["name"].lower())


def _user_online_avatar(user_id: int) -> Optional[int]:
    """Return online avatar_id for this user, or None if offline."""
    if user_id in mnf_server.TOP_WRITERS:
        return user_id
    for aid, w in mnf_server.TOP_WRITERS.items():
        if getattr(w, "_mnf_uid", None) == user_id:
            return aid
    return None


try:
    from zoneinfo import ZoneInfo as _ZoneInfo
    _TZ_EU = _ZoneInfo("Europe/Paris")
except Exception:
    _TZ_EU = None  # type: ignore


def _fmt_ts(ms: int) -> str:
    if not ms:
        return "—"
    ts = ms / 1000
    if _TZ_EU:
        dt = datetime.datetime.fromtimestamp(ts, tz=_TZ_EU)
    else:
        dt = datetime.datetime.fromtimestamp(ts)
    return dt.strftime("%Y-%m-%d %H:%M")


# ─── CSS / shared layout ─────────────────────────────────────────────────────

_CSS = """
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Segoe UI',system-ui,sans-serif;background:#0d1117;color:#c9d1d9;min-height:100vh}
a{color:#58a6ff;text-decoration:none}a:hover{text-decoration:underline}
nav{background:#161b22;border-bottom:1px solid #30363d;padding:0 20px;display:flex;align-items:center;gap:0;flex-wrap:wrap}
.nav-brand{font-size:1.05rem;font-weight:700;color:#58a6ff;padding:13px 16px 13px 0;border-right:1px solid #30363d;margin-right:6px}
.nav-link{padding:13px 14px;color:#8b949e;font-size:.88rem;transition:color .15s;border-bottom:2px solid transparent}
.nav-link:hover,.nav-link.active{color:#e6edf3;border-bottom-color:#58a6ff;text-decoration:none}
.nav-right{margin-left:auto;display:flex;align-items:center;gap:10px;font-size:.85rem;color:#8b949e}
main{padding:20px;max-width:1400px;margin:0 auto}
h1{font-size:1.35rem;font-weight:600;margin-bottom:18px;color:#e6edf3}
h2{font-size:1rem;font-weight:600;margin-bottom:12px;color:#e6edf3}
.grid{display:grid;gap:14px}
.g2{grid-template-columns:1fr 1fr}
.g3{grid-template-columns:1fr 1fr 1fr}
.g4{grid-template-columns:repeat(4,1fr)}
@media(max-width:900px){.g2,.g3,.g4{grid-template-columns:1fr 1fr}}
@media(max-width:560px){.g2,.g3,.g4{grid-template-columns:1fr}}
.card{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:18px}
.stat{text-align:center;padding:20px 16px}
.stat .val{font-size:2rem;font-weight:700;color:#58a6ff;line-height:1}
.stat .lbl{font-size:.8rem;color:#8b949e;margin-top:5px}
.stat.green .val{color:#3fb950}.stat.orange .val{color:#d29922}.stat.red .val{color:#f85149}
table{width:100%;border-collapse:collapse;font-size:.875rem}
th{background:#0d1117;color:#8b949e;font-weight:600;padding:7px 11px;text-align:left;border-bottom:1px solid #30363d;white-space:nowrap}
td{padding:7px 11px;border-bottom:1px solid #21262d;vertical-align:middle}
tr:last-child td{border-bottom:none}tr:hover td{background:#1c2128}
.badge{display:inline-block;padding:2px 7px;border-radius:10px;font-size:.75rem;font-weight:600}
.b-online{background:#0d2f0d;color:#3fb950;border:1px solid #238636}
.b-offline{background:#161b22;color:#6e7681;border:1px solid #30363d}
.b-premium{background:#2d1f00;color:#d29922;border:1px solid #9e6a03}
.b-banned{background:#3a1010;color:#f85149;border:1px solid #da3633}
.b-mod{background:#0d2040;color:#58a6ff;border:1px solid #1f6feb}
.btn{display:inline-block;padding:5px 12px;border-radius:6px;font-size:.82rem;font-weight:500;cursor:pointer;border:none;transition:opacity .15s;line-height:1.4}
.btn:hover{opacity:.82}.btn-sm{padding:3px 9px;font-size:.78rem}
.btn-p{background:#238636;color:#fff}.btn-d{background:#da3633;color:#fff}
.btn-w{background:#9e6a03;color:#fff}.btn-s{background:#21262d;color:#c9d1d9;border:1px solid #30363d}
.btn-i{background:#1f6feb;color:#fff}
.form-row{display:flex;gap:8px;align-items:flex-end;flex-wrap:wrap}
.fg{display:flex;flex-direction:column;gap:4px;flex:1;min-width:110px}
label{font-size:.78rem;color:#8b949e}
input,select,textarea{background:#0d1117;border:1px solid #30363d;border-radius:6px;color:#c9d1d9;padding:6px 10px;font-size:.875rem;width:100%;outline:none;transition:border-color .2s}
input:focus,select:focus,textarea:focus{border-color:#58a6ff}
.sec-hdr{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
.search-bar{display:flex;gap:8px;margin-bottom:14px;align-items:center}
.search-bar input{max-width:280px;width:auto}
.login-wrap{min-height:100vh;display:flex;align-items:center;justify-content:center}
.login-box{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:36px;width:100%;max-width:360px}
.login-box h1{text-align:center;margin-bottom:22px}
.login-box .fg{margin-bottom:12px}
.login-err{color:#f85149;font-size:.85rem;text-align:center;margin-bottom:10px}
#toast{position:fixed;bottom:20px;right:20px;padding:11px 18px;border-radius:7px;font-size:.875rem;z-index:9999;display:none;max-width:340px;word-break:break-word;box-shadow:0 4px 12px rgba(0,0,0,.5)}
#toast.show{display:block}
#toast.ok{background:#0d2f0d;border:1px solid #238636;color:#3fb950}
#toast.err{background:#3a1010;border:1px solid #da3633;color:#f85149}
.overlay{display:none;position:fixed;inset:0;background:rgba(0,0,0,.72);z-index:1000;align-items:center;justify-content:center}
.modal{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:24px;width:100%;max-width:400px}
.modal h2{margin-bottom:16px}
.modal .fg{margin-bottom:12px}
"""


def _base(title: str, body: str, active: str = "", sess: Optional[dict] = None) -> str:
    is_super = sess and sess.get("superadmin")
    mod_link = '<a class="nav-link%s" href="/users">Avatars</a>' % (
        ' active' if active == 'users' else '')
    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — MNF Admin</title>
<style>{_CSS}</style>
</head><body>
<nav>
  <span class="nav-brand">&#127918; MNF Admin</span>
  <a class="nav-link{' active' if active=='dashboard' else ''}" href="/dashboard">Dashboard</a>
  {mod_link}
  <div class="nav-right">
    <span>{'&#9733; ' if is_super else '&#9632; '}{'Super Admin' if is_super else 'Moderator'}</span>
    <a class="btn btn-s btn-sm" href="/logout">Logout</a>
  </div>
</nav>
<main>{body}</main>
<div id="toast"></div>
<script>
function toast(m,ok=true){{const t=document.getElementById('toast');t.textContent=m;t.className='show '+(ok?'ok':'err');setTimeout(()=>t.className='',3500);}}
async function api(url,data){{
  try{{
    const r=await fetch(url,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify(data)}});
    const j=await r.json();
    toast(j.message,j.success);
    if(j.success&&j.reload)setTimeout(()=>location.reload(),400);
    return j;
  }}catch(e){{toast('Network error: '+e,false);return{{success:false}};}}
}}
function openModal(id){{document.getElementById(id).style.display='flex';}}
function closeModal(id){{document.getElementById(id).style.display='none';}}
</script>
</body></html>"""


def _login_page(error: str = "") -> str:
    err = f'<p class="login-err">{error}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Admin Login — MNF</title><style>{_CSS}</style>
</head><body>
<div class="login-wrap"><div class="login-box">
  <h1>&#127918; MNF Admin</h1>
  {err}
  <form method="POST" action="/login">
    <div class="fg"><label>Username</label><input type="text" name="username" autofocus autocomplete="username"></div>
    <div class="fg"><label>Password</label><input type="password" name="password" autocomplete="current-password"></div>
    <div style="margin-top:6px"><button class="btn btn-p" style="width:100%;padding:9px" type="submit">Sign In</button></div>
  </form>
</div></div></body></html>"""


def _dashboard_page(sess: dict) -> str:
    players     = _online_players()
    all_avatars = db.list_avatars()
    online_cnt  = len(players)
    total_cnt   = len(all_avatars)
    banned_cnt  = sum(1 for a in all_avatars if a.get("banned"))
    mod_cnt     = sum(1 for a in all_avatars if a.get("moderator"))

    rows = ""
    for p in players:
        rows += f"""<tr>
          <td style="color:#8b949e;font-size:.8rem">{p['avatar_id']}</td>
          <td><strong>{p['name']}</strong></td>
          <td style="color:#8b949e;font-size:.82rem">{p['area_info']}</td>
          <td>
            <button class="btn btn-w btn-sm"
              onclick="api('/api/kick',{{avatar_id:{p['avatar_id']}}}).then(r=>{{if(r.success)location.reload();}})">
              Kick</button>
            <a class="btn btn-s btn-sm" href="/users?q={urllib.parse.quote(str(p['avatar_id']))}">View</a>
          </td></tr>"""
    if not rows:
        rows = '<tr><td colspan="4" style="text-align:center;color:#6e7681;padding:20px">No players online</td></tr>'

    body = f"""
<h1>Dashboard</h1>
<div class="grid g4" style="margin-bottom:18px">
  <div class="card stat"><div class="val">{online_cnt}</div><div class="lbl">Online Now</div></div>
  <div class="card stat"><div class="val">{total_cnt}</div><div class="lbl">Total Users</div></div>
  <div class="card stat orange"><div class="val">{mod_cnt}</div><div class="lbl">Moderators</div></div>
  <div class="card stat red"><div class="val">{banned_cnt}</div><div class="lbl">Banned</div></div>
</div>
<div class="grid g2">
  <div class="card">
    <div class="sec-hdr">
      <h2>Online Players</h2>
      <button class="btn btn-d btn-sm"
        onclick="if(confirm('Kick ALL {online_cnt} player(s)?'))api('/api/kick_all',{{}}).then(r=>{{if(r.success)setTimeout(()=>location.reload(),600);}})">
        Kick All</button>
    </div>
    <table><thead><tr><th>ID</th><th>Name</th><th>Area</th><th></th></tr></thead>
    <tbody>{rows}</tbody></table>
  </div>
  <div class="card">
    <h2>Broadcast Message</h2>
    <p style="font-size:.83rem;color:#8b949e;margin-bottom:12px">One-shot or repeating admin notice to all players.</p>
    <div class="fg" style="margin-bottom:10px">
      <label>Message</label>
      <textarea id="bc-msg" rows="3" placeholder="Server announcement..."></textarea>
    </div>
    <div style="display:flex;gap:8px;align-items:center;margin-bottom:10px">
      <label style="white-space:nowrap">Repeat every</label>
      <input id="bc-interval" type="number" min="30" max="86400" value="600"
             style="width:80px;background:#161b22;border:1px solid #30363d;color:#e6edf3;padding:4px 8px;border-radius:6px"/>
      <span style="color:#8b949e">seconds (0 = one-shot)</span>
    </div>
    <div style="display:flex;gap:8px">
      <button class="btn btn-p" onclick="
        const m=document.getElementById('bc-msg').value.trim();
        if(!m)return toast('Enter a message',false);
        const iv=parseInt(document.getElementById('bc-interval').value)||0;
        if(iv>0){{
          api('/api/recurrent_broadcast',{{message:m,interval:iv}}).then(r=>toast(r.message,r.success));
        }}else{{
          api('/api/broadcast',{{message:m}}).then(r=>{{if(r.success)document.getElementById('bc-msg').value='';}});
        }}">
        Send to All</button>
      <button class="btn btn-d" onclick="
        api('/api/recurrent_broadcast_stop',{{}}).then(r=>toast('Repeating broadcast stopped',true))">
        Stop Repeat</button>
    </div>
  </div>
</div>"""

    if sess and sess.get("superadmin"):
        body += """
<div class="card" style="margin-top:16px">
  <h2>Super-Admin Tools</h2>
  <div class="grid g2" style="gap:16px;margin-top:12px">
    <div>
      <h3 style="font-size:.9rem;margin-bottom:8px">Reset User Password</h3>
      <div class="fg"><label>User ID</label>
        <input type="number" id="sa-reset-uid" min="1" placeholder="uid"></div>
      <div class="fg"><label>New Password</label>
        <input type="password" id="sa-reset-pw" placeholder="new password"></div>
      <button class="btn btn-w" style="margin-top:6px" onclick="
        const uid=parseInt(document.getElementById('sa-reset-uid').value,10);
        const pw=document.getElementById('sa-reset-pw').value.trim();
        if(!uid||!pw)return toast('Fill in uid and password',false);
        api('/api/reset_password',{uid,password:pw}).then(r=>toast(r.message,r.success));
      ">Reset Password</button>
    </div>
    <div>
      <h3 style="font-size:.9rem;margin-bottom:8px">Cleanup Old Messages</h3>
      <div class="fg"><label>Delete messages older than (days)</label>
        <input type="number" id="sa-cleanup-days" min="1" max="3650" value="30"></div>
      <button class="btn btn-d" style="margin-top:6px" onclick="
        const days=parseInt(document.getElementById('sa-cleanup-days').value,10);
        if(!days)return;
        if(!confirm('Delete all private messages older than '+days+' day(s)?'))return;
        api('/api/cleanup_messages',{days}).then(r=>toast(r.message,r.success));
      ">Run Cleanup</button>
    </div>
    <div style="border:1px solid #da3633;border-radius:6px;padding:14px;margin-top:18px">
      <h3 style="font-size:.9rem;margin-bottom:4px;color:#f85149">⚠ Danger Zone</h3>
      <p style="font-size:.8rem;color:#8b949e;margin:0 0 10px">Purge all player accounts, avatars, items, sex poses, outfits, private messages and brothel entries. Default seed accounts will be restored. <strong style="color:#f85149">This is irreversible.</strong></p>
      <button class="btn btn-d" onclick="
        if(!confirm('PURGE ALL PLAYERS?\\n\\nThis will permanently delete every player account and all associated data.\\nDefault seed accounts will be restored.\\n\\nType OK to confirm.'))return;
        api('/api/purge_players',{confirm:'PURGE'}).then(r=>toast(r.message,r.success));
      ">Purge All Players</button>
    </div>
  </div>
</div>"""

    return _base("Dashboard", body, "dashboard", sess)


def _avatar_server_name(avatar_id: int) -> str:
    """Return the server name the avatar is currently connected to, or ''."""
    for sess in mnf_server.SESSIONS.values():
        if sess.avatar_id == avatar_id and sess.world_base:
            return mnf_server._world_name(sess.world_base)
    return ""


def _server_options(current_server: str = "") -> str:
    """Build <option> tags for every configured game server.
    If current_server matches a world name, that option is pre-selected
    and labelled with '(Currently connected to)'."""
    worlds = sorted(mnf_server.WORLDS, key=lambda w: w["name"])
    parts  = []
    # Blank option — "any server / inherit from connection"
    parts.append('<option value="">(auto — detect from connection)</option>')
    for w in worlds:
        name     = w["name"]
        selected = ' selected' if name == current_server else ''
        label    = f'{name} (Currently connected to)' if name == current_server else name
        parts.append(f'<option value="{name}"{selected}>{label}</option>')
    return "\n        ".join(parts)


def _grant_item_options() -> str:
    """Build <option> tags for the Grant Item dropdown from the full item catalogue."""
    # Base items not in the shop price list (rental room keys)
    extra = [
        (0,  "Motel Room Key"),
        (4,  "Hotel Plaza Room Key"),
    ]
    # All items from the shop catalogue, sorted by id
    catalogue = sorted(
        mnf_server.PRICE_LISTS.get("items", []),
        key=lambda e: e["id"],
    )
    # Merge: start with extras, then catalogue items (skip any id already covered)
    extra_ids = {iid for iid, _ in extra}
    all_items = list(extra) + [
        (e["id"], e["name"]) for e in catalogue if e["id"] not in extra_ids
    ]
    all_items.sort(key=lambda t: t[0])
    return "\n        ".join(
        f'<option value="{iid}">{iid} — {name}</option>'
        for iid, name in all_items
    )


def _users_page(query: str, sess: dict) -> str:
    all_avatars = db.list_avatars()
    if query:
        q = query.lower()
        all_avatars = [
            a for a in all_avatars
            if q in a["avatar_name"].lower()
            or q in a["user_name"].lower()
            or q == str(a["avatar_id"])
            or q == str(a["user_id"])
        ]

    is_super = sess.get("superadmin", False)
    rows = ""
    for a in all_avatars:
        avatar_id     = a["avatar_id"]
        user_id       = a["user_id"]
        avatar_name   = a["avatar_name"]
        user_name     = a["user_name"]
        cash          = a.get("cash", 0)
        exp_gross     = a.get("exp_gross", 0)
        exp_available = a.get("exp_available", 0)
        banned        = a.get("banned", False)
        mod           = a.get("moderator", False)
        created       = _fmt_ts(a.get("created_at", 0))

        # Online if the avatar_id itself is in TOP_WRITERS
        is_online = avatar_id in mnf_server.TOP_WRITERS

        status_badge = (
            '<span class="badge b-online">online</span>'
            if is_online else
            '<span class="badge b-offline">offline</span>'
        )
        ban_badge = ' <span class="badge b-banned">banned</span>' if banned else ""
        mod_badge = ' <span class="badge b-mod">mod</span>' if mod else ""

        # Primary avatar shares user_id == avatar_id; secondary shows parent
        parent_label = (
            "" if avatar_id == user_id else
            f'<span style="color:#6e7681;font-size:.78rem"> ({user_name} #{user_id})</span>'
        )

        kick_btn = (
            f'<button class="btn btn-w btn-sm" '
            f'onclick="api(\'/api/kick\',{{avatar_id:{avatar_id}}}).then(r=>{{if(r.success)location.reload();}})">Kick</button> '
            if is_online else ""
        )
        ban_btn = (
            f'<button class="btn btn-s btn-sm" '
            f'onclick="api(\'/api/unban\',{{uid:{user_id}}}).then(r=>{{if(r.success)location.reload();}})">Unban</button> '
            if banned else
            f'<button class="btn btn-d btn-sm" '
            f'onclick="if(confirm(\'Ban {avatar_name}?\'))'
            f'api(\'/api/ban\',{{uid:{user_id}}}).then(r=>{{if(r.success)location.reload();}})">'
            f'Ban</button> '
        )
        mod_btn = ""
        if is_super:
            if mod:
                mod_btn = (
                    f'<button class="btn btn-s btn-sm" '
                    f'onclick="if(confirm(\'Remove mod from {avatar_name}?\'))'
                    f'api(\'/api/set_moderator\',{{uid:{avatar_id},value:0}})'
                    f'.then(r=>{{if(r.success)location.reload();}})">&minus;Mod</button> '
                )
            else:
                mod_btn = (
                    f'<button class="btn btn-i btn-sm" '
                    f'onclick="api(\'/api/set_moderator\',{{uid:{avatar_id},value:1}})'
                    f'.then(r=>{{if(r.success)location.reload();}})">+Mod</button> '
                )

        jail_btn = (
            f'<button class="btn btn-w btn-sm" '
            f'onclick="if(confirm(\'Jail {avatar_name}?\'))'
            f'api(\'/api/jail\',{{avatar_id:{avatar_id}}})">Jail</button> '
            f'<button class="btn btn-s btn-sm" '
            f'onclick="api(\'/api/release\',{{avatar_id:{avatar_id}}})">Release</button> '
            if is_online else ""
        )
        del_btn = (
            f'<button class="btn btn-d btn-sm" '
            f'onclick="if(confirm(\'PERMANENTLY delete avatar {avatar_name}?\\n'
            f'This cannot be undone.\'))'
            f'api(\'/api/delete_avatar\',{{avatar_id:{avatar_id}}})'
            f'.then(r=>{{if(r.success)location.reload();}})">Delete</button>'
        )
        rows += f"""<tr>
          <td style="color:#6e7681;font-size:.8rem">{avatar_id}</td>
          <td><strong>{avatar_name}</strong>{parent_label}{ban_badge}{mod_badge}</td>
          <td>{status_badge}</td>
          <td>{cash:,}</td>
          <td style="color:#6e7681;font-size:.8rem">{created}</td>
          <td>
            {kick_btn}{ban_btn}{jail_btn}
            <button class="btn btn-s btn-sm"
              onclick="showCash({avatar_id},'{avatar_name}',{cash})">Cash</button>
            <button class="btn btn-s btn-sm"
              onclick="showXp({avatar_id},'{avatar_name}',{exp_gross},{exp_available})">XP</button>
            <button class="btn btn-s btn-sm"
              onclick="showInventory({avatar_id},'{avatar_name}')">Inventory</button>
            <button class="btn btn-s btn-sm"
              onclick="grantAllPoses({avatar_id},'{avatar_name}')">All Poses</button>
            <button class="btn btn-s btn-sm"
              onclick="showProps({avatar_id},'{avatar_name}')">Profile</button>
            {mod_btn}{del_btn}
          </td></tr>"""

    if not rows:
        rows = '<tr><td colspan="6" style="text-align:center;color:#6e7681;padding:20px">No avatars found</td></tr>'

    q_disp   = f' — results for &ldquo;{query}&rdquo;' if query else ""
    srv_json = json.dumps(sorted(w["name"] for w in mnf_server.WORLDS))
    body = f"""
<h1>Avatars{q_disp}</h1>
<div class="card">
  <div class="search-bar">
    <form method="GET" action="/users" style="display:flex;gap:8px;flex:1">
      <input type="search" name="q" value="{query}"
        placeholder="Search avatar name, user name or ID…" style="max-width:320px">
      <button class="btn btn-s" type="submit">Search</button>
      {'<a class="btn btn-s" href="/users">Clear</a>' if query else ''}
    </form>
  </div>
  <table>
    <thead><tr>
      <th>Avatar ID</th><th>Name</th><th>Status</th>
      <th>Cash</th><th>Created</th><th>Actions</th>
    </tr></thead>
    <tbody>{rows}</tbody>
  </table>
</div>

<!-- Cash modal -->
<div id="m-cash" class="overlay" onclick="if(event.target===this)closeModal('m-cash')">
  <div class="modal">
    <h2 id="m-cash-title">Cash</h2>
    <div class="fg"><label>Set Balance To</label>
      <input type="number" id="m-cash-val" min="0" max="9999999" value="1000"></div>
    <div style="display:flex;gap:8px;margin-top:4px">
      <button class="btn btn-p" onclick="submitCash()">Set</button>
      <button class="btn btn-s" onclick="closeModal('m-cash')">Cancel</button>
    </div>
    <hr style="border-color:#21262d;margin:14px 0">
    <div class="fg"><label>Add / Subtract</label>
      <input type="number" id="m-cash-delta" value="1000" step="100"></div>
    <div style="display:flex;gap:8px;margin-top:4px">
      <button class="btn btn-p" onclick="submitAddCash()">Apply Delta</button>
    </div>
  </div>
</div>

<!-- XP modal -->
<div id="m-xp" class="overlay" onclick="if(event.target===this)closeModal('m-xp')">
  <div class="modal">
    <h2 id="m-xp-title">XP</h2>
    <div class="fg"><label>Current XP (gross / available)</label>
      <span id="m-xp-cur" style="color:#8b949e;font-size:.85rem"></span></div>
    <hr style="border-color:#21262d;margin:10px 0">
    <div class="fg"><label>Set Gross XP (total earned)</label>
      <input type="number" id="m-xp-gross" min="0" max="9999999" value="0"></div>
    <div class="fg"><label>Set Available XP (spendable)</label>
      <input type="number" id="m-xp-avail" min="0" max="9999999" value="0"></div>
    <div style="display:flex;gap:8px;margin-top:4px">
      <button class="btn btn-p" onclick="submitSetXp()">Set Both</button>
      <button class="btn btn-s" onclick="closeModal('m-xp')">Cancel</button>
    </div>
    <hr style="border-color:#21262d;margin:14px 0">
    <div class="fg"><label>Add / Subtract (applies to both fields)</label>
      <input type="number" id="m-xp-delta" value="500" step="100"></div>
    <div style="display:flex;gap:8px;margin-top:4px">
      <button class="btn btn-p" onclick="submitAddXp()">Apply Delta</button>
    </div>
  </div>
</div>

<!-- Inventory modal: list + grant + remove -->
<div id="m-inv" class="overlay" onclick="if(event.target===this)closeModal('m-inv')">
  <div class="modal" style="max-width:560px">
    <h2 id="m-inv-title">Inventory</h2>
    <div id="m-inv-list" style="max-height:280px;overflow-y:auto;margin-bottom:14px;
      border:1px solid #30363d;border-radius:6px;padding:8px;background:#0d1117">
      <div style="color:#6e7681;font-size:.85rem">Loading…</div>
    </div>
    <div class="fg" style="margin-bottom:10px"><label>Grant new item</label>
      <select id="m-inv-id">
        {_grant_item_options()}
      </select></div>
    <div class="fg" style="margin-bottom:10px">
      <label>Server (item will only appear on this server; blank = visible everywhere)</label>
      <select id="m-inv-srv">
        <option value="">(auto — detect from connection)</option>
      </select></div>
    <div class="fg" style="margin-bottom:10px"><label>Duration (hours, 0 = permanent)</label>
      <input type="number" id="m-inv-h" min="0" max="8760" value="0"></div>
    <div style="display:flex;gap:8px">
      <button class="btn btn-p" onclick="submitGrant()">Grant</button>
      <button class="btn btn-s" onclick="closeModal('m-inv')">Close</button>
    </div>
  </div>
</div>

<!-- Profile modal: edit origin / about / spouse -->
<div id="m-prof" class="overlay" onclick="if(event.target===this)closeModal('m-prof')">
  <div class="modal">
    <h2 id="m-prof-title">Profile</h2>
    <div class="fg" style="margin-bottom:10px"><label>From / Origin</label>
      <input type="text" id="m-prof-from" maxlength="64"></div>
    <div class="fg" style="margin-bottom:10px"><label>About</label>
      <textarea id="m-prof-about" rows="3" maxlength="500"></textarea></div>
    <div class="fg" style="margin-bottom:10px"><label>Spouse name (empty = single)</label>
      <input type="text" id="m-prof-spouse" maxlength="64"></div>
    <div style="display:flex;gap:8px">
      <button class="btn btn-p" onclick="submitProps()">Save</button>
      <button class="btn btn-s" onclick="closeModal('m-prof')">Cancel</button>
    </div>
  </div>
</div>

<script>
const _ALL_SERVERS={srv_json};
let _cashUid=0,_invUid=0,_propsAid=0,_xpUid=0;
function _buildSrvSelect(currentServer){{
  const sel=document.getElementById('m-inv-srv');
  sel.innerHTML='';
  // Blank = visible everywhere
  const blank=document.createElement('option');
  blank.value='';blank.textContent='(no server — visible everywhere)';
  sel.appendChild(blank);
  _ALL_SERVERS.forEach(name=>{{
    const opt=document.createElement('option');
    opt.value=name;
    opt.textContent=currentServer&&name===currentServer
      ?name+' (Currently connected to)':name;
    if(currentServer&&name===currentServer)opt.selected=true;
    sel.appendChild(opt);
  }});
  // If no server detected, default to blank
  if(!currentServer)sel.value='';
}}
function showCash(uid,name,cur){{
  _cashUid=uid;
  document.getElementById('m-cash-title').textContent='Set Cash — '+name;
  document.getElementById('m-cash-val').value=cur;
  openModal('m-cash');
}}
async function grantAllPoses(uid,name){{
  if(!confirm('Grant ALL purchasable poses to '+name+'?'))return;
  const r=await api('/api/grant_all_poses',{{uid}});
  toast(r.message,r.success);
}}
async function showInventory(uid,name){{
  _invUid=uid;
  document.getElementById('m-inv-title').textContent='Inventory — '+name;
  document.getElementById('m-inv-list').innerHTML='<div style="color:#6e7681;font-size:.85rem">Loading…</div>';
  openModal('m-inv');
  const r=await fetch('/api/list_items?uid='+uid);
  const j=await r.json();
  // Populate server selector with this avatar's current server pre-selected
  _buildSrvSelect(j.current_server||'');
  const box=document.getElementById('m-inv-list');
  if(!j.items||!j.items.length){{
    box.innerHTML='<div style="color:#6e7681;font-size:.85rem;padding:6px">No items</div>';
    return;
  }}
  box.innerHTML=j.items.map(it=>{{
    const exp=it.exp_time?new Date(it.exp_time).toLocaleString():'permanent';
    const label=it.name?`${{it.name}} <span style="color:#6e7681;font-size:.75rem">#${{it.item_id}}</span>`:`<span>#${{it.item_id}}</span>`;
    return `<div style="display:flex;justify-content:space-between;align-items:center;
      padding:6px;border-bottom:1px solid #21262d">
        <div><strong>${{label}}</strong>
        <span style="color:#8b949e;font-size:.78rem;margin-left:8px">${{exp}}</span>
        ${{it.server_name?'<span style="color:#6e7681;font-size:.75rem;margin-left:6px">@'+it.server_name+'</span>':''}}</div>
        <button class="btn btn-d btn-sm"
          onclick="removeItem(${{uid}},${{it.id}})">Remove</button>
      </div>`;
  }}).join('');
}}
async function removeItem(uid,row_id){{
  const r=await api('/api/remove_item',{{uid,row_id}});
  if(r.success)showInventory(uid,document.getElementById('m-inv-title').textContent.replace(/^Inventory — /,''));
}}
async function submitGrant(){{
  const item_id=parseInt(document.getElementById('m-inv-id').value,10);
  const hours=parseInt(document.getElementById('m-inv-h').value,10);
  const server_name=document.getElementById('m-inv-srv').value;
  const r=await api('/api/grant_item',{{uid:_invUid,item_id,hours,server_name}});
  if(r.success)showInventory(_invUid,document.getElementById('m-inv-title').textContent.replace(/^Inventory — /,''));
}}
async function submitCash(){{
  const amount=parseInt(document.getElementById('m-cash-val').value,10);
  const r=await api('/api/set_cash',{{uid:_cashUid,amount}});
  if(r.success)closeModal('m-cash');
}}
async function submitAddCash(){{
  const amount=parseInt(document.getElementById('m-cash-delta').value,10);
  if(isNaN(amount))return;
  const r=await api('/api/add_cash',{{uid:_cashUid,amount}});
  if(r.success){{
    alert(r.message);
    closeModal('m-cash');
  }}
}}
function showXp(uid,name,gross,avail){{
  _xpUid=uid;
  document.getElementById('m-xp-title').textContent='XP — '+name;
  document.getElementById('m-xp-cur').textContent='gross: '+gross.toLocaleString()+' / available: '+avail.toLocaleString();
  document.getElementById('m-xp-gross').value=gross;
  document.getElementById('m-xp-avail').value=avail;
  openModal('m-xp');
}}
async function submitSetXp(){{
  const gross=parseInt(document.getElementById('m-xp-gross').value,10);
  const avail=parseInt(document.getElementById('m-xp-avail').value,10);
  if(isNaN(gross)||isNaN(avail))return;
  const r=await api('/api/set_exp',{{uid:_xpUid,exp_gross:gross,exp_available:avail}});
  if(r.success){{alert(r.message);closeModal('m-xp');}}
}}
async function submitAddXp(){{
  const amount=parseInt(document.getElementById('m-xp-delta').value,10);
  if(isNaN(amount))return;
  const r=await api('/api/add_exp',{{uid:_xpUid,amount}});
  if(r.success){{alert(r.message);closeModal('m-xp');}}
}}
async function showProps(aid,name){{
  _propsAid=aid;
  document.getElementById('m-prof-title').textContent='Profile — '+name;
  const r=await fetch('/api/get_profile?avatar_id='+aid);
  const j=await r.json();
  document.getElementById('m-prof-from').value=j.from||'';
  document.getElementById('m-prof-about').value=j.about||'';
  document.getElementById('m-prof-spouse').value=j.spouse||'';
  openModal('m-prof');
}}
async function submitProps(){{
  const r=await api('/api/set_profile',{{avatar_id:_propsAid,
    from:document.getElementById('m-prof-from').value,
    about:document.getElementById('m-prof-about').value,
    spouse:document.getElementById('m-prof-spouse').value}});
  if(r.success)closeModal('m-prof');
}}
</script>"""
    return _base("Avatars", body, "users", sess)


# ─── HTTP Handler ─────────────────────────────────────────────────────────────

class AdminHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass   # suppress noisy access log

    def _cookie(self, name: str) -> Optional[str]:
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k.strip() == name:
                return v.strip()
        return None

    def _session(self) -> Optional[dict]:
        return _get_session(self._cookie("mnf_admin"))

    def _html(self, html: str, status: int = 200):
        b = html.encode()
        self.send_response(status)
        self.send_header("Content-Type",   "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _json(self, data: dict, status: int = 200):
        b = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type",   "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _redirect(self, path: str):
        self.send_response(302)
        self.send_header("Location", path)
        self.end_headers()

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    def _read_form(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", 0))
            return dict(urllib.parse.parse_qsl(self.rfile.read(n).decode()))
        except Exception:
            return {}

    # ── GET ──────────────────────────────────────────────────────────────────

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        qs   = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
        sess = self._session()

        if path in ("/", ""):
            self._redirect("/dashboard" if sess else "/login")
            return

        if path == "/login":
            self._html(_login_page() if not sess else "")
            if sess:
                self._redirect("/dashboard")
            return

        if path == "/logout":
            token = self._cookie("mnf_admin")
            if token:
                _ADMIN_SESSIONS.pop(token, None)
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Set-Cookie", "mnf_admin=; Path=/; Max-Age=0")
            self.end_headers()
            return

        if not sess:
            self._redirect("/login")
            return

        if path == "/dashboard":
            self._html(_dashboard_page(sess))
            return

        if path == "/users":
            q = qs.get("q", [""])[0]
            self._html(_users_page(q, sess))
            return

        if path == "/api/stats":
            players   = _online_players()
            all_users = db.list_users()
            self._json({
                "online":  len(players),
                "total":   len(all_users),
                "players": players,
            })
            return

        # ── /api/list_items?uid=USER_ID  → JSON inventory
        if path == "/api/list_items":
            try:
                uid = int(qs.get("uid", ["0"])[0])
            except ValueError:
                self._json({"items": []}); return
            rows = db._conn().execute(
                "SELECT id, item_id, unlock_area_id, exp_time, server_name "
                "FROM items WHERE user_id=? ORDER BY id", (uid,)
            ).fetchall()
            # Build a name lookup using ONLY the "items" PRICE_LIST group
            # (venues + room keys) plus a hardcoded potion map that mirrors the
            # grant-item dropdown.  Avoid pulling from outfit/hat/hairstyle groups
            # whose numeric IDs overlap with potion IDs (e.g. id=12 = "Bunny Suit"
            # in outfit_woman but also "Futa Potion (full)" as a grantable item).
            # Build name map from the full item catalogue (PRICE_LISTS["items"]).
            _item_names: dict = {
                e["id"]: e["name"]
                for e in mnf_server.PRICE_LISTS.get("items", [])
            }
            # Add rental room keys that aren't in the shop catalogue.
            _item_names.setdefault(0, "Motel Room Key")
            _item_names.setdefault(4, "Hotel Plaza Room Key")
            self._json({
                "current_server": _avatar_server_name(uid),
                "items": [
                    {"id": r["id"], "item_id": r["item_id"],
                     "name": _item_names.get(r["item_id"], ""),
                     "unlock_area_id": r["unlock_area_id"],
                     "exp_time": r["exp_time"],
                     "server_name": r["server_name"]}
                    for r in rows
                ],
            })
            return

        # ── /api/get_profile?avatar_id=ID  → JSON
        if path == "/api/get_profile":
            try:
                aid = int(qs.get("avatar_id", ["0"])[0])
            except ValueError:
                self._json({}); return
            prof = db.get_avatar_profile(aid) or {}
            self._json({
                "from":   prof.get("origin", ""),
                "about":  prof.get("about", ""),
                "spouse": db.get_spouse(aid) or "",
            })
            return

        self.send_response(404)
        self.end_headers()

    # ── POST ─────────────────────────────────────────────────────────────────

    def do_POST(self):
        path = self.path.split("?", 1)[0]

        # ── Login (no auth required)
        if path == "/login":
            form = self._read_form()
            username = form.get("username", "")
            password = form.get("password", "")

            # Super-admin credentials
            if username == ADMIN_USER and password == ADMIN_PASS:
                token = _new_session(superadmin=True)
                self.send_response(302)
                self.send_header("Location", "/dashboard")
                self.send_header(
                    "Set-Cookie",
                    f"mnf_admin={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"
                )
                self.end_headers()
                log.info("[ADMIN] super-admin login: %s", username)
                return

            # Moderator login via game account.
            # is_moderator() checks the primary avatar (avatar.id == user.id).
            uid = db.authenticate(username, password)   # requires MD5 hash
            # Try plain-text hash for admin convenience
            import hashlib
            uid = uid or db.authenticate(username, hashlib.md5(password.encode()).hexdigest())
            if uid and db.is_moderator(uid):  # checks primary avatar's moderator flag
                token = _new_session(superadmin=False, uid=uid)
                self.send_response(302)
                self.send_header("Location", "/dashboard")
                self.send_header(
                    "Set-Cookie",
                    f"mnf_admin={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}"
                )
                self.end_headers()
                log.info("[ADMIN] moderator login: uid=%d name=%s", uid, username)
                return

            self._html(_login_page("Invalid credentials or insufficient permissions."))
            return

        # ── All other POSTs require an active session
        sess = self._session()
        if not sess:
            self._json({"success": False, "message": "Unauthorized"}, 401)
            return

        is_super = sess.get("superadmin", False)
        data     = self._read_json()

        if path == "/api/broadcast":
            msg = str(data.get("message", "")).strip()
            if not msg:
                self._json({"success": False, "message": "Message cannot be empty"})
                return
            n = _broadcast(msg)
            log.info("[ADMIN] broadcast to %d players: %s", n, msg[:80])
            self._json({"success": True, "message": f"Sent to {n} player(s)"})
            return

        if path == "/api/recurrent_broadcast":
            msg      = str(data.get("message", "")).strip()
            interval = max(30, int(data.get("interval", 600)))
            if not msg:
                # Stop the recurrent broadcast
                _recurrent_stop()
                log.info("[ADMIN] recurrent broadcast stopped")
                self._json({"success": True, "message": "Recurrent broadcast stopped"})
                return
            _recurrent_restart(msg, interval)
            log.info("[ADMIN] recurrent broadcast set: every %ds: %s", interval, msg[:80])
            self._json({"success": True,
                        "message": f"Repeating every {interval}s: {msg[:60]}"})
            return

        if path == "/api/recurrent_broadcast_stop":
            _recurrent_stop()
            self._json({"success": True, "message": "Stopped"})
            return

        if path == "/api/kick":
            aid = int(data.get("avatar_id", 0))
            if _kick(aid):
                log.info("[ADMIN] kicked avatar_id=%d", aid)
                self._json({"success": True, "message": f"Avatar {aid} kicked"})
            else:
                self._json({"success": False, "message": "Player not found or already offline"})
            return

        if path == "/api/kick_all":
            n = _kick_all()
            log.info("[ADMIN] kicked all (%d players)", n)
            self._json({"success": True, "message": f"Kicked {n} player(s)"})
            return

        if path == "/api/ban":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            uid = int(data.get("uid", 0))
            db.ban_user(uid)
            # Also kick if online
            aid = _user_online_avatar(uid)
            if aid:
                _kick(aid)
            log.info("[ADMIN] banned uid=%d", uid)
            self._json({"success": True, "message": f"User {uid} banned", "reload": True})
            return

        if path == "/api/unban":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            uid = int(data.get("uid", 0))
            db.unban_user(uid)
            log.info("[ADMIN] unbanned uid=%d", uid)
            self._json({"success": True, "message": f"User {uid} unbanned", "reload": True})
            return

        if path == "/api/set_cash":
            # uid field contains avatar_id (cash is per-avatar)
            avatar_id = int(data.get("uid", 0))
            amount    = max(0, min(int(data.get("amount", 0)), 9_999_999))
            db.set_cash(avatar_id, amount)
            log.info("[ADMIN] set cash avatar_id=%d amount=%d", avatar_id, amount)
            self._json({"success": True, "message": f"Cash set to {amount:,}"})
            return

        if path == "/api/grant_item":
            # `uid` field carries the avatar_id (items are per-avatar)
            avatar_id = int(data.get("uid", 0))
            item_id   = int(data.get("item_id", 0))
            hours     = int(data.get("hours", 24))
            exp_ms    = (int(time.time() * 1000) + hours * 3_600_000) if hours > 0 else 0
            # Venue items need an unlock_area_id so the client can navigate to
            # the player's private property.  Synthesise it from the known bases.
            _VENUE_BASE_ADMIN: dict = {6: 64, 8: 66, 10: 68, 20: 75, 25: 77}
            unlock_area = _VENUE_BASE_ADMIN.get(item_id, 0)
            if unlock_area:
                unlock_area = unlock_area * 100_000_000 + avatar_id
            # The UI sends an explicit server_name (including "" for "everywhere").
            # If the admin left it blank, fall back to auto-detecting the
            # avatar's current connection so the item is scoped correctly.
            server_name = str(data.get("server_name", "")).strip()
            if not server_name:
                server_name = _avatar_server_name(avatar_id)
            db.grant_item(avatar_id, item_id=item_id,
                          unlock_area_id=unlock_area, exp_time=exp_ms,
                          server_name=server_name)
            log.info("[ADMIN] granted item %d to avatar=%d (hours=%d "
                     "unlock_area=%d server=%r)",
                     item_id, avatar_id, hours, unlock_area, server_name)
            self._json({"success": True, "message": f"Item {item_id} granted"})
            return

        if path == "/api/set_moderator":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            # uid field contains avatar_id (moderator is per-avatar)
            avatar_id = int(data.get("uid", 0))
            value     = int(data.get("value", 0))
            db.set_moderator(avatar_id, value)
            label = "granted" if value else "revoked"
            log.info("[ADMIN] moderator %s avatar_id=%d", label, avatar_id)
            self._json({"success": True, "message": f"Moderator status {label}", "reload": True})
            return

        if path == "/api/set_premium":
            # uid field contains avatar_id (premium is per-avatar)
            avatar_id = int(data.get("uid", 0))
            value     = int(data.get("value", 0))
            db.set_premium(avatar_id, value)
            self._json({"success": True,
                        "message": f"Premium {'granted' if value else 'removed'}",
                        "reload": True})
            return

        # ── Remove a specific inventory row (used by Inventory modal)
        if path == "/api/remove_item":
            uid    = int(data.get("uid", 0))
            row_id = int(data.get("row_id", 0))
            cur = db._conn().execute(
                "DELETE FROM items WHERE id=? AND user_id=?", (row_id, uid)
            )
            db._conn().commit()
            ok = cur.rowcount > 0
            log.info("[ADMIN] remove_item uid=%d row=%d ok=%s", uid, row_id, ok)
            self._json({"success": ok,
                        "message": "Item removed" if ok else "Not found"})
            return

        # ── Set avatar profile (origin / about / spouse)
        if path == "/api/set_profile":
            aid    = int(data.get("avatar_id", 0))
            origin = str(data.get("from", ""))[:64]
            about  = str(data.get("about", ""))[:500]
            spouse = str(data.get("spouse", ""))[:64]
            db.update_profile(aid, origin, about)
            db.set_spouse(aid, spouse)
            log.info("[ADMIN] set_profile avatar_id=%d", aid)
            self._json({"success": True, "message": "Profile updated", "reload": True})
            return

        # ── Jail an avatar (persists across reconnects; also sends live packet if online)
        if path == "/api/jail":
            aid = int(data.get("avatar_id", 0))
            db.set_jailed(aid, 1)
            writer = mnf_server.TOP_WRITERS.get(aid)
            if writer:
                def _do_jail(w=writer):
                    try:
                        mnf_server._xml_send(w, '<jailed />')
                    except Exception:
                        pass
                _schedule(_do_jail)
            log.info("[ADMIN] jailed avatar=%d (persistent)", aid)
            self._json({"success": True, "message": f"Avatar {aid} jailed"})
            return

        # ── Release an avatar from jail (clears persistent flag; notifies if online)
        if path == "/api/release":
            aid = int(data.get("avatar_id", 0))
            db.set_jailed(aid, 0)
            writer = mnf_server.TOP_WRITERS.get(aid)
            if writer:
                def _do_release(w=writer):
                    try:
                        mnf_server._xml_send(w, '<released_from_jail />')
                    except Exception:
                        pass
                _schedule(_do_release)
            log.info("[ADMIN] released avatar=%d from jail (persistent)", aid)
            self._json({"success": True, "message": f"Avatar {aid} released"})
            return

        # ── Permanently delete an avatar
        # Kicks them first if online, then removes the avatar row plus all
        # associated data (items, friends, brothel) from the DB.
        # For primary avatars also clears users.avatar_data so _migrate_avatars
        # does not recreate the row on next server start.
        # If the user has other avatars, the account itself is preserved;
        # deleting the LAST avatar of a user does NOT delete the user account
        # (use Ban for full account removal).
        if path == "/api/delete_avatar":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            aid = int(data.get("avatar_id", 0))
            if aid in mnf_server.TOP_WRITERS:
                _kick(aid)
            ok = db.remove_avatar(aid)
            log.info("[ADMIN] delete_avatar avatar_id=%d ok=%s", aid, ok)
            self._json({"success": ok,
                        "message": f"Avatar {aid} deleted" if ok else "Not found",
                        "reload": ok})
            return

        # ── Add / subtract cash (delta, may be negative)
        if path == "/api/add_cash":
            avatar_id = int(data.get("uid", 0))
            amount    = max(-9_999_999, min(int(data.get("amount", 0)), 9_999_999))
            db.add_cash(avatar_id, amount)
            new_balance = db.get_cash(avatar_id)
            sign = "+" if amount >= 0 else ""
            log.info("[ADMIN] add_cash avatar_id=%d delta=%s%d new=%d",
                     avatar_id, sign, amount, new_balance)
            self._json({"success": True,
                        "message": f"Cash {sign}{amount:,} → balance {new_balance:,}",
                        "new_balance": new_balance})
            return

        # ── Set absolute XP values (both gross and available)
        if path == "/api/set_exp":
            avatar_id     = int(data.get("uid", 0))
            exp_gross     = max(0, min(int(data.get("exp_gross", 0)), 9_999_999))
            exp_available = max(0, min(int(data.get("exp_available", 0)), 9_999_999))
            ok = db.set_exp(avatar_id, exp_gross, exp_available)
            log.info("[ADMIN] set_exp avatar_id=%d gross=%d available=%d ok=%s",
                     avatar_id, exp_gross, exp_available, ok)
            self._json({"success": ok,
                        "message": (f"XP set: gross={exp_gross:,} available={exp_available:,}"
                                    if ok else "Avatar not found")})
            return

        # ── Add / subtract XP delta (adds to both gross and available)
        if path == "/api/add_exp":
            avatar_id = int(data.get("uid", 0))
            amount    = max(-9_999_999, min(int(data.get("amount", 0)), 9_999_999))
            new_gross = db.add_exp(avatar_id, amount)
            # Re-read available after add_exp (it modifies both fields)
            ad = db.get_avatar_data(avatar_id) or ""
            parts = ad.split(",")
            try:
                new_avail = int(parts[26]) if len(parts) > 26 else 0
            except ValueError:
                new_avail = 0
            sign = "+" if amount >= 0 else ""
            log.info("[ADMIN] add_exp avatar_id=%d delta=%s%d gross=%d avail=%d",
                     avatar_id, sign, amount, new_gross, new_avail)
            self._json({"success": True,
                        "message": (f"XP {sign}{amount:,} → "
                                    f"gross={new_gross:,} available={new_avail:,}"),
                        "exp_gross": new_gross,
                        "exp_available": new_avail})
            return

        # ── Reset a user's password (super-admin only)
        if path == "/api/reset_password":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            import hashlib
            uid      = int(data.get("uid", 0))
            password = str(data.get("password", "")).strip()
            if not password:
                self._json({"success": False, "message": "Password cannot be empty"})
                return
            pw_md5 = hashlib.md5(password.encode()).hexdigest()
            ok = db.reset_password(uid, pw_md5)
            log.info("[ADMIN] reset_password uid=%d ok=%s", uid, ok)
            self._json({"success": ok,
                        "message": "Password reset" if ok else "User not found"})
            return

        # ── Delete old private messages (super-admin only)
        if path == "/api/cleanup_messages":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            days = max(1, int(data.get("days", 30)))
            deleted = db.delete_old_messages(days)
            log.info("[ADMIN] cleanup_messages days=%d deleted=%d", days, deleted)
            self._json({"success": True,
                        "message": f"Deleted {deleted} message(s) older than {days} day(s)",
                        "deleted_count": deleted})
            return

        # ── Grant all purchasable poses to a user
        if path == "/api/grant_all_poses":
            uid_target = int(data.get("uid", 0))
            if not uid_target:
                self._json({"success": False, "message": "uid required"}, 400)
                return
            # Collect every pose ID across all pose price lists
            pose_keys = [k for k in mnf_server.PRICE_LISTS if k.endswith("_poses")]
            all_ids = sorted({e["id"]
                              for k in pose_keys
                              for e in mnf_server.PRICE_LISTS[k]})
            for pid in all_ids:
                db.add_sex_pose(uid_target, pid)
            log.info("[ADMIN] grant_all_poses avatar_id=%d count=%d", uid_target, len(all_ids))
            self._json({"success": True,
                        "message": f"Granted {len(all_ids)} pose(s) to uid {uid_target}",
                        "count": len(all_ids)})
            return

        # ── Purge all player data (super-admin only — irreversible)
        if path == "/api/purge_players":
            if not is_super:
                self._json({"success": False, "message": "Super-admin only"}, 403)
                return
            confirm_token = data.get("confirm", "")
            if confirm_token != "PURGE":
                self._json({"success": False,
                            "message": 'Send confirm="PURGE" to confirm this destructive action'},
                           400)
                return
            counts = db.purge_all_players()
            log.warning("[ADMIN] purge_players executed: %s", counts)
            self._json({
                "success": True,
                "message": "All player data purged.",
                "counts": counts,
            })
            return

        self._json({"success": False, "message": "Not found"}, 404)


# ─── Entry point ──────────────────────────────────────────────────────────────

def run_admin_server(port: int = ADMIN_PORT):
    server = HTTPServer(("0.0.0.0", port), AdminHandler)
    log.info("[ADMIN] Panel running on http://0.0.0.0:%d/  (admin user: %s)", port, ADMIN_USER)
    server.serve_forever()
