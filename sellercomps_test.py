"""One-off: PSA set names (pages 2-6) and a few whole sets, printed compactly. Saves nothing."""
import json, os, re, time, urllib.parse, urllib.request
KEY = os.environ["SELLERCOMPS_KEY"].strip()


def get(path, **params):
    req = urllib.request.Request(f"https://api.sellercomps.com{path}?" + urllib.parse.urlencode(params),
                                 headers={"Authorization": f"Bearer {KEY}", "User-Agent": "card-price-tracker"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            print("LEFT", r.headers.get("x-usage-remaining"))
            return json.load(r)
    except Exception as e:
        print("ERR", path, params, repr(e))
        return {}


sets = []
for page in range(2, 7):
    d = get("/psa/sets", game="one-piece", count=100, page=page)
    sets += d.get("items") or []
    if not d.get("hasNextPage"):
        break
bad = re.compile(r"japanese|chinese|french|korean|german|italian|spanish|asia", re.I)
sets = [s for s in sets if not bad.search(s["name"])]
for s in sets:
    print("SET", s["headingId"], s["year"], s["gradedTotal"], s["name"])
for want in ("OP01", "OP05", "OP06", "OP09", "PRB02"):
    hit = [s for s in sets if want in re.sub(r"[- ]", "", s["name"].upper().split("-")[0] + s["name"].upper())]
    if not hit:
        print("NOSET", want)
        continue
    s = max(hit, key=lambda s: int(s["gradedTotal"] or 0))
    d = get("/psa/set", headingId=s["headingId"])
    rows = []
    for i in d.get("items") or []:
        g = {x["grade"]: x["count"] for x in i["population"]["grades"]}
        rows.append([i["cardNumber"], i["name"], i["variety"], i["population"]["total"], g.get("10"), g.get("9")])
    print("DATA", want, s["name"], len(rows))
    for k in range(0, len(rows), 20):
        print("ROWS", want, json.dumps(rows[k:k + 20], ensure_ascii=False))
    time.sleep(11)
