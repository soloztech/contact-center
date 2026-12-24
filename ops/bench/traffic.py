# License AGPL-3.0-or-later
"""Paired commercial load with real UI observation, in a disposable lab only.

Run in odoo shell on cc_bench_erp with /cc mounted read-only. See screen.py.
Sync profile, 2 HTTP workers + websocket worker, no cron. Use erp.py's fake
credentials and CA, plus an ephemeral CC_OBSERVER shared with screen.py.
HTTPS proxy at 32/s (8032 for 16, 8132 for 18), at most 5 in flight.
CC_PHASE=varied spreads the five 4/s windows over the 250 ms commercial
cycle and raises text samples to eight per window. Peak stays unchanged.
CC_PHASE=mixed also tests incoming reactions and votes.
CC_PHASE=production uses five mixed pairs on a database without the debug addon.
CC_PHASE=impact isolates commercial costs without a browser. See README.
CC_PHASE=minute pairs a baseline with 4,800 scheduled events over 60 seconds.
"""
import json
import os
import socket
import ssl
import sys
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import monotonic, sleep, time

from odoo import release

sys.path.insert(0, "/cc/ops/bench")
import erp

PORT = {16: 8032, 18: 8132}[release.version_info[0]]
PHASE = os.getenv("CC_PHASE", "")
RATES = [0, 80] if PHASE == "minute" else [0, 4, 4, 0] * 2 + [0, 4, 80]
IMPACT = PHASE == "impact"
MIXED = PHASE in ("mixed", "production", "impact")
if IMPACT:
    # Negative rate denotes receipts already in their final state.
    RATES = [0, 4, 4, 0, -4, 4, 0, 0, 4] * 2 + [80]
if PHASE == "mixed":
    RATES = [0, 4, 4, 0, 80]
PEAK = 4800 if PHASE == "minute" else 400


def events(seq, rate):
    if not rate:
        return
    normal = 48 if IMPACT else 40
    for i in range(PEAK if rate == 80 else normal):
        text = i % 5 == 2 if rate == 4 and (PHASE == "varied" or MIXED) else i % 20 == 10
        kind = "pdf" if i % 100 == 10 else "text" if text else "ack"
        if MIXED and i % 20 in (0, 5):
            kind = "reaction" if i % 20 == 0 else "vote"
        yield f"R{seq}E{i}X{(seq + i // 100) % 4}", "ack" if rate < 0 else kind


def post(start, offset, payload):
    erp.wait_until(start + offset)
    sent = time()
    total, http = erp.webhook(PORT, *payload, start + offset)
    return [round(sent * 1000), round(total * 1000, 2), round(http * 1000, 2)]


def commercial(session, customer, quote, invoice, start, count):
    samples = []
    for i in range(count):
        erp.wait_until(start + (.35 + i * .4 if IMPACT else i * .25))
        launch = monotonic() - start
        elapsed = erp.sale(session, customer, quote, invoice)
        samples.append([round(t * 1000, 2) for t in (launch, *elapsed)])
    return samples


def run(db, fixture):
    session, _, channel, customer, quote, invoice = fixture
    poll = dict(kind="poll", payload=dict(poll=dict(
        name="Fixture", options=["A", "B"], multipleAnswers=False,
    )))
    db["mail.message"].create([
        dict(model=erp.CHANNEL, res_id=channel.id, cc_channel_id=channel.id,
             cc_episode_id=channel.cc_episode_id.id, cc_external_id=ref,
             cc_direction="out", cc_state="read" if rate < 0 else "accepted", body="Bench", message_type="comment",
             cc_interactive=poll if kind == "vote" else False,
             subtype_id=db.ref("mail.mt_comment").id)
        for seq, rate in enumerate(RATES) for ref, kind in events(seq, rate)
        if kind in ("ack", "vote", "reaction")
    ])
    db.cr.commit()
    db.registry.signal_changes()
    for _ in range(4):
        erp.sale(session, customer, quote, invoice)
    if not IMPACT:
        print("CC_READY", db.ref("contact_center_ui.action_inbox").id, flush=True)
        for _ in range(360):
            if Path("/cc/ready.flag").is_file():
                break
            sleep(.5)
        else:
            raise RuntimeError("Missing observer")

    cycles = 0
    for seq, rate in enumerate(RATES):
        kinds = dict(events(seq, rate))
        # Shift only the 4/s stream to test contention at coincident deadlines.
        offset = 0
        if rate == 4 and not IMPACT:
            if PHASE == "offset":
                offset = .125
            elif PHASE == "varied" or MIXED:
                offset = RATES[:seq].count(4) * (.125 if PHASE == "mixed" else .05)
        bodies = [erp.signed(kind, ref) for ref, kind in kinds.items()]
        start = monotonic() + .2
        epoch = time() + .2
        with ThreadPoolExecutor(5) as pool:
            tasks = [pool.submit(post, start, offset + i / abs(rate), body) for i, body in enumerate(bodies)]
            count = 240 if rate == 80 and PHASE == "minute" else erp.SAMPLES
            if IMPACT:
                count = 25
            cycles += count
            samples = commercial(session, customer, quote, invoice, start, count)
            times = {ref: [kinds[ref], *job.result()] for ref, job in zip(kinds, tasks)}
        db.cr.rollback()
        rows = db["mail.message"].search([
            ("cc_channel_id", "=", channel.id), ("cc_external_id", "in", list(kinds))])
        erp.check(len(rows) == len(kinds) and set(rows.mapped("cc_external_id")) == set(kinds),
                  "ID count or uniqueness")
        reactions = {ref for ref, kind in kinds.items() if kind == "reaction"}
        if reactions:
            stored = db["cc.waha.reaction"].search([
                ("ref", "in", list(reactions)), ("actor", "=", "in"), ("target", "=", "out"),
                ("emoji", "=", "\U0001f44d"),
            ])
            erp.check(len(stored) == len(reactions) and set(stored.mapped("ref")) == reactions,
                      "Missing or duplicate reaction")
        state = {"ack": "read", "vote": "accepted", "reaction": "accepted"}
        for msg in rows:
            ref = msg.cc_external_id
            kind = kinds[ref]
            erp.check(msg.cc_state == state.get(kind, "received"), ref)
            if kind == "vote":
                erp.check(msg.cc_interactive["ballots"]["in"]["selected"] == ["A"], ref)
            if kind == "pdf":
                erp.check(msg.cc_media_state == "ready"
                          and msg._cc_file().raw == erp.PDF[int(ref[-1])], ref)
        if IMPACT and rate and rate != 80:
            erp.check(times and samples[0][0] > times[next(iter(times))][1] - epoch * 1000
                      and sum(samples[-1]) < 11750, "Partial exposure")
        erp.report(seq=seq, rate=rate, epoch=epoch, offset_ms=int(offset * 1000), samples=samples, times=times)
        sleep(1)
    session.close()
    db.cr.rollback()
    for model, field in [("sale.order", "order_line"), ("account.move", "invoice_line_ids")]:
        rows = db[model].search([("partner_id", "=", customer), ("state", "=", "draft")])
        erp.check(len(rows) == len(rows[field]) == 4 + cycles, model)
    print("CC_FINISHED", flush=True)


def main(db):
    if IMPACT:
        erp.check(db.cr.dbname in ("cc_bench_origin", "cc_bench_erp")
                  and "cc.debug.event" not in db and erp.PROXY == "https://proxy"
                  and socket.gethostbyname("lab.invalid") == "127.0.0.1"
                  and not db["res.users"].search_count([("login", "=", "bench")]),
                  "Fresh offline lab without diagnostic only")
        # Same added partner population in both arms.
        extra, value = (",autopost_bills", ",'ask'") if release.version_info[0] == 18 else ("", "")
        db.cr.execute(f"""INSERT INTO res_partner(name, active, is_company{extra})
                           SELECT 'Partner '||i, true, false{value} FROM generate_series(1,4888) i""")
        db.cr.execute("ANALYZE res_partner")
        if db.cr.dbname == "cc_bench_origin":
            erp.check("cc.inbox" not in db, "Expected native ERP")
            session, _, _, customer, quote, invoice = erp.fixtures(db)
            commercial(session, customer, quote, invoice, monotonic(), 4)
            for seq in range(4):
                epoch = time()
                rows = commercial(session, customer, quote, invoice, monotonic(), 25)
                erp.report(seq=seq, rate=0, epoch=epoch, samples=rows, times={})
            session.close()
            print("CC_FINISHED", flush=True)
            return
    erp.check(db.cr.dbname == "cc_bench_erp" and erp.PROXY == "https://proxy"
              and socket.gethostbyname("lab.invalid") == "127.0.0.1"
              and not db["cc.inbox"].with_context(active_test=False).search_count([])
              and not Path("/cc/ready.flag").exists(), "Fresh isolated lab only")
    if PHASE == "production":
        erp.check("cc.debug.event" not in db, "Unexpected diagnostic addon")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("/tmp/lab/server.pem", "/tmp/lab/server.key")
    with ThreadingHTTPServer(("127.0.0.1", 9443), erp.Mock) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.captures, server.posts = {}, []
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            fixture = erp.fixtures(db, os.environ["CC_OBSERVER"], "errors" if MIXED else "full")
            if IMPACT:
                from sample import populate
                n, total, files, boxes = ((7771, 182812, 31639, 9) if release.version_info[0] == 16
                                          else (272, 26633, 3220, 2))
                users = db["res.users"]
                channels = [(i % boxes, 0, 0, total // n + int(i < total % n), 0, 0,
                             files // n + int(i < files % n), 0, 0) for i in range(n)]
                populate(db, channels, [], users.browse(fixture[1]), db.user)
                db.cr.commit()
            run(db, fixture)
        finally:
            server.shutdown()


main(env)
