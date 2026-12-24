# License AGPL-3.0-or-later
"""Summarize traffic.py + screen.py. All intervals are in ms."""
import json
import math
import sys
from pathlib import Path


def extract(name, prefix):
    return [json.loads(line[len(prefix):]) for line in Path(name).read_text().splitlines()
            if line.startswith(prefix)]


def p95(values):
    return sorted(values)[math.ceil(len(values) * .95) - 1]


def erp(rows):
    return [p95(col) for col in list(zip(*rows))[1:]] + [p95([round(sum(r[1:]), 2) for r in rows])]


def summarize(version):
    windows = extract(f"traffic{version}.out", "CC_ERP ")
    observed, = extract(f"screen{version}.out", "CC_DOM ")
    if len(windows) == 2:
        assert [w["rate"] for w in windows] == [0, 80] and len(windows[1]["times"]) == 4800
        rates = (0, 80)
    else:
        assert len(windows) in (5, 11)
        rates = (0, 4, 80)
    for rate in rates:
        group = [w for w in windows if w["rate"] == rate]
        sales = [r for w in group for r in w["samples"]]
        events = {k: v for w in group for k, v in w["times"].items()}
        print(version, rate, len(sales), erp(sales), [erp(w["samples"]) for w in group])
        if not rate:
            baseline = erp(sales)
            continue
        ends = [w.get("offset_ms", 0) + max(i * 1000 / rate + v[2]
                                          for i, v in enumerate(w["times"].values()))
                for w in group]
        overlap = sum(r[0] < end for w, end in zip(group, ends) for r in w["samples"])
        print("delta %", [round(100 * (y / x - 1), 1) for x, y in zip(baseline, erp(sales))],
              "overlap", overlap, "last response", ends)
        for kind in ("all", "ack", "text", "pdf", "reaction", "vote"):
            sample = {k: v for k, v in events.items() if kind in ("all", v[0])}
            if not sample:
                continue
            values = [(round(total - http, 2), http, total) for _, _, total, http in sample.values()]
            print(kind, len(values), "wait, http, scheduled", [p95(col) for col in zip(*values)],
                  "max http", max(t[1] for t in values))
            if kind == "text":
                missing = sample.keys() - observed.keys()
                visible = [(observed[k] - sent, round(observed[k] - sent + total - http, 2))
                           for k, (_, sent, total, http) in sample.items() if k in observed]
                print("missing", sorted(missing), "DOM P95, max from POST and scheduled",
                      [(p95(col), max(col)) for col in zip(*visible)])


if __name__ == "__main__":
    summarize(sys.argv[1])
