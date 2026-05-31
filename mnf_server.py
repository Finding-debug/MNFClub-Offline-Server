#!/usr/bin/env python3
"""
MNF Club Private Server
Implements the Flash socket protocol observed in requests.log / debug.log.

Port layout (mirroring servers_list.php):
  843         – Flash cross-domain policy
  200x / 201x / 202x / … – per-world proxy sockets:
      top_socket   (+0)  main channel  (login, ping, invites, avatar details, outfit, cash …)
      area_socket  (+1)  area session — avatar visibility, movement, beds/poles/stalls
      game_socket  (+2)  mini-game channel
      chat_socket  (+3)  public chat in the current area
"""

import asyncio
import datetime
import logging
import os
import random
import re
import string
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import db

# Event loop reference — set by start_server() so non-asyncio threads (admin
# panel) can schedule calls onto the loop via loop.call_soon_threadsafe().
_LOOP: Optional[asyncio.AbstractEventLoop] = None

# ──────────────────────────────────────────────────────────────────────────────
# Logging
# ──────────────────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S.%f",
)
log = logging.getLogger("mnf")

# ── Dedicated CLIENT-XML wire log ────────────────────────────────────────────
# Every raw XML message from a client is written here, one line per message.
# This is invaluable for figuring out unknown protocol shapes — `tail -f`
# the file while playing in-game to see exactly what the SWF sends.
_REQ_LOG_PATH = os.path.join(os.path.dirname(__file__), "client_requests.log")
req_log = logging.getLogger("mnf.requests")
req_log.setLevel(logging.INFO)
req_log.propagate = False           # don't echo to the main console handler
_req_handler = logging.FileHandler(_REQ_LOG_PATH, encoding="utf-8")
_req_handler.setFormatter(logging.Formatter(
    "[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))
req_log.addHandler(_req_handler)


def _log_client_msg(socket_name: str, world_base: int, raw: str,
                    avatar_uid: Optional[int] = None) -> None:
    """Append a one-line record of an inbound client message."""
    aid = f"avatar={avatar_uid}" if avatar_uid is not None else "avatar=?"
    req_log.info("[%s-%d] [%s] %s", socket_name, world_base, aid, raw[:1000])


def _log_unhandled(socket_name: str, world_base: int, msg: str,
                   avatar_uid: Optional[int] = None) -> None:
    """Mirror unknown messages to the main console at WARNING so they're visible."""
    aid = f"avatar={avatar_uid}" if avatar_uid is not None else "avatar=?"
    log.warning("[%s-%d] [UNHANDLED] [%s] %s",
                socket_name, world_base, aid, msg[:500])
    req_log.info("[%s-%d] [UNHANDLED] [%s] %s",
                 socket_name, world_base, aid, msg[:1000])

# ──────────────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────────────
HOST = "0.0.0.0"
POLICY_PORT = 843
PING_INTERVAL = 60          # seconds between server-initiated pings on idle sockets
NULL = b"\x00"              # Flash XML socket terminator

WORLDS = [
    {"name": "Beaver Bash",                    "base": 2020},
    {"name": "Big Bang",                       "base": 2000},
    {"name": "Booty Camp",                     "base": 2015},
    {"name": "Glory Hole",                     "base": 2005},
    {"name": "Hungry Milf",                    "base": 2025},
    {"name": "Nether Region",                  "base": 2050},
    {"name": "Pink Taco (Espanol,Portuguese)", "base": 2030},
    {"name": "Sugar Basin",                    "base": 2040},
    {"name": "Tight Lipped",                   "base": 2035},
]

POLICY_XML = (
    '<?xml version="1.0"?>\n'
    '<!DOCTYPE cross-domain-policy SYSTEM "/xml/dtds/cross-domain-policy.dtd">\n'
    '<cross-domain-policy>\n'
    '    <allow-access-from domain="*" to-ports="*" />\n'
    '</cross-domain-policy>'
).encode()

# ──────────────────────────────────────────────────────────────────────────────
# Pose → cum act IDs (extracted from decoded SWF frame_2/DoAction.as files)
#
# Key   = sex_pose_to_load string (e.g. "sex_male_3", "sex_mmf_6")
# Value = dict mapping act_selector clip name → 0-based cum act indices list
#
# For single-selector poses: only "act_selector" key.
# For multi-participant poses (MMF, MMMF, etc.): one key per selector.
#
# Cum index conventions within each selector's list:
#   [0] = primary cum  (In Pussy / CUM / Squirt — whatever fires first)
#   [1] = secondary    (In Ass, if present)
#   [2] = tertiary     (Cum Out / Cum In Mouth / …)
#
# ★ = verified by direct SWF file scan   ☆ = from prior scan (unverified)
# ──────────────────────────────────────────────────────────────────────────────
_POSE_CUM_ACTS: Dict[str, Dict[str, List[int]]] = {
    # Indices are 0-based, counting only AddAct() calls (AddLabel ignored).
    # For poses with conditional branches (sex_bulk_*), all reachable cum
    # indices across both branches are included.
    # Multi-selector poses list each selector independently.

    # ── sex_bff ───────────────────────────────────────────────────────────────
    "sex_bff_0":  {"act_selector": [],    "act_selector2": [7]},

    # ── sex_bulk ──────────────────────────────────────────────────────────────
    "sex_bulk_0": {"act_selector": [7, 8]},
    "sex_bulk_1": {"act_selector": [9, 10, 11]},
    # beard==-1: [5]; beard!=-1: [11,12,13]
    "sex_bulk_2": {"act_selector": [5, 11, 12, 13]},
    # beard==-1: [5]; beard!=-1: [9,10,11]
    "sex_bulk_3": {"act_selector": [5, 9, 10, 11]},
    # beard==-1: [5,6]; beard!=-1: [9,10]
    "sex_bulk_4": {"act_selector": [5, 6, 9, 10]},

    # ── sex_female ────────────────────────────────────────────────────────────
    "sex_female_0":  {"act_selector": [12, 13]},
    "sex_female_1":  {"act_selector": [11, 12, 13]},
    "sex_female_2":  {"act_selector": [7]},
    "sex_female_3":  {"act_selector": [8, 9]},
    "sex_female_4":  {"act_selector": [8, 9]},
    "sex_female_5":  {"act_selector": [10, 11, 12]},
    "sex_female_6":  {"act_selector": [9, 10, 11]},
    "sex_female_7":  {"act_selector": [5]},
    "sex_female_8":  {"act_selector": [10, 11, 12]},
    "sex_female_9":  {"act_selector": [9]},
    "sex_female_10": {"act_selector": [12]},
    "sex_female_11": {"act_selector": [11, 12, 13]},
    "sex_female_12": {"act_selector": [9, 10]},
    "sex_female_13": {"act_selector": [9, 10]},

    # ── sex_ffm ───────────────────────────────────────────────────────────────
    "sex_ffm_0": {"act_selector": [13, 14, 15, 16]},
    "sex_ffm_1": {"act_selector": [10],    "act_selector2": [8, 9]},
    "sex_ffm_2": {"act_selector": [5]},
    "sex_ffm_3": {"act_selector": [6]},
    "sex_ffm_4": {"act_selector": [9, 10]},
    "sex_ffm_5": {"act_selector": [5]},
    "sex_ffm_6": {"act_selector": [16, 17, 18, 19, 20]},
    "sex_ffm_7": {"act_selector": [8, 9],  "act_selector2": [8, 9]},
    "sex_ffm_8": {"act_selector": [],      "act_selector2": [7]},

    # ── sex_male ──────────────────────────────────────────────────────────────
    "sex_male_0":  {"act_selector": [13, 14, 15]},
    "sex_male_1":  {"act_selector": [12, 13, 14]},
    "sex_male_2":  {"act_selector": [11, 12, 13]},
    "sex_male_3":  {"act_selector": [11, 12]},
    "sex_male_4":  {"act_selector": [6]},
    "sex_male_5":  {"act_selector": [9, 10, 11]},
    "sex_male_6":  {"act_selector": [9, 10, 11]},
    "sex_male_7":  {"act_selector": [5]},
    "sex_male_8":  {"act_selector": [5]},
    "sex_male_9":  {"act_selector": [5, 6]},
    "sex_male_10": {"act_selector": [9, 10]},
    "sex_male_11": {"act_selector": [5]},
    "sex_male_12": {"act_selector": [9, 10]},
    "sex_male_13": {"act_selector": [9, 10]},
    "sex_male_14": {"act_selector": [5]},
    "sex_male_15": {"act_selector": [9]},
    "sex_male_16": {"act_selector": [8, 9]},
    "sex_male_17": {"act_selector": [9, 10, 11]},
    "sex_male_18": {"act_selector": [9, 10, 11]},
    "sex_male_19": {"act_selector": [6]},
    "sex_male_20": {"act_selector": [9]},
    "sex_male_21": {"act_selector": [9, 10]},

    # ── sex_mmf ───────────────────────────────────────────────────────────────
    "sex_mmf_0": {"act_selector": [12, 13, 14], "act_selector2": [9, 10]},
    "sex_mmf_1": {"act_selector": [5]},
    "sex_mmf_2": {"act_selector": [5],  "act_selector2": [5]},
    "sex_mmf_3": {"act_selector": [4],  "act_selector2": [9, 10]},
    "sex_mmf_4": {"act_selector": [9, 10], "act_selector2": [6]},
    "sex_mmf_5": {"act_selector": [9],  "act_selector2": [7]},
    "sex_mmf_6": {"act_selector": [12, 13], "act_selector2": [6]},
    "sex_mmf_7": {"act_selector": [5],  "act_selector2": [5]},

    # ── sex_mmff ──────────────────────────────────────────────────────────────
    "sex_mmff_0": {"act_selector": [13, 14, 15, 16], "act_selector2": [8, 9]},
    "sex_mmff_1": {"act_selector": [9, 10, 11], "act_selector2": [9, 10, 11]},

    # ── sex_mmmf ──────────────────────────────────────────────────────────────
    "sex_mmmf_0": {"act_selector": [6], "act_selector2": [6], "act_selector3": [6]},
    "sex_mmmf_1": {"act_selector": [9, 10]},

    # ── sex_sf ────────────────────────────────────────────────────────────────
    "sex_sf_0":  {"act_selector": [16, 17, 18, 19]},
    "sex_sf_1":  {"act_selector": [9, 10, 11]},
    "sex_sf_2":  {"act_selector": [9]},
    "sex_sf_3":  {"act_selector": [9, 10]},
    "sex_sf_4":  {"act_selector": [8, 9]},
    "sex_sf_5":  {"act_selector": [9, 10, 11]},
    "sex_sf_6":  {"act_selector": [9, 10, 11]},
    "sex_sf_7":  {"act_selector": [7]},
    "sex_sf_8":  {"act_selector": [9]},
    "sex_sf_9":  {"act_selector": [9, 10]},
    "sex_sf_10": {"act_selector": [9, 10]},

    # ── sex_sff / sex_sfff / sex_sffm / sex_sfm ──────────────────────────────
    "sex_sff_0":  {"act_selector": [8, 9], "act_selector2": [8, 9]},
    "sex_sff_1":  {"act_selector": [],     "act_selector2": [7]},
    "sex_sfff_0": {"act_selector": [8, 9], "act_selector2": [8, 9], "act_selector3": [8, 9]},
    "sex_sffm_0": {"act_selector": [8, 9], "act_selector2": [8, 9], "act_selector3": [8, 9]},
    "sex_sfm_0":  {"act_selector": [8, 9], "act_selector2": [8, 9]},
    "sex_sfm_1":  {"act_selector": [],     "act_selector2": [7]},

    # ── sex_sm ────────────────────────────────────────────────────────────────
    "sex_sm_0": {"act_selector": [11, 12]},
    "sex_sm_1": {"act_selector": [6, 7]},
    "sex_sm_2": {"act_selector": [8, 9]},
    "sex_sm_3": {"act_selector": [5, 6]},
    "sex_sm_4": {"act_selector": [5, 6]},
    "sex_sm_5": {"act_selector": [7]},
    "sex_sm_6": {"act_selector": [9]},
    "sex_sm_7": {"act_selector": [5]},
}


def _bed_pose_cum_ids(bed, selector_name: str = "act_selector") -> List[int]:
    """Return cum act indices for *selector_name* in the pose loaded in *bed*.

    Parses sex_pose_to_load from bed.last_start_xml (always a string like
    "sex_male_3" or "sex_mmf_6"), then looks up the per-selector list in
    _POSE_CUM_ACTS.  Returns [] if the pose or selector is not in the table.
    """
    if bed.last_start_xml is None:
        return []
    try:
        root = ET.fromstring(bed.last_start_xml.rstrip("\x00"))
    except ET.ParseError:
        return []
    pose_name = root.get("sex_pose_to_load", "")
    if not pose_name:
        return []
    return list(_POSE_CUM_ACTS.get(pose_name, {}).get(selector_name, []))


# ──────────────────────────────────────────────────────────────────────────────
# Static price lists (catalog data — not per-user, no need for DB)
# ──────────────────────────────────────────────────────────────────────────────
PRICE_LISTS: Dict[str, List[dict]] = {
    "plastic_surgery": [
        {"id": 0, "name": "Abdomen", "price": 1000, "premium": 0},
        {"id": 1, "name": "Breast",  "price": 1000, "premium": 0},
        {"id": 2, "name": "Areola",  "price": 1000, "premium": 0},
        {"id": 3, "name": "Nose",    "price": 1000, "premium": 0},
        {"id": 4, "name": "Lips",    "price": 1000, "premium": 0},
        {"id": 5, "name": "Jaw",     "price": 1000, "premium": 0},
        {"id": 6, "name": "Eyes",    "price": 1000, "premium": 0},
        {"id": 7, "name": "Ears",    "price": 1000, "premium": 0},
    ],
    # Hair salon & makeup — 500 per service item.
    # id→param mappings observed from the client:
    #   0 = hair_style   (field 14)   5 = pubic_hair    (field 13)
    #   1 = hair_color   (field 5)    6 = skin_color    (field 4)
    #   2 = eyes_color   (field 6)    7 = lip_color     (field 39)
    #   3 = eye_brows    (field 20)   8 = eyeshade_color(field 40)
    #   4 = chest_hair   (field 12)
    "hair_salon": [
        {"id": 0, "name": "Hair Style",      "price": 500, "premium": 0},
        {"id": 1, "name": "Hair Color",      "price": 500, "premium": 0},
        {"id": 2, "name": "Eye Color",       "price": 500, "premium": 0},
        {"id": 3, "name": "Eyebrows",        "price": 500, "premium": 0},
        {"id": 4, "name": "Chest Hair",      "price": 500, "premium": 0},
        {"id": 5, "name": "Pubic Hair",      "price": 500, "premium": 0},
        {"id": 6, "name": "Skin Color",      "price": 500, "premium": 0},
        {"id": 7, "name": "Lip Color",       "price": 500, "premium": 0},
        {"id": 8, "name": "Eyeshade Color",  "price": 500, "premium": 0},
    ],
    # Female outfits — all free, IDs 1-50 cover all available outfits
    "outfit_woman": [
        {"id":  2, "name": "Top & Mini-skirt",  "price": 500, "premium": 0},
        {"id":  4, "name": "Cocktail Dress",     "price": 5000, "premium": 0},
        {"id":  5, "name": "Latex Suit",         "price": 5000, "premium": 0},
        {"id":  6, "name": "Short Skirt",        "price": 5000, "premium": 0},
        {"id":  7, "name": "V-String Bikini",    "price": 5000, "premium": 0},
        {"id":  8, "name": "Nurse Outfit",       "price": 5000, "premium": 0},
        {"id":  9, "name": "Stripper Outfit",    "price": 5000, "premium": 0},
        {"id": 10, "name": "Schoolgirl",         "price": 5000, "premium": 0},
        {"id": 11, "name": "Policewoman",        "price": 5000, "premium": 0},
        {"id": 12, "name": "Bunny Suit",         "price": 5000, "premium": 0},
        {"id": 13, "name": "French Maid",        "price": 5000, "premium": 0},
        {"id": 14, "name": "Businesswoman",      "price": 5000, "premium": 0},
        {"id": 15, "name": "Elf Costume",        "price": 5000, "premium": 0},
        {"id": 16, "name": "Cheerleader",        "price": 5000, "premium": 0},
        {"id": 17, "name": "Sporty Outfit",      "price": 5000, "premium": 0},
        {"id": 18, "name": "Goth Outfit",        "price": 5000, "premium": 0},
        {"id": 19, "name": "Summer Dress",       "price": 5000, "premium": 0},
        {"id": 20, "name": "Evening Gown",       "price": 5000, "premium": 0},
        {"id": 21, "name": "Cat Costume",        "price": 5000, "premium": 0},
        {"id": 22, "name": "Witch Costume",      "price": 5000, "premium": 0},
        {"id": 23, "name": "Kimono",             "price": 5000, "premium": 0},
        {"id": 24, "name": "Bikini Set",         "price": 500, "premium": 0},
        {"id": 25, "name": "Swim Suit",          "price": 5000, "premium": 0},
        {"id": 26, "name": "Party Dress",        "price": 5000, "premium": 0},
        {"id": 27, "name": "Cowgirl",            "price": 5000, "premium": 0},
        {"id": 28, "name": "Pirate",             "price": 5000, "premium": 0},
        {"id": 29, "name": "Lingerie Set",       "price": 5000, "premium": 0},
        {"id": 30, "name": "Santa Outfit",       "price": 5000, "premium": 0},
        {"id": 31, "name": "Yoga Pants",         "price": 5000, "premium": 0},
        {"id": 32, "name": "Secretary",          "price": 5000, "premium": 0},
        {"id": 33, "name": "Stewardess",         "price": 5000, "premium": 0},
        {"id": 34, "name": "Punk Girl",          "price": 5000, "premium": 0},
        {"id": 35, "name": "Fantasy Armor",      "price": 5000, "premium": 0},
        {"id": 36, "name": "Tennis Outfit",      "price": 5000, "premium": 0},
        {"id": 37, "name": "Dominatrix",         "price": 5000, "premium": 0},
        {"id": 38, "name": "Military Girl",      "price": 5000, "premium": 0},
        {"id": 39, "name": "Mechanic Girl",      "price": 5000, "premium": 0},
        {"id": 40, "name": "Harem Girl",         "price": 5000, "premium": 0},
        {"id": 41, "name": "Tribal Outfit",      "price": 5000, "premium": 0},
        {"id": 42, "name": "Medieval Dress",     "price": 5000, "premium": 0},
        {"id": 43, "name": "Geisha",             "price": 5000, "premium": 0},
        {"id": 44, "name": "Cyberpunk Girl",     "price": 5000, "premium": 0},
        {"id": 45, "name": "Angel Costume",      "price": 5000, "premium": 0},
        {"id": 46, "name": "Devil Costume",      "price": 5000, "premium": 0},
        {"id": 47, "name": "Mermaid Outfit",     "price": 5000, "premium": 0},
        {"id": 48, "name": "Sci-Fi Suit",        "price": 5000, "premium": 0},
        {"id": 49, "name": "Vampire Outfit",     "price": 5000, "premium": 0},
        {"id": 50, "name": "Disco Girl",         "price": 5000, "premium": 0},
    ],
    "outfit_man": [
        {"id":  1, "name": "Boxers",             "price": 500, "premium": 0},
        {"id":  3, "name": "Suit",               "price": 1000, "premium": 0},
        {"id":  5, "name": "Casual Shirt",       "price": 200, "premium": 0},
        {"id":  6, "name": "Tank Top",           "price": 200, "premium": 0},
        {"id":  7, "name": "Tuxedo",             "price": 5000, "premium": 0},
        {"id":  8, "name": "Doctor Outfit",      "price": 5000, "premium": 0},
        {"id":  9, "name": "Police Officer",     "price": 5000, "premium": 0},
        {"id": 10, "name": "Cowboy",             "price": 5000, "premium": 0},
        {"id": 11, "name": "Military",           "price": 5000, "premium": 0},
        {"id": 12, "name": "Sports Gear",        "price": 5000, "premium": 0},
        {"id": 13, "name": "Biker",              "price": 5000, "premium": 0},
        {"id": 14, "name": "Swim Shorts",        "price": 500, "premium": 0},
        {"id": 15, "name": "Pirate",             "price": 5000, "premium": 0},
        {"id": 16, "name": "Mechanic",           "price": 5000, "premium": 0},
        {"id": 17, "name": "Santa Outfit",       "price": 5000, "premium": 0},
        {"id": 18, "name": "Viking",             "price": 5000, "premium": 0},
        {"id": 19, "name": "Chef",               "price": 5000, "premium": 0},
        {"id": 20, "name": "Vampire",            "price": 5000, "premium": 0},
    ],
    # Purchasable items — full catalogue from ItemData.names in the game SWF.
    # id 0  = Motel Room Key (handled via rental system, not shop)
    # id 4  = Hotel Plaza Room Key (handled via rental system, not shop)
    # ids 11/13/16/17/23/24 = potions (bought via shaman, handled separately)
    "items": [
        # ── Consumables / gifts ──────────────────────────────────────────────
        {"id":  1, "name": "Penis Growth Pills",            "price":   5000, "premium": 0},
        {"id":  2, "name": "Bouquet",                       "price":   1000, "premium": 0},
        {"id":  3, "name": "Double Ended Dildo",            "price":   2000, "premium": 0},
        {"id":  5, "name": "Black Dual Dildo",              "price":   2000, "premium": 0},
        {"id":  7, "name": "Strap-On Harness",              "price":   2000, "premium": 0},
        {"id":  9, "name": "Fake Gold Brick",               "price":   1000, "premium": 0},
        # ── Potions (also buyable here as permanent items) ───────────────────
        {"id": 11, "name": "Futa Potion (Small Dose)",      "price":  10000, "premium": 0},
        {"id": 12, "name": "Futa Potion (Big Dose)",        "price":  20000, "premium": 0},
        {"id": 13, "name": "Lactation Potion (Small Dose)", "price":  10000, "premium": 0},
        {"id": 14, "name": "Lactation Potion (Big Dose)",   "price":  20000, "premium": 0},
        {"id": 16, "name": "Super Bulk Potion (Small Dose)","price":  10000, "premium": 0},
        {"id": 17, "name": "Super Bulk Potion (Big Dose)",  "price":  20000, "premium": 0},
        {"id": 21, "name": "OctoDildotron",                 "price":  10000, "premium": 0},
        {"id": 23, "name": "Double Dick (Small Dose)",      "price":  10000, "premium": 0},
        {"id": 24, "name": "Double Dick (Big Dose)",        "price":  20000, "premium": 0},
        # ── Car / transport ──────────────────────────────────────────────────
        {"id": 15, "name": "Car Keys",                      "price":  50000, "premium": 0},
        # ── Venues (private properties) ──────────────────────────────────────
        {"id":  6, "name": "Studio Apartment Key",          "price":  50000, "premium": 0},
        {"id":  8, "name": "2 Bedroom House Key",           "price": 200000, "premium": 0},
        {"id": 10, "name": "Yacht Key",                     "price": 300000, "premium": 0},
        {"id": 18, "name": "Wedding Venue Reservation",     "price": 150000, "premium": 0},
        {"id": 19, "name": "Customizable Pool Table",       "price":  75000, "premium": 0},
        {"id": 20, "name": "Private Jet",                   "price": 500000, "premium": 0},
        {"id": 22, "name": "Universal Lock Pick",           "price":  30000, "premium": 0},
        {"id": 25, "name": "Dairy Farm",                    "price": 400000, "premium": 0},
        {"id": 26, "name": "Private Wrestling Arena",       "price": 350000, "premium": 0},
        {"id": 28, "name": "Czech Gloryhole Hut",           "price": 250000, "premium": 0},
        # ── The Eye of MNF — unlocks spectator mode in private venues ────────
        {"id": 27, "name": "Eye of MNF (Spectator Mode)",  "price":  75000, "premium": 0},
    ],
    # Woman hat catalog — IDs observed from official price_list requests
    "hat_woman": [
        {"id":  1, "name": "Hat 1",  "price": 500, "premium": 0},
        {"id":  2, "name": "Hat 2",  "price": 500, "premium": 0},
        {"id":  3, "name": "Hat 3",  "price": 500, "premium": 0},
        {"id":  4, "name": "Hat 4",  "price": 500, "premium": 0},
        {"id":  5, "name": "Hat 5",  "price": 500, "premium": 0},
        {"id":  6, "name": "Hat 6",  "price": 500, "premium": 0},
        {"id":  7, "name": "Hat 7",  "price": 500, "premium": 0},
        {"id":  8, "name": "Hat 8",  "price": 500, "premium": 0},
        {"id":  9, "name": "Hat 9",  "price": 500, "premium": 0},
        {"id": 10, "name": "Hat 10", "price": 500, "premium": 0},
        {"id": 11, "name": "Hat 11", "price": 500, "premium": 0},
        {"id": 12, "name": "Hat 12", "price": 500, "premium": 0},
        {"id": 13, "name": "Hat 13", "price": 500, "premium": 0},
        {"id": 14, "name": "Hat 14", "price": 500, "premium": 0},
        {"id": 15, "name": "Hat 15", "price": 500, "premium": 0},
        {"id": 16, "name": "Hat 16", "price": 500, "premium": 0},
        {"id": 17, "name": "Hat 17", "price": 500, "premium": 0},
        {"id": 18, "name": "Hat 18", "price": 500, "premium": 0},
        {"id": 19, "name": "Hat 19", "price": 500, "premium": 0},
        {"id": 20, "name": "Hat 20", "price": 500, "premium": 0},
        {"id": 21, "name": "Hat 21", "price": 500, "premium": 0},
        {"id": 22, "name": "Hat 22", "price": 500, "premium": 0},
        {"id": 23, "name": "Hat 23", "price": 500, "premium": 0},
        {"id": 24, "name": "Hat 24", "price": 500, "premium": 0},
        {"id": 25, "name": "Hat 25", "price": 500, "premium": 0},
        {"id": 26, "name": "Hat 26", "price": 500, "premium": 0},
        {"id": 27, "name": "Hat 27", "price": 500, "premium": 0},
        {"id": 28, "name": "Hat 28", "price": 500, "premium": 0},
        {"id": 29, "name": "Hat 29", "price": 500, "premium": 0},
        {"id": 30, "name": "Hat 30", "price": 500, "premium": 0},
        {"id": 31, "name": "Hat 31", "price": 500, "premium": 0},
        {"id": 32, "name": "Hat 32", "price": 500, "premium": 0},
        {"id": 33, "name": "Hat 33", "price": 500, "premium": 0},
        {"id": 34, "name": "Hat 34", "price": 500, "premium": 0},
        {"id": 35, "name": "Hat 35", "price": 500, "premium": 0},
        {"id": 36, "name": "Hat 36", "price": 500, "premium": 0},
        {"id": 37, "name": "Hat 37", "price": 500, "premium": 0},
        {"id": 38, "name": "Hat 38", "price": 500, "premium": 0},
        {"id": 39, "name": "Hat 39", "price": 500, "premium": 0},
        {"id": 40, "name": "Hat 40", "price": 500, "premium": 0},
        {"id": 41, "name": "Hat 41", "price": 500, "premium": 0},
        {"id": 42, "name": "Hat 42", "price": 500, "premium": 0},
        {"id": 43, "name": "Hat 43", "price": 500, "premium": 0},
        {"id": 44, "name": "Hat 44", "price": 500, "premium": 0},
        {"id": 45, "name": "Hat 45", "price": 500, "premium": 0},
        {"id": 46, "name": "Hat 46", "price": 500, "premium": 0},
        {"id": 47, "name": "Hat 47", "price": 500, "premium": 0},
        {"id": 48, "name": "Hat 48", "price": 500, "premium": 0},
        {"id": 49, "name": "Hat 49", "price": 500, "premium": 0},
        {"id": 50, "name": "Hat 50", "price": 500, "premium": 0},
    ],
    "hat_man": [
        {"id":  1, "name": "Hat 1",  "price": 500, "premium": 0},
        {"id":  2, "name": "Hat 2",  "price": 500, "premium": 0},
        {"id":  3, "name": "Hat 3",  "price": 500, "premium": 0},
        {"id":  4, "name": "Hat 4",  "price": 500, "premium": 0},
        {"id":  5, "name": "Hat 5",  "price": 500, "premium": 0},
        {"id":  6, "name": "Hat 6",  "price": 500, "premium": 0},
        {"id":  7, "name": "Hat 7",  "price": 500, "premium": 0},
        {"id":  8, "name": "Hat 8",  "price": 500, "premium": 0},
        {"id":  9, "name": "Hat 9",  "price": 500, "premium": 0},
        {"id": 10, "name": "Hat 10", "price": 500, "premium": 0},
        {"id": 11, "name": "Hat 11", "price": 500, "premium": 0},
        {"id": 12, "name": "Hat 12", "price": 500, "premium": 0},
        {"id": 13, "name": "Hat 13", "price": 500, "premium": 0},
        {"id": 14, "name": "Hat 14", "price": 500, "premium": 0},
        {"id": 15, "name": "Hat 15", "price": 500, "premium": 0},
        {"id": 16, "name": "Hat 16", "price": 500, "premium": 0},
        {"id": 17, "name": "Hat 17", "price": 500, "premium": 0},
        {"id": 18, "name": "Hat 18", "price": 500, "premium": 0},
        {"id": 19, "name": "Hat 19", "price": 500, "premium": 0},
        {"id": 20, "name": "Hat 20", "price": 500, "premium": 0},
        {"id": 21, "name": "Hat 21", "price": 500, "premium": 0},
        {"id": 22, "name": "Hat 22", "price": 500, "premium": 0},
        {"id": 23, "name": "Hat 23", "price": 500, "premium": 0},
        {"id": 24, "name": "Hat 24", "price": 500, "premium": 0},
        {"id": 25, "name": "Hat 25", "price": 500, "premium": 0},
        {"id": 26, "name": "Hat 26", "price": 500, "premium": 0},
        {"id": 27, "name": "Hat 27", "price": 500, "premium": 0},
        {"id": 28, "name": "Hat 28", "price": 500, "premium": 0},
        {"id": 29, "name": "Hat 29", "price": 500, "premium": 0},
        {"id": 30, "name": "Hat 30", "price": 500, "premium": 0},
    ],
    "glasses_woman": [
        {"id":  1, "name": "Glasses 1",  "price": 500, "premium": 0},
        {"id":  2, "name": "Glasses 2",  "price": 500, "premium": 0},
        {"id":  3, "name": "Glasses 3",  "price": 500, "premium": 0},
        {"id":  4, "name": "Glasses 4",  "price": 500, "premium": 0},
        {"id":  5, "name": "Glasses 5",  "price": 500, "premium": 0},
        {"id":  6, "name": "Glasses 6",  "price": 500, "premium": 0},
        {"id":  7, "name": "Glasses 7",  "price": 500, "premium": 0},
        {"id":  8, "name": "Glasses 8",  "price": 500, "premium": 0},
        {"id":  9, "name": "Glasses 9",  "price": 500, "premium": 0},
        {"id": 10, "name": "Glasses 10", "price": 500, "premium": 0},
        {"id": 11, "name": "Glasses 11", "price": 500, "premium": 0},
        {"id": 12, "name": "Glasses 12", "price": 500, "premium": 0},
        {"id": 13, "name": "Glasses 13", "price": 500, "premium": 0},
        {"id": 14, "name": "Glasses 14", "price": 500, "premium": 0},
        {"id": 15, "name": "Glasses 15", "price": 500, "premium": 0},
        {"id": 16, "name": "Glasses 16", "price": 500, "premium": 0},
        {"id": 17, "name": "Glasses 17", "price": 500, "premium": 0},
        {"id": 18, "name": "Glasses 18", "price": 500, "premium": 0},
        {"id": 19, "name": "Glasses 19", "price": 500, "premium": 0},
        {"id": 20, "name": "Glasses 20", "price": 500, "premium": 0},
    ],
    "glasses_man": [
        {"id":  1, "name": "Glasses 1",  "price": 500, "premium": 0},
        {"id":  2, "name": "Glasses 2",  "price": 500, "premium": 0},
        {"id":  3, "name": "Glasses 3",  "price": 500, "premium": 0},
        {"id":  4, "name": "Glasses 4",  "price": 500, "premium": 0},
        {"id":  5, "name": "Glasses 5",  "price": 500, "premium": 0},
        {"id":  6, "name": "Glasses 6",  "price": 500, "premium": 0},
        {"id":  7, "name": "Glasses 7",  "price": 500, "premium": 0},
        {"id":  8, "name": "Glasses 8",  "price": 500, "premium": 0},
        {"id":  9, "name": "Glasses 9",  "price": 500, "premium": 0},
        {"id": 10, "name": "Glasses 10", "price": 500, "premium": 0},
        {"id": 11, "name": "Glasses 11", "price": 500, "premium": 0},
        {"id": 12, "name": "Glasses 12", "price": 500, "premium": 0},
        {"id": 13, "name": "Glasses 13", "price": 500, "premium": 0},
        {"id": 14, "name": "Glasses 14", "price": 500, "premium": 0},
        {"id": 15, "name": "Glasses 15", "price": 500, "premium": 0},
    ],
    # Hair salon styles — all free; sent when client requests ids='all'
    "hair_salon": [
        {"id":  1, "name": "Hair Style 1",  "price": 1000, "premium": 0},
        {"id":  2, "name": "Hair Style 2",  "price": 1000, "premium": 0},
        {"id":  3, "name": "Hair Style 3",  "price": 1000, "premium": 0},
        {"id":  4, "name": "Hair Style 4",  "price": 1000, "premium": 0},
        {"id":  5, "name": "Hair Style 5",  "price": 1000, "premium": 0},
        {"id":  6, "name": "Hair Style 6",  "price": 1000, "premium": 0},
        {"id":  7, "name": "Hair Style 7",  "price": 1000, "premium": 0},
        {"id":  8, "name": "Hair Style 8",  "price": 1000, "premium": 0},
        {"id":  9, "name": "Hair Style 9",  "price": 1000, "premium": 0},
        {"id": 10, "name": "Hair Style 10", "price": 1000, "premium": 0},
        {"id": 11, "name": "Hair Style 11", "price": 1000, "premium": 0},
        {"id": 12, "name": "Hair Style 12", "price": 1000, "premium": 0},
        {"id": 13, "name": "Hair Style 13", "price": 1000, "premium": 0},
        {"id": 14, "name": "Hair Style 14", "price": 1000, "premium": 0},
        {"id": 15, "name": "Hair Style 15", "price": 1000, "premium": 0},
        {"id": 16, "name": "Hair Style 16", "price": 1000, "premium": 0},
        {"id": 17, "name": "Hair Style 17", "price": 1000, "premium": 0},
        {"id": 18, "name": "Hair Style 18", "price": 1000, "premium": 0},
        {"id": 19, "name": "Hair Style 19", "price": 1000, "premium": 0},
        {"id": 20, "name": "Hair Style 20", "price": 1000, "premium": 0},
        {"id": 21, "name": "Hair Style 21", "price": 1000, "premium": 0},
        {"id": 22, "name": "Hair Style 22", "price": 1000, "premium": 0},
        {"id": 23, "name": "Hair Style 23", "price": 1000, "premium": 0},
        {"id": 24, "name": "Hair Style 24", "price": 1000, "premium": 0},
        {"id": 25, "name": "Hair Style 25", "price": 1000, "premium": 0},
        {"id": 26, "name": "Hair Style 26", "price": 1000, "premium": 0},
        {"id": 27, "name": "Hair Style 27", "price": 1000, "premium": 0},
        {"id": 28, "name": "Hair Style 28", "price": 1000, "premium": 0},
        {"id": 29, "name": "Hair Style 29", "price": 1000, "premium": 0},
        {"id": 30, "name": "Hair Style 30", "price": 1000, "premium": 0},
    ],
    # Wild West Motel room rental — id = room_id
    "motel": [
        {"id": 0, "name": "Room 101 (1h)",  "price": 100, "premium": 0},
        {"id": 1, "name": "Room 102 (1h)",  "price": 100, "premium": 0},
        {"id": 2, "name": "Room 103 (1h)",  "price": 100, "premium": 0},
        {"id": 3, "name": "Room 104 (1h)",  "price": 100, "premium": 0},
    ],
    # Sexual Wisdom Temple purchasable poses — full lists from actual game logs.
    # Baseline starter poses (0-3 solo, 1000 FF/MM, 3000 MMF, 4000 FFM, etc.)
    # are auto-granted in _build_sex_poses_respond; they appear here too so the
    # price_list response is complete and the SWF can compare against
    # sex_poses_respond to determine what is still purchasable.
    # The client filters futa/bulk variants itself — no server-side injection needed.
    "female_poses": [
        {"id": 0,     "name": "Oral Therapy",            "price": 750,  "premium": 0},
        {"id": 1,     "name": "Rodeo",                   "price": 750,  "premium": 0},
        {"id": 2,     "name": "Boob job",                "price": 750,  "premium": 0},
        {"id": 3,     "name": "Get On Top",              "price": 1000, "premium": 0},
        {"id": 4,     "name": "Sixty-nine",              "price": 1250, "premium": 0},
        {"id": 5,     "name": "Reverse Cowgirl",         "price": 1500, "premium": 0},
        {"id": 6,     "name": "Split Poundage",          "price": 2000, "premium": 0},
        {"id": 7,     "name": "Footjob",                 "price": 2500, "premium": 0},
        {"id": 8,     "name": "Side Roller",             "price": 2500, "premium": 0},
        {"id": 9,     "name": "Face Sitting",            "price": 2850, "premium": 0},
        {"id": 10,    "name": "Rimming Delight",         "price": 4100, "premium": 0},
        {"id": 11,    "name": "Amazon Femdom",           "price": 4200, "premium": 0},
        {"id": 12,    "name": "The Lazy Man",            "price": 4200, "premium": 0},
        {"id": 13,    "name": "Thighs Spread",           "price": 3500, "premium": 0},
        {"id": 1000,  "name": "Scissoring",              "price": 750,  "premium": 0},
        {"id": 1001,  "name": "Naughty Connection",      "price": 1500, "premium": 0},
        {"id": 1002,  "name": "Femme Fatale",            "price": 2000, "premium": 0},
        {"id": 1003,  "name": "Lick it Up",              "price": 2500, "premium": 0},
        {"id": 1004,  "name": "Face Sitting FF",         "price": 2850, "premium": 0},
        {"id": 2000,  "name": "Petnis Fuck",             "price": 1000, "premium": 0},
        {"id": 3000,  "name": "Share the Love",          "price": 3000, "premium": 0},
        {"id": 3001,  "name": "Double Penetration",      "price": 3500, "premium": 0},
        {"id": 3002,  "name": "It&#39;s my turn!",       "price": 5000, "premium": 0},
        {"id": 3003,  "name": "Team Job",                "price": 4200, "premium": 0},
        {"id": 3004,  "name": "Spit Roast",              "price": 5000, "premium": 0},
        {"id": 3005,  "name": "Amoosement",              "price": 5000, "premium": 0},
        {"id": 3006,  "name": "Over the Counter",        "price": 4500, "premium": 0},
        {"id": 3007,  "name": "Stereo Slam",             "price": 5200, "premium": 0},
        {"id": 4000,  "name": "Orgasmic Unity",          "price": 3000, "premium": 0},
        {"id": 4001,  "name": "Dominatrix",              "price": 3500, "premium": 0},
        {"id": 4002,  "name": "Group Pyramid",           "price": 4500, "premium": 0},
        {"id": 4003,  "name": "Pussy Jam",               "price": 4200, "premium": 0},
        {"id": 4004,  "name": "Under Heat (Light)",      "price": 4000, "premium": 0},
        {"id": 4005,  "name": "Double Ass Sandwich",     "price": 5500, "premium": 0},
        {"id": 4006,  "name": "Pussy Stack",             "price": 6000, "premium": 0},
        {"id": 4007,  "name": "Double Blow",             "price": 5500, "premium": 0},
        {"id": 5000,  "name": "Climbing the Tree (Shower)", "price": 1000, "premium": 0},
        {"id": 6000,  "name": "Bang in Gang",            "price": 6000, "premium": 0},
        {"id": 6001,  "name": "Stuff the Turkey",        "price": 7000, "premium": 0},
        {"id": 7000,  "name": "Under Heat",              "price": 6000, "premium": 0},
        {"id": 7001,  "name": "Triple Blow",             "price": 6500, "premium": 0},
        {"id": 8000,  "name": "Swinger Unity",           "price": 6000, "premium": 0},
        {"id": 8001,  "name": "Doggy Pack",              "price": 6000, "premium": 0},
        {"id": 13000, "name": "Ballerina",               "price": 5000, "premium": 0},
        {"id": 13001, "name": "Lick&#39;n&#39;Stick",   "price": 5000, "premium": 0},
        {"id": 14001, "name": "Pile Driver",             "price": 2500, "premium": 0},
        {"id": 14002, "name": "Face Sitting SF",         "price": 2850, "premium": 0},
        {"id": 14003, "name": "Bulldog",                 "price": 4200, "premium": 0},
        {"id": 14004, "name": "Single Blow",             "price": 4000, "premium": 0},
        {"id": 14005, "name": "Turn Crimson",            "price": 5500, "premium": 0},
        {"id": 14006, "name": "Leaned-Back Pounding",    "price": 4250, "premium": 0},
        {"id": 14007, "name": "Meaty Titties",           "price": 4300, "premium": 0},
        {"id": 14008, "name": "Down Throat",             "price": 4500, "premium": 0},
        {"id": 14009, "name": "Thighs Spread",           "price": 3500, "premium": 0},
        {"id": 16001, "name": "Side Roller",             "price": 3000, "premium": 0},
        {"id": 17001, "name": "Nursing Handjob",         "price": 5750, "premium": 0},
        {"id": 18001, "name": "Back Seat Fun",           "price": 5000, "premium": 0},
        {"id": 21000, "name": "It&#39;s my turn!",       "price": 5000, "premium": 0},
        {"id": 23001, "name": "Turn Crimson (Octo)",     "price": 5000, "premium": 0},
        {"id": 32000, "name": "Triple Blow",             "price": 6500, "premium": 0},
        {"id": 36000, "name": "Double Blow",             "price": 5500, "premium": 0},
        {"id": 36001, "name": "Double Titfuck",          "price": 6000, "premium": 0},
        {"id": 39000, "name": "Head Diver",              "price": 4500, "premium": 0},
    ],
    "male_poses": [
        {"id": 0,     "name": "Pirate&#39;s Bounty",    "price": 750,  "premium": 0},
        {"id": 1,     "name": "Doggy Style",             "price": 750,  "premium": 0},
        {"id": 2,     "name": "Spooning",                "price": 750,  "premium": 0},
        {"id": 3,     "name": "Climbing The Tree",       "price": 1000, "premium": 0},
        {"id": 4,     "name": "Muff Diving",             "price": 1250, "premium": 0},
        {"id": 5,     "name": "Full Nelson",             "price": 1500, "premium": 0},
        {"id": 6,     "name": "Pile Driver",             "price": 2000, "premium": 0},
        {"id": 7,     "name": "Banana Milkshake",        "price": 2500, "premium": 0},
        {"id": 8,     "name": "Reverse Entry",           "price": 2500, "premium": 0},
        {"id": 9,     "name": "Bum Bum",                 "price": 2850, "premium": 0},
        {"id": 10,    "name": "Under Heat (1 on 1)",     "price": 3000, "premium": 0},
        {"id": 11,    "name": "Against The Wall",        "price": 3500, "premium": 0},
        {"id": 12,    "name": "Mating Press",            "price": 3900, "premium": 0},
        {"id": 13,    "name": "Bulldog",                 "price": 4200, "premium": 0},
        {"id": 14,    "name": "Reverse Titfuck",         "price": 4000, "premium": 0},
        {"id": 15,    "name": "Amoosement Solo",         "price": 4000, "premium": 0},
        {"id": 16,    "name": "Single Blow",             "price": 4000, "premium": 0},
        {"id": 17,    "name": "Turn Crimson",            "price": 5500, "premium": 0},
        {"id": 18,    "name": "Leaned-Back Pounding",    "price": 4250, "premium": 0},
        {"id": 19,    "name": "Meaty Titties",           "price": 4300, "premium": 0},
        {"id": 20,    "name": "Down Throat",             "price": 4500, "premium": 0},
        {"id": 21,    "name": "Thighs Spread",           "price": 3500, "premium": 0},
        {"id": 1000,  "name": "Pearly Gates",            "price": 750,  "premium": 0},
        {"id": 2000,  "name": "Petnis Fuck",             "price": 1000, "premium": 0},
        {"id": 3000,  "name": "Share the Love",          "price": 3000, "premium": 0},
        {"id": 3001,  "name": "Double Penetration",      "price": 3500, "premium": 0},
        {"id": 3002,  "name": "It&#39;s my turn!",       "price": 5000, "premium": 0},
        {"id": 3003,  "name": "Team Job",                "price": 4200, "premium": 0},
        {"id": 3004,  "name": "Spit Roast",              "price": 5000, "premium": 0},
        {"id": 3005,  "name": "Amoosement",              "price": 5000, "premium": 0},
        {"id": 3006,  "name": "Over the Counter",        "price": 4500, "premium": 0},
        {"id": 3007,  "name": "Stereo Slam",             "price": 5200, "premium": 0},
        {"id": 4000,  "name": "Orgasmic Unity",          "price": 3000, "premium": 0},
        {"id": 4001,  "name": "Dominatrix",              "price": 3500, "premium": 0},
        {"id": 4002,  "name": "Group Pyramid",           "price": 4500, "premium": 0},
        {"id": 4003,  "name": "Pussy Jam",               "price": 4200, "premium": 0},
        {"id": 4004,  "name": "Under Heat (Light)",      "price": 4000, "premium": 0},
        {"id": 4005,  "name": "Double Ass Sandwich",     "price": 5500, "premium": 0},
        {"id": 4006,  "name": "Pussy Stack",             "price": 6000, "premium": 0},
        {"id": 4007,  "name": "Double Blow",             "price": 5500, "premium": 0},
        {"id": 4008,  "name": "Double Titfuck",          "price": 6000, "premium": 0},
        {"id": 5000,  "name": "Climbing the Tree (Shower)", "price": 1000, "premium": 0},
        {"id": 6000,  "name": "Bang in Gang",            "price": 6000, "premium": 0},
        {"id": 6001,  "name": "Stuff the Turkey",        "price": 7000, "premium": 0},
        {"id": 7000,  "name": "Under Heat",              "price": 6000, "premium": 0},
        {"id": 7001,  "name": "Triple Blow",             "price": 6500, "premium": 0},
        {"id": 8000,  "name": "Swinger Unity",           "price": 6000, "premium": 0},
        {"id": 8001,  "name": "Doggy Pack",              "price": 6000, "premium": 0},
        {"id": 18001, "name": "Back Seat Fun",           "price": 5000, "premium": 0},
        {"id": 22001, "name": "Bumpy Ride",              "price": 4800, "premium": 0},
        {"id": 22002, "name": "Cock Sleeve",             "price": 7500, "premium": 0},
        {"id": 22003, "name": "Turn Crimson",            "price": 5500, "premium": 0},
        {"id": 22004, "name": "Anal Pretzel",            "price": 6400, "premium": 0},
        {"id": 23001, "name": "Turn Crimson (Octo)",     "price": 5000, "premium": 0},
        {"id": 25001, "name": "Turn Crimson",            "price": 5000, "premium": 0},
        {"id": 39000, "name": "Head Diver",              "price": 4500, "premium": 0},
        {"id": 40000, "name": "Interconnection",         "price": 4750, "premium": 0},
        {"id": 58000, "name": "Double Titfuck",          "price": 4000, "premium": 0},
    ],
    # Futa / shemale poses — separate list for when the SWF requests them directly
    # (e.g. group_name="futa_poses").  The client handles futa filtering itself
    # when displaying female_poses — no server-side injection needed.
    "futa_poses": [
        {"id": 2001, "name": "Futa Pose 2",    "price": 1000, "premium": 0},
        {"id": 2002, "name": "Futa Pose 3",    "price": 1200, "premium": 0},
        {"id": 2003, "name": "Futa Pose 4",    "price": 1300, "premium": 0},
        {"id": 2004, "name": "Futa Pose 5",    "price": 1400, "premium": 0},
        {"id": 2005, "name": "Futa Pose 6",    "price": 1500, "premium": 0},
        {"id": 2006, "name": "Futa Pose 7",    "price": 1600, "premium": 0},
        {"id": 2007, "name": "Futa Pose 8",    "price": 1700, "premium": 0},
    ],
    # Bulk poses — separate list for when the SWF requests them directly.
    "bulk_poses": [
        {"id": 5001, "name": "Bulk Pose 2",    "price": 1000, "premium": 0},
        {"id": 5002, "name": "Bulk Pose 3",    "price": 1200, "premium": 0},
        {"id": 5003, "name": "Bulk Pose 4",    "price": 1300, "premium": 0},
        {"id": 5004, "name": "Bulk Pose 5",    "price": 1400, "premium": 0},
        {"id": 5005, "name": "Bulk Pose 6",    "price": 1500, "premium": 0},
    ],
    # Shaman tower potions — all free.
    # IDs match ItemData.as: 11=Futa Small, 12=Futa Big,
    # 13=Lactation Small, 14=Lactation Big,
    # 16=Super Bulk Small, 17=Super Bulk Big,
    # 23=Double Dick Small, 24=Double Dick Big
    "shaman": [
        {"id": 11, "name": "Futa Potion (small)",       "price": 10000, "premium": 0},
        {"id": 12, "name": "Futa Potion (full)",        "price": 10000, "premium": 0},
        {"id": 13, "name": "Lactation Potion (small)",  "price": 10000, "premium": 0},
        {"id": 14, "name": "Lactation Potion (full)",   "price": 10000, "premium": 0},
        {"id": 16, "name": "Super Bulk Potion (small)", "price": 10000, "premium": 0},
        {"id": 17, "name": "Super Bulk Potion (full)",  "price": 10000, "premium": 0},
        {"id": 23, "name": "Double Dick (small)",       "price": 10000, "premium": 0},
        {"id": 24, "name": "Double Dick (full)",        "price": 10000, "premium": 0},
    ],
}

# Flat XP-cost lookup for the acquire_sex_pose handler.
# Pose prices are denominated in XP (exp_available), not coins.
# Built from all purchasable pose lists; covers female, male, futa, and bulk.
_POSE_XP_COST: Dict[int, int] = {
    e["id"]: e["price"]
    for key in ("female_poses", "male_poses", "futa_poses", "bulk_poses")
    for e in PRICE_LISTS.get(key, [])
}

# ──────────────────────────────────────────────────────────────────────────────
# All pose IDs known to exist in this server build
# ──────────────────────────────────────────────────────────────────────────────
# Female solo (0-999): sex_female_0 … sex_female_13
_POSES_FEMALE  = "0,1,2,3,4,5,6,7,8,9,10,11,12,13"
# Male solo (0-999): sex_male_0 … sex_male_21
_POSES_MALE    = "0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21"
# FF  (1000-1999): sex_ff_0 … sex_ff_4
_POSES_FF      = "1000,1001,1002,1003,1004"
# MM  (1000-1999): sex_mm_0
_POSES_MM      = "1000"
# MMF (3000-3999): sex_mmf_0 … sex_mmf_7
_POSES_MMF     = "3000,3001,3002,3003,3004,3005,3006,3007"
# FFM (4000-4999): sex_ffm_0 … sex_ffm_8
_POSES_FFM     = "4000,4001,4002,4003,4004,4005,4006,4007,4008"
# Shemale petnis slave (2000-2999) / master
_POSES_PETNIS_S = "2000"
_POSES_PETNIS_M = "2000"
# Shower MF (5000)
_POSES_SHOWER  = "5000"
# MMMF (6000-6999)
_POSES_MMMF    = "6000,6001"
# FFFM (7000-7999)
_POSES_FFFM    = "7001"
# MMFF (8000-8999)
_POSES_MMFF    = "8000,8001"
# Poledance (13000-13999)
_POSES_POLE    = "13000,13001"
# SF / SS / SM (14000-16999)
_POSES_SF      = "14000,14001,14002,14003,14004,14005,14006,14007,14008,14009"
_POSES_SS      = "15000,15001,15002,15003,15004,15005,15006"
_POSES_SM      = "16000,16001,16002,16003,16004,16005,16006,16007"
# Milk (17000-17999)
_POSES_MILK    = "17000,17001"
# Car (18000-18999)
_POSES_CAR     = "18000,18001"
# MMS (21000-21999)
_POSES_MMS     = "21000"
# Bulk (22000-22999)
_POSES_BULK    = "22000,22001,22002,22003,22004"
# Tentacle (23000-24999)
_POSES_TENT_F  = "23000,23001"
_POSES_TENT_S  = "24000,24001"
# Doubledick (25000-26999)
_POSES_DD      = "25000,25001"
_POSES_DD_FUTA = "26000,26001"
# S* threesome / foursome groups
_POSES_SFFM    = "27000"
_POSES_SSFM    = "28000"
_POSES_SSSM    = "29000"
_POSES_SFM     = "30000,30001"
_POSES_SSM     = "31000,31001"
_POSES_SFFF    = "32000"
_POSES_SSFF    = "33000"
_POSES_SSSF    = "34000"
_POSES_SSSS    = "35000"
_POSES_SFF     = "36000,36001"
_POSES_SSF     = "37000,37001"
_POSES_SSS     = "38000,38001"
# Bathtub (39000)
_POSES_BATH    = "39000"
# Dino (40000-42999)
_POSES_DFF     = "40000"
_POSES_DSF     = "41000"
_POSES_DSS     = "42000"
# Milk variants (53000-57999)
_POSES_MILK_FF = "53001"
_POSES_MILK_FS = "54001"
_POSES_MILK_SM = "55000,55001"
_POSES_MILK_SS = "56001"
_POSES_MILK_SF = "57001"
# Bulk shemale (58000-60999)
_POSES_BFF     = "58000"
_POSES_BSF     = "59000"
_POSES_BSS     = "60000"

# Baseline (always-free) poses every player implicitly owns.  These are the
# basic sex_*_0..3 poses for each category — anything past id 3 in a category
# can be bought from the Sexual Wisdom Temple.
_BASELINE_POSES = (
    "0,1,2,3,"             # female / male solo basics (sex 1 / 2 / etc)
    "1000,"                # ff_0 / mm_0 first pair pose
    "3000,"                # mmf_0 first threesome
    "4000,"                # ffm_0 first threesome
    # Shemale / futa baseline (POSE_SM uses sex_male_* SWFs)
    "2000,"
    # Bulk / double-dick baseline (POSE_BULK / POSE_DOUBLEDICK)
    "5000,"
    # Tentacle baseline (POSE_TENTACLES_VS_FEMALE / POSE_TENTACLES_VS_SHEMALE)
    "6000,"
)

def _effective_pose_ids(avatar_id: int) -> set:
    """Return the full set of pose IDs accessible to an avatar.

    Combines:
    • Baseline poses (always free)
    • Purchased poses (stored in sex_poses table, keyed by avatar_id)
    • Potion-unlocked extras (futa, bulk, tentacles, lactation — read from avatar_data)
    """
    owned = set(db.get_sex_poses(avatar_id))
    base  = set(int(x) for x in _BASELINE_POSES.rstrip(",").split(",") if x)

    ad = db.get_avatar_data(avatar_id)
    if ad:
        fields = ad.split(",")
        def _fi(idx: int, default: int = 0) -> int:
            try:
                return int(fields[idx])
            except (IndexError, ValueError):
                return default
        if _fi(22) == -1:       # beard=-1 → futa active
            # Futa uses sex_male_* SWFs — expose basic male + SM/petnis poses
            for p in range(4): base.add(p)         # 0-3
            base.update([2000, 2001, 2002])
        if _fi(10) == -1:       # breast=-1 → bulk muscle active
            base.update([5000, 5001])
        if _fi(10) == -2:       # breast=-2 → double-dick active
            base.update([5000, 5001])
        if _fi(9) == -1 or _fi(11) == -1:   # torso or nipples=-1 → tentacles
            base.update([6000, 6001])
        if _fi(21) == -1:       # moustaches=-1 → lactation active
            base.update([7000])

    return base | owned


def _build_sex_poses_respond(avatar_id: int) -> str:
    """
    <sex_poses_respond ids="comma,separated"/>  — the SWF reads a single
    `ids` attribute.  The temple compares this list against the price_list
    for purchasable poses to decide what to show as buy-able.
    """
    all_ids = sorted(_effective_pose_ids(avatar_id))
    ids = ",".join(str(p) for p in all_ids)
    return f'<sex_poses_respond ids="{ids}"/>'

# ──────────────────────────────────────────────────────────────────────────────
# Runtime state  (ephemeral — resets on server restart, intentionally)
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class Session:
    avatar_id: int
    session_id: str
    color: str = "176/252/232"
    area_info: str = ""
    area_id: int = 0
    world_base: int = 0

@dataclass
class BedRoom:
    area_id: int
    parent_area_id: int
    group_sex_id: int = 0
    spectator_mode: int = 0
    # avatar_id -> (session_id, color, writer)
    occupants: Dict[int, Tuple[str, str, asyncio.StreamWriter]] = field(default_factory=dict)
    # avatar_id -> (session_id, color, writer) — joined after scene started
    spectators: Dict[int, Tuple[str, str, asyncio.StreamWriter]] = field(default_factory=dict)
    pose_select: Dict[int, int] = field(default_factory=dict)
    rounds_num: int = 1
    started_at: float = 0.0   # time.time() when <start> was received
    last_start_xml: Optional[str] = None   # cached for spectator late-joiners
    master_map: Dict[int, str] = field(default_factory=dict)  # uid -> act_selector name
    last_cum_act_id: Optional[int] = None  # tracked from client act_selector_cum_act_id
    seen_act_ids: set = field(default_factory=set)  # act_selector_set_id values seen this session

@dataclass
class PoleRoom:
    area_id: int
    parent_area_id: int
    # The dancer (master) avatar_id, or None if empty
    master_uid: Optional[int] = None
    # avatar_id -> writer for all occupants (master + viewers)
    occupants: Dict[int, asyncio.StreamWriter] = field(default_factory=dict)
    # Last stage-sex state (for late-joiners)
    stage_sex: int = 0
    fucker_data: str = ""
    last_act_set: Optional[str] = None   # last <act_selector_set .../> xml
    fucked_uid: Optional[int] = None     # current grabbed spectator (if any)
    # Clothing strip state: 0 = wearing, 1 = removed
    # strip_1=bra, strip_2=panties, strip_3=stockings, strip_4=gloves
    strip_state: Dict[str, int] = field(default_factory=lambda: {"strip_1": 0, "strip_2": 0, "strip_3": 0, "strip_4": 0})

# session_id -> Session
SESSIONS: Dict[str, Session] = {}

# world_base -> { area_id -> { avatar_id -> (points, writer) } }
AREAS: Dict[int, Dict[int, Dict[int, Tuple[str, asyncio.StreamWriter]]]] = {}

# world_base -> { area_id -> { avatar_id -> writer } }
CHAT_ROOMS: Dict[int, Dict[int, Dict[int, asyncio.StreamWriter]]] = {}

# area_id -> BedRoom
BEDROOMS: Dict[int, BedRoom] = {}

# area_id -> PoleRoom
POLE_ROOMS: Dict[int, PoleRoom] = {}

# avatar_id -> asyncio.StreamWriter  (top socket — used to check online status)
TOP_WRITERS: Dict[int, asyncio.StreamWriter] = {}

# avatar_id -> {area_id, expires_at_ms, swf_id}
# Tracks rooms rented at the Wild West Motel / Hotel Plaza so that other
# players invited via the avatar profile's "Invite" button can be told the
# right area_id and the owner can boot guests.
RENTED_ROOMS: Dict[int, dict] = {}

# avatar_id -> bool  (Do Not Disturb flag — auto-rejects invites)
DONT_DISTURB: Dict[int, bool] = {}

# Default spawn points for private venues when the Flash client can't resolve
# a matching portal (previous_area_id doesn't match any port in the venue SWF,
# or the matching port has no enter_point defined).
# Keyed by area_id // 100_000_000 (the "base" of the venue area).
#   area64 → Studio Apartment : exit door enter_point from area64.swf
#   area66 → 2BR House        : pole-dance enter_point (exit door has no enter_point)
#   area68 → Yacht            : cockpit enter_point (no street-exit port)
#   area75 → Private Jet      : pilot-seat enter_point (no street-exit port)
#   area77 → Dairy Farm       : exit door enter_point from area77.swf
_VENUE_SPAWN: Dict[int, str] = {
    64: "367.65,511.4",    # Studio Apartment  — exit-door enter_point
    66: "476.9,556.15",    # 2BR House          — pole-dance enter_point
    68: "877.6,457.6",     # Yacht              — cockpit enter_point
    69: "241.4,381.45",    # Yacht Cockpit      — exit-to-yacht enter_point
    75: "558.65,414",      # Private Jet        — pilot-seat enter_point
    77: "449.55,443.6",    # Dairy Farm         — exit-door enter_point
}
# Venue area_id bases that support spectator mode when owner has item 27
_VENUE_BASES_SPECTATOR = frozenset({64, 66, 68, 69, 75, 77})

# Pool game lobby state (game_id=8), keyed by world_base
# POOL_LOBBY[world_base][avatar_id] = {"name": str, "writer": StreamWriter}
POOL_LOBBY: Dict[int, Dict[int, dict]] = {}
# POOL_HOSTS[world_base][host_avatar_id] = {name, capacity, params, joined: [avatar_id,...]}
POOL_HOSTS: Dict[int, Dict[int, dict]] = {}


# ── Fake / temporary avatars (chat-spawned for solo-mode bed scenes) ─────────

class _FakeWriter:
    """Stand-in for asyncio.StreamWriter on temp avatars; silently drops writes."""
    def write(self, data): pass
    def close(self): pass
    def get_extra_info(self, key): return None
    async def drain(self): pass

# Map fake avatar_id -> avatar_data, so _avatar_data() can resolve them
FAKE_AVATARS: Dict[int, str] = {}

# Tracks which avatar UIDs have already received the /help welcome message
# this server session (reset on restart, not persisted).
_WELCOMED_UIDS: set = set()

# Anti-farming: track the last time each uid had sex with a given partner.
# Layout: { uid -> { partner_uid -> last_finished_timestamp } }
# XP is zeroed if the same pair finishes a scene within SEX_PARTNER_COOLDOWN seconds.
SEX_RECENT_PARTNERS: Dict[int, Dict[int, float]] = {}
SEX_PARTNER_COOLDOWN = 300.0   # 5-minute cooldown per partner pair
SEX_MIN_DURATION     = 10.0    # scenes shorter than this give 0 XP
# Monthly diminishing returns: { (min_uid,max_uid) -> {"month":"YYYY-MM","count":N} }
# 1st session/month = 100 %, 2nd = 75 %, 3rd = 50 %, 4th = 25 %, 5th+ = 0 %
SEX_MONTHLY_SESSIONS: Dict[Tuple[int, int], dict] = {}
_MONTHLY_FACTORS = [1.0, 0.75, 0.50, 0.25]  # index = session-1; beyond → 0

# Names used for the temp male/female avatars
_FAKE_NAMES_M = ["Tempo_Mike", "GuestDude", "Bot_Bro", "Stranger_M", "Phantom_M"]
_FAKE_NAMES_F = ["Tempo_Mia", "GuestGal", "Bot_Babe", "Stranger_F", "Phantom_F"]

# ── XP / Level helpers ─────────────────────────────────────────────────────────

def _get_level(exp_gross: int) -> int:
    """
    Mirror of the Flash getLevelFromExp() function.
    Level thresholds: 1000, 2500, 4500, 7000, 10000, …  (Δ = 500 + 500*n each step)
    """
    threshold, level = 0, 0
    while threshold <= exp_gross:
        level += 1
        threshold += 500 + 500 * level
    return max(0, level - 1)


def _calc_sex_xp(my_exp: int, partner_exp: int, time_secs: float,
                  monthly_factor: float = 1.0) -> int:
    """
    Calculate XP earned for a completed sex scene.
    Rules:
      • Scene shorter than SEX_MIN_DURATION → 0 XP
      • Partner at less than half my level → 0 XP
      • Higher-level partner → more XP (up to ×2)
      • Longer session → more XP (caps at 5 min / 300 s)
      • monthly_factor: diminishing returns per calendar month (1.0 → 0.0)
      • Randomised base: 150–600
      • Hard cap: 5 000 XP
    """
    if time_secs < SEX_MIN_DURATION or monthly_factor <= 0.0:
        return 0
    my_level      = _get_level(my_exp)
    partner_level = _get_level(partner_exp)
    # Penalty for a much-weaker partner
    if my_level > 0 and partner_level < my_level // 2:
        return 0
    level_factor = max(0.2, 1.0 + (partner_level - my_level) * 0.15)
    time_factor  = min(1.0, time_secs / 300.0)
    base = random.randint(150, 600)
    xp   = int(base * level_factor * (0.4 + 0.6 * time_factor) * monthly_factor)
    return min(5000, max(0, xp))


def _check_and_record_partner(my_uid: int, partner_uid: int, now: float) -> float:
    """
    Return the monthly XP factor (0.0–1.0) to apply for this pair.
      • Fake avatars (uid >= 900_000_000) → always 0.0 (no XP).
      • If the pair is on the 5-minute cooldown → 0.0.
      • Otherwise returns diminishing monthly factor and records the session.
    Monthly factors per unique-pair per calendar month:
      1st session = 1.0, 2nd = 0.75, 3rd = 0.50, 4th = 0.25, 5th+ = 0.0
    """
    # No XP from fake avatars
    if my_uid >= 900_000_000 or partner_uid >= 900_000_000:
        return 0.0

    # 5-minute anti-spam cooldown
    my_map = SEX_RECENT_PARTNERS.setdefault(my_uid, {})
    last   = my_map.get(partner_uid, 0.0)
    if (now - last) < SEX_PARTNER_COOLDOWN:
        return 0.0

    # Record this session timestamp (both directions)
    SEX_RECENT_PARTNERS.setdefault(my_uid, {})[partner_uid] = now
    SEX_RECENT_PARTNERS.setdefault(partner_uid, {})[my_uid] = now

    # Monthly diminishing-returns tracking
    pair_key  = (min(my_uid, partner_uid), max(my_uid, partner_uid))
    cur_month = datetime.datetime.utcnow().strftime("%Y-%m")
    entry     = SEX_MONTHLY_SESSIONS.get(pair_key)
    if entry is None or entry.get("month") != cur_month:
        SEX_MONTHLY_SESSIONS[pair_key] = {"month": cur_month, "count": 1}
        return _MONTHLY_FACTORS[0]
    count = entry["count"]
    entry["count"] = count + 1
    if count < len(_MONTHLY_FACTORS):
        return _MONTHLY_FACTORS[count]
    return 0.0


def _spawn_fake_avatar(subtype: str = "female",
                       breast_size: str = "") -> int:
    """Generate a fake avatar (not persisted) and return its avatar_id.

    Supported subtypes:
      female      — normal female (gender=2)
      male        — normal male   (gender=1)
      futa        — female body with futa marker (field 22 beard=-1)
      bulk        — male body with bulk marker   (field 10 breast=-1)
      doublepenis — male body with double-dick   (field 10 breast=-2)
      octo        — male body with tentacle      (field  9 torso=-1)

    breast_size (for female/futa only):
      "small"  → field 10 = 1
      "medium" → field 10 = 2
      "big"    → field 10 = 3
      (default → random 1-2)
    """
    fid = random.randint(900_000_000, 999_999_999)
    while fid in FAKE_AVATARS:
        fid = random.randint(900_000_000, 999_999_999)

    sub = subtype.lower()
    if sub in ("female", "futa"):
        gender = 2
        name   = random.choice(_FAKE_NAMES_F)
    else:
        gender = 1
        name   = random.choice(_FAKE_NAMES_M)
    name   = f"{name}_{random.randint(10, 99)}"

    # Randomise appearance so bots don't all look identical
    outfit  = random.choice([2, 3, 6, 7]) if gender == 2 else random.choice([1, 3, 4])
    hair    = random.randint(1, 8)
    skin_r  = random.randint(160, 252)
    skin_g  = random.randint(160, 252)
    skin_b  = random.randint(160, 230)
    skin    = f"{skin_r}/{skin_g}/{skin_b}"
    eye_col = random.randint(1, 6)
    brow    = random.randint(1, 4)
    lip     = random.randint(1, 5)
    body    = random.randint(1, 4)   # field 8 (body shape)

    # Potion-specific field overrides (41-field CSV):
    # field 9=torso, 10=breast, 22=beard
    torso  = -1 if sub == "octo"         else 1
    if sub == "doublepenis":
        breast = -2
    elif sub == "bulk":
        breast = -1
    elif gender == 2:
        # Female/futa breast size: 1=small, 2=medium, 3=big
        _bs = breast_size.lower() if breast_size else ""
        breast = {"small": 1, "medium": 2, "big": 3}.get(_bs, random.randint(1, 2))
    else:
        breast = 1
    beard  = -1 if sub == "futa"         else 0

    # Build 41-field CSV:
    # 0=id,1=name,2=gender,3=?,4=face,5=nose,6=mouth_shape,7=outfit_c1,8=body,
    # 9=torso,10=breast,11=nipples,12=?,13=?,14=hair,15=eye_shape,16=lip_c,
    # 17=brow,18=eye_c,19=?,20=?,21=moustache,22=beard,23=outfit_id,
    # 24=skin,25=exp_gross,26=exp_avail,27=?,28=?,29=?,30=premium,
    # 31=hat,32=hat_c1,33=hat_c2,34=glasses,35=gl_c1,36=gl_c2,37=?,38=icon_id,39=?,40=?
    ad = (f"{fid},{name},{gender},0,{random.randint(1,6)},{random.randint(1,4)},"
          f"{random.randint(1,4)},{random.randint(1,8)},{body},"
          f"{torso},{breast},1,1,1,{hair},{random.randint(1,5)},{lip},"
          f"{brow},{eye_col},1,1,0,{beard},"
          f"{outfit},{skin},0,0,-1,,0,1,1,0,0,1,0,0,0,1,-1,-1")
    FAKE_AVATARS[fid] = ad
    return fid


def _rebroadcast_bed_avatars(bed: BedRoom, caller_uid: int) -> None:
    """Re-send the <avatars> XML to all real bed occupants (and spectators) after
    roster changes.  Does NOT pad with empty slots — only real + fake occupants
    are listed so the client never shows phantom avatar slots."""
    occ_list  = list(bed.occupants.keys())
    # Combined pose set: use _effective_pose_ids per occupant (futa/bulk aware)
    combined: set = set()
    for occ_uid in occ_list:
        combined |= _effective_pose_ids(occ_uid)
    pose_ids  = ",".join(str(p) for p in sorted(combined))
    slave_ids = ",".join(str(x) for x in occ_list if x != caller_uid) or str(caller_uid)
    avs_inner = "".join(f'<avatar data="{_avatar_data(a)}" />' for a in occ_list)
    avs_xml = (
        f'<avatars group_sex_id="{bed.group_sex_id}">' + avs_inner +
        f'<act_selector_history></act_selector_history>'
        f'<poses ids="{pose_ids}" select_id="0" sex_pose_to_load="" '
        f'master_ids="" slave_ids="{slave_ids}" round="0" rounds_num="{bed.rounds_num}" />'
        f'</avatars>'
    )
    all_recipients = list(bed.occupants.items()) + list(bed.spectators.items())
    for occ_uid, (_, _, w) in all_recipients:
        if isinstance(w, _FakeWriter):
            continue
        try:
            _xml_send(w, avs_xml)
        except Exception:
            pass


def _gen_session() -> str:
    return ''.join(random.choices(string.hexdigits[:16], k=32))

def _now_ms() -> int:
    return int(time.time() * 1000)

def _broadcast_avatar_data(avatar_id: int, new_ad: str, world_base: int,
                           *, include_self: bool = True) -> None:
    """Push an updated <avatar data="..."/> packet to everyone in the same area
    so cosmetic changes (potions, surgery, salon, mod icon, etc.) take effect live.

    include_self=True (default) also sends the packet back to the requesting
    avatar so their own screen reflects the server-side state.  Set to False
    only if the caller has already notified the avatar through another channel."""
    ad_xml = f'<avatar data="{new_ad}" />'
    for area_id, occupants in AREAS.get(world_base, {}).items():
        if avatar_id in occupants:
            for aid, (apt, aw) in list(occupants.items()):
                if aid == avatar_id and not include_self:
                    continue
                try:
                    _xml_send(aw, ad_xml)
                except Exception:
                    pass


def _avatar_data(uid: int) -> str:
    """Return avatar_data for an avatar_id; checks fake avatars, then DB.
    Patches field 38 (icon_id) to "2" if the avatar is a moderator so other
    players see the moderator badge / jail buttons appear (avatar_info.swf
    DefineSprite_324/frame_1 checks `_root.avatar_data.icon_id == 2`)."""
    if uid in FAKE_AVATARS:
        return FAKE_AVATARS[uid]
    ad = db.get_avatar_data(uid)
    if ad is None:
        u = db.get_user(uid)
        ad = u["avatar_data"] if u else ""
    if ad and db.is_moderator(uid):
        parts = ad.split(",")
        if len(parts) > 38:
            parts[38] = "2"
            ad = ",".join(parts)
    return ad

def _avatar_color(uid: int) -> str:
    """Extract the RGB color string from avatar_data field 24."""
    ad = db.get_avatar_data(uid) or ""
    if not ad:
        u = db.get_user(uid)
        ad = u["avatar_data"] if u else ""
    if ad:
        parts = ad.split(",")
        if len(parts) > 24:
            return parts[24]
    return "176/176/176"

def _world_name(world_base: int) -> str:
    """Return the display name for a world given its base port number."""
    for w in WORLDS:
        if w["base"] == world_base:
            return w["name"]
    return ""

def _is_friend(avatar_id: int, other_avatar_id: int) -> bool:
    """Friendship is per-avatar — both args must be avatar_ids."""
    return db.is_friend(avatar_id, other_avatar_id)

def _escape(s: str) -> str:
    return (s.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
             .replace('"', "&quot;"))

def _send(writer: asyncio.StreamWriter, msg: str):
    writer.write(msg.encode() + NULL)

def _xml_send(writer: asyncio.StreamWriter, xml: str):
    _send(writer, xml)
    log.debug("=> SENT %s", xml[:200])

# ──────────────────────────────────────────────────────────────────────────────
# XML builders
# ──────────────────────────────────────────────────────────────────────────────
def _build_outfit_list(uid: int, avatar_id: Optional[int] = None) -> str:
    """Build outfit list XML.
    Outfits are per-user (shared across avatars); hat/glasses are per-avatar."""
    u = db.get_user(uid)
    if not u:
        return "<outfit_list></outfit_list>"
    # Hat/glasses come from the specific avatar row (per-avatar game data)
    eff_aid = avatar_id if avatar_id is not None else uid
    av_row  = db._conn().execute(
        "SELECT hat_id, hat_c1, hat_c2, glasses_id, glasses_c1, glasses_c2 "
        "FROM avatars WHERE id=?", (eff_aid,)
    ).fetchone()
    hat_id     = av_row["hat_id"]     if av_row else u["hat_id"]
    hat_c1     = av_row["hat_c1"]     if av_row else u["hat_c1"]
    hat_c2     = av_row["hat_c2"]     if av_row else u["hat_c2"]
    glasses_id = av_row["glasses_id"] if av_row else u["glasses_id"]
    glasses_c1 = av_row["glasses_c1"] if av_row else u["glasses_c1"]
    glasses_c2 = av_row["glasses_c2"] if av_row else u["glasses_c2"]

    parts = ["<outfit_list>"]
    for o in u["outfits"]:
        parts.append(
            f'<outfit id="{o["id"]}" color1="{o["c1"]}" color2="{o["c2"]}" '
            f'name="{_escape(o["name"])}" price="{o["price"]}" premium="{o["premium"]}" />'
        )
    parts.append(
        f'<hat id="{hat_id}" color1="{hat_c1}" color2="{hat_c2}" '
        f'name="No Hat" price="0" premium="0" />'
    )
    parts.append(
        f'<glasses id="{glasses_id}" color1="{glasses_c1}" color2="{glasses_c2}" '
        f'name="No Glasses" price="0" premium="0" />'
    )
    parts.append("</outfit_list>")
    return "".join(parts)


def _build_price_list(group_name: str, ids: str, uid: Optional[int] = None) -> str:
    # Normalise legacy / SWF-variant group names before lookup.
    # The SWF may send "shemale_poses" (old server name), "futa_poses"
    # (our canonical name), or "bulk_poses" directly from the temple UI
    # when the avatar has the relevant potion active — treat all of those
    # as their canonical equivalents so the price list is returned.
    _ALIASES = {
        "shemale_poses":  "futa_poses",
        "shemale_sex_poses": "futa_poses",
        "futa_sex_poses": "futa_poses",
    }
    group_name = _ALIASES.get(group_name, group_name)

    items = list(PRICE_LISTS.get(group_name, []))
    if ids != "all":
        wanted = {int(x) for x in ids.split(",") if x.strip()}
        items = [i for i in items if i["id"] in wanted]
    is_pose_list = group_name.endswith("_poses")
    parts = [f'<price_list group_name="{group_name}">']
    for i in items:
        # Pose shops at the Sacred Mountain temple display an EXP cost and a
        # minimum sex-level requirement in addition to the price attribute.
        # Without exp_cost the SWF evaluates Number(undefined) → NaN.
        # All poses are free — display 0 for both price and exp_cost.
        extra = ' exp_cost="0" sex_level="0"' if is_pose_list else ""
        parts.append(
            f'<item id="{i["id"]}" name="{_escape(i["name"])}" '
            f'price="{"0" if is_pose_list else i["price"]}" premium="{i["premium"]}"{extra}/>'
        )
    parts.append("</price_list>")
    return "".join(parts)


def _build_items_list(avatar_id: int, world_base: Optional[int] = None) -> str:
    """
    Build <items_list> for an avatar.  Items are AVATAR-level inventory.

    Per-server filter: any item whose `server_name` is non-empty is only shown
    when the avatar is connected to that server.  Items granted without a
    server_name (empty string) are visible on every server.

    XML format mirrors the official protocol:
      Potions / generic items:  <data id="N" />
      Room keys (unlock items): <data id="N" unlock_area_id=… exp_time=… server_name=… />
    Sending unlock_area_id / exp_time / server_name on potions causes the
    inventory UI to display "Available on server: '' " — so we omit those
    attributes whenever unlock_area_id is 0.
    """
    items = db.get_items(avatar_id)
    if world_base is not None:
        current_srv = _world_name(world_base)
        items = [
            it for it in items
            if not it.get("server_name")
            or it["server_name"] == current_srv
        ]
    if not items:
        return "<items_list></items_list>"
    # Venue items that were stored with unlock_area_id=0 (e.g. bought before the
    # fix, or on a server that didn't populate the column) get a synthesised area
    # ID so the client knows where to navigate.
    # Bases confirmed from decoded SWF (area_id = base * 1e8 + owner_avatar_id):
    #   item 6  (Studio Apartment)     → base 64  → area64.swf
    #   item 8  (2 Bedroom House)      → base 66  → area66.swf
    #   item 10 (Yacht)                → base 68  → area68.swf
    #   item 20 (Private Jet)          → base 75  → area75.swf
    #   item 25 (Dairy Farm)           → base 77  → area77.swf
    _VENUE_BASE: Dict[int, int] = {6: 64, 8: 66, 10: 68, 20: 75, 25: 77}
    parts = ["<items_list>"]
    for it in items:
        item_id     = int(it["id"])
        unlock_area = int(it.get("unlock_area_id") or 0)
        if unlock_area == 0 and item_id in _VENUE_BASE:
            unlock_area = _VENUE_BASE[item_id] * 100_000_000 + avatar_id
        if unlock_area > 0:
            parts.append(
                f'<data id="{item_id}" unlock_area_id="{unlock_area}" '
                f'exp_time="{it["exp_time"]}" '
                f'server_name="{_escape(it["server_name"])}" />'
            )
        else:
            # Potion / generic: only `id` — no unlock_area_id / server_name
            parts.append(f'<data id="{item_id}" />')
    parts.append("</items_list>")
    return "".join(parts)


def _build_spouse_items_list(spouse_name: str) -> str:
    """
    Build <spouse_items_list> for the married spouse.
    The invite_manager uses this to list rooms the spouse owns that you can
    invite people to (e.g. "spousal" invite place).

    Items are per-AVATAR; we resolve the spouse's primary avatar by name and
    fetch *their* inventory.  Only show items with a real unlock_area_id
    (rented rooms, owned venues) — potions aren't useful to the invite UI.
    """
    if not spouse_name:
        return "<spouse_items_list></spouse_items_list>"
    su = db.get_user_by_name(spouse_name)
    if not su:
        return "<spouse_items_list></spouse_items_list>"
    # Spouse's primary avatar id == user id; fetch their per-avatar inventory
    items = db.get_items(su["id"])
    items = [it for it in items if int(it.get("unlock_area_id") or 0) > 0]
    if not items:
        return "<spouse_items_list></spouse_items_list>"
    parts = ["<spouse_items_list>"]
    for it in items:
        parts.append(
            f'<data id="{it["id"]}" unlock_area_id="{it["unlock_area_id"]}" '
            f'exp_time="{it["exp_time"]}" server_name="{_escape(it["server_name"])}" />'
        )
    parts.append("</spouse_items_list>")
    return "".join(parts)


def _build_base_data(avatar_id: int, session_id: str,
                     world_base: Optional[int] = None) -> str:
    """
    Build the initial base_data packet for a socket login.
    avatar_id is the avatar the player chose.
    Game data (ignore_ids) comes from the avatar; items from the owning user.
    """
    # Specific avatar appearance (from avatars table)
    ad = db.get_avatar_data(avatar_id) or ""
    # Owning user for items (still per-user)
    user_id = db.get_avatar_user_id(avatar_id) or avatar_id
    u = db.get_user(user_id)
    if not u:
        return ""
    if not ad:
        ad = u["avatar_data"]  # fallback for legacy primary avatars
    # ignore_ids and game data are per-avatar
    ignore    = ",".join(str(x) for x in db.get_ignore_ids(avatar_id))
    items_xml = _build_items_list(avatar_id, world_base)

    # Per-conversation unread counts — shown as notification badges in the area menu
    contacts    = db.get_contacts(avatar_id)
    unread_xml  = "".join(
        f'<unread_msgs_data avatar_id="{c["avatar_id"]}" msgs_num="{c["new_msgs"]}" />'
        for c in contacts if c["new_msgs"] > 0
    )

    # Moderator status is encoded as field 38 (icon_id) of the avatar_data CSV.
    # Verified in decoded_swf/avatar_info.swf/scripts/DefineSprite_324/frame_1:
    #   if (_root.avatar_data.icon_id == 2 && target.icon_id != 2) → show jail
    # Values: 1 = normal user, 2 = moderator, 3 = jailed.
    if db.is_moderator(avatar_id):
        parts = ad.split(",")
        if len(parts) > 38:
            parts[38] = "2"
            ad = ",".join(parts)
    return (
        f'<base_data server_time="{_now_ms()}" session_id="{session_id}" '
        f'ignore_ids="{ignore}" avatar_data="{ad}">'
        f'{unread_xml}</base_data>{items_xml}'
    )


def _build_avatar_details(avatar_id: int, requester_uid: int, sess: Optional[Session]) -> str:
    """Build avatar_details XML for any avatar_id (primary or secondary).
    All game data (cash, spouse, ignore_ids, profile) is read per-avatar."""
    ad = db.get_avatar_data(avatar_id) or ""
    if not ad:
        # Fallback: try the owning user's cached avatar_data
        user_id = db.get_avatar_user_id(avatar_id) or avatar_id
        u = db.get_user(user_id)
        ad = u["avatar_data"] if u else ""
    if not ad:
        return (
            f'<avatar_details data="{avatar_id},Unknown,1,0,0,0,1,1,1,1,1,1,1,1,1,1,1,1,1,1,'
            f'1,1,1,1,176/176/176,0,0,-1,,0,0,1,0,0,1,0,0,0,1,-1,-1" '
            f'friend="false" status="offline" info="" is_ignoring_you="0" cash="0" '
            f'dont_disturb="0" from="" about="" spouse_name="" />'
        )
    friend = "true" if _is_friend(requester_uid, avatar_id) else "false"
    # Determine online status and location info.
    # Requester's world_base (to detect cross-server presence).
    my_world: Optional[int] = None
    for s in SESSIONS.values():
        if s.avatar_id == requester_uid:
            my_world = s.world_base
            break
    status = "offline"
    info   = ""
    if avatar_id in TOP_WRITERS:
        # Find the friend's session to get their world_base and area_info.
        friend_world: Optional[int] = None
        for s in SESSIONS.values():
            if s.avatar_id == avatar_id:
                info         = s.area_info
                friend_world = s.world_base
                break
        if friend_world is not None and my_world is not None and friend_world != my_world:
            status = "other server"
            # For "other server", prefix the info with the server name so the
            # client can display something meaningful in the location field.
            server_name = _world_name(friend_world) or f"Server {friend_world}"
            if info:
                info = f"{server_name} – {info}"
            else:
                info = server_name
        else:
            status = "online"
    # All game data is per-avatar
    cash        = db.get_cash(avatar_id)
    profile     = db.get_avatar_profile(avatar_id)
    from_       = _escape(profile["origin"])
    about       = _escape(profile["about"])
    spouse_name = _escape(db.get_spouse(avatar_id))
    # Check if target is ignoring the requester
    is_ignoring = "1" if requester_uid in db.get_ignore_ids(avatar_id) else "0"
    dnd = "1" if DONT_DISTURB.get(avatar_id) else "0"
    # Patch icon_id (avatar_data field 38) to advertise moderator status to the
    # client.  The avatar_info SWF reads icon_id off avatar_data — no extra
    # attributes on <avatar_details> are needed.
    if db.is_moderator(avatar_id):
        parts = ad.split(",")
        if len(parts) > 38:
            parts[38] = "2"
            ad = ",".join(parts)
    return (
        f'<avatar_details data="{ad}" friend="{friend}" status="{status}" '
        f'info="{_escape(info)}" is_ignoring_you="{is_ignoring}" cash="{cash}" '
        f'dont_disturb="{dnd}" from="{from_}" about="{about}" '
        f'spouse_name="{spouse_name}" />'
    )


def _build_private_messages(my_avatar_id: int, other_avatar_id: int) -> str:
    """
    Build the <private_messages> XML for a conversation between two avatars.
    The avatar_info SWF parser reads name_from / name_to / id_from / id_to /
    date_time / read / text / type, so all of those must be present on each
    <msg/> element.
    """
    msgs = db.get_messages(my_avatar_id, other_avatar_id)
    if not msgs:
        return "<private_messages></private_messages>"
    parts = ["<private_messages>"]
    for m in msgs:
        from_name = db.get_display_name(m["from"])
        to_name   = db.get_display_name(m["to"])
        parts.append(
            f'<msg id="{m["id"]}" id_from="{m["from"]}" id_to="{m["to"]}" '
            f'name_from="{_escape(from_name)}" name_to="{_escape(to_name)}" '
            f'date_time="{_escape(m["date"])}" read="{m["read"]}" '
            f'type="{_escape(m.get("type",""))}" text="{_escape(m["text"])}" />'
        )
    parts.append("</private_messages>")
    return "".join(parts)


def _bed_xml(bed: BedRoom, with_avatar: bool = False) -> str:
    occ_xml = ""
    if with_avatar and bed.occupants:
        first_uid = next(iter(bed.occupants))
        occ_xml = f'<avatar data="{_avatar_data(first_uid)}" />'
    # Spectator mode: active once someone is spectating, OR when the venue
    # owner has the Eye of MNF item (id=27).  This makes the bed show
    # "Spectate" instead of "Occupied" to other players in the parent area.
    spec = bed.spectator_mode
    if not spec and bed.parent_area_id:
        pbase = bed.parent_area_id // 100_000_000
        if pbase in _VENUE_BASES_SPECTATOR:
            owner_id = bed.parent_area_id % 100_000_000
            if owner_id and db.has_item(owner_id, 27):
                spec = 1
    return (
        f'<bed area_id="{bed.area_id}" group_sex_id="{bed.group_sex_id}" '
        f'spectator_mode="{spec}">{occ_xml}</bed>'
    )

# ──────────────────────────────────────────────────────────────────────────────
# Flash Policy Server
# ──────────────────────────────────────────────────────────────────────────────
async def handle_policy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    addr = writer.get_extra_info("peername")
    log.info("[POLICY] connection from %s", addr)
    try:
        data = await asyncio.wait_for(reader.read(256), timeout=5)
        if b"policy-file-request" in data:
            log.info("[POLICY] sending cross-domain policy")
            writer.write(POLICY_XML + NULL)
            await writer.drain()
    except Exception as e:
        log.debug("[POLICY] error: %s", e)
    finally:
        writer.close()

# ──────────────────────────────────────────────────────────────────────────────
# Generic message splitter (null-byte terminated)
# ──────────────────────────────────────────────────────────────────────────────
async def _read_messages(reader: asyncio.StreamReader):
    """Async generator that yields complete null-terminated messages."""
    buf = b""
    while True:
        try:
            chunk = await reader.read(4096)
        except Exception:
            break
        if not chunk:
            break
        buf += chunk
        while b"\x00" in buf:
            msg, buf = buf.split(b"\x00", 1)
            text = msg.decode(errors="replace").strip()
            if text:
                yield text


def _split_messages(raw: str) -> List[str]:
    """
    The client concatenates XML messages without a separator, e.g.
        <data><invite ... /></data><data area_info="..." />
    Split on top-level tag boundaries.  Note: a naive scan that just looks
    for the first "/>" is buggy because nested self-closing children inside
    a non-self-closing root (e.g. <data><invite/></data>) would split prematurely.
    We must check whether the OPENING tag itself is self-closing.
    """
    parts: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        # Skip until next '<'
        while i < n and raw[i] != '<':
            i += 1
        if i >= n:
            break
        # Match an opening tag and capture its body for the self-closing check
        m = re.match(r'<(\w+)([^>]*)>', raw[i:])
        if not m:
            i += 1
            continue
        tag        = m.group(1)
        attrs_body = m.group(2)
        open_end   = i + m.end()  # index just past the '>' of the opening tag
        if attrs_body.rstrip().endswith('/'):
            # Self-closing root: <tag .../>
            parts.append(raw[i:open_end])
            i = open_end
            continue
        # Non-self-closing root: find its matching </tag>
        close_str = f"</{tag}>"
        close_pos = raw.find(close_str, open_end)
        if close_pos == -1:
            # Malformed — emit the rest as-is and stop
            parts.append(raw[i:])
            break
        end = close_pos + len(close_str)
        parts.append(raw[i:end])
        i = end
    return parts if parts else [raw]

# ──────────────────────────────────────────────────────────────────────────────
# TOP SOCKET handler  (port base+0)
# ──────────────────────────────────────────────────────────────────────────────
async def handle_top(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, world_base: int):
    addr = writer.get_extra_info("peername")
    log.info("[TOP-%d] connection from %s", world_base, addr)

    async def send(xml: str):
        _xml_send(writer, xml)
        await writer.drain()

    async for raw in _read_messages(reader):
        log.debug("[CLIENT->%d] %s", world_base, raw[:300])
        _log_client_msg("TOP", world_base, raw,
                        getattr(writer, "_mnf_avatar_id", None))
        for msg in _split_messages(raw):
            await _handle_top_message(msg, writer, world_base, send)

    # Cleanup — only release entries that are still ours.  Otherwise a stale
    # disconnect after a successful reconnect would erase the live session.
    uid        = getattr(writer, "_mnf_uid",       None)  # user_id for DB
    avatar_uid = getattr(writer, "_mnf_avatar_id", uid)   # avatar_id (TOP_WRITERS key)
    sid        = getattr(writer, "_mnf_sid",        None)
    if avatar_uid and TOP_WRITERS.get(avatar_uid) is writer:
        del TOP_WRITERS[avatar_uid]
    if sid and SESSIONS.get(sid) and SESSIONS[sid].avatar_id == avatar_uid:
        del SESSIONS[sid]
    if avatar_uid in DONT_DISTURB:
        del DONT_DISTURB[avatar_uid]
    log.info("[TOP-%d] disconnected uid=%s avatar_uid=%s", world_base, uid, avatar_uid)
    writer.close()


async def _handle_top_message(msg: str, writer: asyncio.StreamWriter, world_base: int, send):
    # ── Policy request (sometimes sent to top socket too)
    if "policy-file-request" in msg:
        _xml_send(writer, POLICY_XML.decode())
        await writer.drain()
        return

    try:
        root = ET.fromstring(msg)
    except ET.ParseError:
        log.debug("[TOP-%d] non-XML: %s", world_base, msg[:100])
        return

    # ── LOGIN  <data avatar_id="…" password="…" />
    if root.get("avatar_id") and root.get("password") and getattr(writer, "_mnf_uid", None) is None:
        try:
            login_uid = int(root.get("avatar_id"))
            login_pwd = root.get("password")
        except (ValueError, TypeError):
            return

        if not db.check_avatar_password(login_uid, login_pwd):
            await send('<error code="invalid_credentials"/>')
            return

        # Resolve the owning user_id (== login_uid for primary avatars)
        user_uid = db.get_avatar_user_id(login_uid) or login_uid

        # Per-gender capacity cap (200 M + 200 F per world).
        # Moderators bypass the cap.
        _SERVER_CAP = 200
        if not db.is_moderator(login_uid):
            ad = db.get_avatar_data(login_uid) or ""
            gender = int(ad.split(",")[2]) if ad.count(",") >= 2 else 0
            gender_count = sum(
                1 for s in SESSIONS.values()
                if s.world_base == world_base
                and (db.get_avatar_data(s.avatar_id) or "").split(",")[2:3] == [str(gender)]
            )
            if gender_count >= _SERVER_CAP:
                await send('<error code="server_full"/>')
                return

        # Reject duplicate connections for the same avatar — kick the old one.
        # Multiple AVATARS owned by the same user_id are still allowed (each
        # holds its own TOP_WRITERS entry keyed by avatar_id).
        old_writer = TOP_WRITERS.get(login_uid)
        if old_writer is not None and old_writer is not writer:
            log.info("[TOP-%d] kicking stale session for avatar_id=%d",
                     world_base, login_uid)
            try:
                _xml_send(old_writer, '<disconnect reason="0"/>')
            except Exception:
                pass
            try:
                old_writer.close()
            except Exception:
                pass
            # Drop their TOP_WRITERS entry now so our new one isn't immediately
            # erased when the kicked socket's cleanup runs.
            if TOP_WRITERS.get(login_uid) is old_writer:
                del TOP_WRITERS[login_uid]

        sid  = _gen_session()
        sess = Session(avatar_id=login_uid, session_id=sid, world_base=world_base)
        SESSIONS[sid]        = sess
        TOP_WRITERS[login_uid] = writer
        writer._mnf_uid      = user_uid    # user_id for DB lookups (cash, outfits …)
        writer._mnf_avatar_id = login_uid  # avatar_id for appearance data
        writer._mnf_sid      = sid

        db.update_last_login(user_uid)
        name = db.get_display_name(login_uid)
        log.info("[TOP-%d] LOGIN avatar_id=%d user_id=%d name=%s",
                 world_base, login_uid, user_uid, name)
        await send(_build_base_data(login_uid, sid, world_base))
        # If the avatar has a persistent jail flag, notify them immediately.
        if db.is_jailed(login_uid):
            await send('<jailed />')
            log.info("[TOP-%d] avatar=%d is persistently jailed — sent <jailed/>",
                     world_base, login_uid)
        return

    # All subsequent messages require an authenticated session
    uid        = getattr(writer, "_mnf_uid",       None)   # user_id for DB
    avatar_uid = getattr(writer, "_mnf_avatar_id", uid)    # avatar_id for data
    sid        = getattr(writer, "_mnf_sid",        None)
    if uid is None:
        return
    sess = SESSIONS.get(sid)

    # ── PING
    if root.get("ping"):
        return  # no reply required

    # ── AREA INFO  <data area_info="…" />
    if root.get("area_info") is not None and sess:
        sess.area_info = root.get("area_info", "")
        return

    # ── CASH DISPLAY
    if root.get("cash_display"):
        await send(f'<cash_display value="{db.get_cash(avatar_uid)}"/>')
        return

    # ── EXP DISPLAY  <data exp_display="1" />
    if root.get("exp_display"):
        await send('<exp_display gross="9999999" available="9999999"/>')
        return

    # ── SEX POSES REQUEST  <data sex_poses_request="1" />
    if root.get("sex_poses_request"):
        await send(_build_sex_poses_respond(avatar_uid))
        return

    # ── OUTFIT LIST
    if root.get("outfit_list"):
        await send(_build_outfit_list(uid, avatar_uid))
        return

    # ── PRICE LIST
    if root.get("price_list"):
        gn  = root.get("group_name", "")
        ids = root.get("ids", "all")
        await send(_build_price_list(gn, ids, uid=avatar_uid))
        # For pose shops: also push XP so the exp_display widget is populated.
        if gn.endswith("_poses"):
            await send('<exp_display gross="9999999" available="9999999"/>')
        return

    # ── ITEMS LIST  <data items_list="1" />
    # Client also expects <show_items_list/> immediately after to open the panel.
    if root.get("items_list"):
        await send(_build_items_list(avatar_uid, world_base))
        await send('<show_items_list />')
        return

    # ── SPOUSE ITEMS LIST  <data spouse_items_list="1" />
    # Sent when the invite_manager wants to populate the spouse's rooms.
    if root.get("spouse_items_list"):
        spouse_name = db.get_spouse(avatar_uid)
        await send(_build_spouse_items_list(spouse_name))
        return

    # ── DO NOT DISTURB  <data dont_disturb="0|1" />
    if root.get("dont_disturb") is not None and len(root.attrib) == 1:
        DONT_DISTURB[avatar_uid] = root.get("dont_disturb") == "1"
        log.info("[TOP] avatar=%d dont_disturb=%s", avatar_uid, DONT_DISTURB[avatar_uid])
        return

    # ── HIDE PETNIS  <data hide_petnis="0|1" />
    # Persisted as a field in avatar_data (field 37 = hide_petnis per the 41-field CSV).
    if root.get("hide_petnis") is not None and len(root.attrib) == 1:
        val = 1 if root.get("hide_petnis") == "1" else 0
        ad  = db.get_avatar_data(avatar_uid)
        if ad:
            parts = ad.split(",")
            if len(parts) > 37:
                parts[37] = str(val)
                db.update_avatar_data(avatar_uid, ",".join(parts))
        return

    # ── BUY PETNIS  <data buy_petnis_color_id="N" name="PetnisName" />
    # Grants a petnis to the avatar (futa variant chosen by color scheme index).
    # Persists:
    #   avatar_data field[27] = petnis_color  (int, -1 = no petnis)
    #   avatar_data field[28] = petnis_name   (string)
    # Server responds with <buy_petnis error="0" petnis_color="N" petnis_name="Name"/>
    # then broadcasts updated avatar_data so nearby players see the change.
    _PETNIS_PRICE = 5_000
    if root.get("buy_petnis_color_id") is not None:
        try:
            color_id = int(root.get("buy_petnis_color_id", 0))
        except ValueError:
            color_id = 0
        # Sanitize name: strip commas (would corrupt the 41-field CSV),
        # cap length, and escape XML special chars in the response attribute.
        petnis_name = (root.get("name") or "").strip().replace(",", "")[:30]
        ad = db.get_avatar_data(avatar_uid)
        if ad:
            parts = ad.split(",")
            # Ensure the list is long enough for both fields.
            while len(parts) <= 28:
                parts.append("0")
            parts[27] = str(color_id)
            parts[28] = petnis_name
            new_ad = ",".join(parts)
            db.update_avatar_data(avatar_uid, new_ad)
            log.info("[TOP] avatar=%d got petnis color=%d name=%r (free)",
                     avatar_uid, color_id, petnis_name)
            await send(
                f'<buy_petnis error="0" petnis_color="{color_id}"'
                f' petnis_name="{_escape(petnis_name)}"/>'
            )
            _broadcast_avatar_data(avatar_uid, new_ad, world_base)
        else:
            await send('<buy_petnis error="1"/>')
        return

    # ── PLASTIC SURGERY  <data plastic_surgery_service='1'><service_item id='N' param='P' value='V'/></data>
    # Each <service_item> carries:
    #   id    — price catalogue entry (PRICE_LISTS["plastic_surgery"])
    #   param — avatar_data field name (torso, breast, nipples, nose, lips, jaw, eyes, ears)
    #   value — new field value (integer)
    # All items are charged at once; the update is atomic (all-or-nothing on cash).
    # Field positions verified from AvatarData.as:
    #   torso=9  breast=10  nipples=11  nose=17  lips=18  jaw=15  eyes=19  ears=16
    if root.get("plastic_surgery_service") is not None:
        _SURGERY_FIELD_MAP = {
            "torso":   9, "breast": 10, "nipples": 11,
            "nose":   17, "lips":   18, "jaw":     15,
            "eyes":   19, "ears":   16,
        }
        items = root.findall("service_item")
        if items:
            catalog = {e["id"]: e for e in PRICE_LISTS.get("plastic_surgery", [])}
            total_cost = sum(
                catalog[int(it.get("id", -1))]["price"]
                for it in items
                if int(it.get("id", -1)) in catalog
            )
            ad = db.get_avatar_data(avatar_uid)
            if ad:
                parts = ad.split(",")
                for it in items:
                    field_idx = _SURGERY_FIELD_MAP.get(it.get("param", ""))
                    if field_idx is not None and field_idx < len(parts):
                        parts[field_idx] = it.get("value", "0")
                new_ad = ",".join(parts)
                db.update_avatar_data(avatar_uid, new_ad)
                log.info("[TOP] avatar=%d plastic_surgery %d item(s) cost=%d",
                         avatar_uid, len(items), total_cost)
                await send('<plastic_surgery_service success="1"/>')
                _broadcast_avatar_data(avatar_uid, new_ad, world_base)
        return

    # ── HAIR SALON & MAKEUP  <data hair_salon_service='1'><service_item id='N' param='P' value='V'/></data>
    # Covers hair style/color, eye/lip/eyeshade colors, brows, pubic/chest hair, skin color.
    # Field positions verified from AvatarData.as:
    #   hair_style=14  hair_color=5   eyes_color=6   eye_brows=20
    #   chest_hair=12  pubic_hair=13  skin_color=4
    #   lip_color=39   eyeshade_color=40  (fields 39/40 may need list to be extended)
    if root.get("hair_salon_service") is not None:
        _SALON_FIELD_MAP = {
            "hair_style":     14,
            "hair_color":      5,
            "eyes_color":      6,
            "eye_brows":      20,
            "chest_hair":     12,
            "pubic_hair":     13,
            "skin_color":      4,
            "lip_color":      39,
            "eyeshade_color": 40,
        }
        _SALON_FALLBACK_PRICE = 500  # for any id not in the catalogue
        items = root.findall("service_item")
        if items:
            catalog = {e["id"]: e for e in PRICE_LISTS.get("hair_salon", [])}
            total_cost = sum(
                catalog.get(int(it.get("id", -1)), {}).get("price", _SALON_FALLBACK_PRICE)
                for it in items
            )
            ad = db.get_avatar_data(avatar_uid)
            if ad:
                parts = ad.split(",")
                # Ensure list is long enough for makeup fields (39, 40)
                while len(parts) <= 40:
                    parts.append("-1")
                for it in items:
                    field_idx = _SALON_FIELD_MAP.get(it.get("param", ""))
                    if field_idx is not None and field_idx < len(parts):
                        parts[field_idx] = it.get("value", "0")
                new_ad = ",".join(parts)
                db.update_avatar_data(avatar_uid, new_ad)
                log.info("[TOP] avatar=%d hair_salon %d item(s) cost=%d",
                         avatar_uid, len(items), total_cost)
                await send('<hair_salon_service success="1"/>')
                _broadcast_avatar_data(avatar_uid, new_ad, world_base)
        return

    # ── POTION TOGGLES — patch the right field(s) of avatar_data
    # Field positions verified against decoded_swf/avatar_info.swf/frame_2:
    #   set_futa_beard="N"            → avatar_data.beard          (field 22)
    #   set_bulk_breast="N"           → avatar_data.breast         (field 10)
    #     (also used for "double dick" — same field per the SWF source)
    #   set_lactation_moustaches="N"  → avatar_data.moustaches     (field 21)
    #   set_tentacles="on|off"        → avatar_data.nipples (11)+torso (9)
    #     "on"  → both -1 (matches the SWF: tentacles ON if either is -1)
    #     "off" → both reset to 1 (sensible default)
    _SIMPLE_POTION_MAP = {
        "set_futa_beard":           22,    # beard
        "set_bulk_breast":          10,    # breast (also double-dick)
        "set_lactation_moustaches": 21,    # moustaches
    }
    _attr = next((k for k in _SIMPLE_POTION_MAP if root.get(k) is not None), None)
    if _attr is not None:
        try:
            new_val = int(root.get(_attr, "-1"))
        except ValueError:
            new_val = -1
        ad = db.get_avatar_data(avatar_uid)
        if ad:
            parts = ad.split(",")
            idx = _SIMPLE_POTION_MAP[_attr]
            if idx < len(parts):
                parts[idx] = str(new_val)
            new_ad = ",".join(parts)
            db.update_avatar_data(avatar_uid, new_ad)
            log.info("[TOP] avatar=%d %s=%d → field %d",
                     avatar_uid, _attr, new_val, idx)
            _broadcast_avatar_data(avatar_uid, new_ad, world_base)
        return

    if root.get("set_tentacles") is not None:
        state = root.get("set_tentacles", "off").lower()
        ad = db.get_avatar_data(avatar_uid)
        if ad:
            parts = ad.split(",")
            if state == "on":
                # Tentacles ACTIVATE — both nipples (11) & torso (9) → -1
                if len(parts) > 11:
                    parts[9]  = "-1"
                    parts[11] = "-1"
            else:
                # Tentacles DEACTIVATE — restore default
                if len(parts) > 11:
                    parts[9]  = "1"
                    parts[11] = "1"
            new_ad = ",".join(parts)
            db.update_avatar_data(avatar_uid, new_ad)
            log.info("[TOP] avatar=%d set_tentacles=%s", avatar_uid, state)
            _broadcast_avatar_data(avatar_uid, new_ad, world_base)
        return

    # ── ACTIVE OUTFIT  <data active_outfit_id="…" color1="…" color2="…" … />
    if root.get("active_outfit_id") is not None:
        db.update_outfit(
            uid,
            int(root.get("active_outfit_id", 0)),
            int(root.get("color1", 0)),
            int(root.get("color2", 0)),
            int(root.get("hat_id", 1)),
            int(root.get("hat_color1", 0)),
            int(root.get("hat_color2", 0)),
            int(root.get("glasses_id", 1)),
            int(root.get("glasses_color1", 0)),
            int(root.get("glasses_color2", 0)),
            avatar_id=avatar_uid,   # hat/glasses stored per-avatar
        )
        return

    # ── BUY OUTFIT ITEM  <data buy_outfit_id="N" color1="X" color2="Y" type="hat|glasses|outfit" />
    # Covers wardrobe purchases: hats, glasses, and full outfits.
    # Returns <outfit_purchase success="1"/> to let the UI dismiss the buy dialog.
    if root.get("buy_outfit_id") is not None:
        item_id    = int(root.get("buy_outfit_id", 0))
        c1         = int(root.get("color1", 0))
        c2         = int(root.get("color2", 0))
        item_type  = root.get("type", "outfit").lower()
        if item_type == "hat":
            db.buy_hat(uid, avatar_uid, item_id, c1, c2)
        elif item_type == "glasses":
            db.buy_glasses(uid, avatar_uid, item_id, c1, c2)
        else:
            db.buy_outfit_item(uid, avatar_uid, item_id, c1, c2)
        await send('<outfit_purchase success="1"/>')
        log.info("[TOP] avatar=%d bought %s id=%d c1=%d c2=%d", avatar_uid, item_type, item_id, c1, c2)
        return

    # ── WILD WEST MOTEL — room availability  <data wild_west_motel_rooms="1" />
    # rooms_str: 50 chars, '0'=free '1'=occupied (mirrors official protocol).
    if root.get("wild_west_motel_rooms"):
        now_ms = _now_ms()
        occupied: set = set()
        for info in RENTED_ROOMS.values():
            if info.get("kind") == "wild_west_motel" and info["expires_at"] > now_ms:
                occupied.add(info.get("room_id", -1))
        rooms_str = "".join("1" if i in occupied else "0" for i in range(50))
        await send(f'<wild_west_motel rooms_str="{rooms_str}"/>')
        return

    # ── WILD WEST MOTEL — preorder  <data wild_west_motel_room_preorder_id="N" />
    if root.get("wild_west_motel_room_preorder_id") is not None:
        await send('<wild_west_motel preorder_success="1"/>')
        return

    # ── HOTEL PLAZA — room availability  <data hotel_plaza_rooms="1" />
    # rooms_str: 60 chars, '0'=free '1'=occupied.
    if root.get("hotel_plaza_rooms"):
        now_ms = _now_ms()
        occupied = set()
        for info in RENTED_ROOMS.values():
            if info.get("kind") == "hotel_plaza" and info["expires_at"] > now_ms:
                occupied.add(info.get("room_id", -1))
        rooms_str = "".join("1" if i in occupied else "0" for i in range(60))
        await send(f'<hotel_plaza rooms_str="{rooms_str}"/>')
        return

    # ── HOTEL PLAZA — preorder  <data hotel_plaza_room_preorder_id="N" />
    if root.get("hotel_plaza_room_preorder_id") is not None:
        await send('<hotel_plaza preorder_success="1"/>')
        return

    # ── ROOM RENTAL (Wild West Motel / Hotel Plaza)
    # <data room_id="N" wild_west_motel_stay_time="T" room_area_id="A" />
    # <data room_id="N" hotel_plaza_stay_time="T"     room_area_id="A" />
    # Pricing: motel = $100/hour, hotel plaza = $500/hour.
    if root.get("room_id") is not None and root.get("room_area_id") is not None:
        room_id_str = root.get("room_id", "0")
        room_area   = root.get("room_area_id", "0")
        stay_ww     = root.get("wild_west_motel_stay_time", "")
        stay_hp     = root.get("hotel_plaza_stay_time", "")
        stay_time   = stay_ww or stay_hp or "60"
        try:
            room_id_int    = int(room_id_str)
            room_area_int  = int(room_area)
            stay_time_min  = int(stay_time)
        except (TypeError, ValueError):
            room_id_int    = 0
            room_area_int  = 0
            stay_time_min  = 60
        expires_at_ms = _now_ms() + stay_time_min * 60_000
        kind          = "wild_west_motel" if stay_ww else "hotel_plaza"
        item_id       = 0 if stay_ww else 4   # motel=item 0, hotel plaza=item 4
        svr_name      = _world_name(world_base)

        RENTED_ROOMS[avatar_uid] = {
            "area_id":    room_area_int,
            "swf_id":     room_area_int // 100_000_000,
            "expires_at": expires_at_ms,
            "kind":       kind,
            "room_id":    room_id_int,
        }

        # Grant inventory item with unlock_area_id; client reads this to know
        # which area to enter and displays it in the items list.
        try:
            db.grant_item(avatar_uid, item_id=item_id,
                          unlock_area_id=room_area_int,
                          exp_time=expires_at_ms,
                          server_name=svr_name)
        except Exception as e:
            log.warning("[TOP] grant_item for rental failed: %s", e)

        # Official response: just items_list (client reads unlock_area_id from it)
        await send(_build_items_list(avatar_uid, world_base))
        log.info("[TOP] avatar=%d rented %s room_id=%d area=%d time=%dmin (free)",
                 avatar_uid, kind, room_id_int, room_area_int, stay_time_min)
        return

    # ── BOOT GUESTS  <data boot_guests="1" area_id="…" />
    # The owner hits the boot button — kick everyone out of their rented room.
    if root.get("boot_guests") and root.get("area_id") is not None:
        try:
            booted_area = int(root.get("area_id", 0))
        except ValueError:
            return
        # Send <clean_area> to every avatar currently inside the room (except
        # the owner themself).  main.swf reacts by moving them back to a hub.
        for wb, areas in AREAS.items():
            occupants = areas.get(booted_area, {})
            for occ_id, (pts, w) in list(occupants.items()):
                if occ_id == avatar_uid:
                    continue
                try:
                    _xml_send(w, f'<boot_guests area_id="{booted_area}"/>')
                except Exception:
                    pass
                # Also tell their TOP socket so the screen leaves cleanly
                if occ_id in TOP_WRITERS:
                    try:
                        _xml_send(TOP_WRITERS[occ_id],
                                  f'<boot_guests area_id="{booted_area}"/>')
                    except Exception:
                        pass
        log.info("[TOP] avatar=%d booted guests from area=%d",
                 avatar_uid, booted_area)
        return

    # ── BOOT SINGLE GUEST  <data boot_guest_id="…" area_id="…" />
    if root.get("boot_guest_id") and root.get("area_id") is not None:
        try:
            target_id   = int(root.get("boot_guest_id", 0))
            booted_area = int(root.get("area_id", 0))
        except ValueError:
            return
        if target_id in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[target_id],
                          f'<boot_guests area_id="{booted_area}"/>')
            except Exception:
                pass
        log.info("[TOP] avatar=%d booted guest=%d from area=%d",
                 avatar_uid, target_id, booted_area)
        return

    # ── AVATAR DETAILS + MESSAGE HISTORY (combined)
    # <data avatar_details_and_msg_history="1" id="…" />
    if root.get("avatar_details_and_msg_history"):
        target_id = int(root.get("id", avatar_uid))
        await send(_build_avatar_details(target_id, avatar_uid, sess))
        await send(_build_private_messages(avatar_uid, target_id))
        # Mark all messages from target as read for me
        db.mark_messages_read(target_id, avatar_uid)
        return

    # ── AVATAR DETAILS  <data avatar_details="1" id="…" />
    if root.get("avatar_details"):
        target_id = int(root.get("id", avatar_uid))
        await send(_build_avatar_details(target_id, avatar_uid, sess))
        return

    # ── PROFILE UPDATE  <data from="…" about="…" />
    # Only fire when the message ONLY carries from/about (no other action keys)
    _NON_PROFILE_KEYS = {"ping", "area_info", "cash_display", "exp_display",
                         "sex_poses_request", "outfit_list", "price_list",
                         "active_outfit_id", "buy_outfit_id",
                         "wild_west_motel_rooms", "wild_west_motel_room_preorder_id",
                         "hotel_plaza_rooms", "hotel_plaza_room_preorder_id",
                         "room_id",
                         "avatar_details_and_msg_history", "avatar_details",
                         "acquire_sex_pose", "buy_futa_potion_small_dose",
                         "buy_lactation_potion_small_dose", "private_message",
                         "avatar_id", "boot_guests", "boot_guest_id",
                         "items_list", "spouse_items_list", "hide_petnis",
                         "buy_petnis_color_id",
                         "plastic_surgery_service", "hair_salon_service",
                         "dont_disturb", "jail_avatar_id",
                         "release_avatar_from_jail_id",
                         "set_futa_beard", "set_bulk_breast",
                         "set_tentacles", "set_lactation_moustaches",
                         "buy_item_id", "purchase_id", "buy_apartment_id",
                         "buy_house_id", "buy_yacht_id", "buy_private_jet_id",
                         "apply_for_brothel", "brothel_list_request", "brothel_payment",
                         "room_area_id",
                         "sex_npc_id", "start_shower_sex"}
    if (root.get("from") is not None or root.get("about") is not None) and \
       not any(k in root.attrib for k in _NON_PROFILE_KEYS):
        from_str = root.get("from", "")
        about    = root.get("about", "")
        db.update_profile(avatar_uid, from_str, about)
        log.info("[TOP] avatar=%d updated profile from=%r about=%r",
                 avatar_uid, from_str, about)
        return

    # ── ACQUIRE SEX POSE  <data acquire_sex_pose="N" />
    # Poses are free — no XP is checked or deducted.
    # Still send <exp_display> so the SWF counter never shows NaN.
    if root.get("acquire_sex_pose") is not None:
        pose_id = int(root.get("acquire_sex_pose", 0))
        db.add_sex_pose(avatar_uid, pose_id)
        log.info("[TOP] uid=%d avatar=%d acquired pose %d (free)", uid, avatar_uid, pose_id)
        await send(f'<acquire_sex_pose id="{pose_id}" error="0"/>')
        await send('<exp_display gross="9999999" available="9999999"/>')
        await send(_build_sex_poses_respond(avatar_uid))
        return

    # ── BUY FUTA POTION (small dose)  <data buy_futa_potion_small_dose="1" />
    # <shaman_service id="N" success="1"/> tells the shaman dialog the purchase
    # succeeded (no error attribute = dialog doesn't show error popup).
    if root.get("buy_futa_potion_small_dose"):
        exp_time = _now_ms() + 24 * 3600 * 1000
        db.grant_item(avatar_uid, item_id=11, exp_time=exp_time)
        log.info("[TOP] avatar=%d bought futa potion (small)", avatar_uid)
        await send('<shaman_service id="11" success="1"/>')
        await send(_build_items_list(avatar_uid, world_base))
        return

    # ── BUY LACTATION POTION (small dose)  <data buy_lactation_potion_small_dose="1" />
    if root.get("buy_lactation_potion_small_dose"):
        exp_time = _now_ms() + 24 * 3600 * 1000
        db.grant_item(avatar_uid, item_id=13, exp_time=exp_time)
        log.info("[TOP] avatar=%d bought lactation potion (small)", avatar_uid)
        await send('<shaman_service id="13" success="1"/>')
        await send(_build_items_list(avatar_uid, world_base))
        return

    # ── BUY VENUE ITEM  (multiple known message shapes)
    # Covers purchasable venues: Studio Apartment (6), 2BR House (8),
    # Yacht (10), Private Jet (20).  Items are stored permanently (exp_time=0).
    # Recognises:
    #   <data buy_item_id="N" />
    #   <data purchase_id="N" />            (legacy)
    #   <data buy_apartment_id="N" />       (apartment shop)
    #   <data buy_house_id="N" />           (house shop)
    #   <data buy_yacht_id="N" />
    #   <data buy_private_jet_id="N" />
    # The shop UI may also send room_area_id alongside; we use it as the unlock id.
    _BUY_ATTRS = ("buy_item_id", "purchase_id", "buy_apartment_id",
                  "buy_house_id", "buy_yacht_id", "buy_private_jet_id",
                  "buy_property_item_id")
    buy_attr = next((a for a in _BUY_ATTRS if root.get(a) is not None), None)
    if buy_attr is not None:
        try:
            item_id = int(root.get(buy_attr, 0))
        except ValueError:
            return
        catalog = {i["id"]: i for i in PRICE_LISTS.get("items", [])}
        if item_id not in catalog:
            log.warning("[TOP] unknown venue item_id=%d (attr=%s)", item_id, buy_attr)
            await send(f'<item_purchase item_id="{item_id}" error="unknown_item"/>')
            return
        # Allow the client to specify the unlock_area_id for the venue.
        # If not provided, synthesise from the confirmed SWF area_id bases:
        #   item 6 → base 64, item 8 → base 66, item 10 → base 68,
        #   item 20 → base 75, item 25 → base 77
        _VENUE_BASE_BUY: Dict[int, int] = {6: 64, 8: 66, 10: 68, 20: 75, 25: 77}
        try:
            unlock_area = (
                int(root.get("unlock_area_id") or 0)
                or int(root.get("room_area_id") or 0)
                or int(root.get("area_id") or 0)
            )
        except ValueError:
            unlock_area = 0
        if unlock_area == 0 and item_id in _VENUE_BASE_BUY:
            unlock_area = _VENUE_BASE_BUY[item_id] * 100_000_000 + avatar_uid
        svr = _world_name(world_base)
        db.grant_item(avatar_uid, item_id=item_id, unlock_area_id=unlock_area,
                      exp_time=0, server_name=svr)
        log.info("[TOP] avatar=%d bought item_id=%d (attr=%s, free) unlock_area=%d",
                 avatar_uid, item_id, buy_attr, unlock_area)
        # Send several response shapes the client might be listening for, then
        # the refreshed inventory.
        await send(f'<item_purchase item_id="{item_id}" success="1"/>')
        await send(f'<purchase item_id="{item_id}" success="1"/>')
        await send(_build_items_list(avatar_uid, world_base))
        return

    # ── BROTHEL — register as worker
    # <data apply_for_brothel="1" mins="60" rate="100" />
    if root.get("apply_for_brothel"):
        mins = max(1, int(root.get("mins", 60)))
        rate = max(0, int(root.get("rate", 100)))
        db.brothel_apply(avatar_uid, rate=rate, minutes=mins)
        log.info("[TOP] avatar=%d applied for brothel rate=%d mins=%d",
                 avatar_uid, rate, mins)
        await send('<apply_for_brothel success="1"/>')
        return

    # ── BROTHEL — list workers
    # <data brothel_list_request="1" />
    if root.get("brothel_list_request"):
        workers = db.brothel_list()
        parts = ["<brothel_list>"]
        for w in workers:
            parts.append(f'<avatar data="{w["avatar_data"]}" rate="{w["rate"]}"/>')
        parts.append("</brothel_list>")
        await send("".join(parts))
        return

    # ── BROTHEL — pay a worker
    # <data brothel_payment="1" rounds="N" avatar_id="WORKER_ID" />
    if root.get("brothel_payment"):
        worker_id = int(root.get("avatar_id", 0))
        rounds    = max(1, int(root.get("rounds", 1)))
        wstatus   = db.brothel_status(worker_id)
        if not wstatus:
            await send('<brothel_payment status="not_found"/>')
            return
        cost = wstatus["rate"] * rounds
        db.brothel_add_cash(worker_id, cost)
        log.info("[TOP] avatar=%d tipped brothel worker=%d (free, %d credited)",
                 avatar_uid, worker_id, cost)
        await send('<brothel_payment status="success"/>')
        return

    # ── JAIL / RELEASE (moderator-only actions)
    if root.get("jail_avatar_id") is not None:
        if not db.is_moderator(avatar_uid):
            return
        target_id = int(root.get("jail_avatar_id", 0))
        db.set_jailed(target_id, 1)   # persist so reconnect keeps them jailed
        if target_id in TOP_WRITERS:
            _xml_send(TOP_WRITERS[target_id], '<jailed />')
        log.info("[TOP] mod=%d jailed avatar=%d (persistent)", avatar_uid, target_id)
        return

    if root.get("release_avatar_from_jail_id") is not None:
        if not db.is_moderator(avatar_uid):
            return
        target_id = int(root.get("release_avatar_from_jail_id", 0))
        db.set_jailed(target_id, 0)   # clear persistent jail flag
        if target_id in TOP_WRITERS:
            _xml_send(TOP_WRITERS[target_id], '<released_from_jail />')
        log.info("[TOP] mod=%d released avatar=%d from jail (persistent)",
                 avatar_uid, target_id)
        return

    # ── PRIVATE MESSAGE HISTORY  <data private_message="history" id_from="…" />
    if root.get("private_message") == "history":
        from_id = int(root.get("id_from", 0))
        await send(_build_private_messages(avatar_uid, from_id))
        db.mark_messages_read(from_id, avatar_uid)
        return

    # ── DELIVERY APPROVE  <data private_message="delivery_approve" id_from="…" />
    if root.get("private_message") == "delivery_approve":
        from_id = int(root.get("id_from", 0))
        db.mark_messages_read(from_id, avatar_uid)
        # Echo back so sender's UI can mark bubbles read
        if from_id in TOP_WRITERS:
            _xml_send(TOP_WRITERS[from_id],
                      f'<delivery_approve id_to="{avatar_uid}" />')
        return

    # ── SEND PRIVATE MESSAGE  <data private_message="send" id_to="…" text="…" />
    # NOTE: from_id / to_id stored in the DB are AVATAR IDs (not user_ids).
    if root.get("private_message") == "send":
        to_id = int(root.get("id_to", 0))
        text  = root.get("text", "")
        type_ = root.get("type", "")
        msg_rec   = db.add_message(avatar_uid, to_id, text, type_)
        from_name = db.get_display_name(avatar_uid)
        to_name   = db.get_display_name(to_id)
        xml = (
            f'<private_msg id="{msg_rec["id"]}" id_from="{avatar_uid}" id_to="{to_id}" '
            f'name_from="{_escape(from_name)}" name_to="{_escape(to_name)}" '
            f'date_time="{_escape(msg_rec["date"])}" read="0" '
            f'type="{_escape(type_)}" text="{_escape(text)}" />'
        )
        await send(xml)
        if to_id in TOP_WRITERS:
            _xml_send(TOP_WRITERS[to_id], xml)
            # Push an unread-count update so the recipient's contacts list
            # refreshes without requiring them to re-login.
            unread = db.get_contacts(to_id)
            count  = next((c["new_msgs"] for c in unread if c["avatar_id"] == avatar_uid), 1)
            _xml_send(TOP_WRITERS[to_id],
                      f'<unread_msgs_data avatar_id="{avatar_uid}" msgs_num="{count}" />')

        # Persist social-state changes that come as typed private messages.
        # Friendships are AVATAR-level: stored as (my_avatar_id, their_avatar_id).
        if type_ == "friendship_accept":
            # Both sides become friends — symmetric add by avatar id
            db.add_friend(avatar_uid, to_id)
            db.add_friend(to_id,      avatar_uid)
            log.info("[TOP] friendship: avatar=%d <-> avatar=%d", avatar_uid, to_id)
        elif type_ == "friend_remove":
            # Symmetric removal so both sides drop each other
            db.remove_friend(avatar_uid, to_id)
            db.remove_friend(to_id,      avatar_uid)
            log.info("[TOP] friend_remove: avatar=%d <-> avatar=%d", avatar_uid, to_id)
        elif type_ == "marriage_accept":
            # Both sides record the marriage — spouse is per-avatar
            my_name    = db.get_display_name(avatar_uid)
            their_name = db.get_display_name(to_id)
            db.set_spouse(avatar_uid, their_name)
            db.set_spouse(to_id,      my_name)
            log.info("[TOP] married: avatar=%d <-> avatar=%d", avatar_uid, to_id)
        elif type_ == "marriage_remove":
            # Both sides are now single
            db.set_spouse(avatar_uid, "")
            db.set_spouse(to_id,      "")
            log.info("[TOP] divorced: avatar=%d <-> avatar=%d", avatar_uid, to_id)
        return

    # ── INVITE
    # Client sends <data><invite .../></data>; we find the child element.
    # Also accept bare <invite .../> (root tag) for robustness.
    invite_el = root.find("invite") if root.tag != "invite" else root
    if invite_el is not None:
        itype  = invite_el.get("type", "visit")
        reply  = invite_el.get("reply")
        status = invite_el.get("status", "")

        if status == "canceled":
            # Invitor canceled before recipient responded
            target_id = int(invite_el.get("avatar_id", 0))
            if target_id in TOP_WRITERS:
                _xml_send(TOP_WRITERS[target_id],
                          f'<invite_canceled invitor_id="{avatar_uid}" />')
        elif reply is None:
            # New invite (visit / friendship / marriage)
            target_id = int(invite_el.get("avatar_id", 0))
            area_name = invite_el.get("area_name", "")
            area_id   = invite_el.get("area_id", "0")
            swf_id    = invite_el.get("swf_id", "0")
            type_id   = invite_el.get("type_id", "0")
            # For visit invites without area_id, fall back to invitor's rented room
            if itype == "visit" and (not area_id or area_id == "0"):
                room = RENTED_ROOMS.get(avatar_uid)
                if room:
                    area_id = str(room["area_id"])
                    swf_id  = str(room["swf_id"])
            if target_id in TOP_WRITERS:
                # If target has DND on, auto-reject
                if DONT_DISTURB.get(target_id):
                    await send(f'<invite_reply avatar_id="{target_id}" reply="offline" />')
                else:
                    ad = _avatar_data(avatar_uid)
                    # Friendship invite: only invitor_data (per real protocol)
                    # Visit/marriage invite: also include area info + is_invitor_friend
                    if itype == "friendship":
                        xml = f'<invite type="friendship" invitor_data="{ad}" />'
                    else:
                        is_fr = "1" if _is_friend(avatar_uid, target_id) else "0"
                        xml = (
                            f'<invite type="{itype}" invitor_data="{ad}" '
                            f'area_name="{_escape(area_name)}" area_id="{area_id}" '
                            f'swf_id="{swf_id}" type_id="{type_id}" '
                            f'is_invitor_friend="{is_fr}" />'
                        )
                    _xml_send(TOP_WRITERS[target_id], xml)
                    log.info("[TOP] invite type=%s from avatar=%d to avatar=%d",
                             itype, avatar_uid, target_id)
            else:
                # Target is offline
                await send(f'<invite_reply avatar_id="{target_id}" reply="offline" />')
        else:
            # Reply to an existing invite — avatar_id here is the invitor's avatar_id
            invitor_id = int(invite_el.get("avatar_id", 0))
            if invitor_id in TOP_WRITERS:
                _xml_send(TOP_WRITERS[invitor_id],
                          f'<invite_reply avatar_id="{avatar_uid}" reply="{reply}" />')
            # Persist social state changes from invite replies.
            # Friendships are stored per-AVATAR.  Both sides befriend each
            # other so the relation is symmetric in the DB.
            if itype == "friendship" and reply == "accepted":
                db.add_friend(avatar_uid, invitor_id)
                db.add_friend(invitor_id, avatar_uid)
                log.info("[TOP] friendship via invite: avatar=%d <-> avatar=%d",
                         avatar_uid, invitor_id)
            log.info("[TOP] invite_reply type=%s invitor=%d responder=%d reply=%s",
                     itype, invitor_id, avatar_uid, reply)
        return

    # ── NPC SEX  <data sex_npc_id="N" />
    # Sent by the client after completing a mini-game.  The server replies with
    # <start_npc_sex id="pose_id" error="0" /> which makes the client load
    # bed_manager.swf with TYPE_NPC_SEX and the given pose pre-selected.
    # We use the sex_npc_id directly as the pose_id (each mini-game has its
    # own NPC, and the ids correspond to distinct sex scenes in bed_manager).
    if root.get("sex_npc_id") is not None:
        npc_id = int(root.get("sex_npc_id", 0))
        await send(f'<start_npc_sex id="{npc_id}" error="0" />')
        log.info("[TOP] avatar=%d start_npc_sex npc_id=%d", avatar_uid, npc_id)
        return

    # ── SHOWER SEX  <data start_shower_sex="1" id_0="A" id_1="B" />
    # Both players have agreed to shower sex. Broadcast to both via TOP socket
    # so each client navigates to the shared shower area and loads bed_manager
    # with TYPE_SHOWER_SEX.  The shower area_id is derived by the client as:
    #   6300000000 + int((id_0 + id_1) / 2)
    if root.get("start_shower_sex"):
        try:
            id_0 = int(root.get("id_0", 0))
            id_1 = int(root.get("id_1", 0))
        except (TypeError, ValueError):
            return
        xml = f'<start_shower_sex id_0="{id_0}" id_1="{id_1}" />'
        # Send to both participants (the sender gets it too so their screen
        # transitions if they haven't already).
        await send(xml)
        if id_0 != avatar_uid and id_0 in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[id_0], xml)
            except Exception:
                pass
        if id_1 != avatar_uid and id_1 in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[id_1], xml)
            except Exception:
                pass
        log.info("[TOP] avatar=%d start_shower_sex id_0=%d id_1=%d",
                 avatar_uid, id_0, id_1)
        return

    _log_unhandled("TOP", world_base, msg, avatar_uid)


# ──────────────────────────────────────────────────────────────────────────────
# AREA SOCKET handler  (port base+1)
#
# Handles the "area session": who is in the area, where they are, what beds /
# poles / stalls they're using, and synchronisation of bed/pole/stall sex
# scenes.  Public chat happens on the chat socket (port base+3) — that one
# only relays text.
#
# Login message (XML, null-terminated):
#   <data type="area|bed|pole|stall|czechhole"
#         avatar_id="…" password="…" area_id="…" points="x,y"
#         bed_ids="…" pole_ids="…" stall_ids="…" czechhole_stall_ids="…"
#         session_id="…" />
# ──────────────────────────────────────────────────────────────────────────────
async def handle_area(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, world_base: int):
    addr = writer.get_extra_info("peername")
    log.debug("[AREA-%d] connection from %s", world_base, addr)

    async def send(xml: str):
        _xml_send(writer, xml)
        await writer.drain()

    def get_area_writers() -> Dict[int, Tuple[str, asyncio.StreamWriter]]:
        a_uid   = getattr(writer, "_mnf_uid",  None)
        a_area  = getattr(writer, "_mnf_area", None)
        if world_base not in AREAS or a_area is None:
            return {}
        return AREAS[world_base].get(a_area, {})

    async for raw in _read_messages(reader):
        log.debug("[CLIENT->AREA-%d] %s", world_base, raw[:300])
        _log_client_msg("AREA", world_base, raw,
                        getattr(writer, "_mnf_uid", None))

        if "policy-file-request" in raw:
            writer.write(POLICY_XML + NULL)
            await writer.drain()
            continue

        for msg in _split_messages(raw):
            await _handle_area_message(msg, writer, world_base, send, get_area_writers)

    # Cleanup: remove from area + announce departure.  Guard with identity
    # check so a stale disconnect doesn't evict a fresh reconnect.
    uid     = getattr(writer, "_mnf_uid",  None)
    area_id = getattr(writer, "_mnf_area", None)
    is_bed  = getattr(writer, "_mnf_isbed",  False)
    bed_aid = getattr(writer, "_mnf_bedarea", None)
    if uid and area_id is not None and world_base in AREAS:
        room = AREAS[world_base].get(area_id, {})
        cur  = room.get(uid)
        if cur is not None and cur[1] is writer:
            del room[uid]
            for aid, (pts, w) in list(room.items()):
                try:
                    _xml_send(w, f"<avatar_out id='{uid}' />")
                except Exception:
                    pass
    if is_bed and bed_aid and bed_aid in BEDROOMS:
        bed = BEDROOMS[bed_aid]
        parent_bed_area = bed.parent_area_id
        occ = bed.occupants.get(uid)
        # Guard: only tear down the session if this writer actually owns the slot.
        # A stale socket closing after a reconnect must NOT disrupt the new session.
        if occ and occ[2] is writer:
            del bed.occupants[uid]
            # Push updated <avatars> to remaining real occupants so the departed
            # player disappears from their view before sex_finished fires.
            if bed.occupants:
                _rebroadcast_bed_avatars(bed, uid)
            # Only tear down the full bed if sex had actually started.
            # If the partner leaves *before* the scene begins, keep the bed
            # alive so the host can wait for a new partner to join.
            if bed.started_at:
                # A bed scene cannot continue with a missing partner.  Send
                # <sex_finished> to every remaining real occupant — the SWF shows
                # "Sex is Finished" and calls gotoPreviousArea().
                time_secs = time.time() - bed.started_at
                for other_uid, (_, _, other_w) in list(bed.occupants.items()):
                    if isinstance(other_w, _FakeWriter):
                        continue
                    # Award partial XP only if the partner who left was a real player.
                    if uid in FAKE_AVATARS:
                        try:
                            _xml_send(other_w, '<sex_finished exp="0" />')
                        except Exception:
                            pass
                        continue
                    my_ad = db.get_avatar_data(other_uid) or ""
                    my_exp = 0
                    try:
                        my_exp = int(my_ad.split(",")[25])
                    except (IndexError, ValueError):
                        pass
                    partner_ad = db.get_avatar_data(uid) or ""
                    partner_exp = 0
                    try:
                        partner_exp = int(partner_ad.split(",")[25])
                    except (IndexError, ValueError):
                        pass
                    now    = time.time()
                    factor = _check_and_record_partner(other_uid, uid, now)
                    xp     = _calc_sex_xp(my_exp, partner_exp, time_secs, factor)
                    if xp > 0:
                        db.add_exp(other_uid, xp)
                    try:
                        _xml_send(other_w, f'<sex_finished exp="{xp}" />')
                    except Exception:
                        pass
                # Drop any fake avatars that were in this bed (free their ids)
                for occ_uid in list(bed.occupants.keys()):
                    FAKE_AVATARS.pop(occ_uid, None)
                # Force-clear the bedroom (everyone has been told to leave)
                bed.occupants.clear()
                del BEDROOMS[bed_aid]
                # Broadcast empty-bed to parent area so the bed-icon refreshes
                parent_occupants = AREAS.get(world_base, {}).get(parent_bed_area, {})
                empty_xml = (
                    f'<bed area_id="{bed_aid}" group_sex_id="0" spectator_mode="0"></bed>'
                )
                for aid, (apt, aw) in list(parent_occupants.items()):
                    try:
                        _xml_send(aw, empty_xml)
                    except Exception:
                        pass
            # else: sex never started — player removed and avatars rebroadcast;
            # bed stays alive so the host can accept a new partner.

    is_pole   = getattr(writer, "_mnf_ispole", False)
    pole_aid  = getattr(writer, "_mnf_poleid", None)
    if is_pole and pole_aid and pole_aid in POLE_ROOMS:
        pole = POLE_ROOMS[pole_aid]
        parent_area = pole.parent_area_id
        pole.occupants.pop(uid, None)
        # Notify remaining pole occupants that this avatar left
        for other_w in list(pole.occupants.values()):
            try:
                _xml_send(other_w, f"<avatar_out id='{uid}' />")
            except Exception:
                pass
        if not pole.occupants:
            del POLE_ROOMS[pole_aid]
            # Pole is now empty — broadcast empty pole to parent area
            parent_occupants = AREAS.get(world_base, {}).get(parent_area, {})
            for aid, (apt, aw) in list(parent_occupants.items()):
                try:
                    _xml_send(aw, f'<pole area_id="{pole_aid}" avatar_data="" />')
                except Exception:
                    pass
        else:
            # If the dancer left, tell viewers the show is over
            if uid == pole.master_uid:
                pole.master_uid  = None
                pole.stage_sex   = 0
                pole.fucker_data = ""
                pole.fucked_uid  = None
                pole.strip_state = {"strip_1": 0, "strip_2": 0, "strip_3": 0, "strip_4": 0}
                for other_w in list(pole.occupants.values()):
                    try:
                        _xml_send(other_w, '<master avatar_data="" />')
                    except Exception:
                        pass
            else:
                # Update viewer list for remaining viewers
                pass

    log.info("[AREA-%d] disconnected uid=%s area=%s", world_base, uid, area_id)
    writer.close()


async def _handle_area_message(msg, writer, world_base, send, get_area_writers):
    uid         = getattr(writer, "_mnf_uid",     None)
    session_id  = getattr(writer, "_mnf_sid",     None)
    area_id     = getattr(writer, "_mnf_area",    None)
    is_bed      = getattr(writer, "_mnf_isbed",   False)
    bed_area_id = getattr(writer, "_mnf_bedarea", None)

    try:
        root = ET.fromstring(msg)
    except ET.ParseError:
        return

    msg_type = root.get("type")

    # ── LOGIN / AREA JOIN
    if msg_type in ("area", "bed", "pole", "farm_stall", "czechhole_stall"):
        try:
            login_uid = int(root.get("avatar_id", 0))
        except (TypeError, ValueError):
            return
        login_pwd = root.get("password", "")
        if not db.check_avatar_password(login_uid, login_pwd):
            log.warning("[AREA-%d] auth failed for avatar_id=%d", world_base, login_uid)
            return

        sid      = root.get("session_id", "")
        try:
            new_area = int(root.get("area_id", 0))
        except (TypeError, ValueError):
            new_area = 0
        pts      = root.get("points", "0,0")
        color    = root.get("color") or _avatar_color(login_uid)

        # Venue spawn fix: the Flash client spawns at (0,0) when
        # previous_area_id doesn't match any portal in the venue SWF, or when
        # the matching portal has no enter_point defined (area66 exit door).
        # Override with a known-good default for each venue type.
        if pts in ("0,0", "0.0,0.0", ""):
            _vbase = new_area // 100_000_000 if new_area >= 100_000_000 else 0
            if _vbase in _VENUE_SPAWN:
                pts = _VENUE_SPAWN[_vbase]
                log.debug("[AREA] uid=%d venue spawn override: area=%d pts=%s",
                          login_uid, new_area, pts)

        # Remove from old area if we were tracking one on this writer
        if uid and area_id and world_base in AREAS:
            old_occupants = AREAS[world_base].get(area_id, {})
            old_occupants.pop(uid, None)
            for aid, (apt, aw) in list(old_occupants.items()):
                try:
                    _xml_send(aw, f"<avatar_out id='{uid}' />")
                except Exception:
                    pass

        # Bind this writer to the new identity / area
        uid = login_uid
        session_id  = sid
        area_id     = new_area
        is_bed      = msg_type == "bed"
        bed_area_id = new_area if is_bed else None

        writer._mnf_uid     = uid
        writer._mnf_sid     = session_id
        writer._mnf_area    = area_id
        writer._mnf_isbed   = is_bed
        writer._mnf_bedarea = bed_area_id

        if world_base not in AREAS:
            AREAS[world_base] = {}
        if area_id not in AREAS[world_base]:
            AREAS[world_base][area_id] = {}
        AREAS[world_base][area_id][uid] = (pts, writer)

        ad = _avatar_data(uid)

        if msg_type == "area":
            # Send all existing avatars to the newcomer
            for aid, (apt, aw) in AREAS[world_base][area_id].items():
                if aid != uid:
                    _xml_send(writer, f'<avatar data="{_avatar_data(aid)}" points="{apt}" />')
            # Announce newcomer to existing avatars
            for aid, (apt, aw) in AREAS[world_base][area_id].items():
                if aid != uid:
                    try:
                        _xml_send(aw, f'<avatar data="{ad}" points="{pts}" />')
                    except Exception:
                        pass

            # Bed / pole / stall status (whatever the client declared exists in this area)
            bed_ids_str       = root.get("bed_ids", "")
            pole_ids_str      = root.get("pole_ids", "")
            stall_ids_str     = root.get("stall_ids", "")
            czech_ids_str     = root.get("czechhole_stall_ids", "")
            if bed_ids_str:
                for bid in bed_ids_str.split(","):
                    if bid:
                        bid_i = int(bid)
                        bed   = BEDROOMS.get(bid_i)
                        if bed:
                            await send(_bed_xml(bed, with_avatar=bool(bed.occupants)))
                        else:
                            await send(f'<bed area_id="{bid_i}" group_sex_id="0" spectator_mode="0"></bed>')
            if pole_ids_str:
                await send("".join(
                    f'<pole area_id="{p}" avatar_data="" />'
                    for p in pole_ids_str.split(",") if p
                ))
            if stall_ids_str:
                await send("".join(
                    f'<stall area_id="{s}" avatar_data="" />'
                    for s in stall_ids_str.split(",") if s
                ))
            if czech_ids_str:
                await send("".join(
                    f'<czechhole_stall area_id="{s}" avatar_data="" />'
                    for s in czech_ids_str.split(",") if s
                ))

            log.info("[AREA-%d] uid=%d joined area=%d (%d others)",
                     world_base, uid, area_id, len(AREAS[world_base][area_id]) - 1)

        elif msg_type == "bed":
            parent_area = int(root.get("parent_area_id", 0))
            if area_id not in BEDROOMS:
                BEDROOMS[area_id] = BedRoom(area_id=area_id, parent_area_id=parent_area)
            bed = BEDROOMS[area_id]

            writer._mnf_isbed  = True
            writer._mnf_ispole = False
            writer._mnf_bedid  = area_id

            # ── Spectator path: scene already running → don't add to occupants
            if bed.started_at > 0:
                bed.spectators[uid] = (session_id, color, writer)
                bed.spectator_mode  = 1
                # Send current occupant list so the spectator sees who's playing
                occ_list  = list(bed.occupants.keys())
                combined: set = set()
                for occ_uid in occ_list:
                    combined |= _effective_pose_ids(occ_uid)
                pose_ids  = ",".join(str(p) for p in sorted(combined))
                slave_ids = ",".join(str(x) for x in occ_list) or str(uid)
                avs_inner = "".join(f'<avatar data="{_avatar_data(a)}" />' for a in occ_list)
                avs_xml   = (
                    f'<avatars group_sex_id="{bed.group_sex_id}">' + avs_inner +
                    f'<act_selector_history></act_selector_history>'
                    f'<poses ids="{pose_ids}" select_id="0" sex_pose_to_load="" '
                    f'master_ids="" slave_ids="{slave_ids}" round="0" '
                    f'rounds_num="{bed.rounds_num}" />'
                    f'</avatars>'
                )
                await send(avs_xml)
                # Replay the start command so the spectator sees the animation
                if bed.last_start_xml:
                    await send(bed.last_start_xml)
                log.info("[BED-%d] uid=%d joined as spectator bed=%d",
                         world_base, uid, area_id)
                return

            # ── Normal path: join as participant
            bed.occupants[uid] = (session_id, color, writer)

            occ_list = list(bed.occupants.keys())
            # Build the combined pose list (potion-aware) from all occupants
            combined = set()
            for occ_uid in occ_list:
                combined |= _effective_pose_ids(occ_uid)
            pose_ids  = ",".join(str(p) for p in sorted(combined))
            slave_ids = ",".join(str(x) for x in occ_list if x != uid) or str(uid)

            # No empty-slot padding — only list real occupants so the client
            # doesn't show phantom avatar slots for a 3/4-person pose
            avs_inner = "".join(f'<avatar data="{_avatar_data(a)}" />' for a in occ_list)
            avs_xml = (
                f'<avatars group_sex_id="{bed.group_sex_id}">' + avs_inner +
                f'<act_selector_history></act_selector_history>'
                f'<poses ids="{pose_ids}" select_id="0" sex_pose_to_load="" '
                f'master_ids="" slave_ids="{slave_ids}" round="0" rounds_num="1" />'
                f'</avatars><rounds_select num="1" />'
            )
            await send(avs_xml)
            await send(_bed_xml(bed, with_avatar=len(bed.occupants) > 1))
            await send(
                f'<message id="0" name="System" '
                f'text="{_escape("Sex bots: /sexbot add <male|female|futa|bulk|octo|doublepenis> [small|medium|big]"
                               " | /sexbot remove <male|female|futa|all> | /sexbot list | /sexbot act <N>"
                               " | /sexbot act list | /sexbot cum [pussy|ass|mouth|out|<id>]"
                               " | /sexbot <id|all> pose <N>")}" '
                f'color="255/200/0" />'
            )

            for other_uid, (_, _, other_w) in bed.occupants.items():
                if other_uid != uid:
                    _xml_send(other_w, avs_xml)
                    _xml_send(other_w, _bed_xml(bed, with_avatar=True))

            # Broadcast bed-occupied to everyone in the parent area
            parent_area_bed = bed.parent_area_id
            parent_occupants = AREAS.get(world_base, {}).get(parent_area_bed, {})
            bed_xml = _bed_xml(bed, with_avatar=True)
            for aid, (apt, aw) in list(parent_occupants.items()):
                try:
                    _xml_send(aw, bed_xml)
                except Exception:
                    pass

        elif msg_type == "pole":
            parent_area = int(root.get("parent_area_id", 0))
            if area_id not in POLE_ROOMS:
                POLE_ROOMS[area_id] = PoleRoom(area_id=area_id,
                                               parent_area_id=parent_area)
            pole = POLE_ROOMS[area_id]
            new_master = pole.master_uid is None
            pole.occupants[uid] = writer
            writer._mnf_isbed   = False
            writer._mnf_ispole  = True
            writer._mnf_poleid  = area_id

            ad = _avatar_data(uid)

            # Broadcast pole occupancy update to everyone in the parent area
            if new_master and parent_area:
                # First occupant — they'll likely become master after sending master_clothes
                pass  # avatar_data broadcast below once master is set
            parent_occupants = AREAS.get(world_base, {}).get(parent_area, {})
            if parent_occupants:
                # The master_uid is set later when they pick a song. For now,
                # advertise that the pole has at least one occupant (the avatar_data
                # of the first occupant) so the area UI shows something is happening.
                first_uid = next(iter(pole.occupants))
                pole_xml  = (
                    f'<pole area_id="{area_id}" '
                    f'avatar_data="{_avatar_data(first_uid)}" />'
                )
                for aid, (apt, aw) in list(parent_occupants.items()):
                    try:
                        _xml_send(aw, pole_xml)
                    except Exception:
                        pass
            my_name = _escape(db.get_display_name(uid))
            if pole.master_uid is None:
                # First arrival = master / dancer
                pole.master_uid = uid
                # Tell the dancer about themselves as master
                await send(f'<master avatar_data="{ad}" />')
            else:
                # Viewer — send them the dancer info, their own viewer tag,
                # and the current clothes state (may have been stripped already)
                master_ad = _avatar_data(pole.master_uid)
                await send(f'<master avatar_data="{master_ad}" />')
                await send(f'<viewer name="{my_name}" />')
                ss = pole.strip_state
                await send(
                    f'<clothes strip_1="{ss["strip_1"]}" strip_2="{ss["strip_2"]}" '
                    f'strip_3="{ss["strip_3"]}" strip_4="{ss["strip_4"]}" />'
                )
                # Replay last act if available (late joiners catch up)
                if pole.last_act_set:
                    await send(pole.last_act_set)

            # Notify everyone already in the room that a new viewer joined
            for other_uid, other_w in list(pole.occupants.items()):
                if other_uid != uid:
                    try:
                        _xml_send(other_w, f'<viewer name="{my_name}" />')
                    except Exception:
                        pass

            # Broadcast updated avatar_list to all occupants (including the newcomer)
            av_xml = "".join(
                f'<avatar id="{v}" name="{_escape(db.get_display_name(v))}" />'
                for v in pole.occupants
            )
            al_xml = f'<avatar_list>{av_xml}</avatar_list>'
            for other_uid, other_w in list(pole.occupants.items()):
                try:
                    _xml_send(other_w, al_xml)
                except Exception:
                    pass

        return

    if uid is None:
        return

    # ── MOVEMENT  <data points="x,y" />
    if root.get("points") is not None and msg_type is None:
        pts = root.get("points", "")
        if world_base in AREAS and area_id in AREAS[world_base] and uid in AREAS[world_base][area_id]:
            AREAS[world_base][area_id][uid] = (pts, writer)
        xml = f'<avatar id="{uid}" points="{pts}" />'
        for aid, (apt, aw) in list(get_area_writers().items()):
            if aid != uid:
                try:
                    _xml_send(aw, xml)
                except Exception:
                    pass
        return

    # ── BED: pose select / start / loaded / synch (sex scene synchronisation) ──

    # Group-sex slot count: <data group_sex_id="N" />
    #   0 → 2 avatars (1+1), 1 → 3 avatars, 2 → 4 avatars.
    # When the master flips this we re-broadcast <avatars> with the new group_sex_id.
    # We do NOT pad with empty slots — phantom slots confuse the SWF into showing
    # ghost avatars.  Extra slots only appear after the user runs /sexbot add.
    if root.get("group_sex_id") is not None and is_bed and bed_area_id in BEDROOMS:
        try:
            new_gid = int(root.get("group_sex_id", 0))
        except ValueError:
            new_gid = 0
        bed = BEDROOMS[bed_area_id]
        bed.group_sex_id = new_gid
        # Build avatars XML — only real/fake occupants already in the bed
        occ_list    = list(bed.occupants.keys())
        avatars_xml = "".join(f'<avatar data="{_avatar_data(a)}" />' for a in occ_list)
        # Pose ids: potion-aware combined set
        combined: set = set()
        for occ_uid in occ_list:
            combined |= _effective_pose_ids(occ_uid)
        pose_ids  = ",".join(str(p) for p in sorted(combined))
        slave_ids = ",".join(str(x) for x in occ_list if x != uid) or str(uid)
        xml = (
            f'<avatars group_sex_id="{new_gid}">{avatars_xml}'
            f'<act_selector_history></act_selector_history>'
            f'<poses ids="{pose_ids}" select_id="0" sex_pose_to_load="" '
            f'master_ids="" slave_ids="{slave_ids}" round="0" rounds_num="{bed.rounds_num}" />'
            f'</avatars>'
        )
        all_recipients = list(bed.occupants.items()) + list(bed.spectators.items())
        for _, (_, _, other_w) in all_recipients:
            if isinstance(other_w, _FakeWriter):
                continue
            try:
                _xml_send(other_w, xml)
            except Exception:
                pass
        return

    if root.get("select_id") is not None and is_bed and bed_area_id in BEDROOMS:
        sel_id = root.get("select_id", "0")
        bed    = BEDROOMS[bed_area_id]
        xml    = f'<pose_select id="{sel_id}" />'
        for _, (_, _, other_w) in bed.occupants.items():
            if isinstance(other_w, _FakeWriter):
                continue
            _xml_send(other_w, xml)
        return

    if root.get("rounds_num") is not None and is_bed and bed_area_id in BEDROOMS:
        num = root.get("rounds_num", "1")
        bed = BEDROOMS[bed_area_id]
        bed.rounds_num = int(num)
        xml = f'<rounds_select num="{num}"></rounds_select>'
        for _, (_, _, other_w) in bed.occupants.items():
            if isinstance(other_w, _FakeWriter):
                continue
            _xml_send(other_w, xml)
        return

    # ── BED: next_pose — scene complete, return everyone to pose selection ──────
    # Sent by the master when the sex scene finishes (orgasm complete or skipped).
    # We relay <next_pose /> to all real occupants and spectators so every client
    # transitions back to the pose-picker, then reset the scene state so the bed
    # is treated as pre-start again (spectators see it as available, late-joiners
    # get the idle bed XML instead of the stale <start> packet).
    if root.get("next_pose") is not None and is_bed and bed_area_id in BEDROOMS:
        bed = BEDROOMS[bed_area_id]
        bed.started_at      = 0
        bed.last_start_xml  = None
        bed.master_map      = {}
        bed.seen_act_ids    = set()
        bed.last_cum_act_id = None
        all_recipients = list(bed.occupants.items()) + list(bed.spectators.items())
        for _, (_, _, other_w) in all_recipients:
            if isinstance(other_w, _FakeWriter):
                continue
            try:
                _xml_send(other_w, "<next_pose />")
            except Exception:
                pass
        return

    if root.get("start") and is_bed and bed_area_id in BEDROOMS:
        bed     = BEDROOMS[bed_area_id]
        slaves  = root.get("slave_ids", "")
        pose    = root.get("sex_pose_to_load", "")

        # Build the final master/slave assignment:
        #   • Fake avatars can't drive their act_selector — when the client
        #     puts a fake as master, we promote the first available real slave
        #     into that slot instead.  The fake moves to slave_ids.
        #   • If there are no real masters at all, fall back to the caller.
        real_uids  = [a for a, (_, _, w) in bed.occupants.items()
                      if not isinstance(w, _FakeWriter)]
        fake_uids  = [a for a in bed.occupants if a in FAKE_AVATARS]
        # Strip suffix tokens like ":act_selector2" to get bare IDs,
        # and record each uid -> act_selector name for /sexbot act targeting.
        raw_master_ids = root.get("master_ids", "").split(",")
        master_list: List[int] = []
        bed.master_map = {}
        for tok in raw_master_ids:
            parts_tok = tok.strip().split(":")
            bare = parts_tok[0]
            if bare.lstrip("-").isdigit():
                m_uid = int(bare)
                master_list.append(m_uid)
                if len(parts_tok) >= 2:
                    bed.master_map[m_uid] = parts_tok[1]

        cleaned: List[int] = []
        pending_real_slaves: List[int] = []   # real slaves available to promote
        # First pass: keep real masters as-is
        for m in master_list:
            if m in real_uids:
                cleaned.append(m)
        # Identify real slaves (in slave_ids but not already a master)
        raw_slave_ids = slaves.split(",")
        for tok in raw_slave_ids:
            tok = tok.strip().split(":")[0]
            if tok.lstrip("-").isdigit():
                sid_ = int(tok)
                if sid_ in real_uids and sid_ not in cleaned:
                    pending_real_slaves.append(sid_)
        # Second pass: for each fake in master_list, promote a real slave
        for m in master_list:
            if m in FAKE_AVATARS:
                if pending_real_slaves:
                    replacement = pending_real_slaves.pop(0)
                    if replacement not in cleaned:
                        cleaned.append(replacement)
                # The fake itself becomes a slave (handled below)
        if not cleaned and real_uids:
            cleaned = [uid if uid in real_uids else real_uids[0]]
        # Preserve the :selector_name suffix for each master so the SWF can
        # instantiate the correct act_selector movie-clip for each participant.
        masters = ",".join(
            f"{m}:{bed.master_map.get(m, 'act_selector')}" for m in cleaned
        )
        # slave_ids: everyone NOT in cleaned becomes a slave; fakes included
        slave_set = {int(tok.strip().split(":")[0])
                     for tok in raw_slave_ids
                     if tok.strip().split(":")[0].lstrip("-").isdigit()}
        for a in bed.occupants:
            if a not in cleaned:
                slave_set.add(a)
        slaves = ",".join(str(x) for x in sorted(slave_set))

        xml = (
            f'<start sex_pose_to_load="{pose}" master_ids="{masters}" '
            f'slave_ids="{slaves}" round="1" rounds_num="{bed.rounds_num}"/>'
        )
        bed.started_at    = time.time()   # track when the session actually begins
        bed.last_start_xml = xml          # cache for spectator late-joiners
        bed.seen_act_ids  = set()         # reset act ID tracking for the new scene
        bed.last_cum_act_id = None        # reset cum ID for the new scene
        all_recipients = list(bed.occupants.items()) + list(bed.spectators.items())
        for _, (_, _, other_w) in all_recipients:
            if isinstance(other_w, _FakeWriter):
                continue
            _xml_send(other_w, xml)
        return

    if root.get("pose_loaded") and is_bed and bed_area_id in BEDROOMS:
        bed = BEDROOMS[bed_area_id]
        bed._loaded = getattr(bed, "_loaded", 0) + 1
        # Only count REAL (non-fake) occupants — fake avatars never reply
        real_occupants = sum(
            1 for _, _, w in bed.occupants.values()
            if not isinstance(w, _FakeWriter)
        )
        if bed._loaded >= real_occupants:
            bed._loaded = 0
            for _, (_, _, other_w) in bed.occupants.items():
                if isinstance(other_w, _FakeWriter):
                    continue
                _xml_send(other_w, "<show_pose />")
        return

    if root.get("bar_values") is not None and is_bed and bed_area_id in BEDROOMS:
        vals = root.get("bar_values", "0")
        bed  = BEDROOMS[bed_area_id]
        xml  = f'<synch_bar values="{vals}" />'
        # Forward to slaves + spectators (not other masters — each fills their
        # own bar independently; receiving another master's bar values would
        # desync their pleasure bar).
        has_real_partner = False
        all_bed = list(bed.occupants.items()) + list(bed.spectators.items())
        for other_uid, (_, _, other_w) in all_bed:
            if other_uid == uid:
                continue
            if isinstance(other_w, _FakeWriter):
                continue
            if other_uid in bed.master_map:
                continue  # skip other masters
            has_real_partner = True
            try:
                _xml_send(other_w, xml)
            except Exception:
                pass
        # Fake-only partner: echo bar back to master so solo-play UI doesn't desync
        if not has_real_partner:
            has_fake = any(isinstance(w, _FakeWriter)
                           for _, _, w in bed.occupants.values())
            if has_fake:
                try:
                    _xml_send(writer, xml)
                except Exception:
                    pass
        return

    # ── BED: act_selector_set / act_selector_cum_act / rollover / open_pressed ──
    # The master's act-selector UI sends these; we forward them to all slaves and
    # spectators so everyone's animation stays in sync.

    _BED_ACT_MAP = {
        # client attribute            → server element name,           extra attr
        "act_selector_set_id":        ("act_selector_set",             "id"),
        "act_selector_cum_act_id":    ("act_selector_cum_act",         "id"),
        "act_selector_rollover_id":   ("act_selector_rollover",        "id"),
        "act_selector_open_pressed":  ("act_selector_open_pressed",    None),
    }
    for client_attr, (elem_name, val_attr) in _BED_ACT_MAP.items():
        val = root.get(client_attr)
        if val is not None and is_bed and bed_area_id in BEDROOMS:
            bed  = BEDROOMS[bed_area_id]
            name = root.get("name", "act_selector")
            if val_attr:
                xml = f'<{elem_name} id="{val}" name="{name}" />'
            else:
                xml = f'<{elem_name} name="{name}" />'
            # Track act IDs seen this session so /sexbot act list shows real values
            if client_attr == "act_selector_set_id":
                try:
                    bed.seen_act_ids.add(int(val))
                except (ValueError, TypeError):
                    pass
            # Track pose-specific cum act ID so /sexbot cum can use the right one
            if client_attr == "act_selector_cum_act_id":
                try:
                    bed.last_cum_act_id = int(val)
                except (ValueError, TypeError):
                    pass
            all_bed = list(bed.occupants.items()) + list(bed.spectators.items())
            for other_uid, (_, _, other_w) in all_bed:
                if isinstance(other_w, _FakeWriter):
                    continue
                # Each master controls their own act_selector independently.
                # Forwarding one master's act_selector changes to another master
                # would cause that master's animation (and position sync) to
                # jump to the sender's act — breaking independence.
                # Only the sender themselves, slaves, and spectators should
                # receive these messages.
                if other_uid != uid and other_uid in bed.master_map:
                    continue
                # act_selector_open_pressed is a UI toggle: the SWF opens the
                # menu locally when the button is pressed (before sending the
                # packet).  Echoing it back to the sender would cause a second
                # toggle, immediately closing the menu.  Only relay to others.
                if other_uid == uid and client_attr == "act_selector_open_pressed":
                    continue
                try:
                    _xml_send(other_w, xml)
                except Exception:
                    pass
            return

    # ── BED: mouse_move_log — animation position sync ──────────────────────────
    if root.get("mouse_move_log") is not None and is_bed and bed_area_id in BEDROOMS:
        bed = BEDROOMS[bed_area_id]
        all_bed = list(bed.occupants.items()) + list(bed.spectators.items())
        for other_uid, (_, _, other_w) in all_bed:
            if other_uid == uid or isinstance(other_w, _FakeWriter):
                continue
            # In multi-master poses (MMF, FFM…) each master drives their own
            # act_selector independently via their own mouse; forwarding one
            # master's position to another master would make the recipient's
            # animation jump to the sender's position.
            # Guard: skip only when BOTH sender AND recipient are masters.
            # A slave's movements must still reach the master (and vice-versa)
            # so 2-player manual fucking is synced in both directions.
            if uid in bed.master_map and other_uid in bed.master_map:
                continue
            try:
                _xml_send(other_w, msg)
            except Exception:
                pass
        return

    # ── BED: swap_over — forward to partner ────────────────────────────────────
    if root.get("swap_over") and is_bed and bed_area_id in BEDROOMS:
        bed = BEDROOMS[bed_area_id]
        all_bed = list(bed.occupants.items()) + list(bed.spectators.items())
        for _, (_, _, other_w) in all_bed:
            if not isinstance(other_w, _FakeWriter):
                try:
                    _xml_send(other_w, "<swap_over />")
                except Exception:
                    pass
        return

    # ── BED: finish_pressed — end the scene, award XP, clean up ───────────────
    if root.get("finish_pressed") and is_bed and bed_area_id in BEDROOMS:
        bed = BEDROOMS[bed_area_id]
        time_secs = time.time() - bed.started_at if bed.started_at else 0.0
        # Gather exp values for every occupant
        exp_by_uid: Dict[int, int] = {}
        for occ_uid in list(bed.occupants):
            if occ_uid in FAKE_AVATARS:
                exp_by_uid[occ_uid] = 0
                continue
            ad = db.get_avatar_data(occ_uid) or ""
            try:
                exp_by_uid[occ_uid] = int(ad.split(",")[25])
            except (IndexError, ValueError):
                exp_by_uid[occ_uid] = 0
        # Award XP and send <sex_finished> to each real occupant
        now = time.time()
        # Only real (non-fake) uids are eligible as XP partners
        real_uids_in_bed = [
            k for k, (_, _, w) in bed.occupants.items()
            if not isinstance(w, _FakeWriter)
        ]
        for occ_uid, (_, _, occ_w) in list(bed.occupants.items()):
            if isinstance(occ_w, _FakeWriter):
                continue
            my_exp = exp_by_uid.get(occ_uid, 0)
            # Best partner: highest-level REAL (non-fake) non-self occupant.
            # Fake avatars (sexbots) never count as XP partners.
            real_partner_uids = [k for k in real_uids_in_bed if k != occ_uid]
            best_partner_uid = max(
                real_partner_uids,
                key=lambda k: exp_by_uid.get(k, 0),
                default=None,
            )
            partner_exp = exp_by_uid.get(best_partner_uid, 0) if best_partner_uid else 0
            # No XP when there are no real partners (solo with sexbots only)
            if best_partner_uid is None:
                xp = 0
            else:
                factor = _check_and_record_partner(occ_uid, best_partner_uid, now)
                xp = _calc_sex_xp(my_exp, partner_exp, time_secs, factor)
            if xp > 0:
                db.add_exp(occ_uid, xp)
            try:
                _xml_send(occ_w, f'<sex_finished exp="{xp}" />')
            except Exception:
                pass
        # Notify spectators that the scene ended (no XP for them)
        for spec_uid, (_, _, spec_w) in list(bed.spectators.items()):
            try:
                _xml_send(spec_w, '<sex_finished exp="0" />')
            except Exception:
                pass
        # Clean up fakes
        for occ_uid in list(bed.occupants):
            FAKE_AVATARS.pop(occ_uid, None)
        bed.occupants.clear()
        bed.spectators.clear()
        del BEDROOMS[bed_area_id]
        # Broadcast empty-bed to parent area
        parent_occupants = AREAS.get(world_base, {}).get(
            bed.parent_area_id, {}
        )
        empty_xml = (
            f'<bed area_id="{bed_area_id}" group_sex_id="0" spectator_mode="0"></bed>'
        )
        for _, (_, aw) in list(parent_occupants.items()):
            try:
                _xml_send(aw, empty_xml)
            except Exception:
                pass
        log.info("[BED] finish_pressed by uid=%d, bed=%d, time=%.0fs",
                 uid, bed_area_id, time_secs)
        return

    # ── PING during sex scenes (every second) — silent ack
    if root.get("ping"):
        return

    # ── POLE DANCE — message relay ──────────────────────────────────────────────
    is_pole    = getattr(writer, "_mnf_ispole", False)
    pole_area  = getattr(writer, "_mnf_poleid", None)
    if is_pole and pole_area and pole_area in POLE_ROOMS:
        pole = POLE_ROOMS[pole_area]

        def _pole_broadcast(xml: str, exclude_self: bool = False):
            for other_uid, other_w in list(pole.occupants.items()):
                if exclude_self and other_uid == uid:
                    continue
                try:
                    _xml_send(other_w, xml)
                except Exception:
                    pass

        # ── Act selector sync (master → viewers)
        # Client sends: <data act_selector_set_id="N" mouth="M" brows="B" mirror="X"/>
        # SWF expects:  <act_selector_set stage_sex="S" id="N" mouth="M" brows="B" mirror="X"/>
        if (root.get("act_selector_set") is not None
                or root.get("act_selector_set_id") is not None
                or root.get("stage_sex") is not None):
            if root.get("stage_sex") is not None:
                pole.stage_sex = int(root.get("stage_sex", pole.stage_sex))
            pole.fucker_data = root.get("fucker_data", pole.fucker_data)
            act_id = root.get("act_selector_set_id") or root.get("act_selector_set")
            mouth  = root.get("mouth",  "0")
            brows  = root.get("brows",  "0")
            mirror = root.get("mirror", "0")
            fd     = pole.fucker_data
            if act_id is not None:
                xml = (f'<act_selector_set stage_sex="{pole.stage_sex}" id="{act_id}"'
                       f' mouth="{mouth}" brows="{brows}" mirror="{mirror}"'
                       + (f' fucker_data="{fd}"' if fd else "") + ' />')
            else:
                xml = ('<act_selector_set stage_sex="{}"'.format(pole.stage_sex)
                       + (f' fucker_data="{fd}"' if fd else "") + ' />')
            pole.last_act_set = xml
            _pole_broadcast(xml, exclude_self=True)
            return

        # Client picks a named spectator to become the "slave" for stage sex.
        # We broadcast the same trio of elements used by grab_spectator so the
        # SWF's existing listeners fire regardless of the build's exact tag names.
        if root.get("start_stage_sex_avatar_name") is not None:
            target_name = root.get("start_stage_sex_avatar_name", "")
            # Find the target uid by display name (case-insensitive)
            target_uid = None
            for ouid in list(pole.occupants):
                if ouid != uid and db.get_display_name(ouid).lower() == target_name.lower():
                    target_uid = ouid
                    break
            if target_uid is not None:
                pole.fucked_uid  = target_uid
                pole.stage_sex   = 1
                # The spectator (target_uid) is the fucker — use their avatar data
                pole.fucker_data = _avatar_data(target_uid)
                esc_name = _escape(db.get_display_name(target_uid))
                grab_xml = (
                    f'<spectator_grabbed avatar_id="{target_uid}" '
                    f'fucker_data="{pole.fucker_data}" />'
                    f'<fuck_spectator avatar_id="{target_uid}" '
                    f'fucker_data="{pole.fucker_data}" '
                    f'spectator_name="{esc_name}" />'
                    f'<stage_sex value="1" fucker_data="{pole.fucker_data}" '
                    f'spectator_id="{target_uid}" spectator_name="{esc_name}" />'
                )
                # Also send act_selector_set with stage_sex=1 so the animation
                # actually starts on both the master and the spectator's client
                act_xml = (
                    f'<act_selector_set stage_sex="1" id="0" mouth="0" '
                    f'brows="0" mirror="0" fucker_data="{pole.fucker_data}" />'
                )
                pole.last_act_set = grab_xml + act_xml
                _pole_broadcast(grab_xml + act_xml, exclude_self=False)
                log.info("[POLE] start_stage_sex: master=%d target_uid=%d name=%s",
                         uid, target_uid, target_name)
            else:
                log.warning("[POLE] start_stage_sex_avatar_name: '%s' not found in pole %d",
                            target_name, pole.area_id)
            return

        # Client: <data act_selector_cum_act_id="N"/> → <act_selector_cum_act id="N"/>
        if (root.get("act_selector_cum_act") is not None
                or root.get("act_selector_cum_act_id") is not None):
            act_id = root.get("act_selector_cum_act_id") or root.get("act_selector_cum_act", "0")
            _pole_broadcast(f'<act_selector_cum_act id="{act_id}" />', exclude_self=True)
            return

        # Client: <data act_selector_rollover_id="N"/> → <act_selector_rollover id="N"/>
        if (root.get("act_selector_rollover") is not None
                or root.get("act_selector_rollover_id") is not None):
            act_id = root.get("act_selector_rollover_id") or root.get("act_selector_rollover", "0")
            _pole_broadcast(f'<act_selector_rollover id="{act_id}" />', exclude_self=True)
            return

        if root.get("act_selector_open_pressed") is not None:
            _pole_broadcast('<act_selector_open_pressed />', exclude_self=True)
            return

        # ── Stripping: <data strip_N="1" /> (1=removed, 0=wearing)
        # strip_1=bra, strip_2=panties, strip_3=stockings, strip_4=gloves
        _STRIP_ATTRS = ("strip_1", "strip_2", "strip_3", "strip_4")
        if any(root.get(a) is not None for a in _STRIP_ATTRS):
            for attr in _STRIP_ATTRS:
                val = root.get(attr)
                if val is not None:
                    try:
                        pole.strip_state[attr] = int(val)
                    except ValueError:
                        pass
            ss = pole.strip_state
            clothes_xml = (
                f'<clothes strip_1="{ss["strip_1"]}" strip_2="{ss["strip_2"]}" '
                f'strip_3="{ss["strip_3"]}" strip_4="{ss["strip_4"]}" />'
            )
            _pole_broadcast(clothes_xml, exclude_self=False)
            return

        # ── Position sync (master broadcasts mouse / pose data to viewers)
        # Any of these attributes carries dance-position data; we forward the
        # whole message so any future variants are also relayed.
        _POLE_SYNC_ATTRS = (
            "mouse_move_log", "mouse_move", "mouse_coords",
            "stage_pose", "dance_pose", "pose_id",
            "points", "spin_move", "cue_rotation",
        )
        if any(root.get(a) is not None for a in _POLE_SYNC_ATTRS):
            _pole_broadcast(msg, exclude_self=True)
            return

        if root.get("clothes") is not None:
            _pole_broadcast(msg, exclude_self=True)
            return

        if root.get("back_to_dance") is not None:
            pole.stage_sex    = 0
            pole.fucker_data  = ""
            pole.fucked_uid   = None
            reset_xml = '<act_selector_set stage_sex="0" id="0" mouth="0" brows="0" mirror="0" />'
            pole.last_act_set = reset_xml
            master_ad  = _avatar_data(pole.master_uid) if pole.master_uid else ""
            viewer_xml = "".join(
                f'<viewer name="{_escape(db.get_display_name(v))}" />'
                for v in pole.occupants if v != pole.master_uid
            )
            _pole_broadcast(
                reset_xml + f'<master avatar_data="{master_ad}" />' + viewer_xml,
                exclude_self=False
            )
            return

        # ── GRAB SPECTATOR: master picks a viewer and starts fucking them.
        # Several attribute names cover different SWF builds.
        _GRAB_ATTRS = ("grab_spectator", "fuck_spectator",
                       "select_spectator", "pick_spectator")
        grab_attr = next((a for a in _GRAB_ATTRS if root.get(a) is not None), None)
        if grab_attr is not None and uid == pole.master_uid:
            try:
                target_id = int(root.get(grab_attr, "0")) or int(root.get("avatar_id", "0"))
            except ValueError:
                target_id = 0
            if target_id and target_id in pole.occupants:
                pole.fucked_uid = target_id
                pole.stage_sex  = 1
                # The grabbed spectator (target_id) is the fucker
                pole.fucker_data = _avatar_data(target_id)
                target_name = _escape(db.get_display_name(target_id))
                # Tell every viewer who's been picked. Send a few common shapes
                # so whatever the SWF listens for fires.
                xml = (
                    f'<spectator_grabbed avatar_id="{target_id}" '
                    f'fucker_data="{pole.fucker_data}" />'
                    f'<fuck_spectator avatar_id="{target_id}" '
                    f'fucker_data="{pole.fucker_data}" '
                    f'spectator_name="{target_name}" />'
                    f'<stage_sex value="1" fucker_data="{pole.fucker_data}" '
                    f'spectator_id="{target_id}" />'
                )
                pole.last_act_set = xml
                _pole_broadcast(xml, exclude_self=False)
                log.info("[POLE] master=%d grabbed spectator=%d at pole=%d",
                         uid, target_id, pole.area_id)
            else:
                _xml_send(writer, '<spectator_grabbed error="not_in_pole" />')
            return

        if root.get("give_a_tip") is not None:
            tip = max(0, int(root.get("give_a_tip", 0)))
            if tip > 0 and pole.master_uid and pole.master_uid != uid:
                tipper_name = _escape(db.get_display_name(uid))
                master_w = pole.occupants.get(pole.master_uid)
                if master_w:
                    _xml_send(master_w,
                              f'<got_a_tip tipper_name="{tipper_name}" sum="{tip}" />')
                log.info("[POLE] tip %d from uid=%d to master=%d (free)", tip, uid, pole.master_uid)
            _xml_send(writer, '<give_a_tip success="1" />')
            return

    # ── BOOT GUESTS (area-socket echo)  <data boot_guests="1" />
    # The area_manager_screen also fires this on the AREA socket (no area_id)
    # as a local signal.  The actual kicking has already been done via the TOP
    # socket message; here we just silently acknowledge it.
    if root.get("boot_guests") == "1" and root.get("area_id") is None:
        return

    _log_unhandled("AREA", world_base, msg, uid)


# ──────────────────────────────────────────────────────────────────────────────
# GAME SOCKET handler  (port base+2)
# ──────────────────────────────────────────────────────────────────────────────
import random as _random

async def handle_game(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, world_base: int):
    addr = writer.get_extra_info("peername")
    log.debug("[GAME-%d] connection from %s", world_base, addr)
    uid: Optional[int] = None
    avatar_uid: Optional[int] = None
    game_id: Optional[int] = None
    in_pool_lobby = False

    async def send(xml: str):
        _xml_send(writer, xml)
        await writer.drain()

    def _pool_lobby_xml() -> str:
        lobby = POOL_LOBBY.get(world_base, {})
        parts = ["<lobby_list>"]
        for aid, info in lobby.items():
            parts.append(f'<avatar id="{aid}" name="{_escape(info["name"])}" />')
        parts.append("</lobby_list>")
        hosts = POOL_HOSTS.get(world_base, {})
        parts.append("<host_list>")
        for haid, hinfo in hosts.items():
            parts.append(
                f'<host avatar_id="{haid}" name="{_escape(hinfo["name"])}" '
                f'joined="{len(hinfo["joined"])}" capacity="{hinfo["capacity"]}" '
                f'p_0="{_escape(str(hinfo.get("p_0","1")))}" '
                f'p_1="{_escape(str(hinfo.get("p_1","Strip ON")))}" />'
            )
        parts.append("</host_list>")
        return "".join(parts)

    def _broadcast_pool(xml: str):
        lobby = POOL_LOBBY.get(world_base, {})
        for aid, info in list(lobby.items()):
            try:
                _xml_send(info["writer"], xml)
            except Exception:
                pass

    async for raw in _read_messages(reader):
        log.debug("[CLIENT->GAME-%d] %s", world_base, raw[:200])
        _log_client_msg("GAME", world_base, raw, avatar_uid)
        if "policy-file-request" in raw:
            writer.write(POLICY_XML + NULL)
            await writer.drain()
            continue

        # The client may concatenate multiple <data> elements — split and process each
        for msg in _split_messages(raw):
            try:
                root = ET.fromstring(msg)
            except ET.ParseError:
                continue

            # ── LOGIN  <data avatar_id="N" game_id="G" session_id="S" password="P" area_id="A"/>
            # Validate via session_id created by the TOP socket, then send a login
            # acknowledgment so the client unblocks its "connecting…" state.
            if root.get("avatar_id") and root.get("game_id"):
                avatar_uid = int(root.get("avatar_id"))
                uid        = db.get_avatar_user_id(avatar_uid) or avatar_uid
                game_id    = int(root.get("game_id"))
                sid        = root.get("session_id", "")
                if sid and sid not in SESSIONS:
                    log.warning("[GAME-%d] avatar=%d unknown session_id=%s",
                                world_base, avatar_uid, sid)
                log.info("[GAME-%d] avatar_id=%d game_id=%d", world_base, avatar_uid, game_id)
                # Send login acknowledgment — client waits for this before sending
                # game-specific requests.
                await send(f'<game_login ok="1" cash="{db.get_cash(avatar_uid)}"/>')
                continue

            if uid is None:
                continue   # not logged in yet

            # ────────── CASINO (game_id=4) ──────────────────────────────────
            if game_id == 4:
                if root.get("spin_bet") is not None:
                    # Generate 3 random slot positions (0-9) — always free, no cash exchanged
                    s = [_random.randint(0, 9) for _ in range(3)]
                    icon_ids = f'{"".join(str(x) for x in s)}x0'
                    log.info("[GAME-CASINO] avatar=%d slots=%s (free)", avatar_uid, icon_ids)
                    await send(f'<response icon_ids="{icon_ids}"/>')
                    continue
                # Log any other casino message so we can discover the protocol
                _log_unhandled("GAME-CASINO", world_base, msg, avatar_uid)
                continue

            # ────────── POOL GAME LOBBY (game_id=8) ─────────────────────────
            if game_id == 8:

                def _hosts_xml() -> str:
                    hosts = POOL_HOSTS.get(world_base, {})
                    parts = ["<host_list>"]
                    for haid, hinfo in hosts.items():
                        parts.append(
                            f'<host avatar_id="{haid}" name="{_escape(hinfo["name"])}" '
                            f'joined="{len(hinfo["joined"])}" capacity="{hinfo["capacity"]}" '
                            f'p_0="{_escape(str(hinfo.get("p_0","1")))}" '
                            f'p_1="{_escape(str(hinfo.get("p_1","Strip ON")))}" />'
                        )
                    parts.append("</host_list>")
                    return "".join(parts)

                def _joined_xml_for_host(host_id: int) -> str:
                    hosts = POOL_HOSTS.get(world_base, {})
                    joined = hosts.get(host_id, {}).get("joined", [host_id])
                    parts = ["<joined_list>"]
                    for jid in joined:
                        parts.append(
                            f'<avatar id="{jid}" name="{_escape(db.get_display_name(jid))}" />'
                        )
                    parts.append("</joined_list>")
                    return "".join(parts)

                def _broadcast_to(uids, xml):
                    lobby = POOL_LOBBY.get(world_base, {})
                    for u in uids:
                        info = lobby.get(u)
                        if info:
                            try:
                                _xml_send(info["writer"], xml)
                            except Exception:
                                pass

                # Cash display
                if root.get("cash_display"):
                    await send(f'<cash_display value="{db.get_cash(avatar_uid)}"/>')
                    continue

                # Enter lobby (+optionally close any existing host)
                if root.get("lobby_enter"):
                    if world_base not in POOL_LOBBY:
                        POOL_LOBBY[world_base] = {}
                    name = db.get_display_name(avatar_uid)
                    POOL_LOBBY[world_base][avatar_uid] = {"name": name, "writer": writer}
                    in_pool_lobby = True
                    log.info("[POOL-%d] avatar=%d entered lobby", world_base, avatar_uid)

                if root.get("close_host") and world_base in POOL_HOSTS:
                    POOL_HOSTS[world_base].pop(avatar_uid, None)

                if root.get("lobby_enter"):
                    # Send to the joiner first
                    await send(_pool_lobby_xml())
                    # Broadcast updated lobby_list to everyone else already there
                    others = [u for u in POOL_LOBBY.get(world_base, {}).keys()
                              if u != avatar_uid]
                    _broadcast_to(others, _pool_lobby_xml())
                    continue

                # Host a game
                if root.get("start_host"):
                    capacity = int(root.get("capacity", 2))
                    p0 = root.get("p_0", "1")
                    p1 = root.get("p_1", "Strip ON")
                    name = db.get_display_name(avatar_uid)
                    if world_base not in POOL_HOSTS:
                        POOL_HOSTS[world_base] = {}
                    POOL_HOSTS[world_base][avatar_uid] = {
                        "name": name, "capacity": capacity,
                        "p_0": p0, "p_1": p1, "joined": [avatar_uid],
                    }
                    await send('<start_host success="1"/>')
                    # Host gets joined_list + updated host_list
                    await send(_joined_xml_for_host(avatar_uid) + _hosts_xml())
                    # All other lobby members get the updated host_list
                    others = [u for u in POOL_LOBBY.get(world_base, {}).keys()
                              if u != avatar_uid]
                    _broadcast_to(others, _hosts_xml())
                    log.info("[POOL-%d] avatar=%d hosting capacity=%d",
                             world_base, avatar_uid, capacity)
                    continue

                # Join someone's hosted game
                if root.get("join_host"):
                    host_id = int(root.get("avatar_id", 0))
                    hosts = POOL_HOSTS.get(world_base, {})
                    if host_id not in hosts:
                        await send('<host_joining success="0"/>')
                        continue
                    if avatar_uid not in hosts[host_id]["joined"]:
                        hosts[host_id]["joined"].append(avatar_uid)
                    # 1) Joiner gets confirmation
                    await send('<host_joining success="1"/>')
                    # 2) Host gets the updated joined_list
                    joined_xml = _joined_xml_for_host(host_id)
                    if host_id != avatar_uid:
                        _broadcast_to([host_id], joined_xml)
                    # 3) Joiner gets the updated joined_list + host_list
                    await send(joined_xml + _hosts_xml())
                    # 4) Everyone else in the lobby gets the host_list (capacity bump)
                    others = [u for u in POOL_LOBBY.get(world_base, {}).keys()
                              if u not in (host_id, avatar_uid)]
                    _broadcast_to(others, _hosts_xml())
                    log.info("[POOL-%d] avatar=%d joined host=%d", world_base, avatar_uid, host_id)
                    continue

                # ── In-game messages: forward to opponents in the same hosted game
                #    (spin_move, cue_rotation, power_move, strike_pressed, sync_data)
                def _opponents_in_game() -> list:
                    """Return avatar_ids of all other players in the host group I'm in."""
                    hosts = POOL_HOSTS.get(world_base, {})
                    for haid, hinfo in hosts.items():
                        if avatar_uid in hinfo["joined"]:
                            return [u for u in hinfo["joined"] if u != avatar_uid]
                    return []

                if root.get("spin_move") is not None:
                    coords = root.get("spin_move", "0,0")
                    _broadcast_to(_opponents_in_game(),
                                  f'<spin_move mouse_coords="{coords}" />')
                    continue

                if root.get("cue_rotation") is not None:
                    coords = root.get("cue_rotation", "0,0")
                    _broadcast_to(_opponents_in_game(),
                                  f'<cue_rotation mouse_move="{coords}" />')
                    continue

                if root.get("power_move") is not None:
                    val = root.get("power_move", "0")
                    _broadcast_to(_opponents_in_game(),
                                  f'<power_move xmouse="{val}" />')
                    continue

                if root.get("strike_pressed") is not None:
                    cue_vec_x   = root.get("cue_vec_x",  "0")
                    cue_vec_y   = root.get("cue_vec_y",  "0")
                    power       = root.get("power",      "0")
                    spin_side   = root.get("spin_side",  "0")
                    spin_roll   = root.get("spin_roll",  "0")
                    cueball_x   = root.get("cueball_x",  "0")
                    cueball_y   = root.get("cueball_y",  "0")
                    # strike_offset is server-injected (random latency-style value)
                    strike_off  = _random.randint(100, 1500)
                    xml = (
                        f'<strike_pressed cue_vec_x="{cue_vec_x}" cue_vec_y="{cue_vec_y}" '
                        f'power="{power}" spin_side="{spin_side}" spin_roll="{spin_roll}" '
                        f'cueball_x="{cueball_x}" cueball_y="{cueball_y}" '
                        f'strike_offset="{strike_off}" />'
                    )
                    # Echo back to sender too (per protocol logs)
                    await send(xml)
                    _broadcast_to(_opponents_in_game(), xml)
                    continue

                if root.get("sync_data") is not None:
                    # Server validates/echoes — just confirm
                    await send('<sync_data result="1" />')
                    _broadcast_to(_opponents_in_game(), '<sync_data result="1" />')
                    continue

                # Generic score/start/stop passthrough
                if root.get("status") == "start":
                    await send('<start success="1"/>')
                    continue
                if root.get("status") == "stop":
                    continue
                continue

            # ────────── GENERIC GAME (other game_ids) ───────────────────────
            if root.get("status") == "start":
                await send('<start success="1" />')
                continue

            if root.get("scores") is not None:
                continue

            if root.get("status") == "stop":
                continue

    # Cleanup pool lobby on disconnect — also remove from any host's joined list,
    # then broadcast the updated lists to remaining lobby members.
    if game_id == 8 and avatar_uid is not None:
        if world_base in POOL_LOBBY:
            POOL_LOBBY[world_base].pop(avatar_uid, None)
        if world_base in POOL_HOSTS:
            # If we were a host, drop the host
            POOL_HOSTS[world_base].pop(avatar_uid, None)
            # If we were a joiner in someone else's host, drop ourselves
            for haid, hinfo in POOL_HOSTS[world_base].items():
                if avatar_uid in hinfo["joined"]:
                    hinfo["joined"].remove(avatar_uid)
        # Rebuild and broadcast updated lobby_list + host_list to remaining members
        remaining = list(POOL_LOBBY.get(world_base, {}).keys())
        if remaining:
            lobby = POOL_LOBBY.get(world_base, {})
            lparts = ["<lobby_list>"]
            for aid in remaining:
                lparts.append(
                    f'<avatar id="{aid}" name="{_escape(lobby[aid]["name"])}" />'
                )
            lparts.append("</lobby_list>")
            hparts = ["<host_list>"]
            for haid, hinfo in POOL_HOSTS.get(world_base, {}).items():
                hparts.append(
                    f'<host avatar_id="{haid}" name="{_escape(hinfo["name"])}" '
                    f'joined="{len(hinfo["joined"])}" capacity="{hinfo["capacity"]}" '
                    f'p_0="{_escape(str(hinfo.get("p_0","1")))}" '
                    f'p_1="{_escape(str(hinfo.get("p_1","Strip ON")))}" />'
                )
            hparts.append("</host_list>")
            update_xml = "".join(lparts) + "".join(hparts)
            for aid in remaining:
                try:
                    _xml_send(lobby[aid]["writer"], update_xml)
                except Exception:
                    pass
        log.info("[POOL-%d] avatar=%d left lobby", world_base, avatar_uid)
    writer.close()


# ──────────────────────────────────────────────────────────────────────────────
# CHAT SOCKET handler  (port base+3)
#
# Public chat for the area the player is currently in.  Avatar visibility,
# movement and bed/pole synchronisation all happen on the area socket — this
# socket only carries text chat + emoticons + join/leave notices.
#
# Protocol (chat_manager.swf, reverse-engineered from frame_1/frame_2):
#   CLIENT → SERVER (plain text, null-terminated):
#     login    : "<avatar_id>,<pass>,<area_id>,<session_id>,<R>/<G>/<B>[,l]"
#                (",l" suffix = private/lobby chat mode)
#     message  : "m<text>"
#     emoticon : "e<eid>"
#   SERVER → CLIENT (XML, null-terminated):
#     <avatar_list><avatar id name/>…</avatar_list>     (sent on join)
#     <avatar_enter name="…"/>                          (broadcast on join)
#     <avatar_exit  name="…"/>                          (broadcast on leave)
#     <message id name text color="R/G/B"/>             (chat broadcast)
#     <emoticon id eid/>                                (emoticon broadcast)
# ──────────────────────────────────────────────────────────────────────────────
async def handle_chat(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, world_base: int):
    addr = writer.get_extra_info("peername")
    log.debug("[CHAT-%d] connection from %s", world_base, addr)

    async for raw in _read_messages(reader):
        log.debug("[CLIENT->CHAT-%d] %s", world_base, raw[:300])
        _log_client_msg("CHAT", world_base, raw,
                        getattr(writer, "_mnf_uid", None))

        if "policy-file-request" in raw:
            writer.write(POLICY_XML + NULL)
            await writer.drain()
            continue

        await _handle_chat_message(raw, writer, world_base)

    # Cleanup: remove from chat room (only if we're still the owner) and
    # broadcast an avatar_exit notice to remaining players.
    uid     = getattr(writer, "_mnf_uid",  None)
    area_id = getattr(writer, "_mnf_area", None)
    if uid and area_id is not None and world_base in CHAT_ROOMS:
        room = CHAT_ROOMS[world_base].get(area_id, {})
        if room.get(uid) is writer:
            del room[uid]
            name = db.get_display_name(uid)
            xml  = f'<avatar_exit name="{_escape(name)}" />'
            for w in list(room.values()):
                try:
                    _xml_send(w, xml)
                except Exception:
                    pass
    log.info("[CHAT-%d] disconnected uid=%s area=%s", world_base, uid, area_id)
    writer.close()


async def _handle_chat_message(raw: str, writer: asyncio.StreamWriter, world_base: int):
    raw = raw.strip()
    if not raw:
        return

    uid = getattr(writer, "_mnf_uid", None)

    # ── LOGIN  (first message on the socket)
    if uid is None:
        parts = raw.split(",")
        if len(parts) < 5:
            log.warning("[CHAT-%d] malformed login: %s", world_base, raw[:100])
            return
        if parts[0] in ("undefined", ""):
            log.debug("[CHAT-%d] login ignored: avatar_id not yet set (%s)", world_base, raw[:60])
            return
        try:
            login_uid = int(parts[0])
            new_area  = int(parts[2]) if parts[2] not in ("undefined", "") else 0
        except ValueError:
            log.warning("[CHAT-%d] bad numeric in login: %s", world_base, raw[:100])
            return
        login_pwd = parts[1]
        sid       = parts[3]
        color     = parts[4]  # "R/G/B"
        # parts[5] (== "l") flags private lobby mode — currently unused server-side

        if not db.check_avatar_password(login_uid, login_pwd):
            log.warning("[CHAT-%d] auth failed for avatar_id=%d", world_base, login_uid)
            return

        # Detach from previous chat room if we had one (only if it's still us)
        # — defensive, login is normally the very first message.
        old_uid  = getattr(writer, "_mnf_uid",  None)
        old_area = getattr(writer, "_mnf_area", None)
        if old_uid and old_area is not None and world_base in CHAT_ROOMS:
            old_room = CHAT_ROOMS[world_base].get(old_area, {})
            if old_room.get(old_uid) is writer:
                del old_room[old_uid]

        writer._mnf_uid   = login_uid
        writer._mnf_sid   = sid
        writer._mnf_area  = new_area
        writer._mnf_color = color

        if world_base not in CHAT_ROOMS:
            CHAT_ROOMS[world_base] = {}
        room = CHAT_ROOMS[world_base].setdefault(new_area, {})

        name = db.get_display_name(login_uid)

        # Tell everyone already in the room that someone joined
        enter_xml = f'<avatar_enter name="{_escape(name)}" />'
        for w in list(room.values()):
            try:
                _xml_send(w, enter_xml)
            except Exception:
                pass

        # Now register us
        room[login_uid] = writer

        # Send the newcomer the full roster
        roster = ["<avatar_list>"]
        for aid in room:
            roster.append(
                f'<avatar id="{aid}" name="{_escape(db.get_display_name(aid))}" />'
            )
        roster.append("</avatar_list>")
        _xml_send(writer, "".join(roster))

        # Auto-show /help once per session (not repeated on area changes)
        if login_uid not in _WELCOMED_UIDS:
            _WELCOMED_UIDS.add(login_uid)
            try:
                _xml_send(writer,
                    f'<message id="0" name="System" '
                    f'text="{_escape("Welcome to MNF Club Private Server!")}" '
                    f'color="255/200/0" />')
                _xml_send(writer,
                    f'<message id="0" name="System" '
                    f'text="{_escape("Commands: /server list | /server connect <name> | /get_all_poses | /pm <name> <msg> | /rent_room <motel|plaza> <hours> | /invite_here <name>")}" '
                    f'color="255/200/0" />')
            except Exception:
                pass

        log.info("[CHAT-%d] uid=%d joined chat area=%d (%d in room)",
                 world_base, login_uid, new_area, len(room))
        return

    area_id = getattr(writer, "_mnf_area",  None)
    color   = getattr(writer, "_mnf_color", "176/176/176")
    room    = CHAT_ROOMS.get(world_base, {}).get(area_id, {})
    if not room:
        return

    # ── PUBLIC MESSAGE  "m<text>"
    if raw.startswith("m"):
        text = raw[1:]

        # ── Slash commands (handled server-side, never broadcast as chat)
        if text.startswith("/"):
            handled = await _handle_chat_command(uid, text, room, color, world_base)
            if handled:
                return
            # Unknown command → whisper error, do NOT broadcast
            cmd_word = text.strip().split()[0] if text.strip() else text
            my_w = room.get(uid)
            if my_w:
                try:
                    _xml_send(my_w,
                              f'<message id="0" name="System" '
                              f'text="{_escape(f"Unknown command: {cmd_word}. Type /help for a list.")}" '
                              f'color="255/200/0" />')
                except Exception:
                    pass
            return

        name = db.get_display_name(uid)
        xml = (
            f'<message id="{uid}" name="{_escape(name)}" '
            f'text="{_escape(text)}" color="{color}" />'
        )
        for w in list(room.values()):
            try:
                _xml_send(w, xml)
            except Exception:
                pass
        return

    # ── EMOTICON  "e<eid>"
    if raw.startswith("e"):
        try:
            eid = int(raw[1:])
        except ValueError:
            return
        xml = f'<emoticon id="{uid}" eid="{eid}" />'
        for w in list(room.values()):
            try:
                _xml_send(w, xml)
            except Exception:
                pass
        return

    log.debug("[CHAT-%d] unhandled raw: %s", world_base, raw[:200])


# ──────────────────────────────────────────────────────────────────────────────
# Chat slash-commands
# ──────────────────────────────────────────────────────────────────────────────
async def _handle_chat_command(uid: int, text: str, room: dict, color: str, world_base: int = 0) -> bool:
    """
    Returns True if the command was recognised (so the chat handler does NOT
    broadcast it as a regular message).

    Currently supported:
      /add_male, /add_female  — spawn a temporary fake avatar into the bed
                                scene the caller is currently in, but only if
                                the selected group_sex_id requires more avatars
                                than are present.
      /help                   — list available commands.
    """
    parts = text.strip().split()
    cmd   = parts[0].lower() if parts else ""
    args  = parts[1:]

    def _whisper(msg: str):
        """Send a system message to just the caller."""
        my_w = room.get(uid)
        if not my_w:
            return
        try:
            _xml_send(my_w,
                      f'<message id="0" name="System" '
                      f'text="{_escape(msg)}" color="255/200/0" />')
        except Exception:
            pass

    if cmd in ("/help", "/?", "/commands"):
        _whisper(
            "Commands: "
            "/server list | /server connect <name> | "
            "/sexbot add <male|female|futa|bulk|octo|doublepenis> [small|medium|big] | "
            "/sexbot remove <male|female|futa|all> | "
            "/sexbot list | "
            "/sexbot act <N> | /sexbot act list | /sexbot cum [pussy|ass|mouth|out|<id>] | "
            "/sexbot <id|all> pose <N> | "
            "/get_all_poses | "
            "/pm <name> <msg> | "
            "/rent_room <motel|plaza> <hours> | /invite_here <name>"
        )
        return True

    # ── /server list | /server connect <name>
    if cmd == "/server":
        subcmd = args[0].lower() if args else "list"

        if subcmd == "list":
            lines = []
            for w in WORLDS:
                cnt = sum(1 for s in SESSIONS.values() if s.world_base == w["base"])
                lines.append(f"{w['name']} — {cnt} player{'s' if cnt != 1 else ''}")
            _whisper("Servers: " + " | ".join(lines))
            return True

        if subcmd == "connect" and args[1:]:
            target_name = " ".join(args[1:]).strip()
            target_world = next(
                (w for w in WORLDS if w["name"].lower() == target_name.lower()), None
            )
            if not target_world:
                # Partial / case-insensitive substring match as fallback
                target_world = next(
                    (w for w in WORLDS if target_name.lower() in w["name"].lower()), None
                )
            if not target_world:
                _whisper(f"Unknown server '{target_name}'. Use /server list.")
                return True
            if target_world["base"] == world_base:
                _whisper(f"You are already on {target_world['name']}.")
                return True
            _whisper(f"Connecting to {target_world['name']}…")
            my_top_w = TOP_WRITERS.get(uid)
            if my_top_w:
                try:
                    _xml_send(my_top_w,
                        f'<switch_server name="{_escape(target_world["name"])}"'
                        f' port="{target_world["base"]}"/>')
                except Exception:
                    pass
            log.info("[CHAT] uid=%d /server connect → %s (port %d)",
                     uid, target_world["name"], target_world["base"])
            return True

        _whisper("Usage: /server list  |  /server connect <server name>")
        return True

    # ── /pm <target_name> <message>
    if cmd == "/pm":
        if len(args) < 2:
            _whisper("Usage: /pm <target_avatar_name> <message>")
            return True
        target_name = args[0]
        body        = " ".join(args[1:])
        target = db.get_avatar_by_display_name(target_name)
        if not target:
            _whisper(f"No avatar named '{target_name}'.")
            return True
        target_aid = target["id"]   # avatar_id from display-name lookup
        msg_rec = db.add_message(uid, target_aid, body, "")
        from_name = db.get_display_name(uid)
        pm_xml = (
            f'<private_msg id="{msg_rec["id"]}" id_from="{uid}" id_to="{target_aid}" '
            f'name_from="{_escape(from_name)}" name_to="{_escape(target_name)}" '
            f'date_time="{_escape(msg_rec["date"])}" read="0" type="" '
            f'text="{_escape(body)}" />'
        )
        # Echo to the sender's TOP socket so it appears in their PM history
        if uid in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[uid], pm_xml)
            except Exception:
                pass
        if target_aid in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[target_aid], pm_xml)
                _xml_send(TOP_WRITERS[target_aid],
                          f'<unread_msgs_data avatar_id="{uid}" msgs_num="1" />')
            except Exception:
                pass
        _whisper(f"PM sent to {target_name}.")
        return True

    # ── /get_all_poses
    # Grants every pose from every pose list (female, male, futa, bulk) to the
    # caller's avatar, then pushes a refreshed sex_poses_respond so the temple
    # and bed act-selector immediately see the full unlock.
    if cmd == "/get_all_poses":
        all_pose_ids: set[int] = set()
        for group in ("female_poses", "male_poses", "futa_poses", "bulk_poses"):
            for entry in PRICE_LISTS.get(group, []):
                all_pose_ids.add(entry["id"])
        already_owned = set(db.get_sex_poses(uid))
        to_grant = all_pose_ids - already_owned
        for pose_id in to_grant:
            db.add_sex_pose(uid, pose_id)
        # Push updated pose list to the player's TOP socket so the SWF picks it up
        poses_xml = _build_sex_poses_respond(uid)
        top_w = TOP_WRITERS.get(uid)
        if top_w:
            try:
                _xml_send(top_w, poses_xml)
            except Exception:
                pass
        log.info("[CHAT] uid=%d /get_all_poses granted %d pose(s)", uid, len(to_grant))
        _whisper(f"All poses unlocked! ({len(to_grant)} new, {len(already_owned)} already owned)")
        return True

    # ── /rent_room <motel|plaza> <hours>
    if cmd == "/rent_room":
        if len(args) < 2:
            _whisper("Usage: /rent_room <motel|plaza> <hours>")
            return True
        kind_arg = args[0].lower()
        try:
            hours = int(args[1])
        except ValueError:
            _whisper("Hours must be a positive integer.")
            return True
        if hours <= 0 or hours > 24:
            _whisper("Hours must be between 1 and 24.")
            return True
        if kind_arg not in ("motel", "plaza"):
            _whisper("First arg must be 'motel' or 'plaza'.")
            return True
        is_motel = (kind_arg == "motel")
        kind   = "wild_west_motel" if is_motel else "hotel_plaza"
        item_id = 0 if is_motel else 4
        # Find a free room slot — motel has 50, plaza has 60
        max_slots = 50 if is_motel else 60
        now_ms = _now_ms()
        used = {info.get("room_id") for info in RENTED_ROOMS.values()
                if info.get("kind") == kind and info.get("expires_at", 0) > now_ms}
        free = next((i for i in range(max_slots) if i not in used), None)
        if free is None:
            _whisper(f"No free {kind_arg} rooms available right now.")
            return True
        # Build an area_id similar to the in-game rentals. Uses swf prefix * 100M.
        # motel swf=18 → area = 1800000000 + room_idx*1000; plaza swf=22 → 2200000000.
        swf_prefix   = 18 if is_motel else 22
        room_area_id = swf_prefix * 100_000_000 + free * 1000
        expires_ms   = now_ms + hours * 3_600_000
        wb = next((s.world_base for s in SESSIONS.values() if s.avatar_id == uid),
                  None)
        svr_name = _world_name(wb) if wb else ""
        RENTED_ROOMS[uid] = {
            "area_id":    room_area_id,
            "swf_id":     swf_prefix,
            "expires_at": expires_ms,
            "kind":       kind,
            "room_id":    free,
        }
        try:
            db.grant_item(uid, item_id=item_id,
                          unlock_area_id=room_area_id,
                          exp_time=expires_ms,
                          server_name=svr_name)
        except Exception as e:
            log.warning("[CHAT] /rent_room grant_item failed: %s", e)
        # Refresh items list on the caller's TOP socket
        if uid in TOP_WRITERS:
            try:
                _xml_send(TOP_WRITERS[uid], _build_items_list(uid, wb))
            except Exception:
                pass
        log.info("[CHAT] uid=%d rented %s room=%d hours=%d cost=$%d",
                 uid, kind, free, hours, cost)
        _whisper(f"Rented {kind_arg} room #{free} for {hours}h (-${cost:,}).")
        return True

    # ── /act and /cum are now sub-commands of /sexbot (kept as aliases) ──
    if cmd in ("/act", "/cum"):
        _whisper(f"'{cmd}' moved into /sexbot — use /sexbot act <N> or /sexbot cum [pussy|ass|mouth|out|<id>]")
        return True

    # ── /invite_here <player_name>
    # Send a visit invite to the named player pointing them at your current area.
    if cmd == "/invite_here":
        if not args:
            _whisper("Usage: /invite_here <player_name>")
            return True
        target_name = " ".join(args)
        target = db.get_avatar_by_display_name(target_name)
        if not target:
            _whisper(f"No avatar named '{target_name}'.")
            return True
        target_aid = target["id"]
        if target_aid == uid:
            _whisper("You cannot invite yourself.")
            return True
        if target_aid not in TOP_WRITERS:
            _whisper(f"{target_name} is not online.")
            return True
        # Find the caller's current area from the AREAS dict (set by the AREA
        # socket, not the TOP socket, so SESSIONS.area_id is never reliable).
        area_id = None
        for _aid, _occs in AREAS.get(world_base, {}).items():
            if uid in _occs:
                area_id = _aid
                break
        if not area_id:
            _whisper("Could not determine your current location.")
            return True
        # Derive a friendly name from the session if available.
        my_sess  = next((s for s in SESSIONS.values() if s.avatar_id == uid), None)
        area_info = (my_sess.area_info if my_sess and my_sess.area_info else "") or "Room"
        # swf_id:
        #  • Private venues / rented rooms: area_id = base*1e8 + owner_uid
        #    → swf_id = base  (64=apt, 66=house, 68=yacht, 75=jet, 77=farm)
        #  • Map / lobby areas: area_id is a small plain integer → swf_id = area_id
        swf_id = area_id // 100_000_000 if area_id >= 100_000_000 else area_id
        is_fr    = "1" if _is_friend(uid, target_aid) else "0"
        my_ad    = _avatar_data(uid)
        xml = (
            f'<invite type="visit" invitor_data="{my_ad}" '
            f'area_name="{_escape(area_info)}" area_id="{area_id}" '
            f'swf_id="{swf_id}" type_id="0" '
            f'is_invitor_friend="{is_fr}" />'
        )
        try:
            _xml_send(TOP_WRITERS[target_aid], xml)
        except Exception:
            pass
        _whisper(f"Invite sent to {target_name}.")
        log.info("[CHAT] uid=%d sent /invite_here to %d (%s) area=%d",
                 uid, target_aid, target_name, area_id)
        return True

    # ── /sexbot — manage temporary NPC bots in the current bed scene
    if cmd == "/sexbot":
        subcmd  = args[0].lower() if args else ""
        subargs = args[1:]

        # Allow "/sexbot <index> act/cum ..." to target a specific bot by 1-based
        # index in the ordered list of fake occupants.
        # e.g. "/sexbot 1 act 3"  "/sexbot 2 cum pussy"
        _bot_index: Optional[int] = None
        if subcmd.isdigit():
            _bot_index = int(subcmd) - 1  # convert to 0-based
            subcmd  = subargs[0].lower() if subargs else ""
            subargs = subargs[1:]

        _VALID_SUBTYPES = ("male", "female", "futa", "bulk", "octo", "doublepenis")

        # /sexbot act <N> | /sexbot act list
        if subcmd == "act":
            act_arg = subargs[0] if subargs else ""
            bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
            if not bed:
                _whisper("You are not in a bed scene.")
                return True
            if act_arg.lower() == "list":
                # Show act_selector IDs (small integers, pose-specific) seen from
                # the client since this scene started — NOT sex pose IDs.
                if bed.seen_act_ids:
                    ids_str = ", ".join(str(i) for i in sorted(bed.seen_act_ids))
                    _whisper(f"Act IDs used so far: {ids_str}")
                else:
                    _whisper("No act IDs recorded yet — use the pose controls "
                             "in-game first to let the server learn the available IDs.")
                return True
            try:
                act_n = int(act_arg)
            except (ValueError, TypeError):
                _whisper("Usage: /sexbot act <N>  or  /sexbot act list")
                return True
            # Determine which act_selector name the fake avatar was assigned.
            # The start message encodes "uid:act_selector" or "uid:act_selector2"
            # in master_ids; bed.master_map stores uid -> name.
            # We send the command targeting the fake's name so the SWF changes
            # the fake's animation, not the real player's.
            # If _bot_index is set, target that specific bot (1-based → 0-based).
            fake_entries = [
                (occ_uid, bed.master_map[occ_uid])
                for occ_uid in bed.occupants
                if occ_uid in FAKE_AVATARS and occ_uid in bed.master_map
            ]
            if _bot_index is not None and 0 <= _bot_index < len(fake_entries):
                fake_name = fake_entries[_bot_index][1]
            elif fake_entries:
                fake_name = fake_entries[0][1]
            else:
                fake_name = "act_selector"  # fallback
            xml = f'<act_selector_set id="{act_n}" name="{fake_name}" />'
            all_writers = (
                list(bed.occupants.items()) + list(bed.spectators.items())
            )
            for _, (_, _, w) in all_writers:
                if not isinstance(w, _FakeWriter):
                    try:
                        _xml_send(w, xml)
                    except Exception:
                        pass
            _whisper(f"Act {act_n} set (selector: {fake_name}).")
            return True

        # /sexbot cum [pussy|ass|mouth|out|<id>]
        # Fills the synch bar then triggers cum for EVERY act_selector in the
        # scene — primary selector uses the chosen arg, secondary selectors
        # always use their own primary (first) cum ID.
        #
        #   (no arg)  → primary: last_cum_act_id tracked from client, else [0]
        #   pussy     → primary: index 0 (Cum In Pussy / primary cum)
        #   ass       → primary: index 1 (Cum In Ass), fall back to [0]
        #   mouth     → primary: index 2 (Cum In Mouth), fall back to [-1]
        #   out       → primary: last index (Cum Out)
        #   <int>     → primary: that ID directly; secondaries use table[0]
        if subcmd == "cum":
            bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
            if not bed:
                _whisper("You are not in a bed scene.")
                return True

            arg = subargs[0].lower() if subargs else ""

            # Identify the primary (real player's) act_selector name
            primary_name = "act_selector"
            for m_uid, sel_name in bed.master_map.items():
                if m_uid not in FAKE_AVATARS and m_uid in bed.occupants:
                    primary_name = sel_name
                    break

            def _pick(ids: List[int], named: str) -> Optional[int]:
                """Pick a cum index from ids based on the named arg."""
                if not ids:
                    return None
                if named in ("", "pussy"):
                    return ids[0]
                if named == "ass":
                    return ids[1] if len(ids) > 1 else ids[0]
                if named == "mouth":
                    return ids[2] if len(ids) > 2 else ids[-1]
                if named == "out":
                    return ids[-1]
                return ids[0]

            # Build (selector_name, cum_id) pairs — only for FAKE masters.
            # Real masters control their own act_selector; the command should
            # only trigger bots, not override the real player's animation.
            cum_sends: List[Tuple[str, int]] = []

            fake_selectors: List[Tuple[str, str]] = [
                (m_uid, sel_name)
                for m_uid, sel_name in bed.master_map.items()
                if m_uid in FAKE_AVATARS
            ]
            # If a specific bot index was requested, narrow to just that one
            if _bot_index is not None and 0 <= _bot_index < len(fake_selectors):
                fake_selectors = [fake_selectors[_bot_index]]
            # Fallback: if no fakes in master_map, use the primary selector
            # (solo-bot scene where fakes aren't tracked yet)
            if not fake_selectors and bed.master_map:
                fake_selectors = [(None, primary_name)]

            explicit_id: Optional[int] = None
            if arg and arg not in ("pussy", "ass", "mouth", "out"):
                try:
                    explicit_id = int(arg)
                except ValueError:
                    _whisper(
                        f"Unknown arg '{arg}'. "
                        "Usage: /sexbot cum [pussy|ass|mouth|out|<id>]"
                    )
                    return True

            for _fake_uid, sel_name in fake_selectors:
                ids_for_sel = _bed_pose_cum_ids(bed, sel_name)
                if explicit_id is not None:
                    c_id: Optional[int] = explicit_id
                elif arg == "" and bed.last_cum_act_id is not None:
                    c_id = bed.last_cum_act_id
                else:
                    c_id = _pick(ids_for_sel, arg)
                if c_id is not None:
                    cum_sends.append((sel_name, c_id))

            if not cum_sends:
                if not fake_selectors:
                    _whisper("No sexbots are masters in this scene — nothing to cum.")
                else:
                    # Show IDs from the first fake's selector as a hint
                    hint_sel = fake_selectors[0][1]
                    hint_ids = _bed_pose_cum_ids(bed, hint_sel)
                    if hint_ids:
                        ids_str = ", ".join(str(i) for i in hint_ids)
                        _whisper(
                            f"Cum IDs for {hint_sel}: {ids_str}  — "
                            "use /sexbot cum [pussy|ass|mouth|out|<id>]"
                        )
                    else:
                        _whisper("Unknown cum ID for this pose — use /sexbot cum <id>.")
                return True

            # Fill both bars so the cum animation is allowed, then fire each selector
            bar_xml = '<synch_bar values="1,1" />'
            cum_xmls = [
                f'<act_selector_cum_act id="{cid}" name="{sname}" />'
                for sname, cid in cum_sends
            ]
            all_writers = list(bed.occupants.items()) + list(bed.spectators.items())
            for _, (_, _, w) in all_writers:
                if not isinstance(w, _FakeWriter):
                    try:
                        _xml_send(w, bar_xml)
                        for cx in cum_xmls:
                            _xml_send(w, cx)
                    except Exception:
                        pass
            info = ", ".join(f"{sn}={cid}" for sn, cid in cum_sends)
            _whisper(f"Cum triggered ({info}).")
            return True

        # /sexbot list
        if subcmd == "list":
            bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
            if not bed:
                _whisper("You are not in a bed scene.")
                return True
            fakes = [(fid, FAKE_AVATARS[fid]) for fid in bed.occupants if fid in FAKE_AVATARS]
            if not fakes:
                _whisper("No sexbots in this scene.")
            else:
                for idx, (fid, fad) in enumerate(fakes, start=1):
                    p = fad.split(",")
                    fname = p[1] if len(p) > 1 else "?"
                    _whisper(f"  [{idx}] {fname} (uid #{fid})")
            return True

        # /sexbot add <subtype> [small|medium|big]
        if subcmd == "add":
            subtype = subargs[0].lower() if subargs else ""
            if subtype not in _VALID_SUBTYPES:
                _whisper(f"Usage: /sexbot add <{'|'.join(_VALID_SUBTYPES)}> [small|medium|big]")
                return True
            # Optional breast size for female/futa
            _SIZE_OPTS = ("small", "medium", "big")
            breast_size = ""
            if len(subargs) > 1 and subargs[1].lower() in _SIZE_OPTS:
                breast_size = subargs[1].lower()
                if subtype not in ("female", "futa"):
                    _whisper("Breast size option only applies to female/futa bots.")
                    breast_size = ""
            bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
            if not bed:
                _whisper("You are not in a bed scene.")
                return True
            needed = {0: 2, 1: 3, 2: 4}.get(bed.group_sex_id, 2)
            if len(bed.occupants) >= needed:
                _whisper(f"Bed full ({needed} slots for this pose).")
                return True
            fake_id = _spawn_fake_avatar(subtype, breast_size=breast_size)
            bed.occupants[fake_id] = ("fake_session", "176/176/176", _FakeWriter())
            _rebroadcast_bed_avatars(bed, uid)
            fname = FAKE_AVATARS[fake_id].split(",")[1]
            size_label = f" ({breast_size} breasts)" if breast_size else ""
            log.info("[SEXBOT] uid=%d spawned %s%s bot=%d bed=%d",
                     uid, subtype, size_label, fake_id, bed.area_id)
            _whisper(f"Spawned {subtype}{size_label} bot: {fname} (#{fake_id}).")
            return True

        # /sexbot remove <subtype|all>
        if subcmd == "remove":
            target = subargs[0].lower() if subargs else "all"
            bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
            if not bed:
                _whisper("You are not in a bed scene.")
                return True
            removed = 0
            for fid in list(bed.occupants.keys()):
                if fid not in FAKE_AVATARS:
                    continue
                fad = FAKE_AVATARS.get(fid, "")
                fp  = fad.split(",")
                try:
                    g = int(fp[2])
                except (IndexError, ValueError):
                    g = 0
                match = (
                    target == "all"
                    or (target in ("female", "futa") and g == 2)
                    or (target in ("male", "bulk", "octo", "doublepenis") and g == 1)
                )
                if match:
                    bed.occupants.pop(fid, None)
                    FAKE_AVATARS.pop(fid, None)
                    removed += 1
                    if target != "all":
                        break   # remove one at a time unless "all"
            if removed:
                _rebroadcast_bed_avatars(bed, uid)
                log.info("[SEXBOT] uid=%d removed %d bot(s) from bed=%d", uid, removed, bed.area_id)
                _whisper(f"Removed {removed} bot(s).")
            else:
                _whisper("No matching bots found.")
            return True

        # /sexbot <id|all> <pose N | cum>
        try:
            bot_id = int(subcmd) if subcmd != "all" else None
            is_all = (subcmd == "all")
        except ValueError:
            _whisper("Unknown /sexbot subcommand. Try /help.")
            return True

        if not subargs:
            _whisper("Usage: /sexbot <id|all> pose <N> | /sexbot <id|all> cum")
            return True

        action = subargs[0].lower()
        bed = next((b for b in BEDROOMS.values() if uid in b.occupants), None)
        if not bed:
            _whisper("You are not in a bed scene.")
            return True

        target_bots = []
        if is_all:
            target_bots = [fid for fid in bed.occupants if fid in FAKE_AVATARS]
        elif bot_id and bot_id in FAKE_AVATARS and bot_id in bed.occupants:
            target_bots = [bot_id]
        if not target_bots:
            _whisper("No matching sexbot found.")
            return True

        if action == "cum":
            try:
                cum_id = int(subargs[1]) if len(subargs) > 1 else 4
            except ValueError:
                cum_id = 4
            if cum_id == 0:
                cum_id = 4
            bar_xml = '<synch_bar values="1,1" />'
            cum_xml = f'<act_selector_cum_act id="{cum_id}" name="" />'
            all_writers = (
                list(bed.occupants.items()) + list(bed.spectators.items())
            )
            for _, (_, _, w) in all_writers:
                if not isinstance(w, _FakeWriter):
                    try:
                        _xml_send(w, bar_xml)
                        _xml_send(w, cum_xml)
                    except Exception:
                        pass
            _whisper(f"Cum triggered (id={cum_id}).")
            return True

        if action == "pose":
            try:
                pose_n = int(subargs[1]) if len(subargs) > 1 else 0
            except ValueError:
                _whisper("Usage: /sexbot <id|all> pose <N>")
                return True
            xml = f'<act_selector_set id="{pose_n}" />'
            for _, (_, _, w) in list(bed.occupants.items()):
                if not isinstance(w, _FakeWriter):
                    try:
                        _xml_send(w, xml)
                    except Exception:
                        pass
            _whisper(f"Pose {pose_n} set.")
            return True

        _whisper("Unknown /sexbot action. Use: pose <N> | cum")
        return True

    return False


# ──────────────────────────────────────────────────────────────────────────────
# Background tasks
# ──────────────────────────────────────────────────────────────────────────────
async def _rental_expiry_task():
    """
    Periodically checks RENTED_ROOMS for expired rentals and:
      - Sends <clean_area> to the room owner's top socket
      - Removes the entry so the client stops showing the item in inventory
    Also prunes DB items that have expired.
    """
    while True:
        await asyncio.sleep(30)  # check every 30 seconds
        now = _now_ms()
        expired = [uid for uid, r in list(RENTED_ROOMS.items()) if r["expires_at"] <= now]
        for owner_uid in expired:
            room = RENTED_ROOMS.pop(owner_uid, None)
            if not room:
                continue
            area_id = room["area_id"]
            log.info("[EXPIRY] room owner=%d area=%d expired", owner_uid, area_id)
            # Boot everyone in the room, including the owner.
            # boot_guests navigates the client away; clean_area additionally
            # removes the room from the owner's inventory display.
            for wb, areas in AREAS.items():
                occupants = areas.get(area_id, {})
                for occ_id, (pts, w) in list(occupants.items()):
                    try:
                        _xml_send(w, f'<boot_guests area_id="{area_id}"/>')
                    except Exception:
                        pass
                    if occ_id in TOP_WRITERS:
                        try:
                            _xml_send(TOP_WRITERS[occ_id],
                                      f'<boot_guests area_id="{area_id}"/>')
                        except Exception:
                            pass
            # Also send clean_area to owner so the room is removed from inventory
            if owner_uid in TOP_WRITERS:
                try:
                    _xml_send(TOP_WRITERS[owner_uid],
                              f'<clean_area area_id="{area_id}"/>')
                except Exception:
                    pass

        # Also clean expired items for all online avatars (per-avatar inventory)
        for avatar_uid, w in list(TOP_WRITERS.items()):
            removed = db.remove_expired_items(avatar_uid, now)
            if removed:
                log.info("[EXPIRY] removed %d expired items for avatar=%d",
                         len(removed), avatar_uid)
                wb = next((s.world_base for s in SESSIONS.values()
                           if s.avatar_id == avatar_uid), None)
                try:
                    _xml_send(w, _build_items_list(avatar_uid, wb))
                except Exception:
                    pass


# ──────────────────────────────────────────────────────────────────────────────
# Server bootstrap
# ──────────────────────────────────────────────────────────────────────────────
async def start_server():
    global _LOOP
    _LOOP = asyncio.get_running_loop()

    servers = []

    s = await asyncio.start_server(handle_policy, HOST, POLICY_PORT)
    servers.append(s)
    log.info("[INIT] Policy server on port %d", POLICY_PORT)

    for world in WORLDS:
        base = world["base"]
        name = world["name"]

        s = await asyncio.start_server(lambda r, w, b=base: handle_top(r, w, b),  HOST, base)
        servers.append(s)
        s = await asyncio.start_server(lambda r, w, b=base: handle_area(r, w, b), HOST, base + 1)
        servers.append(s)
        s = await asyncio.start_server(lambda r, w, b=base: handle_game(r, w, b), HOST, base + 2)
        servers.append(s)
        s = await asyncio.start_server(lambda r, w, b=base: handle_chat(r, w, b), HOST, base + 3)
        servers.append(s)

        log.info("[INIT] World '%s' — ports %d-%d", name, base, base + 3)

    log.info("[INIT] All servers ready")
    async with asyncio.TaskGroup() as tg:
        tg.create_task(_rental_expiry_task())
        for srv in servers:
            tg.create_task(srv.serve_forever())


if __name__ == "__main__":
    db.init_db()
    try:
        asyncio.run(start_server())
    except KeyboardInterrupt:
        log.info("[SHUTDOWN] Server stopped by user")
