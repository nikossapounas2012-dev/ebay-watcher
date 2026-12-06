"""
eBay UK card price watcher (official eBay Browse API, no browser needed)
- Reads card names from ebay_cards.txt (one per line, # for comments, [Section] headers)
  and Magic: The Gathering booster boxes from mtg_boxes.txt (Telegram numbers B1, B2...)
  and Sorcery: Contested Realm Unique cards from sorcery_uniques.txt (Telegram numbers S1, S2...)
  and Frank Frazetta artwork in MTG and Sorcery from frazetta.txt (Telegram numbers F1, F2...)
  and One Piece cards and boxes from op_cards.txt / op_boxes.txt (P1, G1, PB1...)
  and Riftbound overnumbered cards from riftbound_cards.txt (Telegram numbers R1, R2...)
- Searches eBay UK for Buy It Now Yu-Gi-Oh! singles located in the United Kingdom
- Only counts listings whose title contains the exact card name
- Records the cheapest total price (item + postage), keeps a history of every change,
  and sends a numbered summary to Telegram. Reply to the bot with a number to get that card's link.

Setup:
    1. Create a free account at https://developer.ebay.com
    2. Create a *Production* keyset and copy the App ID (Client ID) and Cert ID (Client Secret)
    3. Set them as environment variables:
         export EBAY_CLIENT_ID="your-app-id"
         export EBAY_CLIENT_SECRET="your-cert-id"

Telegram (set as environment variables):
    TELEGRAM_TOKEN, TELEGRAM_CHAT_ID
    - a message is sent only for alerts: under your target price ("| £90" on a line), 20%+ under
      market, or a new lowest ever (set ALERTS_ONLY = False for every price change)
    - reply 'deals' for everything at/under target or under market right now
    - reply with a number (e.g. "12" or "3 7 15") to get the eBay link(s)

Run:
    python ebay_watch.py              # loop forever
    python ebay_watch.py --once       # single pass (also answers replies first)
    python ebay_watch.py --replies    # only answer Telegram replies, no eBay check
"""

import argparse
import base64
import unicodedata
import csv
import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

# ---------------- settings ----------------
BASE_DIR = Path(__file__).resolve().parent   # files live next to this script, wherever it is run from
CARDS_FILE = BASE_DIR / "ebay_cards.txt"
BOXES_FILE = BASE_DIR / "mtg_boxes.txt"
SORCERY_FILE = BASE_DIR / "sorcery_uniques.txt"
FRAZETTA_FILE = BASE_DIR / "frazetta.txt"
OP_CARDS_FILE = BASE_DIR / "op_cards.txt"
OP_BOXES_FILE = BASE_DIR / "op_boxes.txt"
RB_CARDS_FILE = BASE_DIR / "riftbound_cards.txt"
COLLECTION_FILE = BASE_DIR / "collection.txt"
# saved prices + history go in DATA_DIR (GitHub Actions points this at the "data" branch folder)
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR))
STATE_FILE = DATA_DIR / "ebay_prices.json"
HISTORY_FILE = DATA_DIR / "ebay_history.csv"

MARKETPLACE = "EBAY_GB"
ITEM_COUNTRY = "GB"              # only listings located in the UK
CATEGORY_ID = "183454"           # eBay "CCG Individual Cards" (Yu-Gi-Oh! singles live here)
BUY_IT_NOW_ONLY = True           # skip auctions (their current bid is not a real price)
RESULTS_PER_SEARCH = 200         # max allowed; many cheap results are other cards with similar names

# listings whose title contains any of these words are ignored (whole words only)
EXCLUDE_WORDS = {"japanese", "korean", "chinese", "asian", "ocg", "proxy", "orica", "custom",
                 "replica", "fake", "psa", "bgs", "cgc", "graded", "empty", "bundle", "lot", "x3", "3x",
                 "sleeve", "sleeves", "playmat", "binder", "digital", "code", "poster"}

# ---- MTG booster boxes (mtg_boxes.txt) ----
# only sealed boxes: eBay condition "New", and titles with these words are skipped
BOX_EXCLUDE_WORDS = {
    "case", "cases", "opened", "unsealed", "resealed", "used", "omega", "jumpstart", "prerelease",
    "draft", "commander", "deck", "decks", "starter", "sample", "topper", "x2", "2x", "x4", "4x",
    "damage", "damaged", "dented", "crushed", "torn",
    # English only
    "german", "deutsch", "french", "francais", "italian", "italiano", "spanish", "espanol",
    "portuguese", "russian", "japanese", "japan", "jp", "jpn", "chinese", "korean",
}
BOX_EXCLUDE_PHRASES = ["no packs", "set booster", "collector booster pack", "play booster pack"]
BOX_TYPE_WORDS = {"play": {"play"}, "collector": {"collector", "collectors"}}
# a "box" cheaper than this is a single pack or a scam - also passed to eBay as a price filter
BOX_MIN_PRICE = {"play": 50, "collector": 120}

# ---- Sorcery: Contested Realm Uniques (sorcery_uniques.txt) ----
# Sorcery has few UK listings, so instead of one search per card, these broad searches are read
# page by page (~20 eBay calls per check) and every listing is matched to the card lines.
SORCERY_QUERIES = ["sorcery contested realm", "sorcery tcg", "sorcery gothic", "sorcery arthurian",
                   "sorcery dragonlord"]
SORCERY_MAX_RESULTS = 3000           # per query (15 pages of 200)
SORCERY_SET_WORDS = {"Alpha": {"alpha"}, "Beta": {"beta"}, "Arthurian Legends": {"arthurian"},
                     "Gothic": {"gothic"}, "Dragonlord": {"dragonlord"}}
SORCERY_EXCLUDE_WORDS = {"playset", "x2", "2x", "x3", "3x", "x4", "4x", "deck", "decks", "precon",
                         "booster", "box", "pack", "packs", "bulk", "collection", "joblot",
                         "book", "paperback", "hardcover", "novel", "grimoire"}
# a Sorcery card title says one of these (books and games also use the word "sorcery")
SORCERY_GAME_WORDS = {"contested", "realm", "tcg", "gothic", "arthurian", "dragonlord"}
SORCERY_CARDS_URL = "https://api.sorcerytcg.com/api/cards"
SORCERY_NAMES_FILE = DATA_DIR / "sorcery_names.json"   # every card name, to skip longer names

# ---- Frank Frazetta artwork (frazetta.txt) ----
# Sorcery lines are matched from the shared Sorcery listings above; each MTG card gets one search.
FRAZETTA_EXCLUDE_WORDS = {"proxy", "custom", "altered", "signed", "print", "prints", "poster", "canvas",
                          "framed", "book", "lot", "bundle", "complete", "sealed", "playset", "deck",
                          "x2", "2x", "x3", "3x", "x4", "4x"}

# ---- One Piece Card Game (op_cards.txt, op_boxes.txt) ----
# Singles: a few searches that read EVERY matching listing (eBay stops at 10,000 results a search), then
# every card line (and its PSA 10 copy) is matched by card number from those listings.
#   - ungraded: only titles naming a high rarity (alt art, SP, SEC, manga...), Japanese and graded left out
#     by eBay, so the search is small enough to read in full (~7,500 listings over £15 in Dec 2026)
#   - every check reads ungraded copies from £15; once a day (the "full" check, see grading.py) it reads
#     from £1 and the PSA copies too. The full check also saves listing counts for the grading page.
#   - Super Alt Art and Gold SP titles also say alt / SP, so "super" and "gold" are not search words
#     (they would add every Super Rare and ~3,000 listings)
OP_QUERY = ("(one piece, opcg) (alt, alternate, parallel, aa, sec, secret, sp, special, manga, wanted, "
            "treasure, tr, full) -japanese -japan -jp -jpn -chinese -korean -proxy -lot -bundle "
            "-psa -bgs -cgc -graded -slab -beckett")
OP_PRICE_BANDS = [(15, 40), (40, None)]                 # £ from..to, every check (~7,500 listings)
OP_FULL_PRICE_BANDS = [(1, 15)] + OP_PRICE_BANDS        # once a day (~6,700 more)
OP_GRADED_QUERY = "(one piece, opcg) psa -japanese -japan -jp -jpn -chinese -korean -proxy -lot -bundle"
OP_MAX_RESULTS = 9800                 # per band: eBay returns at most 10,000 (the log says if one is cut off)
OP_BOX_QUERY = "(one piece, opcg) booster (box, display)"
OP_BOX_MIN_PRICE = 60
OP_BOX_MAX_RESULTS = 1000
OP_GRADED = "PSA 10"                  # every card line is also watched as this graded copy (numbers G1, G2...)
# a listing under this share of the version's TCGplayer market price is another version with the same number
# (the plain Super Rare titled "Special Foil", a promo reprint...), so it doesn't count - for PSA copies too
OP_MIN_MARKET_SHARE = 0.3
OP_NAME_SKIP = {"the", "and", "of", "with", "us", "st", "mr", "ms", "miss", "dr"}
OP_LANGUAGE_WORDS = {"japanese", "japan", "jap", "jp", "jpn", "chinese", "cn", "korean", "kr", "asia", "asian",
                     "french", "thai", "simplified", "traditional"}
OP_EXCLUDE_WORDS = {"proxy", "orica", "custom", "replica", "fake", "bundle", "lot", "joblot", "playset",
                    "x2", "2x", "x3", "3x", "x4", "4x", "sleeve", "sleeves", "playmat", "binder", "digital",
                    "choose", "pick", "select", "booster", "box", "pack", "display", "sealed", "case"}
OP_GRADED_WORDS = {"psa", "bgs", "cgc", "beckett", "graded", "slab", "slabbed", "sgc", "gem", "gma"}
# the UK grader ACE ("ACE 10", "Ace graded") - not the word alone, which is also Portgas.D.Ace
ACE_GRADED_RE = re.compile(r"\bace\s*(?:grad\w*|label|slab\w*|(?:10|[1-9](?:\.5)?)(?![0-9.]))", re.I)
OP_ALT = {"alt", "alternate", "aa", "parallel"}
# the words a title needs for each version (one word from each group)
OP_VERSIONS = {
    "Red Super Alt Art": [{"red"}, {"super"}], "Super Alt Art": [{"super"}, OP_ALT],
    "Gold SP": [{"sp", "special"}, {"gold"}], "Alt Art Manga": [{"manga"}, OP_ALT], "Manga": [{"manga"}],
    "SP": [{"sp", "special"}], "Wanted Poster": [{"wanted"}], "TR": [{"tr", "treasure"}],
    "Full Art": [{"full"}], "Alt Art": [OP_ALT],
    "SEC": [{"sec", "secret"}],       # the plain secret rare (its alt art / manga / SP versions match above)
}
# rare versions sellers always name, so a title naming one never counts for another version
OP_ALWAYS_NAMED = {"Red Super Alt Art", "Super Alt Art", "Gold SP"}
OP_CODE_RE = re.compile(r"(?<![a-z0-9])(?:(op|eb|st|prb)\s*-?\s*(\d{1,2})|(p))\s*-?\s*(\d{3})(?![0-9])")
OP_BOX_EXCLUDE_WORDS = BOX_EXCLUDE_WORDS | {"double", "sleeved", "tin", "tins", "illustration", "gift",
                                           "asia", "asian"}

# ---- Riftbound overnumbered cards (riftbound_cards.txt) ----
# Like One Piece: a few broad searches split by price, then every line is matched by its card number.
RB_QUERY = "riftbound"
# £ from..to: the cheapest overnumbered cards are ~£20, the dearest ~£450 (signatures, £150-£5,000, mostly
# fall above the top band). Bands of under 1,000 listings each, so none is cut off - check the dry run's
# "N of M listings read" lines as more cards get listed.
RB_PRICE_BANDS = [(15, 35), (35, 65), (65, 600)]
RB_GRADED_QUERY = "riftbound psa"         # once a day, for the grading page (~140 listings in Dec 2026)
RB_MAX_RESULTS = 1000                     # per band (5 pages of 200)
RB_SETS = {"OGN": "origins", "SFD": "spiritforged", "UNL": "unleashed", "VEN": "vendetta", "RAD": "radiance"}
RB_SIGNATURE_WORDS = {"signature", "signatures", "signed", "sig", "autograph", "autographed"}
RB_EXCLUDE_WORDS = OP_EXCLUDE_WORDS | {"deck", "decks", "precon", "token", "tokens", "chn", "zh"}
# graders: also the UK's ACE ("ACE 10"), TAG, AGS and PCA
RB_GRADED_WORDS = OP_GRADED_WORDS | {"ace", "tag", "ags", "pca"}

# "25th Anniversary Edition" reprints reuse the original set code (e.g. MRD-EN138, PSV-EN000).
# A 4th column in ebay_cards.txt keeps them apart: "original" skips titles with these words,
# "25th" only counts titles that have one of them.
ANNIVERSARY_WORDS = {"anniversary", "20th", "25th"}

# the same set under a different code in Europe and North America
PREFIX_ALIASES = {"SRL": ["MRL"], "MRL": ["SRL"]}

# how each rarity is written in titles, and words that mean it is a *different* rarity
RARITY_WORDS = {
    "secret rare":   ({"secret", "scr"}, {"starlight", "platinum", "prismatic", "quarter", "collectors", "ultimate"}),
    "ultra rare":    ({"ultra", "ur"}, {"ultimate", "secret", "ghost", "scr", "utr"}),
    "ultimate rare": ({"ultimate", "utr"}, set()),
    "ghost rare":    ({"ghost"}, set()),
    "ghost/gold rare": ({"ghost"}, set()),
}
RARITY_SHORT = {"secret rare": "ScR", "ultra rare": "UR", "ultimate rare": "UtR",
                "ghost rare": "GR", "ghost/gold rare": "GGR"}

# other official card names that contain a watched name (e.g. "Spirit of the Pot of Greed",
# "Mirror Force Launcher") are looked up once from YGOPRODeck and cached here
NAMES_FILE = DATA_DIR / "card_names.json"
YGOPRODECK_URL = "https://db.ygoprodeck.com/api/v7/cardinfo.php"

# Cardmarket + TCGplayer reference prices are saved once a day (see references.py).
# Cardmarket versions that can't be matched automatically are set by hand in this file.
REFERENCES = True
CARDMARKET_IDS_FILE = BASE_DIR / "cardmarket_ids.txt"

# Telegram only messages when something is worth buying (an "alert"), when a listing gets cheaper and:
#   - it is at or under the target price on its line ("| £90" anywhere after the name), or
#   - it is DEAL or less of the market price (Cardmarket trend; boxes, Sorcery and Frazetta also
#     TCGplayer, which is matched to the exact product there - Yu-Gi-Oh! TCGplayer prices are often
#     for another edition), or
#   - it is at least LOWEST_MIN_DROP under the lowest price ever recorded for it
#   The last two only for things worth ALERT_MIN_PRICE or more, so cheap cards don't flood the chat.
ALERTS_ONLY = True               # False = also send every price change after every pass (the old summary)
DEAL = 0.8                       # 0.8 = 20% or more under the market price
LOWEST_MIN_DROP = 0.10           # 10% under the lowest ever (so a few pence cheaper doesn't alert)
ALERT_MIN_PRICE = 10.0           # £

# eBay allows 5,000 searches a day and one check uses ~385, so a check started less than this long after
# the last one is skipped (e.g. a duplicate cron-job.org job). --force runs it anyway.
MIN_GAP_MIN = 100
LAST_CHECK_FILE = DATA_DIR / "last_check.txt"
REPO_PAGES = "nikossapounas2012-dev.github.io/ebay-watcher"   # the website (docs/ on GitHub Pages)
CHECK_INTERVAL_MIN = 30          # minutes between full passes (only when looping locally)
PARALLEL_SEARCHES = 5            # eBay searches at the same time (GitHub bills every started minute)
DELAY_BETWEEN_CARDS = (0.2, 0.6) # seconds, random pause before each search
# ------------------------------------------

TOKEN_URL = "https://api.ebay.com/identity/v1/oauth2/token"
SEARCH_URL = "https://api.ebay.com/buy/browse/v1/item_summary/search"
_token = {"value": None, "expires": 0}


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_cards():
    """
    Returns a list of entries. Numbers in Telegram are the position in this list (from 1).
    A line is either "Card name" (any printing) or "Card name | SET-CODE | Rarity" (one printing).
    """
    if not CARDS_FILE.exists():
        sys.exit(f"{CARDS_FILE} not found")
    cards, section = [], ""
    for line in CARDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", ""]
        name, code, rarity, edition = parts[0], parts[1].upper(), parts[2].lower(), parts[3].lower()
        if rarity and rarity not in RARITY_WORDS:
            sys.exit(f"Unknown rarity '{parts[2]}' in: {line}  (use one of: {', '.join(RARITY_WORDS)})")
        if edition not in ("", "original", "25th"):
            sys.exit(f"Unknown 4th column '{parts[3]}' in: {line}  (use original or 25th)")
        label = name
        if code:
            label += f" · {code}" + (f" {RARITY_SHORT[rarity]}" if rarity else "")
        if edition == "25th":
            label += " (25th)"
        cards.append({"kind": "card", "num": str(len(cards) + 1), "section": section, "name": name,
                      "code": code, "rarity": rarity, "edition": edition, "key": line, "target": target, "label": label})
    return cards


def load_boxes():
    """MTG booster boxes: "Set name | SET | Play or Collector | eBay name / other eBay name"."""
    if not BOXES_FILE.exists():
        return []
    boxes, section = [], ""
    for line in BOXES_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", ""]
        name, set_code, box = parts[0], parts[1].upper(), parts[2].lower()
        if box not in BOX_TYPE_WORDS:
            sys.exit(f"Unknown box type '{parts[2]}' in: {line}  (use Play or Collector)")
        ebay_names = [n.strip() for n in (parts[3] or name).split("/") if n.strip()]
        boxes.append({"kind": "box", "num": f"B{len(boxes) + 1}", "section": section, "name": name,
                      "set": set_code, "box": box, "ebay_names": ebay_names,
                      "code": "", "rarity": "", "edition": "", "key": line, "target": target,
                      "label": f"{name} {box.title()} box"})
    return boxes


def load_sorcery():
    """Sorcery Uniques: "Card name | Set | Standard or Foil"."""
    if not SORCERY_FILE.exists():
        return []
    entries, section = [], ""
    for line in SORCERY_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", ""]
        name, set_name, finish = parts[0], parts[1], parts[2].lower()
        if set_name not in SORCERY_SET_WORDS or finish not in ("standard", "foil"):
            sys.exit(f"Check this line in {SORCERY_FILE.name}: {line}  (set: {', '.join(SORCERY_SET_WORDS)}; Standard or Foil)")
        entries.append({"kind": "sorcery", "num": f"S{len(entries) + 1}", "section": section, "name": name,
                        "set": set_name, "foil": finish == "foil", "code": "", "rarity": "", "edition": "",
                        "key": line, "target": target, "label": f"{name} ({set_name}{', foil' if finish == 'foil' else ''})"})
    return entries


def load_frazetta():
    """Frazetta art: "Game | Card | Printing | Standard or Foil | eBay words | TCGplayer | Cardmarket"."""
    if not FRAZETTA_FILE.exists():
        return []
    entries, section = [], ""
    for line in FRAZETTA_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", "", ""]
        game, name, printing, finish, words = parts[0], parts[1], parts[2], parts[3].lower(), parts[4]
        if game not in ("MTG", "Sorcery") or finish not in ("standard", "foil"):
            sys.exit(f"Check this line in {FRAZETTA_FILE.name}: {line}  (game MTG or Sorcery; Standard or Foil)")
        tokens = words.split()
        entries.append({"kind": "frazetta", "num": f"F{len(entries) + 1}", "section": section, "game": game,
                        "name": name, "printing": printing, "foil": finish == "foil",
                        "want": [w.lower() for t in tokens if not t.startswith("-") for w in t.split("/") if w],
                        "avoid": [t[1:].lower() for t in tokens if t.startswith("-")],
                        "tcgplayer": parts[5], "cardmarket": parts[6],
                        "code": "", "rarity": "", "edition": "", "key": line, "target": target,
                        "label": f"{name} ({game} {printing}{', foil' if finish == 'foil' else ''})"})
    return entries


def op_code(prefix, set_no, number):
    """('op', '5', '119') -> 'OP05-119'; ('p', '', '084') -> 'P-084'."""
    return f"{prefix.upper()}{int(set_no):02d}-{number}" if set_no else f"{prefix.upper()}-{number}"


def op_codes_in(text):
    return {op_code(m[0] or m[2], m[1], m[3]) for m in OP_CODE_RE.findall(text.lower())}


def load_op_cards():
    """One Piece singles: "Card name | Card number | Version | TCGplayer". Each line gives two entries:
    the ungraded card (P1, P2...) and its PSA 10 copy (G1, G2...)."""
    if not OP_CARDS_FILE.exists():
        return []
    entries, section, n = [], "", 0
    for line in OP_CARDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", ""]
        name, version = parts[0], parts[2]
        codes = op_codes_in(parts[1])
        if len(codes) != 1 or version not in OP_VERSIONS:
            sys.exit(f"Check this line in {OP_CARDS_FILE.name}: {line}  (number like OP05-119; version one of: "
                     f"{', '.join(OP_VERSIONS)})")
        n += 1
        base = {"section": section, "name": name, "op_code": codes.pop(), "version": version, "foil": None,
                "code": "", "rarity": "", "edition": ""}
        entries.append({**base, "kind": "opcard", "num": f"P{n}", "key": line, "target": target,
                        "tcgplayer": parts[3], "cardmarket": "",
                        "label": f"{name} {parts[1]} {version}"})
        entries.append({**base, "kind": "opgraded", "num": f"G{n}", "key": f"{line} | {OP_GRADED}",
                        "target": None, "tcgplayer": "", "cardmarket": "",
                        "label": f"{name} {parts[1]} {version} {OP_GRADED}"})
    return entries


def load_op_boxes():
    """One Piece boxes: "Set name | CODE | eBay names | TCGplayer | Cardmarket"."""
    if not OP_BOXES_FILE.exists():
        return []
    boxes, section = [], ""
    for line in OP_BOXES_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", ""]
        m = re.fullmatch(r"([A-Za-z]+)-?(\d{1,2})", parts[1])
        if not m:
            sys.exit(f"Check this line in {OP_BOXES_FILE.name}: {line}  (set code like OP05, EB01, PRB01)")
        names = [n.strip() for n in (parts[2] or parts[0]).split("/")]
        avoid = [w[1:].lower() for n in names for w in n.split() if w.startswith("-")]
        names = [" ".join(w for w in n.split() if not w.startswith("-")) for n in names]
        boxes.append({"kind": "opbox", "num": f"PB{len(boxes) + 1}", "section": section, "name": parts[0],
                      "set": parts[1].upper(), "set_re": re.compile(
                          rf"(?<![a-z0-9]){m[1].lower()}\s*-?\s*0?{int(m[2])}(?![0-9])"),
                      "ebay_names": [n for n in names if n], "avoid": avoid, "foil": None,
                      "tcgplayer": parts[3], "cardmarket": parts[4],
                      "code": "", "rarity": "", "edition": "", "key": line, "target": target,
                      "label": f"{parts[0]} booster box"})
    return boxes


def load_rb_cards():
    """Riftbound overnumbered cards: "Card name | OGN-299/298 | Card type | TCGplayer"."""
    if not RB_CARDS_FILE.exists():
        return []
    entries, section = [], ""
    for line in RB_CARDS_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        line, target = split_target(line)   # "| £90" = alert at or under £90
        parts = [p.strip() for p in line.split("|")] + ["", "", ""]
        m = re.fullmatch(r"([A-Za-z]{3})-0*(\d+)/0*(\d+)", parts[1])
        if not m or m[1].upper() not in RB_SETS:
            sys.exit(f"Check this line in {RB_CARDS_FILE.name}: {line}  (number like OGN-299/298; set one of: "
                     f"{', '.join(RB_SETS)})")
        set_code, number, size = m[1].upper(), m[2], m[3]
        first = words_of(parts[0].split(",")[0])
        code, num = set_code.lower(), re.escape(number)
        entries.append({
            "kind": "rbcard", "num": f"R{len(entries) + 1}", "section": section, "name": parts[0],
            "set": set_code, "rb_number": number, "card_type": parts[2],
            # the first word of the name, spaces ignored ("Kai Sa" and "KaiSa" are both Kai'Sa)
            "rb_name": first[0] if first else "",
            # "299/298", "OGN-299", "OGN 299", "ogn#299"
            "rb_code_re": re.compile(rf"(?<![0-9])0*{num}\s*/\s*0*{size}(?![0-9])"
                                     rf"|(?<![a-z0-9]){code}\s*[-#]?\s*0*{num}(?![0-9])"),
            "rb_bare_re": re.compile(rf"(?<![0-9/]){num}(?![0-9/])"),     # "299" with the set's name
            "rb_star_re": re.compile(rf"(?<![0-9])0*{num}\s*\*"),          # "299*/298" = signature
            "foil": None, "tcgplayer": parts[3], "cardmarket": "",
            "code": "", "rarity": "", "edition": "", "key": line, "target": target,
            "label": f"{parts[0]} {set_code}-{number} Overnumbered"})
    return entries


# ---------------- collection (collection.txt) ----------------
COLLECTION_HEADER = """# My collection: what I own and what I paid, one item per line:
#   Kind | the item's line from its list | £paid | date bought
#   Kinds: Yu-Gi-Oh, MTG box, Sorcery, Frazetta, One Piece, One Piece PSA 10, One Piece box, Riftbound
#   e.g.  Sorcery | Aino | Gothic | Foil | £40 | 2026-11-05
#         One Piece box | Two Legends | OP08 | Two Legends | 68/23462/542504 | 18/753001 | £230 | 2026-11-05
#         Riftbound | Jinx, Loose Cannon | OGN-301/298 | Legend | 89/24344/653097 | £60 | 2026-12-03
#   - easiest from Telegram: 'own S12 £40' (any watched number) adds the right line for you
#   - Sorcery lines can be any card from Alpha, Beta, Arthurian Legends, Gothic or Dragonlord
#     ('own Sorcery | Death Dealer | Beta | Standard | £25'); the price check then watches it too
#   - 'sold C3' removes a line. The number is C + the line's position (C1, C2...).
# Worth now: Cardmarket trend, else TCGplayer, else the cheapest eBay listing (shown on the website too).

"""

# "Kind | <the line from its list> | £paid | date": the kind names the list the line comes from
COLLECTION_KINDS = {"yu-gi-oh": "card", "mtg box": "box", "sorcery": "sorcery", "frazetta": "frazetta",
                    "one piece": "opcard", "one piece psa 10": "opgraded", "one piece box": "opbox",
                    "riftbound": "rbcard"}
COLLECTION_TAGS = {"card": "Yu-Gi-Oh", "box": "MTG box", "sorcery": "Sorcery", "frazetta": "Frazetta",
                   "opcard": "One Piece", "opgraded": "One Piece PSA 10", "opbox": "One Piece box",
                   "rbcard": "Riftbound"}


def parse_collection_line(line):
    """-> (kind, key, paid, date) or None. The key is the line as written in its own list."""
    parts = [p.strip() for p in line.split("|")]
    paid_at = next((i for i, p in enumerate(parts) if re.fullmatch(r"£\s*\d+(\.\d+)?", p)), None)
    kind = COLLECTION_KINDS.get(parts[0].lower())
    if not kind or paid_at is None or paid_at < 2:
        return None
    key = " | ".join(parts[1:paid_at])
    if kind == "opgraded":
        key += f" | {OP_GRADED}"
    return kind, key, float(parts[paid_at][1:].strip()), parts[paid_at + 1] if len(parts) > paid_at + 1 else ""


def sorcery_entry(key, num):
    """A Sorcery card that is only in the collection ("Name | Set | Standard or Foil"), or None."""
    parts = [p.strip() for p in key.split("|")] + ["", ""]
    name, set_name, finish = parts[0], parts[1], parts[2].lower()
    if not name or set_name not in SORCERY_SET_WORDS or finish not in ("standard", "foil"):
        return None
    return {"kind": "sorcery", "num": num, "section": "Collection", "name": name, "set": set_name,
            "foil": finish == "foil", "code": "", "rarity": "", "edition": "", "key": key, "target": None,
            "label": f"{name} ({set_name}{', foil' if finish == 'foil' else ''})"}


def load_collection(watched):
    """Collection lines as dicts: num (C1...), kind, key, paid, date, entry (None if unknown), line.
    Sorcery cards that aren't watched get their own entry (watched from then on, numbered C...)."""
    if not COLLECTION_FILE.exists():
        return []
    by_key = {e["key"]: e for e in watched}
    items = []
    for line in COLLECTION_FILE.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or (line.startswith("[") and line.endswith("]")):
            continue
        parsed = parse_collection_line(line)
        num = f"C{len(items) + 1}"
        if not parsed:
            log(f"collection: can't read '{line}' (Kind | line from its list | £paid | date)")
            continue
        kind, key, paid, date = parsed
        entry = by_key.get(key) or (sorcery_entry(key, num) if kind == "sorcery" else None)
        if entry is None:
            log(f"collection: '{key}' is not in the {COLLECTION_TAGS[kind]} list")
        items.append({"num": num, "kind": kind, "key": key, "paid": paid, "date": date, "entry": entry,
                      "line": line})
    return items


def load_all():
    watched = (load_cards() + load_boxes() + load_sorcery() + load_frazetta() + load_op_cards() + load_op_boxes()
               + load_rb_cards())
    keys = {e["key"] for e in watched}
    extra = {}
    for item in load_collection(watched):
        e = item["entry"]
        if e and e["key"] not in keys:
            extra.setdefault(e["key"], e)
    return watched + list(extra.values())


TARGET_RE = re.compile(r"\s*\|\s*(?:max\s*)?£\s*(\d+(?:\.\d+)?)\s*(?=\||$)", re.I)


def split_target(line):
    """'Bloomburrow | BLB | Play | £200' -> ('Bloomburrow | BLB | Play', 200.0).
    The target is left out of the line's key, so adding or changing one keeps the item's history."""
    m = TARGET_RE.search(line)
    if not m:
        return line, None
    return " | ".join(p.strip() for p in (line[:m.start()] + line[m.end():]).split("|")), float(m.group(1))


def lowest_ever():
    """Lowest eBay price recorded for each line, from the history file."""
    lows = {}
    if HISTORY_FILE.exists():
        with HISTORY_FILE.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row["price"]:
                    price = float(row["price"])
                    lows[row["card"]] = min(price, lows.get(row["card"], price))
    return lows


def market_prices(entries):
    """Latest market price per line: Cardmarket trend, else TCGplayer (not for Yu-Gi-Oh! cards).
    Returns {key: (price in £, "Cardmarket" or "TCGplayer")}."""
    kinds = {e["key"]: e["kind"] for e in entries}
    latest = {}
    path = DATA_DIR / "reference_history.csv"
    if path.exists():
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):      # oldest first, so later rows win
                latest.setdefault(row["card"], {})[row["source"]] = float(row["price"]) if row["price"] else None
    out = {}
    for key, sources in latest.items():
        for source, label in (("cardmarket", "Cardmarket"), ("tcgplayer", "TCGplayer")):
            if source == "tcgplayer" and kinds.get(key, "card") == "card":
                continue
            if sources.get(source):
                out[key] = (sources[source], label)
                break
    return out


def alert_reasons(entry, offer, prev, lows, markets):
    """Why this listing is worth a message (empty list = no alert). Only when it got cheaper or is new,
    so the same listing at the same price never alerts twice."""
    price = offer["price"]
    if prev is not None and price >= prev["price"]:
        return []
    reasons = []
    if entry.get("target") and price <= entry["target"]:
        reasons.append(f"🎯 at/under your £{entry['target']:g}")
    if prev is None and entry["key"] not in lows:
        return reasons   # never seen before (e.g. a new list): only your own target alerts, no flood
    market = markets.get(entry["key"])
    if market and market[0] >= ALERT_MIN_PRICE and price <= DEAL * market[0]:
        reasons.append(f"💰 {1 - price / market[0]:.0%} under {market[1]} £{market[0]:.2f}")
    low = lows.get(entry["key"])
    if low is not None and low >= ALERT_MIN_PRICE and price <= low * (1 - LOWEST_MIN_DROP):
        reasons.append(f"📉 lowest ever (before: £{low:.2f})")
    return reasons


# ---------------- set codes ----------------
def split_code(code):
    """'MRD-EN138' -> ('MRD', '138'); 'CT05-ENS03' -> ('CT05', 'S03'); 'IOC-SE3' -> ('IOC', 'SE3')."""
    prefix, _, suffix = code.partition("-")
    if suffix.startswith("EN"):
        suffix = suffix[2:]
    elif suffix.startswith("E") and suffix[1:2].isdigit():
        suffix = suffix[1:]
    return prefix, suffix


def code_prefixes(code):
    prefix, _ = split_code(code)
    return [prefix] + PREFIX_ALIASES.get(prefix, [])


def code_query(code):
    """Old cards are listed as MRD-138, MRD-E138 or MRD-EN138 - search all of them at once."""
    _, number = split_code(code)
    variants = [f"{p}-{region}{number}" for p in code_prefixes(code) for region in ("", "EN", "E")]
    return "(" + ", ".join(variants) + ")"


def title_has_code(title, code):
    _, number = split_code(code)
    prefixes = "|".join(re.escape(p.lower()) for p in code_prefixes(code))
    pattern = rf"(?<![a-z0-9])(?:{prefixes})\s*-?\s*(?:en|e)?\s*{re.escape(number.lower())}(?![0-9])"
    return re.search(pattern, title.lower()) is not None


def title_has_rarity(title, rarity):
    wanted, other = RARITY_WORDS[rarity]
    words = set(words_of(title))
    return bool(words & wanted) and not (words & other)


def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


HISTORY_COLUMNS = ["time", "card", "price", "item", "postage", "previous", "seller", "title", "url"]


def add_history(name, offer, prev):
    """Append one row to the history CSV whenever a card's cheapest price changes (or is first seen).
    offer=None writes a row with an empty price: the card is no longer listed (a gap in the charts)."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    new_file = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(HISTORY_COLUMNS)
        if offer is None:
            writer.writerow([datetime.now().isoformat(timespec="seconds"), name, "", "", "",
                             "" if prev is None else f"{prev['price']:.2f}", "", "", ""])
            return
        writer.writerow([
            datetime.now().isoformat(timespec="seconds"), name, f"{offer['price']:.2f}",
            f"{offer['item']:.2f}", "" if offer["postage"] is None else f"{offer['postage']:.2f}",
            "" if prev is None else f"{prev['price']:.2f}",
            offer["seller"], offer["title"], offer["url"],
        ])


# ---------------- title matching ----------------
def words_of(text):
    """Lower-case words, with '.' and apostrophes removed so 'D.D.' -> 'dd' and "Gravekeeper's" -> 'gravekeepers'."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()   # "á" -> "a"
    return re.findall(r"[a-z0-9]+", re.sub(r"[.'’]", "", text.lower()))


def contains_phrase(words, phrase):
    n = len(phrase)
    return any(words[i:i + n] == phrase for i in range(len(words) - n + 1))


_names_cache = None


def longer_names(name):
    """Official card names that contain this name, e.g. 'Cyber Dragon' -> ['Cyber Dragon Infinity', ...]."""
    global _names_cache
    if _names_cache is None:
        _names_cache = json.loads(NAMES_FILE.read_text(encoding="utf-8")) if NAMES_FILE.exists() else {}
    if name not in _names_cache:
        try:
            req = urllib.request.Request(f"{YGOPRODECK_URL}?{urllib.parse.urlencode({'fname': name})}",
                                         headers={"User-Agent": "ebay-card-watcher/1.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                found = [card["name"] for card in json.load(r).get("data", [])]
        except urllib.error.HTTPError as e:
            if e.code != 400:     # 400 = no card with this name
                raise
            found = []
        own = words_of(name)
        if not any(words_of(n) == own for n in found):
            log(f"warning: '{name}' is not an exact card name on YGOPRODeck, check the spelling")
        _names_cache[name] = [n for n in found if words_of(n) != own and contains_phrase(words_of(n), own)]
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        NAMES_FILE.write_text(json.dumps(_names_cache, indent=1, ensure_ascii=False), encoding="utf-8")
    return _names_cache[name]


def title_matches(title, name):
    """True if the title has the exact card name and none of the longer card names that contain it."""
    words = words_of(title)
    if not contains_phrase(words, words_of(name)):
        return False
    return not any(contains_phrase(words, words_of(other)) for other in longer_names(name))


# ---------------- eBay API ----------------
def get_token():
    """Application token (client credentials). Valid ~2 hours, reused until it expires."""
    if _token["value"] and time.time() < _token["expires"] - 60:
        return _token["value"]

    client_id = os.getenv("EBAY_CLIENT_ID")
    client_secret = os.getenv("EBAY_CLIENT_SECRET")
    if not client_id or not client_secret:
        sys.exit("Set EBAY_CLIENT_ID and EBAY_CLIENT_SECRET first (see the setup notes at the top)")

    auth = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    data = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "scope": "https://api.ebay.com/oauth/api_scope",
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=data, headers={
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/x-www-form-urlencoded",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        body = json.load(r)
    _token["value"] = body["access_token"]
    _token["expires"] = time.time() + body.get("expires_in", 7200)
    return _token["value"]


def search(query, category=CATEGORY_ID, min_price=None, new_only=False, offset=0, with_total=False,
           max_price=None):
    filters = [f"itemLocationCountry:{ITEM_COUNTRY}", "priceCurrency:GBP"]
    if BUY_IT_NOW_ONLY:
        filters.append("buyingOptions:{FIXED_PRICE}")
    if min_price or max_price:
        filters.append(f"price:[{min_price or 0}..{max_price or ''}]")
    if new_only:
        filters.append("conditions:{NEW}")
    params = {
        "q": query,
        "filter": ",".join(filters),
        "sort": "price",          # cheapest first
        "limit": RESULTS_PER_SEARCH,
        "offset": offset,
    }
    if category:
        params["category_ids"] = category
    req = urllib.request.Request(f"{SEARCH_URL}?{urllib.parse.urlencode(params)}", headers={
        "Authorization": f"Bearer {get_token()}",
        "X-EBAY-C-MARKETPLACE-ID": MARKETPLACE,
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.load(r)
    items = body.get("itemSummaries", [])
    return (items, body.get("total", 0)) if with_total else items


def shipping_cost(item):
    options = item.get("shippingOptions") or []
    if not options:
        return None   # unknown (often "collection only" or calculated postage)
    cost = options[0].get("shippingCost")
    return float(cost["value"]) if cost else 0.0


def listing_matches(title, entry):
    words = set(words_of(title))
    if EXCLUDE_WORDS & words:
        return False
    if entry["edition"] == "original" and ANNIVERSARY_WORDS & words:
        return False
    if entry["edition"] == "25th" and not ANNIVERSARY_WORDS & words:
        return False
    if entry["code"]:
        # set code + rarity identify the printing; names in titles are often wrong or shortened
        if not title_has_code(title, entry["code"]):
            return False
        return not entry["rarity"] or title_has_rarity(title, entry["rarity"])
    return title_matches(title, entry["name"])


def box_listing_matches(title, entry):
    """Title has one of the box's eBay names, its type (play/collector) and box/display - nothing else."""
    words = set(words_of(title))
    text = " ".join(words_of(title))
    if (EXCLUDE_WORDS | BOX_EXCLUDE_WORDS) & words or any(p in text for p in BOX_EXCLUDE_PHRASES):
        return False
    if not any(contains_phrase(words_of(title), words_of(n)) for n in entry["ebay_names"]):
        return False
    if not {"box", "display"} & words:
        return False
    wanted = BOX_TYPE_WORDS[entry["box"]]
    others = set().union(*(w for t, w in BOX_TYPE_WORDS.items() if t != entry["box"]))
    return bool(wanted & words) and not others & words


def why_not_box(title, entry):
    """Dry-run help: the reason a title is skipped, or '' if it counts."""
    words, text = set(words_of(title)), " ".join(words_of(title))
    bad = (EXCLUDE_WORDS | BOX_EXCLUDE_WORDS) & words
    if bad:
        return "word: " + ", ".join(sorted(bad))
    phrase = next((p for p in BOX_EXCLUDE_PHRASES if p in text), None)
    if phrase:
        return "phrase: " + phrase
    if not any(contains_phrase(words_of(title), words_of(n)) for n in entry["ebay_names"]):
        return "no set name"
    if not {"box", "display"} & words:
        return "no box/display"
    return "" if box_listing_matches(title, entry) else "wrong box type"


def cheapest_box(entry):
    """MTG boxes: one search per eBay name, any category, sealed (New) only, above the pack price."""
    type_query = "play" if entry["box"] == "play" else "(collector, collectors)"
    items, seen = [], set()
    for name in entry["ebay_names"]:
        for item in search(f"{name} {type_query} booster", category=None,
                           min_price=BOX_MIN_PRICE[entry["box"]], new_only=True):
            if item.get("itemId") not in seen:
                seen.add(item.get("itemId"))
                items.append(item)
    return cheapest_of(items, lambda title: box_listing_matches(title, entry))


def sorcery_names():
    """Every Sorcery card name (any rarity), cached for a week - used to skip longer names."""
    if SORCERY_NAMES_FILE.exists() and time.time() - SORCERY_NAMES_FILE.stat().st_mtime < 7 * 86400:
        return json.loads(SORCERY_NAMES_FILE.read_text(encoding="utf-8"))
    try:
        req = urllib.request.Request(SORCERY_CARDS_URL, headers={"User-Agent": "ebay-card-watcher/1.0"})
        with urllib.request.urlopen(req, timeout=60) as r:
            names = sorted({card["name"] for card in json.load(r)})
    except Exception as e:
        if SORCERY_NAMES_FILE.exists():
            return json.loads(SORCERY_NAMES_FILE.read_text(encoding="utf-8"))
        log(f"Sorcery card names not loaded ({e}) - longer names are not skipped")
        return []
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SORCERY_NAMES_FILE.write_text(json.dumps(names, ensure_ascii=False), encoding="utf-8")
    return names


def title_is_foil(words):
    """'Foil' -> True; 'Non-Foil', 'Nonfoil', 'Non Foil', 'not foil', 'Regular' -> False."""
    text = " ".join(words)
    if "nonfoil" in words or re.search(r"\b(non|no|not) foil", text):
        return False
    return "foil" in words or "foils" in words


def sorcery_matches(title, entry, longer):
    words = words_of(title)
    found = set(words)
    extra = found - set(words_of(entry["name"]))      # a card may be called "... Box"
    if (EXCLUDE_WORDS | SORCERY_EXCLUDE_WORDS) & extra or "sorcery" not in found:
        return False
    if not SORCERY_GAME_WORDS & found:
        return False
    if not contains_phrase(words, words_of(entry["name"])):
        return False
    if any(contains_phrase(words, words_of(other)) for other in longer):
        return False
    other_sets = set().union(*(w for s, w in SORCERY_SET_WORDS.items() if s != entry["set"]))
    if other_sets & found and not SORCERY_SET_WORDS[entry["set"]] & found:
        return False   # names a different set (Alpha, Beta...)
    return title_is_foil(words) == entry["foil"]


def sorcery_listings():
    """Every UK Buy It Now Sorcery listing from the shared searches: (items, None) or (None, error text)."""
    try:
        items, seen = [], set()
        for query in SORCERY_QUERIES:
            offset = 0
            while offset < SORCERY_MAX_RESULTS:
                page, total = search(query, category=None, min_price=1, offset=offset, with_total=True)
                for item in page:
                    if item.get("itemId") not in seen:
                        seen.add(item.get("itemId"))
                        items.append(item)
                offset += RESULTS_PER_SEARCH
                if not page or offset >= total:
                    break
        log(f"Sorcery: {len(items)} UK listings read")
        return items, None
    except urllib.error.HTTPError as e:
        log(f"Sorcery: eBay error {e.code} — {e.read().decode(errors='ignore')[:300]}")
        return None, f"eBay error {e.code}"
    except Exception as e:
        log(f"Sorcery: error — {e}")
        return None, "error"


def longer_sorcery_names(name, names):
    own = words_of(name)
    return [n for n in names if words_of(n) != own and contains_phrase(words_of(n), own)]


def sorcery_results(entries, pool):
    """(offer, error) for each Sorcery line, from the shared listings."""
    items, error = pool
    if error:
        return [(None, error)] * len(entries)
    names = sorcery_names() if entries else []
    results = []
    for e in entries:
        longer = longer_sorcery_names(e["name"], names)    # once per line, not once per listing
        results.append((cheapest_of(items, lambda title: sorcery_matches(title, e, longer)), None))
    return results


def frazetta_matches(title, entry, longer=()):
    words = words_of(title)
    found = set(words)
    extra = found - set(words_of(entry["name"]))
    if (EXCLUDE_WORDS | FRAZETTA_EXCLUDE_WORDS) & extra:
        return False
    if not contains_phrase(words, words_of(entry["name"])):
        return False
    if any(contains_phrase(words, words_of(other)) for other in longer):
        return False
    if entry["want"] and not set(entry["want"]) & found:
        return False
    if set(entry["avoid"]) & found:
        return False
    if entry["game"] == "Sorcery" and not ("sorcery" in found and (SORCERY_GAME_WORDS | {"alpha", "promo"}) & found):
        return False
    return title_is_foil(words) == entry["foil"]


def frazetta_results(entries, pool):
    """Sorcery lines from the shared Sorcery listings; one eBay search per MTG card name."""
    results = {}
    sorcery = [e for e in entries if e["game"] == "Sorcery"]
    if sorcery:
        items, error = pool
        names = sorcery_names() if not error else []
        for e in sorcery:
            if error:
                results[e["key"]] = (None, error)
                continue
            longer = longer_sorcery_names(e["name"], names)  # once per line, not once per listing
            results[e["key"]] = (cheapest_of(items, lambda t: frazetta_matches(t, e, longer)), None)
    mtg_names = sorted({e["name"] for e in entries if e["game"] == "MTG"})
    found = {}
    for name in mtg_names:
        try:
            found[name] = (search(f"frazetta {name}", category=None, min_price=1), None)
        except urllib.error.HTTPError as e:
            found[name] = (None, f"eBay error {e.code}")
        except Exception as e:
            found[name] = (None, "error")
    for e in entries:
        if e["game"] == "MTG":
            items, error = found[e["name"]]
            results[e["key"]] = (None, error) if error else (
                cheapest_of(items, lambda t: frazetta_matches(t, e)), None)
    return [results[e["key"]] for e in entries]


def ebay_calls_left():
    """(calls left today, text) from eBay's own count of Browse API calls (this lookup is not counted).
    calls left is None if eBay didn't say."""
    try:
        url = ("https://api.ebay.com/developer/analytics/v1_beta/rate_limit/?"
               + urllib.parse.urlencode({"api_context": "buy", "api_name": "browse"}))
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {get_token()}"})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = json.load(r)
        for limit in body.get("rateLimits", []):
            for res in limit.get("resources", []):
                for rate in res.get("rates", []):
                    if rate.get("limit"):
                        return rate.get("remaining"), (f"{rate.get('remaining')} of {rate['limit']} "
                                                       f"(resets {rate.get('reset', '')[:16]} UTC)")
    except Exception as e:
        return None, f"unknown ({e})"
    return None, "unknown"


def paged(query, cap, **kw):
    """Every result of one search, page by page (up to cap)."""
    items, offset = [], 0
    while offset < cap:
        page, total = search(query, offset=offset, with_total=True, **kw)
        items += page
        offset += RESULTS_PER_SEARCH
        if not page or offset >= total:
            break
    return items, total


def read_bands(name, query, bands, by_code, seen, index):
    """Reads every listing of a search, band by band, into by_code (via index(title) -> keys)."""
    for low, high in bands:
        items, total = paged(query, OP_MAX_RESULTS, min_price=low, max_price=high)
        capped = " - CUT OFF, split this band" if total > len(items) else ""
        log(f"{name} £{low}-{high or ''}: {len(items)} of {total} listings read{capped}")
        for item in items:
            if item.get("itemId") in seen:
                continue
            seen.add(item.get("itemId"))
            for code in index(item.get("title", "")):
                by_code.setdefault(code, []).append(item)


def op_listings(full=False):
    """Every UK Buy It Now One Piece single from the searches, indexed by card number:
    ({'OP05-119': [items]}, None) or (None, error text). full: also under £15 and the PSA copies."""
    try:
        by_code, seen = {}, set()
        read_bands("One Piece", OP_QUERY, OP_FULL_PRICE_BANDS if full else OP_PRICE_BANDS, by_code, seen,
                   op_codes_in)
        if full:
            read_bands("One Piece PSA", OP_GRADED_QUERY, [(1, None)], by_code, seen, op_codes_in)
        log(f"One Piece: {len(seen)} UK listings read")
        return by_code, None
    except urllib.error.HTTPError as e:
        log(f"One Piece: eBay error {e.code} — {e.read().decode(errors='ignore')[:300]}")
        return None, f"eBay error {e.code}"
    except Exception as e:
        log(f"One Piece: error — {e}")
        return None, "error"


def psa_grade(title):
    """10 or 9 for a PSA 10 / PSA 9 copy, None for anything else (ungraded, other graders, other grades)."""
    words = words_of(title)
    found = set(words)
    if {"bgs", "cgc", "sgc", "beckett", "tag"} & found or ACE_GRADED_RE.search(title):
        return None
    for grade in (10, 9):
        if f"psa{grade}" in found or contains_phrase(words, ["psa", str(grade)]):
            return grade
    return None


def op_version(found, versions):
    """The version a title's words name, from the ones this card number has (plus the always-named rare ones)."""
    for v, groups in OP_VERSIONS.items():       # most specific first
        if (v in versions or v in OP_ALWAYS_NAMED) and all(g & found for g in groups):
            return v
    return None


def is_graded(title, found, name):
    """Any graded copy: PSA, BGS, CGC... (also "PSA10", "BGS9.5") and ACE ("ACE 10"; the word "ace" alone
    counts too unless the card is named Ace, e.g. Portgas.D.Ace)."""
    return bool(OP_GRADED_WORDS & found or any(w.startswith(("psa", "bgs", "cgc", "sgc")) for w in found)
                or ACE_GRADED_RE.search(title) or ("ace" in found and "ace" not in words_of(name)))


def op_name_words(name):
    """The words of a card's name a title must have one of ("Monkey.D.Luffy" -> monkey, luffy)."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return {w for w in re.findall(r"[a-z]+", plain) if len(w) >= 3 and w not in OP_NAME_SKIP}


def op_card_matches(title, entry, versions, grade=None):
    """The card number, a word of the card's name and the version; grade None = ungraded copies only,
    10 / 9 = PSA 10 / PSA 9 copies (a PSA 10 line, kind opgraded, is always grade 10)."""
    words = words_of(title)
    found = set(words)
    if (OP_LANGUAGE_WORDS | OP_EXCLUDE_WORDS) & found:
        return False
    if entry["op_code"] not in op_codes_in(title):
        return False
    names = op_name_words(entry["name"])
    if names and not any(n in "".join(words) for n in names):
        return False     # another card under this number (a seller's typo)
    if entry["kind"] == "opgraded":
        grade = 10
    if grade:
        if psa_grade(title) != grade:
            return False
    elif is_graded(title, found, entry["name"]):
        return False
    return op_version(found, versions) == entry["version"]


def op_results(entries, pool):
    """(offer, error) for each One Piece card line, from the shared listings."""
    by_code, error = pool
    if error:
        return [(None, error)] * len(entries)
    versions = {}
    for e in entries:
        versions.setdefault(e["op_code"], set()).add(e["version"])
    floors = op_price_floors(entries)
    return [(cheapest_of(by_code.get(e["op_code"], []),
                         lambda t: op_card_matches(t, e, versions[e["op_code"]]), floors.get(e["key"], 0)), None)
            for e in entries]


def op_price_floors(entries):
    """{key: £} the cheapest a listing of each One Piece line can be (OP_MIN_MARKET_SHARE of the TCGplayer
    market price of the ungraded version; its PSA 10 line uses the same)."""
    markets = market_prices(entries)
    floors = {}
    for e in entries:
        raw_key = e["key"].removesuffix(f" | {OP_GRADED}")
        if raw_key in markets:
            floors[e["key"]] = round(markets[raw_key][0] * OP_MIN_MARKET_SHARE, 2)
    return floors


def op_box_matches(title, entry):
    words = words_of(title)
    found = set(words)
    text = " ".join(words)
    if (EXCLUDE_WORDS | OP_BOX_EXCLUDE_WORDS) & found or any(p in text for p in BOX_EXCLUDE_PHRASES):
        return False
    if op_codes_in(title):
        return False     # a card number: a single card, not a box
    if any(re.search(rf"(?<![a-z0-9]){re.escape(a)}", title.lower()) for a in entry["avoid"]):
        return False     # "-vol" also skips "Vol.2"
    if "booster" not in found or not {"box", "display"} & found:
        return False
    return bool(entry["set_re"].search(title.lower())
                or any(contains_phrase(words, words_of(n)) for n in entry["ebay_names"]))


def op_box_results(entries):
    try:
        items, total = paged(OP_BOX_QUERY, OP_BOX_MAX_RESULTS, category=None, min_price=OP_BOX_MIN_PRICE,
                             new_only=True)
        log(f"One Piece boxes: {len(items)} of {total} listings read")
    except urllib.error.HTTPError as e:
        return [(None, f"eBay error {e.code}")] * len(entries)
    except Exception:
        return [(None, "error")] * len(entries)
    return [(cheapest_of(items, lambda t: op_box_matches(t, e)), None) for e in entries]


RB_NUMBER_RE = re.compile(r"(?<![0-9])0*(\d{1,3})(?![0-9])")


def rb_listings(full=False):
    """Every UK Buy It Now Riftbound single from the price-band searches, indexed by every number in the
    title: ({'299': [items]}, None) or (None, error text). full: the PSA copies too (once a day)."""
    try:
        by_number, seen = {}, set()
        numbers = lambda title: set(RB_NUMBER_RE.findall(title))
        read_bands("Riftbound", RB_QUERY, RB_PRICE_BANDS, by_number, seen, numbers)
        if full:
            read_bands("Riftbound PSA", RB_GRADED_QUERY, [(1, None)], by_number, seen, numbers)
        log(f"Riftbound: {len(seen)} UK listings read")
        return by_number, None
    except urllib.error.HTTPError as e:
        log(f"Riftbound: eBay error {e.code} — {e.read().decode(errors='ignore')[:300]}")
        return None, f"eBay error {e.code}"
    except Exception as e:
        log(f"Riftbound: error — {e}")
        return None, "error"


def rb_card_matches(title, entry, grade=None):
    """Card number (299/298, OGN-299, or the set's name and 299) and the card's first name; not a signature,
    foreign-language or multi-card listing. grade None = ungraded only, 10 / 9 = PSA 10 / PSA 9 copies."""
    words = words_of(title)
    found = set(words)
    low = title.lower()
    if (OP_LANGUAGE_WORDS | RB_EXCLUDE_WORDS | RB_SIGNATURE_WORDS) & found:
        return False
    if grade:
        if psa_grade(title) != grade:
            return False
    elif RB_GRADED_WORDS & found or any(w.startswith(("psa", "bgs", "cgc", "sgc", "ace")) for w in found):
        return False
    if entry["rb_star_re"].search(low):
        return False     # 299*/298: the signature copy
    if not (entry["rb_code_re"].search(low)
            or (RB_SETS[entry["set"]] in found and entry["rb_bare_re"].search(low))):
        return False
    return entry["rb_name"] in "".join(words)


def rb_results(entries, pool):
    """(offer, error) for each Riftbound line, from the shared listings."""
    by_number, error = pool
    if error:
        return [(None, error)] * len(entries)
    return [(cheapest_of(by_number.get(e["rb_number"], []), lambda t: rb_card_matches(t, e)), None)
            for e in entries]


POOLS = {}     # the shared One Piece / Riftbound listings of the last search_all, for grading.py


def search_all(entries, full=True):
    """{key: (offer, error)} for every entry: single searches in parallel, then the shared ones.
    full=False (the 2-hourly checks): One Piece only from £15 and no PSA copies, so PSA 10 lines are
    left out of the result (their saved price is kept until the next full check)."""
    single = [e for e in entries if e["kind"] in ("card", "box")]
    with ThreadPoolExecutor(max_workers=PARALLEL_SEARCHES) as threads:
        found = dict(zip((e["key"] for e in single), threads.map(fetch_offer, single)))
    sorcery = [e for e in entries if e["kind"] == "sorcery"]
    frazetta = [e for e in entries if e["kind"] == "frazetta"]
    pool = sorcery_listings() if sorcery or any(e["game"] == "Sorcery" for e in frazetta) else ([], None)
    found.update(zip((e["key"] for e in sorcery), sorcery_results(sorcery, pool)))
    found.update(zip((e["key"] for e in frazetta), frazetta_results(frazetta, pool)))
    op = [e for e in entries if e["kind"] == "opcard" or (full and e["kind"] == "opgraded")]
    if op:
        POOLS["onepiece"] = op_listings(full)
        found.update(zip((e["key"] for e in op), op_results(op, POOLS["onepiece"])))
    boxes = [e for e in entries if e["kind"] == "opbox"]
    if boxes:
        found.update(zip((e["key"] for e in boxes), op_box_results(boxes)))
    rift = [e for e in entries if e["kind"] == "rbcard"]
    if rift:
        POOLS["riftbound"] = rb_listings(full)
        found.update(zip((e["key"] for e in rift), rb_results(rift, POOLS["riftbound"])))
    return found


def cheapest_listing(entry):
    if entry["kind"] == "box":
        return cheapest_box(entry)
    query = code_query(entry["code"]) if entry["code"] else entry["name"]
    return cheapest_of(search(query), lambda title: listing_matches(title, entry))


def cheapest_of(items, matches, floor=0):
    """The cheapest matching listing (total with postage) at or over floor (£)."""
    best = None
    for item in items:
        title = item.get("title", "")
        if not matches(title):
            continue
        price = item.get("price") or {}
        if price.get("currency") != "GBP":
            continue
        postage = shipping_cost(item)
        total = float(price["value"]) + (postage or 0.0)
        if total < floor:
            continue
        if best is None or total < best["price"]:
            best = {
                "price": round(total, 2),
                "item": float(price["value"]),
                "postage": postage,
                "title": title,
                "condition": item.get("condition", ""),
                "seller": (item.get("seller") or {}).get("username", ""),
                "url": item.get("itemWebUrl", "").split("?")[0],   # drop eBay's tracking parameters
                "image": ((item.get("thumbnailImages") or [{}])[0].get("imageUrl")
                          or (item.get("image") or {}).get("imageUrl", "")),
                "first_edition": bool({"1st", "first"} & set(words_of(title))),
            }
    return best


# ---------------- Telegram ----------------
telegram_failed = False   # set when a message could not be sent, so the run can be marked as failed


def telegram_config():
    return os.getenv("TELEGRAM_TOKEN", "").strip(), os.getenv("TELEGRAM_CHAT_ID", "").strip()


def telegram_call(method, params):
    token, _ = telegram_config()
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/{method}", data, timeout=20) as r:
        return json.load(r)


def send_telegram(text, preview=False):
    global telegram_failed
    token, chat = telegram_config()
    if not (token and chat):
        missing = [name for name, value in (("TELEGRAM_TOKEN", token), ("TELEGRAM_CHAT_ID", chat)) if not value]
        log(f"Telegram not sent: {', '.join(missing)} not set")
        return
    try:
        params = {"chat_id": chat, "text": text, "disable_web_page_preview": "false" if preview else "true"}
        try:
            telegram_call("sendMessage", params)
        except urllib.error.HTTPError:
            raise
        except Exception as e:          # a dropped connection (5 Dec 2026: "Connection reset by peer"): once more
            log(f"Telegram: {e} - trying again")
            time.sleep(5)
            telegram_call("sendMessage", params)
        log("Telegram sent")
    except urllib.error.HTTPError as e:
        telegram_failed = True
        log(f"Telegram failed: {e.code} — {e.read().decode(errors='ignore')[:200]}")
    except Exception as e:
        telegram_failed = True
        log(f"Telegram failed: {e}")


def send_long(header, lines):
    """Telegram allows 4096 characters per message, so long lists are split."""
    message = header
    for line in lines:
        if len(message) + len(line) > 3900:
            send_telegram(message)
            message = header
        message += line + "\n"
    send_telegram(message)


def answer_replies(state):
    """Reply to messages like '12' or '3 7 15' with the eBay link of those card numbers."""
    token, chat = telegram_config()
    if not (token and chat):
        return
    try:
        updates = telegram_call("getUpdates", {"timeout": 0}).get("result", [])
    except Exception as e:
        log(f"Telegram replies not read: {e}")
        return
    if not updates:
        return

    cards = load_all()
    by_num = {entry["num"]: entry for entry in cards}
    for item in load_collection(cards):        # C1, C2... = the collection lines
        if item["entry"]:
            by_num[item["num"]] = item["entry"]
    for update in updates:
        message = update.get("message") or {}
        if str((message.get("chat") or {}).get("id")) != chat:
            continue   # only answer you, not anyone else who finds the bot
        text = message.get("text", "").strip()
        low = text.lower()
        if low.startswith(("own ", "bought ")):
            add_to_collection(text.split(None, 1)[1], cards, by_num, state)
            log(f"Answered reply: {text}")
            continue
        if low.startswith(("sold ", "remove ")):
            remove_from_collection(text.split(None, 1)[1], cards)
            log(f"Answered reply: {text}")
            continue
        if low.strip() in ("collection", "my collection", "owned"):
            send_collection(cards, state)
            log(f"Answered reply: {text}")
            continue
        if text.lower().strip() in ("deals", "deal", "alerts"):
            send_deals(cards, state)
            log(f"Answered reply: {text}")
            continue
        if re.fullmatch(r"grad(?:e|ing)(?:\s+(?:op|rb|riftbound|one piece|elite|mid|low))*", text.lower().strip()):
            send_grading(text.lower())
            log(f"Answered reply: {text}")
            continue
        if text.lower().startswith("list"):
            send_list(cards, state, text[4:].strip())
            log(f"Answered reply: {text}")
            continue
        numbers = [n.upper() for n in re.findall(r"\b(?:pb|[bsfpgcr])?\d+\b", text, re.I)]
        if not numbers:
            send_telegram("Reply with a number (e.g. 12, or 3 7 15, B4 for a booster box, S20 for a Sorcery Unique, "
                          "F3 for Frazetta art, P5 for a One Piece card, G5 for its PSA 10, PB2 for a One Piece box, "
                          "R7 for a Riftbound overnumbered card, C1 for your collection) "
                          "to get the eBay link.\nReply 'list' for everything, 'list cards', 'list boxes', "
                          "'list sorcery', 'list frazetta', 'list riftbound', or e.g. 'list goat' for one section.\n"
                          "Reply 'deals' for everything at/under its target price or 20%+ under market.\n"
                          "Reply 'grade' for the One Piece and Riftbound cards most worth sending to PSA, by price tier "
                          "(Elite £50+, Mid £5-50, Low under £5), or e.g. 'grade elite', 'grade op mid'.\n"
                          "Collection: 'own S12 £40' (any number), 'own Sorcery | Aino | Beta | Foil | £25' "
                          "(any Sorcery card), 'sold C3', 'collection' for what it's worth now.")
            continue
        lines = []
        for n in numbers[:10]:
            entry = by_num.get(n)
            if not entry:
                lines.append(f"{n}: nothing with that number")
                continue
            offer = state.get(entry["key"])
            if not offer:
                lines.append(f"{n}. {entry['label']}: no listing found at the last check")
                continue
            checked = offer.get("checked", "")[11:16]
            lines.append(f"{n}. {entry['label']} — £{offer['price']:.2f} (at {checked})\n"
                         f"{offer['title']}\n{offer['url']}")
        send_telegram("\n\n".join(lines), preview=len(lines) == 1)
        log(f"Answered reply: {' '.join(numbers[:10])}")

    # tell Telegram these messages are handled, so they are not answered again next time
    try:
        telegram_call("getUpdates", {"offset": updates[-1]["update_id"] + 1, "timeout": 0})
    except Exception as e:
        log(f"Telegram confirm failed: {e}")


def send_list(cards, state, section_filter=""):
    """Full numbered list with the latest prices, optionally only sections containing the filter word."""
    lines, section_shown = [], None
    word = section_filter.lower()
    kinds = {"cards": "card", "card": "card", "yugioh": "card", "boxes": "box", "box": "box", "mtg": "box",
             "sorcery": "sorcery", "uniques": "sorcery", "frazetta": "frazetta", "onepiece": "opcard",
             "one piece": "opcard", "op": "opcard", "graded": "opgraded", "psa": "opgraded",
             "opboxes": "opbox", "op boxes": "opbox", "riftbound": "rbcard", "rb": "rbcard"}
    for entry in cards:
        if word in kinds:
            if entry["kind"] != kinds[word]:
                continue
        elif word and word not in entry["section"].lower():
            continue
        if entry["section"] != section_shown:
            lines.append(f"\n{entry['section']}")
            section_shown = entry["section"]
        offer = state.get(entry["key"])
        price = f"£{offer['price']:.2f}" if offer else "none found"
        lines.append(f"{entry['num']}. {entry['label']}: {price}")
    if not lines:
        send_telegram(f"No section matches '{section_filter}'.")
        return
    send_long("Latest prices\n", lines + ["\nReply with a number for the eBay link."])


def value_of(entry, state, markets):
    """(value in £, where from): the market price, else the cheapest eBay listing now."""
    if entry and entry["key"] in markets:
        return markets[entry["key"]]
    offer = state.get(entry["key"]) if entry else None
    return (offer["price"], "eBay") if offer else (None, "")


def add_to_collection(text, cards, by_num, state):
    """'S12 £40' (any watched number) or 'Sorcery | Aino | Beta | Foil | £25' (any Sorcery card)."""
    m = re.fullmatch(r"\s*((?:pb|[bsfpgcr])?\d+)\s+£?\s*(\d+(?:\.\d+)?)\s*", text, re.I)
    today = datetime.now().strftime("%Y-%m-%d")
    if m:
        entry = by_num.get(m[1].upper())
        if not entry:
            send_telegram(f"{m[1].upper()}: nothing with that number.")
            return
        line = f"{COLLECTION_TAGS[entry['kind']]} | {entry['key'].removesuffix(' | ' + OP_GRADED)} | £{float(m[2]):g} | {today}"
    else:
        parsed = parse_collection_line(text if re.search(r"\|\s*£", text) else "")
        entry = sorcery_entry(parsed[1], "") if parsed and parsed[0] == "sorcery" else None
        if not entry:
            send_telegram("Didn't get that. Send e.g. 'own S12 £40' (a watched number) or "
                          "'own Sorcery | Aino | Beta | Foil | £25' (any Sorcery card: Alpha, Beta, "
                          "Arthurian Legends, Gothic or Dragonlord; Standard or Foil).")
            return
        entry = next((e for e in cards if e["key"] == entry["key"]), entry)
        line = f"Sorcery | {entry['key']} | £{parsed[2]:g} | {today}"
    text_now = COLLECTION_FILE.read_text(encoding="utf-8") if COLLECTION_FILE.exists() else COLLECTION_HEADER
    text_now = text_now if text_now.endswith("\n") else text_now + "\n"
    COLLECTION_FILE.write_text(text_now + line + "\n", encoding="utf-8")
    num = load_collection(cards)[-1]["num"]
    value, source = value_of(entry, state, market_prices(cards))
    now = f"{source} £{value:.2f}" if value else "no price yet - it will be checked at the next price check"
    send_telegram(f"Added {num}: {entry['label']}, paid £{float(m[2] if m else parsed[2]):.2f}.\nNow: {now}.\n"
                  "Reply 'collection' to see everything, 'sold " + num + "' to remove it.")


def remove_from_collection(text, cards):
    m = re.fullmatch(r"\s*c?(\d+)\s*", text, re.I)
    items = load_collection(cards)
    if not m or not 1 <= int(m[1]) <= len(items):
        send_telegram(f"Send e.g. 'sold C3' (your collection has C1 to C{len(items)}).")
        return
    item = items[int(m[1]) - 1]
    lines = COLLECTION_FILE.read_text(encoding="utf-8").splitlines()
    lines.remove(item["line"])
    COLLECTION_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    label = item["entry"]["label"] if item["entry"] else item["key"]
    send_telegram(f"Removed {item['num']}: {label} (paid £{item['paid']:.2f}). Numbers after it moved up by one.")


def send_collection(cards, state):
    items = load_collection(cards)
    if not items:
        send_telegram("Your collection is empty. Add with e.g. 'own S12 £40' or 'own Sorcery | Aino | Beta | Foil | £25'.")
        return
    markets, lines, paid, worth, unpriced = market_prices(cards), [], 0.0, 0.0, 0
    for item in items:
        value, source = value_of(item["entry"], state, markets)
        label = item["entry"]["label"] if item["entry"] else item["key"]
        if value is None:
            unpriced += 1
            lines.append(f"{item['num']}. {label}: paid £{item['paid']:.2f} · no price yet")
            continue
        paid += item["paid"]      # totals compare only items that have a price now
        worth += value
        gain = value - item["paid"]
        lines.append(f"{item['num']}. {label}: paid £{item['paid']:.2f} · now £{value:.2f} ({source}) "
                     f"{'▲' if gain >= 0 else '▼'}£{abs(gain):.2f}")
    total = worth - paid
    send_long(f"Your collection: {len(items)} items. Paid £{paid:.2f}, worth £{worth:.2f} now "
              f"({'+' if total >= 0 else '-'}£{abs(total):.2f})"
              + (f" - {unpriced} without a price yet, not counted" if unpriced else "") + "\n",
              lines + ["\nWorth = Cardmarket trend, else TCGplayer, else the cheapest eBay listing now."])


def send_deals(cards, state):
    """Everything listed now at/under its target or DEAL or less of the market price, best deal first."""
    markets, rows = market_prices(cards), []
    for entry in cards:
        offer = state.get(entry["key"])
        if not offer:
            continue
        reasons, price = [], offer["price"]
        if entry.get("target") and price <= entry["target"]:
            reasons.append(f"🎯 £{entry['target']:g}")
        market = markets.get(entry["key"])
        ratio = price / market[0] if market else 1
        if market and market[0] >= ALERT_MIN_PRICE and ratio <= DEAL:
            reasons.append(f"💰 {1 - ratio:.0%} under {market[1]} £{market[0]:.2f}")
        if reasons:
            rows.append((ratio, f"{entry['num']}. {entry['label']}: £{price:.2f} · {' · '.join(reasons)}"))
    if not rows:
        send_telegram("Nothing is at/under its target or 20%+ under market right now.")
        return
    send_long(f"{len(rows)} deals now\n", [r for _, r in sorted(rows)] + ["\nReply a number for the link."])


def send_grading(text):
    """The best grading scores (see grading.py): top 5 per price tier, One Piece and/or Riftbound.
    'grade elite' / 'grade mid' / 'grade low': that tier only (top 10)."""
    import grading
    words = set(text.split())
    games = ([("onepiece", "One Piece")] if "rb" not in words and "riftbound" not in words else []) + \
            ([("riftbound", "Riftbound")] if "op" not in words and "one" not in words else [])
    tiers = [t for t in grading.TIERS if t[0] in words] or grading.TIERS
    lines, data = [], {}
    for game, name in games:
        for tier, tier_name, _ in tiers:
            best, data = grading.top(DATA_DIR, game, tier, 10 if len(tiers) == 1 else 5)
            if not best and game == "riftbound" and tier == "low":
                continue                                # no Riftbound overnumbered card is that cheap
            lines.append(f"\n{name} · {tier_name}")
            for c in best:
                m = c["metrics"]
                if c.get("score") is not None:      # with pop numbers (PSA, else CGC via PriceCharting)
                    lines.append(f"{c['num']}. {c['label']}: {c['score']:.0f} (no pop {c['score0']:.0f}) · "
                                 f"EV {'-' * (m['ev'] < 0)}£{abs(m['ev']):.0f} (ROI {m['roi']:.0%}) · "
                                 f"{c['pop']['source']} gem {m['gem']:.0%} · PSA 10 £{c['psa10']['low']:.0f}")
                else:
                    lines.append(f"{c['num']}. {c['label']}: no pop · {c['score0']:.0f} without pop · "
                                 f"EV {'-' * (m['ev0'] < 0)}£{abs(m['ev0']):.0f} at "
                                 f"{grading.DEFAULTS['assumed_gem']:.0%} gem · PSA 10 £{c['psa10']['low']:.0f}")
            if not best:
                lines.append("no scores yet (a card needs a PSA 10 listed on eBay)")
    lines.append(f"\nDefault costs; change them on the grading page: https://{REPO_PAGES}/grading.html")
    send_long(f"🎓 Grading scores ({(data.get('updated') or 'not yet')[:10]})\n", lines)


def describe(offer):
    postage = "postage unknown" if offer["postage"] is None else f"incl. £{offer['postage']:.2f} postage"
    return f"£{offer['price']:.2f} ({postage}) — {offer['title']} [{offer['seller']}]"


# ---------------- main loop ----------------
def fetch_offer(entry):
    """Returns (offer, error text). Runs in parallel threads."""
    time.sleep(random.uniform(*DELAY_BETWEEN_CARDS))
    try:
        return cheapest_listing(entry), None
    except urllib.error.HTTPError as e:
        log(f"{entry['label']}: eBay error {e.code} — {e.read().decode(errors='ignore')[:300]}")
        return None, f"eBay error {e.code}"
    except Exception as e:
        log(f"{entry['label']}: error — {e}")
        return None, "error"


def run_pass(state):
    cards = load_all()
    get_token()
    for entry in cards:         # fill the card-name cache first (one file, so not in parallel)
        if entry["kind"] == "card" and not entry["code"]:
            longer_names(entry["name"])
    import grading
    full = grading.full_check_due(DATA_DIR)     # once a day: One Piece from £1, PSA copies, grading data
    log("Full check (once a day): One Piece from £1, PSA copies, grading data" if full else
        f"Quick check: One Piece from £{OP_PRICE_BANDS[0][0]}, no PSA copies")
    by_key = search_all(cards, full)
    if full:
        grading.mark_full_check(DATA_DIR)
    cards = [c for c in cards if c["key"] in by_key]     # PSA 10 lines are only checked on a full check

    drops, rises, new, gone, errors, alerts = [], [], [], [], [], []
    found = 0
    lows, markets = lowest_ever(), market_prices(cards)
    for entry in cards:
        offer, error = by_key[entry["key"]]
        label, key, number = entry["label"], entry["key"], entry["num"]
        if error:
            errors.append(f"{number}. {label}: {error}")
            continue
        prev = state.get(key)
        if (not full and entry["kind"] == "opcard" and prev and prev["price"] < OP_PRICE_BANDS[0][0]
                and (offer is None or offer["price"] > prev["price"])):
            continue     # cheaper than a quick check looks: wait for the next full check
        if offer is None:
            log(f"{label}: no UK Buy It Now listings")
            if prev:
                gone.append(f"{number}. {label} (was £{prev['price']:.2f})")
                add_history(key, None, prev)
                state.pop(key)
            continue

        found += 1
        edition = " 1st" if entry["kind"] == "card" and offer["first_edition"] else ""
        if prev is None:
            new.append(f"{number}. {label}: £{offer['price']:.2f}{edition}")
        elif offer["price"] < prev["price"]:
            drops.append(f"{number}. {label}: £{offer['price']:.2f}{edition} (was £{prev['price']:.2f})")
        elif offer["price"] > prev["price"]:
            rises.append(f"{number}. {label}: £{offer['price']:.2f}{edition} (was £{prev['price']:.2f})")
        log(f"{label}: {describe(offer)}")
        reasons = alert_reasons(entry, offer, prev, lows, markets)
        if reasons:
            was = f" (was £{prev['price']:.2f})" if prev else ""
            alerts.append(f"{number}. {label}: £{offer['price']:.2f}{edition}{was}\n"
                          f"   {' · '.join(reasons)}\n   {offer['url']}")
        if prev is None or offer["price"] != prev["price"]:
            add_history(key, offer, prev)
        offer["checked"] = datetime.now().isoformat(timespec="seconds")
        state[key] = offer
    save_state(state)

    when = f"{datetime.now():%d %b %H:%M}"
    if ALERTS_ONLY:
        # only alerts (and errors) are sent; the website and 'list' have everything else
        if alerts or errors:
            lines = ([f"\n{a}" for a in alerts]
                     + (["\n⚠️ eBay's daily search limit is used up - no prices until it resets (08:00 UK)"]
                        if errors and all("429" in e for e in errors)
                        else [f"\n⚠️ Errors: {len(errors)}"] + errors[:10] if errors else [])
                     + ["\nReply a number for details, 'deals' for everything under market or target."])
            send_long(f"🔔 eBay {when} — {len(alerts)} alert{'s' * (len(alerts) != 1)}\n", lines)
        else:
            log(f"No alerts ({len(drops)} drops, {len(new)} new) - nothing sent to Telegram")
    else:
        lines = ([f"\n🔔 Alerts"] + alerts if alerts else [])
        for title, items in (("🔻 Price drops", drops), ("🔺 Price rises", rises),
                             ("🆕 Now listed", new), ("❌ No longer listed", gone), ("⚠️ Errors", errors)):
            if not items:
                continue
            if len(items) > 25:
                lines.append(f"\n{title}: {len(items)} (reply 'list' to see them)")
            else:
                lines.append(f"\n{title}")
                lines.extend(items)
        if not lines:
            lines.append("\nNo price changes.")
        lines.append("\nReply a number for the link, or 'list' for all prices.")
        send_long(f"eBay check {when} — {found} of {len(cards)} listed\n", lines)

    if REFERENCES:
        try:
            import references
            references.update([c for c in cards if c["kind"] == "card"], DATA_DIR, CARDMARKET_IDS_FILE, log,
                              boxes=[c for c in cards if c["kind"] == "box"],
                              sorcery=[c for c in cards if c["kind"] == "sorcery"],
                              frazetta=[c for c in cards if c["kind"] == "frazetta"],
                              onepiece=[c for c in cards if c["kind"] in ("opcard", "opbox")],
                              riftbound=[c for c in cards if c["kind"] == "rbcard"])
        except Exception as e:     # reference prices are extra - never stop the eBay check
            log(f"references: failed - {e}")

    log(f"eBay calls left today: {ebay_calls_left()[1]}")

    if full:
        try:       # after references, so today's TCGplayer prices are in
            grading.update(load_all(), POOLS, DATA_DIR, log, sys.modules[__name__])
        except Exception as e:     # grading data is extra too
            log(f"grading: failed - {e!r}")


def too_soon():
    """True if the last check started less than MIN_GAP_MIN minutes ago."""
    try:
        last = datetime.fromisoformat(LAST_CHECK_FILE.read_text().strip())
    except (OSError, ValueError):
        return False
    minutes = (datetime.now() - last).total_seconds() / 60
    if minutes < MIN_GAP_MIN:
        log(f"Skipped: the last check was {minutes:.0f} min ago (less than {MIN_GAP_MIN}). "
            "Probably a duplicate start - use --force to check anyway.")
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    ap.add_argument("--replies", action="store_true", help="only answer Telegram replies and exit")
    ap.add_argument("--force", action="store_true", help="check even if the last check was recent")
    ap.add_argument("--psa-now", action="store_true",
                    help="only the PSA searches and PSA lookups (grading page), saved to DATA_DIR")
    ap.add_argument("--dry-run", choices=["cards", "boxes", "sorcery", "frazetta", "onepiece", "opboxes",
                                          "riftbound", "collection", "grading", "psa-probe", "all"],
                    help="search eBay and print the cheapest match for each line; saves and sends nothing")
    args = ap.parse_args()

    if args.psa_now:
        import grading
        get_token()
        pools = {}
        for game, name, query, index in (("onepiece", "One Piece PSA", OP_GRADED_QUERY, op_codes_in),
                                         ("riftbound", "Riftbound PSA", RB_GRADED_QUERY,
                                          lambda title: set(RB_NUMBER_RE.findall(title)))):
            by_code = {}
            try:
                read_bands(name, query, [(1, None)], by_code, set(), index)
                pools[game] = (by_code, None)
            except Exception as e:
                log(f"{name}: error - {e}")
                pools[game] = (None, "error")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        grading.psa_now(load_op_cards() + load_rb_cards(), pools, DATA_DIR, log, sys.modules[__name__])
        log(f"eBay calls left today: {ebay_calls_left()[1]}")
        return

    if args.dry_run == "psa-probe":
        # what PSA answers from here, to tell a wrong path from a refused token (tokens are never printed)
        import grading
        cert = "92644652"           # a PSA 10 Portgas.D.Ace OP03-001 listed on eBay (cert in its title)
        tokens = {n: os.getenv(n, "").strip() for n in grading.PSA_TOKEN_NAMES}
        tries = [("made-up path, no token", "cert/NoSuchMethod/1", None),
                 ("cert path, no token", f"cert/GetByCertNumber/{cert}", None),
                 ("cert path, made-up token", f"cert/GetByCertNumber/{cert}", "bearer madeup123")]
        for n, t in tokens.items():
            if t:
                tries += [(f"cert path, {n} as 'bearer'", f"cert/GetByCertNumber/{cert}", f"bearer {t}"),
                          (f"cert path, {n} as 'Bearer'", f"cert/GetByCertNumber/{cert}", f"Bearer {t}")]
            else:
                log(f"{n} not set")
        for label, path, auth in tries:
            headers = {"Accept": "application/json", **({"Authorization": auth} if auth else {})}
            try:
                with urllib.request.urlopen(urllib.request.Request(f"{grading.PSA_API}/{path}", headers=headers),
                                            timeout=30) as r:
                    code, body = r.status, r.read().decode(errors="ignore")
            except urllib.error.HTTPError as e:
                code, body = e.code, e.read().decode(errors="ignore")
            except Exception as e:
                code, body = "-", repr(e)
            log(f"PSA {label}: {code} {body[:300]}")
        return

    if args.dry_run == "grading":
        # the full check's One Piece + Riftbound searches and grading data, into DATA_DIR (not the data branch)
        import grading
        entries = load_op_cards() + load_rb_cards()
        get_token()
        found = search_all(entries, full=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        grading.update(entries, POOLS, DATA_DIR, log, sys.modules[__name__])
        cards = json.loads((DATA_DIR / grading.OUT_FILE).read_text())["cards"]
        for game in ("onepiece", "riftbound"):
            g = [c for c in cards if c["game"] == game]
            log(f"{game}: {len(g)} cards; listed raw {sum(1 for c in g if c['raw']['listed'])}, "
                f"PSA 10 {sum(1 for c in g if c['psa10']['listed'])}, PSA 9 {sum(1 for c in g if c['psa9']['listed'])}; "
                f"listings raw {sum(c['raw']['listed'] or 0 for c in g)}, PSA 10 "
                f"{sum(c['psa10']['listed'] or 0 for c in g)}, PSA 9 {sum(c['psa9']['listed'] or 0 for c in g)}")
        log(f"eBay calls left today: {ebay_calls_left()[1]}")
        priced = sum(1 for e in entries if e["kind"] == "opcard" and found[e["key"]][0])
        log(f"One Piece lines with a price: {priced} of {sum(1 for e in entries if e['kind'] == 'opcard')}")
        return

    if args.dry_run:
        entries = {"cards": load_cards, "boxes": load_boxes, "sorcery": load_sorcery, "frazetta": load_frazetta,
                   "onepiece": load_op_cards, "opboxes": load_op_boxes, "riftbound": load_rb_cards, "all": load_all,
                   "collection": lambda: [i["entry"] for i in load_collection(load_all()) if i["entry"]]
                   }[args.dry_run]()
        entries = list({e["key"]: e for e in entries}.values())
        get_token()
        found = search_all(entries)
        for entry, (offer, error) in ((e, found[e["key"]]) for e in entries):
            result = error or (describe(offer) + f"\n      {offer['url']}" if offer else "no listing")
            print(f"{entry['num']:>4}. {entry['label']}: {result}", flush=True)
            if entry["kind"] == "box" and not offer and not error:
                # show what eBay returned without the condition filter, and why each was skipped
                type_query = "play" if entry["box"] == "play" else "(collector, collectors)"
                for new_only in (True, False):
                    items = search(f"{entry['ebay_names'][-1]} {type_query} booster", category=None,
                                   min_price=BOX_MIN_PRICE[entry["box"]], new_only=new_only)
                    print(f"      {len(items)} results{' (New only)' if new_only else ' (any condition)'}")
                    for item in items[:8]:
                        print(f"        £{item.get('price', {}).get('value')} [{item.get('condition')}] "
                              f"{why_not_box(item.get('title', ''), entry) or 'OK'} | {item.get('title')}")
        return

    state = load_state()
    answer_replies(state)
    if args.replies:
        sys.exit(1 if telegram_failed else 0)

    while True:
        if args.once and not args.force and too_soon():
            break
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LAST_CHECK_FILE.write_text(datetime.now().isoformat(timespec="seconds"))
        run_pass(state)
        if args.once:
            if telegram_failed:
                sys.exit("Telegram message could not be sent (see the 'Telegram failed' line above)")
            break
        wait = CHECK_INTERVAL_MIN * 60 + random.uniform(0, 120)
        log(f"next pass in {wait/60:.0f} min")
        time.sleep(wait)
        answer_replies(state)


if __name__ == "__main__":
    main()
