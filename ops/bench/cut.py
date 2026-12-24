# License AGPL-3.0-or-later
"""Short HTTP outage following traffic.py in a disposable lab.

Run via Odoo shell with CC_PHASE=before, down, up. Stop just the bench
Odoo server after before. Start it again after down. Use the same scratch
directory inside the lab container across all steps to replay exact bytes.
"""
import json
import os
import socket
import sys
from pathlib import Path

import requests
from odoo import release

sys.path.insert(0, "/cc/ops/bench")
import erp


def exercise(db, phase):
    erp.check(db.cr.dbname == "cc_bench_erp" and erp.PROXY == "https://proxy"
              and socket.gethostbyname("lab.invalid") == "127.0.0.1", "Lab only")
    route = db["cc.waha.connection"].search([]).ensure_one()
    erp.check(route.route_id == erp.ROUTE and route.owner == erp.OWNER, "Unexpected route")
    port = {16: 8032, 18: 8132}[release.version_info[0]]
    path = Path("/tmp/lab/replay.json")
    ids = ["CUTONE", "CUTTWO", "CUTTHREE"]
    records = db["mail.message"]

    def check_rows(expected):
        db.cr.rollback()
        found = records.search([("cc_channel_id.cc_box_id", "=", route.box_id.id),
                                ("cc_external_id", "in", ids)])
        erp.check(sorted(found.mapped("cc_external_id")) == sorted(expected)
                  and all(r.cc_state == "received" for r in found), "Missing or duplicate events")

    if phase == "before":
        check_rows([])
        with path.open("x") as stream:
            json.dump([[raw.decode(), headers] for raw, headers in
                       (erp.signed("text", key) for key in ids)], stream)
    bodies = json.loads(path.read_text())
    statuses = []
    for raw, headers in bodies[:{"before": 1, "down": 2, "up": 3}[phase]]:
        result = requests.post(f"{erp.PROXY}:{port}/contact-center/waha/{erp.ROUTE}",
                               data=raw.encode(), headers=headers, timeout=30, allow_redirects=False)
        statuses.append(result.status_code)
    erp.check(statuses == {"before": [204], "down": [502, 502], "up": [204] * 3}[phase], statuses)
    check_rows(ids if phase == "up" else ids[:1])
    if phase == "up":
        path.unlink()
    print("CC_CUT", phase, statuses)


exercise(env, os.environ["CC_PHASE"])
