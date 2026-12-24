# License AGPL-3.0-or-later
"""Read a closed, isolated impact run. Args: directories with traffic.log and http.log."""
import json
import math
import re
import sys
from pathlib import Path
from random import Random
from statistics import median


def percentile(values, q=.95):
    return sorted(values)[math.ceil(len(values) * q) - 1]


def compute(path):
    rows = (path / "traffic.log").read_text().splitlines()
    windows = [json.loads(r[7:]) for r in rows if r.startswith("CC_ERP ")]
    assert "CC_FINISHED" in rows
    logs = (path / "http.log").read_text().splitlines()
    pattern = r'POST /web/dataset/call_kw/([^ ]+) HTTP/[^"]+" 200 - (\d+) ([.\d]+) ([.\d]+)'
    hits = [m.groups() for line in logs if (m := re.search(pattern, line))]
    assert len(hits) == (4 + 25 * len(windows)) * 3
    hits = hits[12:]
    for i, w in enumerate(windows):
        w["calls"] = hits[75*i:75*(i+1)]
        w["cycle"] = [sum(s[1:]) for s in w["samples"]]
        assert len(w["cycle"]) == 25
        if abs(w["rate"]) == 4:
            times = list(w["times"].values())
            assert len(times) == 48 and times[0][1] < w["epoch"] * 1000 + w["samples"][0][0]
            assert sum(w["samples"][-1]) < 11750
    for rate in sorted({w["rate"] for w in windows}):
        group = [w for w in windows if w["rate"] == rate]
        cases = [s for w in group for s in w["samples"]]
        cycle = [sum(s[1:]) for s in cases]
        calls = [c for w in group for c in w["calls"]]
        print(path.name, rate, len(cycle), "P95 ms", *[round(percentile(x), 2)
              for x in [*list(zip(*cases))[1:], cycle]], "median", round(median(cycle), 2))
        for j in range(3):
            chunk = calls[j::3]
            assert len({r[0] for r in chunk}) == 1
            print(chunk[0][0], "median SQL count, SQL ms, other ms",
                  median(int(r[1]) for r in chunk),
                  *[round(1000 * median(float(r[k]) for r in chunk), 2) for k in (2, 3)])
        events = [e for w in group for e in w["times"].values()]
        if events:
            print("events", len(events), "P95 HTTP, elapsed ms",
                  percentile([e[3] for e in events]), percentile([e[2] for e in events]))
    if len(windows) > 4:
        assert [w["rate"] for w in windows] == [0, 4, 4, 0, -4, 4, 0, 0, 4] * 2 + [80]
        groups = [[w["cycle"] for w in windows if w["rate"] == r] for r in (0, 4)]

        def delta(indices):
            base, load = (percentile([s for i in indices for s in g[i]]) for g in groups)
            return round(100 * (load / base - 1), 2)

        rng = Random(29)
        draws = [delta(rng.choices(range(8), k=8)) for _ in range(2000)]
        print("P95 change %", delta(range(8)), "paired block bootstrap",
              percentile(draws, .025), percentile(draws, .975))


for arg in sys.argv[1:]:
    compute(Path(arg))
