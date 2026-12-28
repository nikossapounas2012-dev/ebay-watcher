"""One-off end-to-end test on a copy of the data; nothing is saved back."""
import base64, gzip, json, subprocess
from datetime import date
from pathlib import Path
subprocess.run(["git", "clone", "-q", "--depth", "1", "--branch", "data",
                "https://github.com/nikossapounas2012-dev/ebay-watcher.git", "data"], check=True)
import sellercomps as s
s.SETS_PER_RUN = 14
old = s.list_sets


def listed(index):
    sets = old(index)
    # sets already seen in the earlier test: not read again
    index["pops"].update({c: {"date": date.today().isoformat(), "rows": []} for c in ("OP01", "OP05", "OP06", "OP09", "PRB02")})
    return sets


s.list_sets = listed
s.main()
s.main()
d = json.loads(Path("data/grading.json").read_text())
cs = d["cards"]
print("RESULT", len(cs), "PSA", sum((c.get("pop") or {}).get("source") == "PSA" for c in cs), "scores", sum(c["score"] is not None for c in cs))
b = base64.b64encode(gzip.compress(Path("data/sellercomps_sets.json").read_bytes())).decode()
for i in range(0, len(b), 3000):
    print("B64", b[i:i + 3000])
