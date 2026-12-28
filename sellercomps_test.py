"""One-off test of the SellerComps PSA population API. Prints only, saves nothing."""
import json, os, urllib.error, urllib.parse, urllib.request

KEY = os.getenv("SELLERCOMPS_KEY", "").strip()
print("key set:", bool(KEY))


def get(path, **params):
    req = urllib.request.Request(f"https://api.sellercomps.com{path}?" + urllib.parse.urlencode(params),
                                 headers={"Authorization": f"Bearer {KEY}", "User-Agent": "card-price-tracker"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            extra = {k: v for k, v in r.headers.items() if "limit" in k.lower() or "remaining" in k.lower()}
            print(path, params, r.status, extra)
            return json.load(r)
    except urllib.error.HTTPError as e:
        print(path, params, "HTTP", e.code, e.read()[:400].decode(errors="ignore"))
        return {}


if KEY:
    picks = []
    for game in ("one-piece", "riftbound"):
        d = get("/psa/sets", game=game, count=100)
        sets = d.get("items") or []
        print(game, "total", d.get("totalResults"), "more pages", d.get("hasNextPage"))
        for s in sets:
            print("SET", s.get("headingId"), s.get("year"), s.get("gradedTotal"), s.get("name"))
        words = ("strongest", "op17") if game == "one-piece" else ("origins",)
        named = [s for s in sets if any(w in s["name"].lower() for w in words)
                 and not any(w in s["name"].lower() for w in ("japanese", "chinese", "plated"))] or sets
        if named:
            picks.append(max(named, key=lambda s: int(s.get("gradedTotal") or 0)))
    for s in picks:
        d = get("/psa/set", headingId=s["headingId"])
        items = d.get("items") or []
        print("PICKED", s["name"], "cards", d.get("totalCards"), "scraped", d.get("scrapedAt"))
        if items:
            print("SAMPLE", json.dumps(items[0])[:900])
        for i in items:
            g = i["population"].get("grades") or {}
            ten = (g.get("10") or {}).get("count") if isinstance(g, dict) else None
            print("CARD", i.get("cardNumber"), "|", i.get("name"), "|", i.get("variety"), "|",
                  i["population"].get("total"), "|", ten)
