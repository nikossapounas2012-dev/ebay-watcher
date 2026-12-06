"""
Grading data for One Piece and Riftbound cards: is a raw copy worth sending to PSA?

Runs once a day, on the first price check after eBay's daily limit resets (the "full" check, which also reads One Piece from £1
and every PSA copy on eBay). For every One Piece line (op_cards.txt) and Riftbound line (riftbound_cards.txt):

- eBay UK listings: how many ungraded / PSA 10 / PSA 9 copies are listed and the cheapest of each.
- Sales (an estimate): eBay doesn't give sold listings, so a listing that was there yesterday and is gone
  today counts as sold. Some were only taken down, so this is a rough guide, not a sales count.
- PSA population (needs the PSA_TOKEN secret; PSA_TOKEN2, a second account, is used when the first runs out): PSA's public API looks up a card by the certificate number of a
  slab, which eBay gives for graded listings ("Certification Number"). That gives PSA's id for the card (the
  spec), and the spec gives how many copies PSA has graded and how many got a 10 or 9. A few new cards are
  looked up each day (PSA_NEW_PER_DAY) and every card's numbers are refreshed about once a week.
- TCGplayer market price (from references.py) today and its 30 and 90-day averages.

The score (0-100) follows the formulas on the grading page (docs/grading.html), which can change the costs
and weights. Here they are worked out with DEFAULTS, for the Telegram 'grade' reply.

Saved in DATA_DIR:
    grading.json            everything the grading page shows
    grading_state.json      day of the last full check, PSA ids found so far, PSA calls made today
    grading_listings.json   today's eBay listings per card: ids (to spot the ones gone tomorrow), cheapest
    grading_history.csv     date, card, grade (raw / psa10 / psa9), listed, cheapest, gone since last time
                            (only rows with something listed or gone)
    psa_pop_history.csv     date, card, spec, total graded, PSA 10s, PSA 9s
"""

import csv
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

DATA_DIR = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent))
STATE_FILE = "grading_state.json"
LISTINGS_FILE = "grading_listings.json"
HISTORY_FILE = "grading_history.csv"
POP_FILE = "psa_pop_history.csv"
OUT_FILE = "grading.json"

PSA_API = "https://api.psacard.com/publicapi"
PSA_DAILY_CALLS = 95       # per PSA account: PSA allows 100 calls a day ("maximum admitted 100 per Day")
PSA_NEW_PER_DAY = 40       # per PSA account: new cards looked up a day, 1 eBay call + 2 PSA calls each
PSA_TOKEN_NAMES = ("PSA_TOKEN", "PSA_TOKEN2")   # the user's PSA accounts; the next is used when one runs out
PSA_REFRESH_DAYS = 7       # population numbers older than this are looked up again
# eBay listing lookups for PSA certificates only when at least this many eBay calls are left today, i.e. on the
# full check just after eBay's reset (~4,500 left), never later in the day when the checks need them all
EBAY_RESET_HOUR = 8      # eBay's daily call limit resets at 08:00 UTC
EBAY_RESERVE = 3500
EBAY_ITEM_URL = "https://api.ebay.com/buy/browse/v1/item/"

# the grading page starts with these (and can change them); EV and score here use them too
DEFAULTS = {
    "grading_fee": 20.0,     # £ per card (PSA's cheapest tier, in pounds)
    "postage": 6.0,          # £ per card: tracked postage to PSA and back, insurance
    "vat": 0.20,             # import VAT/duty on the way back, as a share of the grading fee
    "sell_fee": 0.13,        # eBay's fee when the slab sells
    "ask_discount": 0.10,    # slabs sell for about this much under the cheapest listing
    "assumed_gem": 0.40,     # the score without pop numbers takes every card's gem rate to be this
    "weights": {"roi": 0.35, "str": 0.25, "mult": 0.15, "pop": 0.15, "growth": 0.10},
}
GRADES = ("raw", "psa10", "psa9")
# price tiers (£, a raw copy: TCGplayer market price, else the cheapest UK eBay listing). Scores are ranked
# within a game and tier, so a £2 card is compared with other £2 cards. Same split on both web pages.
TIERS = [("elite", "Elite £50+", 50), ("mid", "Mid £5-50", 5), ("low", "Low under £5", 0)]
MIN_SALES_DAYS = 7         # days of listings before the sales estimate is shown


def ebay_day():
    """eBay's day: its call limit resets at 08:00 UTC (07:00 in summer), so the full check is the first
    check after that, when nearly all of the day's 5,000 calls are left."""
    return (datetime.now(timezone.utc) - timedelta(hours=EBAY_RESET_HOUR)).date().isoformat()


def full_check_due(data_dir=DATA_DIR):
    """True once a day: the first check of a new eBay day reads everything and saves the grading data."""
    return load_json(Path(data_dir) / STATE_FILE).get("last_full") != ebay_day()


def mark_full_check(data_dir=DATA_DIR):
    """Called as soon as a full check has searched, even if the rest fails, so a failure never makes every
    check a full one (that would use up eBay's daily limit)."""
    path = Path(data_dir) / STATE_FILE
    state = load_json(path)
    state["last_full"] = ebay_day()
    save_json(path, state)


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_json(path, value, indent=None):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, indent=indent), encoding="utf-8")


def later_than_op13(entry):
    """One Piece sets after OP13 (OP14-EB04 and on); the page hides them unless asked."""
    m = re.match(r"(OP|EB|PRB)(\d+)", entry.get("op_code", ""))
    return bool(m) and int(m[2]) > {"OP": 13, "EB": 2, "PRB": 2}[m[1]]


# ---------------- eBay listings per card ----------------
def card_listings(entries, pools, w):
    """{key: {grade: [items]}} for every card whose game's listings were read without errors."""
    out = {}
    versions = {}
    for e in entries:
        if e["kind"] == "opcard":
            versions.setdefault(e["op_code"], set()).add(e["version"])
    floors = w.op_price_floors([e for e in entries if e["kind"] == "opcard"])   # other versions, cheaper
    for e in entries:
        game = "onepiece" if e["kind"] == "opcard" else "riftbound"
        by_code, error = pools.get(game, (None, "not read"))
        if error:
            continue
        if game == "onepiece":
            items = by_code.get(e["op_code"], [])
            match = lambda t, g: w.op_card_matches(t, e, versions[e["op_code"]], g)
        else:
            items = by_code.get(e["rb_number"], [])
            match = lambda t, g: w.rb_card_matches(t, e, g)
        floor = floors.get(e["key"], 0)
        out[e["key"]] = {grade: [i for i in items if match(i.get("title", ""), g)
                                 and (price_of(i, w) or 0) >= floor]
                         for grade, g in (("raw", None), ("psa10", 10), ("psa9", 9))}
    return out


def price_of(item, w):
    p = item.get("price") or {}
    if p.get("currency") != "GBP":
        return None
    return round(float(p["value"]) + (w.shipping_cost(item) or 0.0), 2)


def save_listings(entries, pools, data_dir, w, log):
    """Saves today's listing counts and how many of yesterday's listings are gone (sold, probably).
    Returns {key: {grade: cheapest item}} for the PSA lookups."""
    found = card_listings(entries, pools, w)
    today = date.today().isoformat()
    path = data_dir / LISTINGS_FILE
    before = load_json(path)
    read_today = {i.get("itemId") for game in ("onepiece", "riftbound")
                  for items in (pools.get(game, (None, None))[0] or {}).values() for i in items}
    rows, snapshot, cheapest = [], {}, {}
    for key, grades in found.items():
        snapshot[key] = {}
        cheapest[key] = {}
        for grade in GRADES:
            items = [i for i in grades[grade] if price_of(i, w) is not None]
            ids = sorted(i["itemId"] for i in items)
            low = min(items, key=lambda i: price_of(i, w)) if items else None
            cheapest[key][grade] = low
            snapshot[key][grade] = {"ids": ids, "low": price_of(low, w) if low else None}
            # gone = listed at the last full check, not in any of today's listings (not just this card's)
            prev = ((before.get("cards", {}).get(key) or {}).get(grade) or {}).get("ids")
            gone = "" if prev is None else sum(1 for i in prev if i not in read_today)
            if ids or gone:          # rows of nothing listed and nothing gone are left out
                rows.append([today, key, grade, len(ids), price_of(low, w) if low else "", gone])
    if not found:
        log("grading: no One Piece / Riftbound listings read - nothing saved")
        return {}
    history = data_dir / HISTORY_FILE
    new_file = not history.exists()
    with history.open("a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["date", "card", "grade", "listed", "low", "gone"])
        writer.writerows(rows)
    # games not read today keep yesterday's ids, so tomorrow still compares with something
    cards = {**before.get("cards", {}), **snapshot}
    save_json(path, {"date": today, "since": before.get("since", today), "cards": cards})
    log(f"grading: listings saved for {len(found)} cards")
    return cheapest


# ---------------- PSA ----------------
class PSAStop(Exception):
    """PSA refused (bad token, daily limit): no more PSA calls today."""


def psa_tokens():
    """The PSA tokens that are set, in order."""
    return [t for t in (os.getenv(n, "").strip() for n in PSA_TOKEN_NAMES) if t]


def psa_get(path, state):
    """One PSA call with the first account that still has calls today; an account PSA refuses (daily limit,
    bad token) is skipped for the rest of the day and the call is tried with the next one."""
    tokens = psa_tokens()
    calls = state.setdefault("psa_calls", {})
    if calls.get("date") != date.today().isoformat() or "per" not in calls:
        calls.clear()
        calls.update(date=date.today().isoformat(), n=0, per=[0] * len(PSA_TOKEN_NAMES), out=[])
    errors = []
    for i, token in enumerate(tokens):
        if i in calls["out"] or calls["per"][i] >= PSA_DAILY_CALLS:
            continue
        calls["per"][i] += 1
        calls["n"] += 1
        req = urllib.request.Request(f"{PSA_API}/{path}", headers={"Authorization": f"bearer {token}",
                                                                    "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")[:200]
            # PSA answers 500 for a bad token, 403 for an account not allowed, and the daily limit as
            # "API calls quota exceeded! maximum admitted 100 per Day"
            if e.code in (401, 403, 429, 500) or "quota" in body.lower():
                calls["out"].append(i)
                errors.append(f"account {i + 1}: PSA error {e.code} {re.sub(r'<[^>]+>', '', body).strip()}")
                continue
            raise
    raise PSAStop("; ".join(errors) or f"{PSA_DAILY_CALLS} PSA calls made today on every account")


def find_key(value, key):
    """The first dict under value that has key (PSA wraps its answers differently per endpoint)."""
    if isinstance(value, dict):
        if key in value:
            return value
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            found = find_key(v, key)
            if found is not None:
                return found
    return None


def cert_number(item, w):
    """The PSA certificate number eBay shows for a graded listing (1 eBay call)."""
    req = urllib.request.Request(EBAY_ITEM_URL + urllib.parse.quote(item["itemId"]), headers={
        "Authorization": f"Bearer {w.get_token()}", "X-EBAY-C-MARKETPLACE-ID": w.MARKETPLACE})
    with urllib.request.urlopen(req, timeout=30) as r:
        body = json.load(r)
    for d in body.get("conditionDescriptors") or []:
        if "cert" in d.get("name", "").lower():
            values = [v.get("content", "") for v in d.get("values") or []]
            digits = re.sub(r"\D", "", values[0]) if values else ""
            return digits or None
    return None


def card_number_fits(entry, psa_number):
    """PSA's card number for the slab has this card's number (OP13-118 -> 118, OGN-299/298 -> 299)."""
    number = entry["op_code"].split("-")[-1] if entry["kind"] == "opcard" else entry["rb_number"]
    return bool(re.search(rf"(?<!\d)0*{int(number)}(?!\d)", psa_number or ""))


def refresh_pop(key, spec, state, today, rows):
    body = psa_get(f"pop/GetPSASpecPopulation/{spec['spec']}", state)
    pop = find_key(body, "Total")
    if not pop:
        spec["pop_error"] = "no population data"
        return
    spec["pop"] = {"date": today, "total": int(pop.get("Total") or 0),
                   "g10": int(pop.get("Grade10") or 0), "g9": int(pop.get("Grade9") or 0)}
    spec.pop("pop_error", None)
    rows.append([today, key, spec["spec"], spec["pop"]["total"], spec["pop"]["g10"], spec["pop"]["g9"]])


def update_psa(entries, cheapest, data_dir, state, w, log, force=False):
    """Finds PSA's spec for a few more cards and refreshes the oldest population numbers.
    force: look up new cards whatever eBay's count says (a PSA-only run, started by hand)."""
    if not psa_tokens():
        state["psa_status"] = "PSA_TOKEN secret not set - no population numbers"
        log("grading: " + state["psa_status"])
        return
    specs = state.setdefault("specs", {})
    tried = state.setdefault("tried_certs", {})
    today = date.today().isoformat()
    by_key = {e["key"]: e for e in entries}
    rows, new, refreshed = [], 0, 0
    left, _ = w.ebay_calls_left()
    # eBay's count lags behind its daily reset: at 08:03 on 5 Dec 2026 it still said 460 left (yesterday's
    # count) though the reset had passed. The full check is the first check after the reset, so the day's
    # calls are still almost all there; the reserve only matters for a full check that runs late in the day.
    fresh = datetime.now(timezone.utc).hour in (EBAY_RESET_HOUR, EBAY_RESET_HOUR + 1)
    lookups = PSA_NEW_PER_DAY * len(psa_tokens()) if force or fresh or left is None or left - PSA_NEW_PER_DAY >= EBAY_RESERVE else 0
    if not lookups:
        log(f"grading: only {left} eBay calls left today - no new PSA cards looked up")
    try:
        # 1. new cards: those with a PSA slab listed, dearest PSA 10 first (most worth knowing about)
        todo = [k for k in cheapest if k not in specs and k in by_key
                and (cheapest[k].get("psa10") or cheapest[k].get("psa9"))]
        todo.sort(key=lambda k: -(price_of(cheapest[k].get("psa10") or cheapest[k]["psa9"], w) or 0))
        for key in todo[:lookups]:
            entry = by_key[key]
            # a slab not tried before (a listing whose cert was missing or for another card is not retried)
            item = next((i for i in (cheapest[key].get("psa10"), cheapest[key].get("psa9"))
                         if i and i["itemId"] not in tried.get(key, [])), None)
            if not item:
                continue
            tried.setdefault(key, []).append(item["itemId"])
            cert = cert_number(item, w)
            if not cert:
                continue
            body = psa_get(f"cert/GetByCertNumber/{cert}", state)
            c = find_key(body, "SpecID")
            if not c or not c.get("SpecID"):
                continue
            if not card_number_fits(entry, str(c.get("CardNumber", ""))):
                log(f"grading: PSA cert {cert} is card {c.get('CardNumber')} ({c.get('Subject')}), "
                    f"not {entry['label']} - skipped")
                continue
            specs[key] = {"spec": c["SpecID"], "cert": cert, "found": today,
                          "psa": " ".join(str(c.get(f) or "") for f in ("Year", "Brand", "CardNumber",
                                                                          "Subject", "Variety")).strip()}
            refresh_pop(key, specs[key], state, today, rows)
            new += 1
        # 2. population numbers more than a week old, oldest first
        old = sorted((s.get("pop", {}).get("date", ""), k) for k, s in specs.items())
        cutoff = (date.today() - timedelta(days=PSA_REFRESH_DAYS)).isoformat()
        for when, key in old:
            if when > cutoff:
                break
            refresh_pop(key, specs[key], state, today, rows)
            refreshed += 1
        state["psa_status"] = "ok"
    except PSAStop as e:
        state["psa_status"] = str(e)
        log(f"grading: PSA stopped - {e}")
    except Exception as e:
        state["psa_status"] = f"error: {e!r}"
        log(f"grading: PSA error - {e!r}")
    finally:
        if rows:
            path = data_dir / POP_FILE
            new_file = not path.exists()
            with path.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if new_file:
                    writer.writerow(["date", "card", "spec", "total", "grade10", "grade9"])
                writer.writerows(rows)
        log(f"grading: PSA - {new} new cards found, {refreshed} refreshed, "
            f"{state.get('psa_calls', {}).get('n', 0)} PSA calls today, {len(specs)} cards known")


# ---------------- the page's data ----------------
def read_csv(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def average(values):
    return round(sum(values) / len(values), 2) if values else None


def percent_rank(values):
    """PERCENTRANK.INC for each value (None stays None): the share of the other values below it."""
    known = sorted(v for v in values if v is not None)
    n = len(known)
    out = []
    for v in values:
        if v is None:
            out.append(None)
        elif n < 2:
            out.append(0.5)
        else:
            out.append(sum(1 for k in known if k < v) / (n - 1))
    return out


def card_metrics(c, s):
    """EV, ROI, multiplier, sell-through, gem rate and pop growth for one card with settings s."""
    m = {}
    raw = c["raw"]["low"] or c["tcg"]                        # what a raw copy costs to buy
    g10 = c["psa10"]["low"] * (1 - s["ask_discount"]) if c["psa10"]["low"] else None
    g9 = c["psa9"]["low"] * (1 - s["ask_discount"]) if c["psa9"]["low"] else raw   # no PSA 9 listed: ~raw
    cost = s["grading_fee"] * (1 + s["vat"]) + s["postage"]
    pop = c.get("pop") or {}
    m["gem"] = pop["g10"] / pop["total"] if pop.get("total") else None
    # ev / roi: with the card's gem rate (pop numbers); ev0 / roi0: with the assumed gem rate (no pop needed)
    for suffix, gem in (("", m["gem"]), ("0", s["assumed_gem"])):
        if raw and g10 and gem is not None:
            ev = round((gem * g10 + (1 - gem) * g9) * (1 - s["sell_fee"]) - raw - cost, 2)
            m["ev" + suffix], m["roi" + suffix] = ev, round(ev / (raw + cost), 3)
        else:
            m["ev" + suffix] = m["roi" + suffix] = None
    m["mult"] = round(g10 / raw, 2) if raw and g10 else None
    listed, sold = c["raw"]["listed"], c["raw"]["sold30"]
    m["str"] = round(sold / listed, 2) if sold is not None and listed else None
    m["p10"] = pop.get("g10")
    m["growth"] = pop.get("growth90")
    return m


def tier_of(c):
    """'elite', 'mid', 'low' or None (no price at all), from TCGplayer's market price, else the cheapest raw listing."""
    price = c["tcg"] or c["raw"]["low"]
    if not price:
        return None
    return next(t for t, _, floor in TIERS if price >= floor)


def scores(cards, s):
    """Score 0-100 per card, ranked within its game and price tier (different markets)."""
    w = s["weights"]
    for group_key in {(c["game"], c["tier"]) for c in cards}:
        group = [c for c in cards if (c["game"], c["tier"]) == group_key]
        ms = [card_metrics(c, s) for c in group]
        ranks = {k: percent_rank([m[k] for m in ms]) for k in ("roi", "roi0", "str", "mult", "p10", "growth")}
        no_pop = (w["roi"] + w["str"] + w["mult"]) or 1
        for i, (c, m) in enumerate(zip(group, ms)):
            c["metrics"] = m
            r = {k: (ranks[k][i] if ranks[k][i] is not None else 0.5) for k in ranks}
            # with pop: needs the card's gem rate; without: the assumed gem rate, and no pop terms
            c["score"] = None if m["roi"] is None else round(100 * (
                w["roi"] * r["roi"] + w["str"] * r["str"] + w["mult"] * r["mult"]
                + w["pop"] * (1 - r["p10"]) + w["growth"] * (1 - r["growth"])), 1)
            c["score0"] = None if m["roi0"] is None else round(100 * (
                w["roi"] * r["roi0"] + w["str"] * r["str"] + w["mult"] * r["mult"]) / no_pop, 1)


def pc_summary(pc):
    """A PriceCharting card (pricecharting.py) for the page: link, and per grader 10s / 9s / total / growth."""
    out = {"url": f"https://www.pricecharting.com/pop/item/{pc['set']}/{pc['uri']}", "name": pc["name"],
           "date": pc["date"]}
    for i, grader in ((1, "psa"), (2, "cgc")):
        counts = pc.get(grader) or {}
        if not counts.get("total"):
            out[grader] = None
            continue
        out[grader] = {"total": counts["total"], "g10": counts.get("10", 0), "g9": counts.get("9", 0)}
        # growth of all graded copies over ~3 months, from PriceCharting's monthly history, scaled to 90 days
        hist = [(row[0], row[i]) for row in pc.get("history", []) if row[i]]
        if len(hist) >= 2:
            last_m, last_v = hist[-1]
            y, mo = map(int, last_m.split("-"))
            back = [(m, v) for m, v in hist if (y * 12 + mo) - (int(m[:4]) * 12 + int(m[5:])) >= 2]
            if back:
                m, v = min(back, key=lambda h: abs((y * 12 + mo) - (int(h[0][:4]) * 12 + int(h[0][5:])) - 3))
                months = (y * 12 + mo) - (int(m[:4]) * 12 + int(m[5:]))
                out[grader]["growth90"] = round((last_v - v) / v * 3 / months, 3)
    return out


def build_page_data(entries, data_dir, state, log):
    today = date.today()
    # TCGplayer prices (pounds) per line, by date
    tcg = {}
    for row in read_csv(data_dir / "reference_history.csv"):
        if row["source"] == "tcgplayer" and row["price"]:
            tcg.setdefault(row["card"], []).append((row["date"], float(row["price"])))
    # listings: today's counts (the snapshot), and gone listings over the last 30 days (the history)
    snapshot = load_json(data_dir / LISTINGS_FILE)
    now = snapshot.get("cards", {})
    tracked = min(30, (today - date.fromisoformat(snapshot.get("since", today.isoformat()))).days)
    gone = {}
    cut30 = (today - timedelta(days=30)).isoformat()
    for row in read_csv(data_dir / HISTORY_FILE):
        if row["date"] > cut30 and row["gone"] not in ("", "0"):
            k = (row["card"], row["grade"])
            gone[k] = gone.get(k, 0) + int(row["gone"])
    # PSA 10 population about 90 days ago (the oldest within 90 days, at least 2 weeks back)
    pops = {}
    for row in read_csv(data_dir / POP_FILE):
        pops.setdefault(row["card"], []).append((row["date"], int(row["grade10"])))
    specs = state.get("specs", {})
    pc_pops = load_json(data_dir / "pc_pops.json")       # pricecharting.py
    cards = []
    for e in entries:
        key = e["key"]
        c = {"game": "onepiece" if e["kind"] == "opcard" else "riftbound", "num": e["num"], "key": key,
             "label": e["label"], "section": e["section"], "later": later_than_op13(e)}
        prices = sorted(tcg.get(key, []))
        c["tcg"] = prices[-1][1] if prices else None
        for days in (30, 90):
            cut = (today - timedelta(days=days)).isoformat()
            c[f"tcg{days}"] = average([p for d, p in prices if d > cut])
        c["tcg_days"] = (today - date.fromisoformat(prices[0][0])).days + 1 if prices else 0
        for grade in GRADES:
            snap = (now.get(key) or {}).get(grade)
            sold = gone.get((key, grade), 0)
            c[grade] = {
                "listed": len(snap["ids"]) if snap else None,
                "low": snap["low"] if snap else None,
                # gone listings scaled up to 30 days while there are fewer days of data (from a week on)
                "sold30": round(sold * 30 / tracked, 1) if snap and tracked >= MIN_SALES_DAYS else None,
                "days": tracked,
            }
        spec = specs.get(key)
        pc = pc_pops.get(key)
        if pc:
            c["pc"] = pc_summary(pc)
        if spec and spec.get("pop"):
            c["pop"] = dict(spec["pop"], source="PSA")
            c["psa"] = spec.get("psa", "")
            c["spec"] = spec["spec"]
            hist = sorted(pops.get(key, []))
            old = [(d, g) for d, g in hist if (today - timedelta(days=90)).isoformat() <= d
                   <= (today - timedelta(days=14)).isoformat()]
            if old and old[0][1]:
                days = (today - date.fromisoformat(old[0][0])).days
                c["pop"]["growth90"] = round((c["pop"]["g10"] - old[0][1]) / old[0][1] * 90 / days, 3)
                c["pop"]["growth_days"] = days
        elif pc:
            # PriceCharting: PSA's counts where it has them, else CGC's (gem rate is mostly about the printing)
            for grader in ("psa", "cgc"):
                if c["pc"][grader]:
                    c["pop"] = dict(c["pc"][grader], source=grader.upper())
                    break
        c["tier"] = tier_of(c)
        cards.append(c)
    scores(cards, DEFAULTS)
    psa = {"status": state.get("psa_status", ""), "known": len(specs),
           "calls_today": state.get("psa_calls", {}).get("n", 0)}
    save_json(data_dir / OUT_FILE, {"updated": datetime.now().isoformat(timespec="seconds"),
                                    "settings": DEFAULTS, "psa": psa, "cards": cards})
    log(f"grading: page data saved - {sum(1 for c in cards if c['score'] is not None)} of {len(cards)} "
        f"cards have a score")


def update(cards, pools, data_dir, log, w):
    """Called by ebay_watch.py after a full check. cards: every watched entry; pools: POOLS of ebay_watch;
    w: the ebay_watch module (for its matching functions and eBay token)."""
    data_dir = Path(data_dir)
    entries = [c for c in cards if c["kind"] in ("opcard", "rbcard")]
    entries = list({e["key"]: e for e in entries}.values())     # collection copies of watched lines
    state_path = data_dir / STATE_FILE
    state = load_json(state_path)
    try:
        cheapest = save_listings(entries, pools, data_dir, w, log)
        update_psa(entries, cheapest, data_dir, state, w, log)
    finally:
        save_json(state_path, state, indent=1)
    build_page_data(entries, data_dir, state, log)


def top(data_dir, game, tier, n=5):
    """The best-scoring cards of a game and price tier, for Telegram."""
    data = load_json(Path(data_dir) / OUT_FILE)
    cards = [c for c in data.get("cards", []) if c["game"] == game and c.get("tier") == tier
             and (c.get("score") is not None or c.get("score0") is not None) and not c.get("later")]
    # cards with pop numbers first (their score is surer), then the rest by the score without pop
    return sorted(cards, key=lambda c: (c.get("score") is None, -(c["score"] if c.get("score") is not None
                                                                   else c["score0"])))[:n], data


def psa_now(cards, pools, data_dir, log, w):
    """PSA lookups without a full check (started by hand): pools holds only the PSA searches, so the listing
    counts and sales history are left alone; only PSA numbers and the page data change."""
    data_dir = Path(data_dir)
    entries = [c for c in cards if c["kind"] in ("opcard", "rbcard")]
    entries = list({e["key"]: e for e in entries}.values())
    found = card_listings(entries, pools, w)
    cheapest = {}
    for key, grades in found.items():
        cheapest[key] = {}
        for grade in ("psa10", "psa9"):
            items = [i for i in grades[grade] if price_of(i, w) is not None]
            cheapest[key][grade] = min(items, key=lambda i: price_of(i, w)) if items else None
    state_path = data_dir / STATE_FILE
    state = load_json(state_path)
    try:
        update_psa(entries, cheapest, data_dir, state, w, log, force=True)
    finally:
        save_json(state_path, state, indent=1)
    build_page_data(entries, data_dir, state, log)
