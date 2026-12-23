"""One small live request per source that needs no key: python tests/live_smoke.py

Not part of the unit tests: results depend on the network and on each service's
mood. Prints what happened; exits 1 only if a source broke (not if rate limited).
"""
import sys
import tempfile
import os
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "deepsearcher" / "scripts"))
from concurrent.futures import ThreadPoolExecutor

import deepsearcher as cli
import ds_core as core

QUERIES = {"europepmc": "sickle cell gene therapy", "github": "backtesting", "github_issues": "backtest overfitting",
           "stackexchange": "numpy broadcasting", "substack": "momentum investing", "bluesky": "open source"}
SKIP = {"scholar", "reddit", "instagram"}  # need credentials

if __name__ == "__main__":
    core.utf8_console()
    broke = 0
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["DEEPSEARCHER_CACHE"] = tmp
        names = [n for n in cli.src.SOURCES if n not in SKIP]
        http = core.Http(timeout=25)
        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(lambda n: cli.run_source(n, [QUERIES.get(n, "momentum crashes")], http, 3, None, {}), names))
    for s, recs in rows:
        fields = [k for k in ("author", "date", "snippet") if recs and any(r[k] for r in recs)]
        print("%-16s %-13s %d results in %ss  has %s  %s" % (
            s["source"], s["status"], s["count"], s["seconds"], ",".join(fields) or "-", s["message"]))
        broke += s["status"] not in ("ok", "partial", "rate_limited", "needs_setup", "timeout")
    sys.exit(1 if broke else 0)
