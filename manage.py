#!/usr/bin/env python3
"""
MNF Club — Admin CLI
Manage player accounts without touching the server.

Usage:
  python manage.py adduser  NAME PASSWORD [--gender m|f] [--premium] [--cash N] [--country CC]
  python manage.py listusers
  python manage.py showuser  NAME_OR_ID
  python manage.py passwd    NAME_OR_ID NEW_PASSWORD
  python manage.py setcash   NAME_OR_ID AMOUNT
  python manage.py addcash   NAME_OR_ID AMOUNT
  python manage.py setpremium NAME_OR_ID 0|1
  python manage.py addfriend  NAME_OR_ID FRIEND_NAME_OR_ID
  python manage.py removefriend NAME_OR_ID FRIEND_NAME_OR_ID
  python manage.py deluser   NAME_OR_ID
"""

import argparse
import hashlib
import sys
from typing import Optional

import db


# ── Helpers ───────────────────────────────────────────────────────────────────

def _md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()

def _md5_user(email: str, password: str) -> str:
    """Matches the client formula: MD5(email.toLowerCase() + password)."""
    return hashlib.md5((email.lower() + password).encode()).hexdigest()


def _resolve(name_or_id: str) -> Optional[dict]:
    """Look up a user by numeric ID or by name."""
    if name_or_id.isdigit():
        u = db.get_user(int(name_or_id))
        if u:
            return u
    # Fall through to name lookup (also handles non-digit strings)
    return db.get_user_by_name(name_or_id)


def _require(name_or_id: str) -> dict:
    u = _resolve(name_or_id)
    if u is None:
        print(f"Error: user '{name_or_id}' not found.")
        sys.exit(1)
    return u


def _print_user(u: dict) -> None:
    friends = u.get("friends", [])
    print(f"  ID        : {u['id']}")
    print(f"  Name      : {u['name']}")
    print(f"  Gender    : {'Male' if _gender_from_ad(u) == 1 else 'Female'}")
    print(f"  Premium   : {'Yes' if u['premium'] else 'No'}")
    print(f"  Cash      : {u['cash']}")
    print(f"  Country   : {u['from'] or '—'}")
    print(f"  About     : {u['about'] or '—'}")
    print(f"  Friends   : {friends}")
    print(f"  Outfits   : {[o['name'] for o in u.get('outfits', [])]}")
    print(f"  Items     : {len(u.get('items', []))}")
    print(f"  Ignore IDs: {u.get('ignore_ids', [])}")


def _gender_from_ad(u: dict) -> int:
    """Extract gender from avatar_data field 2 (1=M, 2=F)."""
    ad = u.get("avatar_data", "")
    parts = ad.split(",")
    try:
        return int(parts[2])
    except (IndexError, ValueError):
        return 2


# ── Sub-commands ──────────────────────────────────────────────────────────────

def cmd_adduser(args) -> None:
    gender = 1 if args.gender.lower() in ("m", "male", "1") else 2
    email  = (args.email or "").strip().lower()
    pw_md5 = _md5_user(email, args.password) if email else _md5(args.password)
    try:
        uid = db.create_user(
            name=args.name,
            password_md5=pw_md5,
            gender=gender,
            premium=1 if args.premium else 0,
            cash=args.cash,
            origin=args.country,
            email=email,
        )
    except Exception as e:
        print(f"Error creating user: {e}")
        sys.exit(1)
    print(f"Created user '{args.name}' with ID {uid}.")
    print(f"  Email   : {email or '(none)'}")
    print(f"  Gender  : {'Male' if gender == 1 else 'Female'}")
    print(f"  Premium : {'Yes' if args.premium else 'No'}")
    print(f"  Cash    : {args.cash}")
    print(f"  MD5 pw  : {pw_md5}")


def cmd_listusers(args) -> None:
    users = db.list_users()
    if not users:
        print("No users in database.")
        return
    fmt = "{:<12} {:<22} {:<8} {:>6} {}"
    print(fmt.format("ID", "Name", "Premium", "Cash", "Country"))
    print("-" * 64)
    for u in users:
        print(fmt.format(
            u["id"],
            u["name"],
            "Yes" if u["premium"] else "No",
            u["cash"],
            u["origin"] or "—",
        ))
    print(f"\n{len(users)} user(s) total.")


def cmd_showuser(args) -> None:
    u = _require(args.user)
    print(f"\nUser record for '{u['name']}':")
    _print_user(u)


def cmd_passwd(args) -> None:
    u = _require(args.user)
    row = db._conn().execute("SELECT email FROM users WHERE id=?", (u["id"],)).fetchone()
    email = (row["email"] if row else "") or ""
    new_md5 = _md5_user(email, args.password) if email else _md5(args.password)
    db.change_password(u["id"], new_md5)
    print(f"Password updated for '{u['name']}'.")
    if email:
        print(f"  Hash formula: MD5({email!r} + password)")
    print(f"  New MD5: {new_md5}")


def cmd_setcash(args) -> None:
    u = _require(args.user)
    db.set_cash(u["id"], args.amount)
    print(f"Cash for '{u['name']}' set to {args.amount}.")


def cmd_addcash(args) -> None:
    u = _require(args.user)
    db.add_cash(u["id"], args.amount)
    new_cash = db.get_cash(u["id"])
    print(f"Added {args.amount} cash to '{u['name']}'. New balance: {new_cash}.")


def cmd_setpremium(args) -> None:
    u = _require(args.user)
    val = int(bool(int(args.value)))
    db.set_premium(u["id"], val)
    print(f"Premium for '{u['name']}' set to {'Yes' if val else 'No'}.")


def cmd_addfriend(args) -> None:
    u = _require(args.user)
    f = _require(args.friend)
    if u["id"] == f["id"]:
        print("Cannot add yourself as a friend.")
        sys.exit(1)
    db.add_friend(u["id"], f["id"])
    db.add_friend(f["id"], u["id"])
    print(f"Friendship added: '{u['name']}' <-> '{f['name']}'.")


def cmd_removefriend(args) -> None:
    u = _require(args.user)
    f = _require(args.friend)
    db.remove_friend(u["id"], f["id"])
    db.remove_friend(f["id"], u["id"])
    print(f"Friendship removed: '{u['name']}' <-> '{f['name']}'.")


def cmd_deluser(args) -> None:
    u = _require(args.user)
    confirm = input(f"Delete user '{u['name']}' (ID {u['id']})? [y/N] ").strip().lower()
    if confirm != "y":
        print("Cancelled.")
        return
    db.delete_user(u["id"])
    print(f"User '{u['name']}' deleted.")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    db.init_db()

    parser = argparse.ArgumentParser(
        prog="manage.py",
        description="MNF Club admin CLI — manage player accounts",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # adduser
    p = sub.add_parser("adduser", help="Create a new player account")
    p.add_argument("name",     help="Username (must be unique)")
    p.add_argument("password", help="Plaintext password")
    p.add_argument("--email",   default="", help="Email address (required to log in via the game form)")
    p.add_argument("--gender",  default="f", metavar="m|f",
                   help="Avatar gender: m or f (default: f)")
    p.add_argument("--premium", action="store_true", help="Grant premium status")
    p.add_argument("--cash",    type=int, default=0, help="Starting cash amount")
    p.add_argument("--country", default="", metavar="CC", help="Country / origin string")
    p.set_defaults(func=cmd_adduser)

    # listusers
    p = sub.add_parser("listusers", help="List all player accounts")
    p.set_defaults(func=cmd_listusers)

    # showuser
    p = sub.add_parser("showuser", help="Show full details for one player")
    p.add_argument("user", help="Username or numeric ID")
    p.set_defaults(func=cmd_showuser)

    # passwd
    p = sub.add_parser("passwd", help="Change a player's password")
    p.add_argument("user",     help="Username or numeric ID")
    p.add_argument("password", help="New plaintext password")
    p.set_defaults(func=cmd_passwd)

    # setcash
    p = sub.add_parser("setcash", help="Set a player's cash to an exact amount")
    p.add_argument("user",   help="Username or numeric ID")
    p.add_argument("amount", type=int, help="New cash balance")
    p.set_defaults(func=cmd_setcash)

    # addcash
    p = sub.add_parser("addcash", help="Add (or subtract with negative) cash")
    p.add_argument("user",   help="Username or numeric ID")
    p.add_argument("amount", type=int, help="Amount to add (negative to subtract)")
    p.set_defaults(func=cmd_addcash)

    # setpremium
    p = sub.add_parser("setpremium", help="Enable or disable premium status")
    p.add_argument("user",  help="Username or numeric ID")
    p.add_argument("value", choices=["0", "1"], help="0 = off, 1 = on")
    p.set_defaults(func=cmd_setpremium)

    # addfriend
    p = sub.add_parser("addfriend", help="Add a mutual friendship between two players")
    p.add_argument("user",   help="First player (username or ID)")
    p.add_argument("friend", help="Second player (username or ID)")
    p.set_defaults(func=cmd_addfriend)

    # removefriend
    p = sub.add_parser("removefriend", help="Remove a mutual friendship")
    p.add_argument("user",   help="First player (username or ID)")
    p.add_argument("friend", help="Second player (username or ID)")
    p.set_defaults(func=cmd_removefriend)

    # deluser
    p = sub.add_parser("deluser", help="Permanently delete a player account")
    p.add_argument("user", help="Username or numeric ID")
    p.set_defaults(func=cmd_deluser)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
