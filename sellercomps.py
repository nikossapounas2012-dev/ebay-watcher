"""PSA population numbers from SellerComps' free API, for the grading page.

PSA's own API only answers approved accounts, and PriceCharting has CGC counts but almost no PSA ones. SellerComps
(https://sellercomps.com/docs/marketplaces/psa) returns PSA's population of a whole set in one request; the free
plan (SELLERCOMPS_KEY secret) allows 100 requests a month. It is not an official PSA service.

Each watched card is looked up in the PSA set it was released in (the list's [section], e.g. "OP11 ..." for an
OP05-119 SP): same card number, a similar name, and the version's PSA "variety". No clear match = no numbers.
The numbers go in grading_state.json as PSA specs (these are PSA's own spec ids) and in psa_pop_history.csv, so
the grading page shows them like numbers read from PSA itself.

Run by the price check (.github/workflows/watch.yml) after every check; it works once a day and returns at once
on the day's later checks:  python sellercomps.py   (DATA_DIR = the data branch checkout)
A problem with SellerComps is only a warning: the numbers already saved stay, and it is tried again the next day.
"""
import csv
import difflib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import grading

API = "https://api.sellercomps.com"
KEY = os.getenv("SELLERCOMPS_KEY", "").strip()
SETS_FILE = "sellercomps_sets.json"   # {listed, last_run, left, sets: {code: [id, name, graded]}, pops: {code: {...}}}
# ~32 sets every REFRESH_DAYS + the list of sets every LIST_DAYS (~8 requests) stay under 100 requests a month
REFRESH_DAYS = 14
LIST_DAYS = 30
SETS_PER_RUN = 12          # a day: the first fill takes a few days
DELAY = 11                 # seconds between whole sets: SellerComps allows 6 a minute

OP_SET = re.compile(r"^One Piece (?:Starter Deck |Ultra Deck )?((?:OP|EB|ST|PRB)\d{2})-", re.I)
RB_SET = re.compile(r"^Riftbound: League of Legends ([A-Z]{3})-(?!.*Plated Legends)", re.I)
SECTION = re.compile(r"^(OP|EB|ST|PRB)-?(\d{2})\b", re.I)
# PSA's variety for each of our One Piece versions, best first ("" = the plain card)
VARIETIES = {
    "Alt Art": ["alternate art"],
    "Alt Art Manga": ["manga alternate art"],
    "Manga": ["manga alternate art", "gold manga alternate art"],
    "SP": ["special alternate art", "3rd anniversary-silver"],
    "Gold SP": ["3rd anniversary-gold"],
    "Wanted Poster": ["wanted alternate art"],
    "TR": ["treasure rare"],
    "Super Alt Art": ["super alternate art", "manga alternate art"],     # OP13's are "Manga" at PSA
    "Red Super Alt Art": ["red manga alternate art"],
    "SEC": [""],
    # "Full Art" (PRB01) is left out: PSA has "Holofoil" and "Jolly Roger Foil", and it isn't clear which it is
}


class Stop(Exception):
    """No more requests today (monthly limit, bad key, or SellerComps not answering)."""


def get(path, index, **params):
    req = urllib.request.Request(f"{API}{path}?" + urllib.parse.urlencode(params), headers={
        "Authorization": f"Bearer {KEY}", "User-Agent": "card-price-tracker"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            index["left"] = r.headers.get("x-usage-remaining")
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise Stop(f"SellerComps error {e.code} {e.read()[:200].decode(errors='ignore')}")
    except (OSError, ValueError) as e:
        raise Stop(f"SellerComps not read: {e!r}")


# ---------------- PSA's sets ----------------
def set_code(name):
    m = OP_SET.match(name) or RB_SET.match(name)
    return m.group(1).upper() if m else None


def list_sets(index):
    """{'OP05': [PSA heading id, name, cards graded]} for the English sets (the most graded when two fit)."""
    sets = {}
    for game in ("one-piece", "riftbound"):
        page = 1
        while True:
            d = get("/psa/sets", index, game=game, count=100, page=page)
            for s in d.get("items") or []:
                code, graded = set_code(s["name"]), int(s.get("gradedTotal") or 0)
                if code and (code not in sets or graded > sets[code][2]):
                    sets[code] = [s["headingId"], s["name"], graded]
            if not d.get("hasNextPage"):
                break
            page += 1
    return sets


def read_set(index, heading):
    """[[number, name, variety, spec, total, 10s, 9s]] of every card in a PSA set."""
    rows = []
    for i in get("/psa/set", index, headingId=heading).get("items") or []:
        pop = i.get("population") or {}
        grades = {g["grade"]: g["count"] for g in pop.get("grades") or []}
        rows.append([str(i.get("cardNumber") or ""), i.get("name") or "", i.get("variety") or "", int(i["specId"]),
                     int(pop.get("total") or 0), int(grades.get("10") or 0), int(grades.get("9") or 0)])
    if not rows:
        raise Stop(f"SellerComps: no cards in PSA set {heading}")
    return rows


# ---------------- matching ----------------
def entry_set(entry):
    if entry["kind"] == "rbcard":
        return entry["set"]
    m = SECTION.match(entry["section"])
    return (m.group(1) + m.group(2)).upper() if m else None


def plain(name):
    name = unicodedata.normalize("NFKD", name)
    return re.sub(r"[^a-z0-9]", "", name.lower())


def same_name(a, b):
    a, b = plain(a), plain(b)
    return a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= 0.75


def match(entry, rows):
    """(rank, PSA rows) of a card: one row, or two when PSA counts the corrected ("Errata") printing apart.
    rank: the place of PSA's variety in the version's list (0 = the version's own name). None = no clear match."""
    if entry["kind"] == "rbcard":
        number, varieties = entry["rb_number"], ["overnumber"]
    else:
        number, varieties = entry["op_code"].split("-")[-1], VARIETIES.get(entry["version"], [])
    same = [r for r in rows if r[0].isdigit() and int(r[0]) == int(number) and same_name(r[1], entry["name"])]
    home = entry.get("op_code", "").split("-")[0].lower()      # PRB02 has two Laws "002": PRB02's and "...-ST17"
    varieties = [f"{v}-{home}".lstrip("-") for v in varieties if home] + varieties
    for rank, variety in enumerate(varieties):
        hits = [r for r in same if r[2].lower() == variety]
        if len(hits) == 1:
            return rank, hits + [r for r in same if r[2].lower() == f"{variety}-errata".lstrip("-")]
        if hits:
            return None
    return None


def match_all(entries, pops):
    """{card key: PSA rows}. When two watched cards fit the same PSA card, the one whose own name it is keeps it;
    if that doesn't settle it, neither gets it."""
    users = {}
    for e in entries:
        hit = match(e, (pops.get(entry_set(e)) or {}).get("rows", []))
        if hit:
            users.setdefault(hit[1][0][3], []).append((hit[0], e["key"], hit[1]))
    out = {}
    for fits in users.values():
        best = min(rank for rank, _, _ in fits)
        first = [(key, rows) for rank, key, rows in fits if rank == best]
        if len(first) == 1:
            out[first[0][0]] = first[0][1]
    return out


# ---------------- the daily run ----------------
def read_sets(entries, index, today, log):
    sets = index.setdefault("sets", {})
    pops = index.setdefault("pops", {})
    if not sets or (today - date.fromisoformat(index["listed"])).days >= LIST_DAYS:
        index["sets"] = sets = list_sets(index)
        index["listed"] = today.isoformat()
    wanted = {entry_set(e) for e in entries} - {None}
    missing = sorted(c for c in wanted if c not in sets)
    if missing:
        log(f"SellerComps: no PSA set for {', '.join(missing)}")
    cutoff = (today - timedelta(days=REFRESH_DAYS)).isoformat()
    # never read first (the most graded sets first), then the oldest
    todo = sorted((c for c in wanted if c in sets and pops.get(c, {}).get("date", "") <= cutoff),
                  key=lambda c: (pops.get(c, {}).get("date", ""), -sets[c][2]))
    for n, code in enumerate(todo[:SETS_PER_RUN]):
        if n:
            time.sleep(DELAY)
        pops[code] = {"date": today.isoformat(), "rows": read_set(index, sets[code][0])}
    log(f"SellerComps: {min(len(todo), SETS_PER_RUN)} PSA sets read, {max(0, len(todo) - SETS_PER_RUN)} left for "
        f"the next days, {index.get('left')} requests left this month")


def save_pops(entries, index, state, data_dir, log):
    """The matched numbers into the grading state (as PSA specs) and the population history."""
    specs = state.setdefault("specs", {})
    history = []
    matches = match_all(entries, index.get("pops", {}))
    for e in entries:
        key, rows = e["key"], matches.get(e["key"])
        if not rows:
            if specs.get(key, {}).get("from") == "SellerComps":      # no longer a clear match
                del specs[key]
            continue
        when = index["pops"][entry_set(e)]["date"]
        old = specs.get(key, {}).get("pop") or {}
        if old.get("date", "") > when:                               # newer numbers from PSA itself
            continue
        pop = {"date": when, "total": sum(r[4] for r in rows), "g10": sum(r[5] for r in rows),
               "g9": sum(r[6] for r in rows)}
        specs[key] = {"spec": rows[0][3], "from": "SellerComps", "pop": pop,
                      "psa": " ".join([index["sets"][entry_set(e)][1], rows[0][0], rows[0][1], rows[0][2]]).strip()}
        if old.get("date") != when:
            history.append([when, key, rows[0][3], pop["total"], pop["g10"], pop["g9"]])
    if history:
        path = data_dir / grading.POP_FILE
        new_file = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["date", "card", "spec", "total", "grade10", "grade9"])
            writer.writerows(history)
    log(f"SellerComps: {len(matches)} of {len(entries)} watched cards have PSA numbers, {len(history)} new or updated")


def main():
    import ebay_watch as w
    from pricecharting import log
    if not KEY:
        print("SellerComps: SELLERCOMPS_KEY secret not set - no PSA numbers")
        return
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    index = grading.load_json(data_dir / SETS_FILE)
    today = date.today()
    if index.get("last_run") == today.isoformat() and "--force" not in sys.argv:
        print("SellerComps: already read today")
        return
    entries = [e for e in w.load_op_cards() + w.load_rb_cards() if e["kind"] in ("opcard", "rbcard")]
    entries = list({e["key"]: e for e in entries}.values())
    try:
        read_sets(entries, index, today, log)
    except Stop as e:
        print(f"::warning::{e} - the saved PSA numbers are kept", flush=True)
    index["last_run"] = today.isoformat()
    grading.save_json(data_dir / SETS_FILE, index)
    state = grading.load_json(data_dir / grading.STATE_FILE)
    save_pops(entries, index, state, data_dir, log)
    grading.save_json(data_dir / grading.STATE_FILE, state, indent=1)
    grading.build_page_data(entries, data_dir, state, log)


if __name__ == "__main__":
    sys.exit(main())
