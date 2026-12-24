"""Graded population numbers (PSA and CGC) from PriceCharting's free population report, for the grading page.

PSA's own API is limited to approved accounts, so the population numbers come from PriceCharting:
  https://www.pricecharting.com/pop/set/<set>          every card of a set (JSON with format=json, 150 a page)
  https://www.pricecharting.com/pop/item/<set>/<card>  one card: PSA and CGC counts per grade, monthly history
robots.txt allows /pop; PriceCharting's terms allow personal use and showing the numbers on a website with a
link to PriceCharting as the source (the grading page links every card to its PriceCharting page).

Once a week the card lists of every English One Piece set and every Riftbound set are read (~150 requests) and
each watched card is matched to PriceCharting's card (number + version: "[Alternate Art]", "[SP]",
"[Alternate Art Manga]"...). Every day ITEMS_PER_RUN cards' own pages are read (new ones first, then the
oldest), so every card is refreshed about weekly. One request every DELAY seconds.
In Dec 2026 PriceCharting had CGC counts for most One Piece cards but PSA counts for few.

Run by the price check (.github/workflows/watch.yml) after every check; it works once a day and returns at once
on the day's later checks:  python pricecharting.py   (DATA_DIR = the data branch checkout)
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = "https://www.pricecharting.com"
UA = "Mozilla/5.0 (compatible; personal card price tracker)"
DELAY = 1.5                  # seconds between requests
INDEX_DAYS = 7               # re-read the set lists after this many days
REFRESH_DAYS = 7             # re-read a card's page after this many days
ITEMS_PER_RUN = 160          # card pages a day (~870 cards -> each about weekly)
MAX_SECONDS = 420            # stop reading card pages after this long (the rest follow the next day)
INDEX_FILE = "pc_index.json"  # {date, sets: {set: [products]}, matches: {key: [set, uri, name]}}
POPS_FILE = "pc_pops.json"   # {key: {set, uri, name, date, psa: {...}, cgc: {...}, history: [[month, psa, cgc]]}}
# a new Riftbound set must be added here: PriceCharting's search page refuses scripts (403 since Dec 2026)
RB_SETS = {"OGN": "riftbound-origins", "SFD": "riftbound-spiritforged", "UNL": "riftbound-unleashed",
           "VEN": "riftbound-vendetta", "RAD": "riftbound-radiance"}

# PriceCharting's [tags] for each of our One Piece versions, best first (lower case; "" = no tag)
VERSION_TAGS = {
    "Alt Art": ["alternate art", "alt art", "parallel", "parallel foil", "alternate art errata", "alt art errata",
                "alternate art foil", "alternate art prb01", "alternate art foil prb01", "alternate art prb-02",
                "alternate art prb02"],
    "Alt Art Manga": ["alternate art manga", "manga alternate art", "manga"],
    "Manga": ["manga", "manga prb01", "manga prb-02", "alternate art manga", "manga alternate art"],
    "SP": ["sp", "sp foil", "special alternate art", "special", "sp alternate art", "sp silver", "silver",
           "sp prb-02"],
    "Gold SP": ["sp gold", "gold sp", "sp foil gold", "gold"],
    "Wanted Poster": ["wanted", "wanted poster", "wanted poster foil"],
    "TR": ["treasure rare", "tr"],
    "Full Art": ["full art", "full art prb01", "full art prb-02"],
    "Super Alt Art": ["super alternate art", "manga"],             # OP13's are "[Manga]" on PriceCharting
    "Red Super Alt Art": ["red super alternate art", "red manga"],
    "SEC": ["", "foil"],
}
# lines from a Premium Booster (TCGplayer group) are its reprints: PriceCharting adds "PRB01" / "PRB-02" to the tag
PRB_GROUPS = {"23496": ["prb01"], "24305": ["prb-02", "prb02"]}
OP_CODE = re.compile(r"\b((?:OP|EB|ST|PRB)\d{2}|P)-(\d{3})\b", re.I)


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def get(url, data=None):
    time.sleep(DELAY)
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None,
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode("utf-8", errors="ignore")


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_json(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ---------------- set lists ----------------
def set_slugs(saved=()):
    """Every English One Piece set (incl. starter decks and promos) and the Riftbound sets in RB_SETS.
    saved: the sets read last time, used when PriceCharting's list of sets can't be read."""
    try:
        page = get(f"{BASE}/category/one-piece-cards")
    except OSError as e:                       # HTTP errors (403...), no connection, timeout
        if not saved:
            raise
        print(f"::warning::PriceCharting's list of sets not read ({e}) - using the saved list", flush=True)
        return sorted(set(saved) | set(RB_SETS.values()))
    op = {html.unescape(s) for s in re.findall(r'href="/console/(one-piece-[^"]+)"', page)}
    op = {s for s in op if not re.search(r"japanese|chinese|carddass", s)}
    return sorted(op | set(RB_SETS.values()))


def set_products(slug):
    """[{productName, productUri, popTotal...}] of one set, 150 a page."""
    url = f"{BASE}/pop/set/" + urllib.parse.quote(urllib.parse.unquote(slug), safe="-")
    products, cursor = [], "0"
    while cursor is not None:
        d = json.loads(get(url, {"sort": "popularity", "when": "none", "cursor": cursor, "format": "json"}))
        page = d.get("products") or []
        products += [{"name": p.get("productName", ""), "uri": p.get("productUri", ""),
                      "total": p.get("popTotal", "-")} for p in page]
        cursor = d.get("cursor") if len(page) >= 150 else None
    return products


# ---------------- matching ----------------
def tag_of(name):
    return " ".join(re.findall(r"\[([^\]]+)\]", name)).strip().lower()


def as_int(v):
    try:
        return int(str(v).replace(",", ""))
    except ValueError:
        return 0


def match_op(entry, by_code, taken=()):
    """(PriceCharting's card, rank) for a One Piece line: same number, the version's tag (best first, rank =
    its place in VERSION_TAGS); between sets the most graded. taken: cards already given to a closer line."""
    cands = [c for c in by_code.get(entry["op_code"].upper(), []) if (c[0], c[1]) not in taken]
    tags = VERSION_TAGS.get(entry["version"], [])
    group = (entry.get("tcgplayer") or "").split("/")[1:2]
    marks = PRB_GROUPS.get(group[0], []) if group else []
    if marks and not entry["op_code"].upper().startswith("PRB"):
        # a reprint: "[Manga PRB01]", "[SP PRB-02]", plain "[PRB01]" for the SEC; then the usual names
        tags = [f"{t} {m}".strip() for t in tags for m in marks] + tags
    for rank, tag in enumerate(tags):
        hits = [c for c in cands if tag_of(c[2]) == tag]
        if hits:
            return max(hits, key=lambda c: as_int(c[3])), rank
    if entry["version"] == "SP":
        # SPs inserted in a later set are listed there with no tag ("Sabo OP05-001" in OP07 as well as OP05):
        # the untagged card outside the set that has the card's other versions
        home = {c[0] for c in cands if tag_of(c[2])}
        hits = [c for c in cands if not tag_of(c[2]) and c[0] not in home]
        if len({c[0] for c in hits}) == 1:
            return max(hits, key=lambda c: as_int(c[3])), 99
    return None, None


def match_rb(entry, by_set):
    """PriceCharting's card for a Riftbound line: its set and '#299' with no tag (no Signature / Foil)."""
    m = re.search(r"\b([A-Z]{3})-\d+", entry["label"])
    slug = RB_SETS.get(m.group(1)) if m else None
    first = re.split(r"[ ,]", entry["name"])[0].lower()        # "Kennen" in "Yordle, Kennen - Heart of..."
    hits = [c for c in by_set.get(slug, []) if re.search(rf"#0*{int(entry['rb_number'])}$", c[2])
            and not tag_of(c[2]) and first in c[2].lower()]
    return max(hits, key=lambda c: as_int(c[3])) if hits else None


def match_all(entries, sets):
    by_code, by_set = {}, {}
    for slug, products in sets.items():
        for p in products:
            row = [slug, p["uri"], p["name"], p["total"]]
            by_set.setdefault(slug, []).append(row)
            for prefix, num in OP_CODE.findall(p["name"]):
                by_code.setdefault(f"{prefix.upper()}-{num}", []).append(row)
    out = {}
    for e in entries:
        if e["kind"] == "rbcard":
            hit = match_rb(e, by_set)
            if hit:
                out[e["key"]] = hit[:3]
    # One Piece: one PriceCharting card per line; when two lines want the same card ("Alt Art Manga" and
    # "Manga" both accept "[Alternate Art Manga]"), the line whose own name it is keeps it, the other tries on
    op = [e for e in entries if e["kind"] == "opcard"]
    taken = set()
    for _ in range(3):
        best = {}
        for e in op:
            if e["key"] in out:
                continue
            hit, rank = match_op(e, by_code, taken)
            if hit and (tuple(hit[:2]) not in best or rank < best[tuple(hit[:2])][1]):
                best[tuple(hit[:2])] = (e, rank, hit)
        if not best:
            break
        for card, (e, rank, hit) in best.items():
            out[e["key"]] = hit[:3]
            taken.add(card)
    return out


# ---------------- a card's page ----------------
def item_pop(slug, uri):
    """{'psa': {'1'..'10', 'total'}, 'cgc': {...}, 'history': [[month, psa total, cgc total]]}"""
    page = get(f"{BASE}/pop/item/{urllib.parse.quote(urllib.parse.unquote(slug), safe='-')}/{uri}")
    page = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", page, flags=re.S)
    out = {"psa": {}, "cgc": {}, "history": []}
    for table in re.findall(r"<table.*?</table>", page, re.S):
        for row in re.findall(r"<tr.*?</tr>", table, re.S):
            cells = [re.sub(r"\s+", " ", html.unescape(c)).strip() for c in re.split(r"<[^>]+>", row)]
            cells = [c for c in cells if c]
            if len(cells) < 3:
                continue
            if re.fullmatch(r"\d{1,2}|Total", cells[0]):
                out["psa"][cells[0].lower()] = as_int(cells[1])
                out["cgc"][cells[0].lower()] = as_int(cells[2])
            elif re.fullmatch(r"\d{4}-\d{2}", cells[0]):
                out["history"].append([cells[0], as_int(cells[1]), as_int(cells[2])])
    if "total" not in out["psa"]:
        raise ValueError("no population table")
    return out


# ---------------- the daily run ----------------
def update(entries, data_dir):
    data_dir = Path(data_dir)
    index = load_json(data_dir / INDEX_FILE)
    today = date.today()
    if not index.get("date") or (today - date.fromisoformat(index["date"])).days >= INDEX_DAYS:
        sets = {}
        for slug in set_slugs(index.get("sets") or {}):
            try:
                sets[slug] = set_products(slug)
            except Exception as e:
                log(f"PriceCharting set {slug}: {e!r}")
                sets[slug] = (index.get("sets") or {}).get(slug, [])
        index = {"date": today.isoformat(), "sets": sets}
        log(f"PriceCharting: {len(sets)} sets, {sum(len(v) for v in sets.values())} cards listed")
    index["matches"] = match_all(entries, index["sets"])
    save_json(data_dir / INDEX_FILE, index)
    keys = [e["key"] for e in entries]
    log(f"PriceCharting: {sum(1 for k in keys if k in index['matches'])} of {len(keys)} watched cards matched")

    pops = load_json(data_dir / POPS_FILE)
    matches = index["matches"]
    todo = [k for k in keys if k in matches and (k not in pops or pops[k]["uri"] != matches[k][1])]
    cutoff = (today - timedelta(days=REFRESH_DAYS)).isoformat()
    todo += sorted((k for k in keys if k in pops and k not in todo and pops[k]["date"] <= cutoff
                    and k in matches), key=lambda k: pops[k]["date"])
    done = errors = 0
    start = time.time()
    for key in todo[:ITEMS_PER_RUN]:
        if time.time() - start > MAX_SECONDS:
            log("PriceCharting: time's up - the rest tomorrow")
            break
        slug, uri, name = matches[key]
        try:
            pops[key] = {"set": slug, "uri": uri, "name": name, "date": today.isoformat(), **item_pop(slug, uri)}
            done += 1
        except Exception as e:
            errors += 1
            log(f"PriceCharting {slug}/{uri}: {e!r}")
            if errors >= 10:
                log("PriceCharting: 10 errors - stopping for today")
                break
    for key in [k for k in pops if k not in keys]:        # lines no longer watched
        del pops[key]
    save_json(data_dir / POPS_FILE, pops)
    with_psa = sum(1 for p in pops.values() if p["psa"].get("total"))
    with_cgc = sum(1 for p in pops.values() if p["cgc"].get("total"))
    log(f"PriceCharting: {done} card pages read, {len(pops)} cards known ({with_psa} with PSA counts, "
        f"{with_cgc} with CGC counts), {max(0, len(todo) - ITEMS_PER_RUN)} left for the next days")


def main():
    import ebay_watch as w
    import grading
    data_dir = Path(os.getenv("DATA_DIR", "data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    entries = [e for e in w.load_op_cards() + w.load_rb_cards() if e["kind"] in ("opcard", "rbcard")]
    entries = list({e["key"]: e for e in entries}.values())
    index = load_json(data_dir / INDEX_FILE)
    if index.get("last_run") == date.today().isoformat() and "--force" not in sys.argv:
        print("PriceCharting: already read today")
        return
    update(entries, data_dir)
    index = load_json(data_dir / INDEX_FILE)
    index["last_run"] = date.today().isoformat()
    save_json(data_dir / INDEX_FILE, index)
    state = load_json(data_dir / grading.STATE_FILE)
    grading.build_page_data(entries, data_dir, state, log)


if __name__ == "__main__":
    sys.exit(main())
