# License AGPL-3.0-or-later
"""Run via odoo shell --no-http on a disposable cc_bench_erp* database only.

Install sale, account, contact_center_ui, contact_center_whatsapp_waha,
contact_center_debug, contact_center_queue_job and queue_job. Run the same DB
on localhost:8164 (2 workers, no cron, OCA runner, root:2,root.contact_center:1).
Use a private network without egress. The internal proxy, http://proxy on ports
8032 and 8048, must forward to that instance at 32/s and 48/s respectively.
Map lab.invalid to 127.0.0.1. Provide the test server certificate and key under
/tmp/lab/server.pem and /tmp/lab/server.key, set REQUESTS_CA_BUNDLE to that PEM.
In both processes configure only fake HMAC, API_KEY and URL (ORIGIN) for ROUTE.
Commits synthetic messages, quotes and draft invoices. Drop DB after the run.
For each text, split scheduled latency at the POST boundary before computing
percentiles. The single history RPC after each loaded phase checks visibility
and read latency only. It does not measure arrival in a browser.
"""
import base64
import hashlib
import hmac
import json
import math
import os
import secrets
import socket
import ssl
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from statistics import median
from threading import Thread
from time import monotonic, sleep, time

import requests

from odoo import release

CHANNEL = "mail.channel" if release.version_info[0] == 16 else "discuss.channel"

ROUTE = "ab31" * 8
ORIGIN = "https://lab.invalid:9443"
OWNER = "990000000001@c.us"
PEER = "990000000002@c.us"
PROXY = os.getenv("CC_PROXY", "http://proxy")
HTTP = "http://127.0.0.1:8164"
SAMPLES = 40
PDF = [b"%PDF-1.5\n" + b"x" * size + b"\n%%EOF" for size in (65536, 1048576, 2097152, 4194304)]


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def report(**values):
    print("CC_ERP", json.dumps(dict(series=release.version, **values)), flush=True)


def stats(seconds):
    ms = sorted(round(s * 1000, 2) for s in seconds)
    if not ms:
        return None
    return dict(n=len(ms), p50=round(median(ms), 2), p95=ms[math.ceil(.95 * len(ms)) - 1],
                maximum=ms[-1])


def wait_until(deadline):
    sleep(max(0, deadline - monotonic()))


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.headers.get("X-Api-Key") != os.environ["CC_WAHA_API_KEY_" + ROUTE.upper()]:
            return self.send_error(403)
        if self.path == "/api/sessions/fixture":
            body = dict(name="fixture", status="WORKING", me=dict(id=OWNER))
        elif self.path == "/api/fixture/new-message-id":
            body = dict(id="OUT" + secrets.token_hex(10))
        elif self.path.startswith("/api/files/fixture/"):
            ref = self.path.split("/")[-1].split(".")[0]
            self.server.captures[ref] = monotonic()
            sleep(.25)
            body = PDF[int(ref[-1])]
        elif self.command == "POST" and self.path == "/api/sendText":
            sent = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if sent["chatId"] != PEER or sent["session"] != "fixture":
                return self.send_error(400)
            self.server.posts.append(sent["id"])
            sleep(1)
            self.server.reply = monotonic()
            body = dict(id="true_" + PEER + "_" + sent["id"], ack=1)
        else:
            return self.send_error(404)
        is_file = isinstance(body, bytes)
        raw = body if is_file else json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf" if is_file else "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_POST = do_GET


def signed(kind, ref):
    stamp = int(time())
    info = dict(Chat=PEER, IsGroup=False, IsFromMe=False)
    payload = {"from": PEER, "fromMe": kind == "ack", "timestamp": stamp}
    if kind == "ack":
        payload.update(id="true_" + PEER + "_" + ref, ack=3, _data=dict(info, MessageIDs=[ref]))
    else:
        payload.update(_data=dict(Info=dict(info, Sender=PEER, ID=ref)), body="Fixture " + ref)
        if kind == "pdf":
            pdf = PDF[int(ref[-1])]
            payload.update(hasMedia=True, media=dict(url=ORIGIN + "/api/files/fixture/" + ref + ".bin"))
            payload["_data"]["Message"] = dict(documentMessage=dict(
                mimetype="application/pdf", fileName="fixture.pdf", fileLength=len(pdf),
                fileSHA256=base64.b64encode(hashlib.sha256(pdf).digest()).decode(),
            ))
    data = dict(session="fixture", event="message.ack" if kind == "ack" else "message.any",
                engine="GOWS", timestamp=stamp * 1000, me=dict(id=OWNER), payload=payload)
    if kind in ("reaction", "vote"):
        raw = payload.pop("_data")
        payload.pop("body")
        raw["Info"]["ID"] = "op" + ref
        if kind == "reaction":
            # Incoming reaction to the accepted outbound message.
            emoji = "\U0001f44d"
            key = dict(remoteJID=PEER, fromMe=False, ID=ref)
            raw["Message"] = dict(reactionMessage=dict(key=key, text=emoji))
            payload.update(_data=raw, id="false_" + PEER + "_op" + ref,
                           reaction=dict(messageId="false_" + PEER + "_" + ref, text=emoji))
            data["event"] = "message.reaction"
        else:
            raw["Message"] = dict(pollUpdateMessage=dict(
                senderTimestampMS=stamp * 1000, pollCreationMessageKey={"ID": ref},
            ))
            data.update(event="poll.vote", payload=dict(
                poll=dict(fromMe=True, id="true_" + PEER + "_" + ref),
                vote=dict(payload, timestamp=stamp * 1000, selectedOptions=["A"]), _data=raw,
            ))
    raw = json.dumps(data).encode()
    key = os.environ["CC_WAHA_HMAC_" + ROUTE.upper()].encode()
    return raw, {
        "Content-Type": "application/json", "X-Webhook-Hmac-Algorithm": "sha512",
        "X-Webhook-Hmac": hmac.digest(key, raw, "sha512").hex(),
    }


def rpc(session, path, params):
    response = session.post(HTTP + path, json=dict(jsonrpc="2.0", id=1, method="call", params=params),
                            timeout=45, allow_redirects=False)
    response.raise_for_status()
    obj = response.json()
    if "error" in obj:
        detail = obj["error"]["data"]
        raise AssertionError((path, detail["name"], detail["message"][:300]))
    return obj["result"]


def call(session, model, method, *args):
    return rpc(session, f"/web/dataset/call_kw/{model}/{method}",
               dict(model=model, method=method, args=args, kwargs={}))


def fixtures(db, password=None, debug="full"):
    password = password or secrets.token_urlsafe(30)
    native = db.cr.dbname == "cc_bench_origin"
    groups = ["sales_team.group_sale_salesman", "account.group_account_invoice"]
    if not native:
        groups.append("contact_center.group_agent")
    user = db["res.users"].with_context(no_reset_password=True).create(dict(
        name="Bench", login="bench", password=password,
        groups_id=[(6, 0, [db.ref(g).id for g in groups])],
    ))
    channel = None
    if not native:
        box = db["cc.inbox"].create(dict(name="Bench", user_ids=[(4, user.id)]))
        server = db["cc.server"].create(dict(provider="waha", name="Fake", url=ORIGIN))
        conn = db["cc.waha.connection"].create(dict(
            owner=OWNER, session="fixture", server_id=server.id, box_id=box.id, route_id=ROUTE,
            enabled=True, allow_send=True,
        ))
        if "cc.debug.event" in db:
            conn.debug_level = debug
        check(conn._client().origin == ORIGIN and conn._can_send(), "Wrong lab route")
        channel = conn._ingest(*signed("text", "FIRST")).cc_channel_id
        box.with_user(user).perform(channel.id, "join")
    receivable, income = db["account.account"].create([
        dict(name="Bench debtor", code="941001", account_type="asset_receivable", reconcile=True),
        dict(name="Bench income", code="941002", account_type="income"),
    ])
    journal = db["account.journal"].create(dict(
        name="Bench sales", code="CCERP", type="sale", default_account_id=income.id,
    ))
    customer = db["res.partner"].create(dict(
        name="Bench customer", user_id=user.id, property_account_receivable_id=receivable.id,
    ))
    product = db["product.product"].create(dict(name="Bench service", type="service"))
    line = dict(name=product.name, product_id=product.id, price_unit=15)
    quote = dict(partner_id=customer.id, order_line=[
        (0, 0, dict(line, product_uom_qty=2, product_uom=product.uom_id.id)),
    ])
    invoice = dict(partner_id=customer.id, journal_id=journal.id, move_type="out_invoice",
                   invoice_line_ids=[(0, 0, dict(line, quantity=2, account_id=income.id))])
    db.cr.commit()
    browser = requests.Session()
    auth = rpc(browser, "/web/session/authenticate",
               dict(db=db.cr.dbname, login=user.login, password=password))
    check(auth["uid"] == user.id, "Unexpected user")
    return browser, user.id, channel, customer.id, quote, invoice


def sale(browser, customer, quote, invoice):
    start = monotonic()
    rows = call(browser, "res.partner", "search_read", [["name", "=", "Bench customer"]], ["name"])
    found = monotonic()
    qid = call(browser, "sale.order", "create", quote)
    quoted = monotonic()
    mid = call(browser, "account.move", "create", invoice)
    finished = monotonic()
    check([row["id"] for row in rows] == [customer] and qid and mid, "ERP operation missing")
    return found - start, quoted - found, finished - quoted


def enqueue_invoice(registry, uid, invoice, mark, start):
    # Independent accounting work on the shared OCA root, never posted.
    from odoo import api

    wait_until(start + .35)
    with registry.cursor() as cr:
        moves = api.Environment(cr, uid, {})["account.move"]
        moves.with_delay(channel="root", description=mark).create(dict(invoice, ref=mark))
    submitted = monotonic()
    while monotonic() - submitted < 45:
        sleep(.1)
        with registry.cursor() as cr:
            cr.execute("SELECT state FROM queue_job WHERE name=%s", [mark])
            if cr.fetchone() == ("done",):
                return round((monotonic() - submitted) * 1000)
    raise AssertionError("Shared accounting job did not finish")


def webhook(port, raw, headers, scheduled):
    wait_until(scheduled)
    posted = monotonic()
    result = requests.post(f"{PROXY}:{port}/contact-center/waha/{ROUTE}", data=raw, headers=headers,
                           timeout=45, allow_redirects=False)
    now = monotonic()
    check(result.status_code == 204, ("Unexpected webhook status", result.status_code))
    return now - scheduled, now - posted


def send(browser, cid, key, start, revision):
    wait_until(start + .05)
    t = monotonic()
    call(browser, "cc.inbox", "perform", cid, "send", dict(text="Bench", key=key, route_revision=revision))
    return t, round((monotonic() - t) * 1000)


def phase(db, fixture, mock, seq, mode, port, rate):
    browser, uid, channel, customer, quote, invoice = fixture
    mark = f"ERP{seq}-"
    db["cc.processing"]._set_profile("waha", mode)
    events = {}
    for i in range(400 if rate == 80 else 40 if rate else 0):
        kind = "pdf" if i % 100 == 10 else "text" if i % 20 == 10 else "ack"
        ref = f"{mark}{i}-{i // 100}"
        events[ref] = kind
    # Distinct accepted IDs per phase, a single resolved synthetic alias.
    db["mail.message"].create([
        dict(model=CHANNEL, res_id=channel.id, cc_channel_id=channel.id,
             cc_episode_id=channel.cc_episode_id.id, cc_external_id=ref,
             cc_direction="out", cc_state="accepted", body="Bench", message_type="comment",
             subtype_id=db.ref("mail.mt_comment").id)
        for ref, kind in events.items() if kind == "ack"
    ])
    jobs = db["queue.job"]
    channel_filter = [("channel", "=", "root.contact_center")]
    key = secrets.token_hex(16)
    last = jobs.search(channel_filter, order='id desc', limit=1).id or 0
    channel_filter.append(('id', '>', last))
    db.cr.commit()
    db.registry.signal_changes()
    revision = channel.cc_box_id._live_adapter().generation if rate else None
    sender = requests.Session()
    sender.cookies.update(browser.cookies)
    raw = {ref: signed(kind, ref) for ref, kind in events.items()}
    mock.posts.clear()
    mock.reply = None
    mock.captures.clear()
    samples, launched = [], []
    start = monotonic() + .2
    with ThreadPoolExecutor(5) as pool, ThreadPoolExecutor(2) as extra:
        if rate:
            sent = extra.submit(send, sender, channel.id, key, start, revision)
            account = extra.submit(enqueue_invoice, db.registry, uid, invoice, mark, start)
        hooks = {ref: pool.submit(webhook, port, *data, start + i / rate)
                 for i, (ref, data) in enumerate(raw.items())}
        for i in range(SAMPLES):
            wait_until(start + i * .25)
            launched.append(monotonic() - start)
            samples.append(sale(browser, customer, quote, invoice))
        sales_end = monotonic() - start
        times = {ref: task.result() for ref, task in hooks.items()}
        extra_ms = {}
        if rate:
            sent_at, rpc_ms = sent.result()
            extra_ms.update(send_rpc=rpc_ms, shared_invoice=account.result())
    sender.close()
    erp = dict(zip(("customer", "quote", "invoice"), map(stats, zip(*samples))))
    totals = {kind: stats(t[0] for ref, t in times.items() if events[ref] == kind)
              for kind in ("ack", "text", "pdf")}
    texts = [times[ref] for ref, kind in events.items() if kind == "text"]
    expected_jobs = (1 + list(events.values()).count("pdf")) if rate and mode == "balanced" else 0
    for _ in range(180):
        db.cr.rollback()  # New snapshot of the HTTP workers' and job runner's commits.
        states = jobs.search(channel_filter).mapped("state")
        if all(s in ("done", "failed", "cancelled") for s in states):
            break
        sleep(.25)
    errors = []
    if states != ["done"] * expected_jobs:
        errors.append("Unexpected jobs " + str(states))
    delivery = {}
    if rate:
        messages = db["mail.message"]
        outbound = messages.search([("cc_channel_id", "=", channel.id), ("cc_send_key", "=", key)])
        delivery = dict(posts=len(mock.posts), state=outbound.cc_state, reserved=bool(outbound.cc_external_id))
        if mock.reply:
            extra_ms["send_to_provider_reply"] = round((mock.reply - sent_at) * 1000)
        if mock.posts != [outbound.cc_external_id] or outbound.cc_state != "sent":
            errors.append("Provider send count/state")
        check(db["account.move"].search_count([("ref", "=", mark), ("state", "=", "draft")]) == 1,
              "Missing accounting task result")
        received = messages.search([
            ("cc_channel_id", "=", channel.id), ("cc_external_id", "in", list(events)),
        ])
        check(set(received.mapped("cc_external_id")) == set(events)
              and len(received) == len(events), "Incomplete or duplicate history")
        for msg in received:
            ref = msg.cc_external_id
            if msg.cc_state != ("read" if events[ref] == "ack" else "received"):
                errors.append("Bad state " + ref)
            if events[ref] == "pdf":
                file = msg._cc_file()
                if msg.cc_media_state != "ready" or not file or file.raw != PDF[int(ref[-1])]:
                    errors.append("Bad attachment " + ref)
        # Sample once after load, without adding polling traffic during the run.
        expected = {m.id for m in received if events[m.cc_external_id] == "text"}
        started = monotonic()
        rows = call(browser, "cc.inbox", "get_messages", channel.id)
        extra_ms["history_rpc"] = round((monotonic() - started) * 1000, 2)
        check(expected <= {row["id"] for row in rows}, "Text missing from operator history")
    capture = [mock.captures[ref] - (start + i / rate) for i, ref in enumerate(events)
               if events[ref] == "pdf" and ref in mock.captures]
    # A saturated ERP can continue taking samples after the last webhook returned.
    hooks_end = max((i / rate + t[0] for i, t in enumerate(times.values())), default=0)
    report(seq=seq, mode=mode, proxy=port - 8000, rate=rate, http_204=len(times),
           erp_end_ms=round(sales_end * 1000), webhooks_end_ms=round(hooks_end * 1000),
           erp_started_under_load=sum(t < hooks_end for t in launched),
           contact_jobs=len(states), delivery=delivery, errors=errors, erp_ms=erp, scheduled_ms=totals, extra_ms=extra_ms,
           text_wait_ms=stats(total - http for total, http in texts),
           text_post_ms=stats(http for _, http in texts),
           capture_start_ms=stats(capture), post_ms=stats(t[1] for t in times.values()))
    return errors


def main(db):
    check(db.cr.dbname.startswith("cc_bench_erp") and PROXY == "http://proxy"
          and socket.gethostbyname("lab.invalid") == "127.0.0.1", "Lab only")
    check(not db["cc.inbox"].with_context(active_test=False).search_count([])
          and not db["queue.job"].search_count([]), "Fresh disposable DB required")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain("/tmp/lab/server.pem", "/tmp/lab/server.key")
    with ThreadingHTTPServer(("127.0.0.1", 9443), Mock) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.captures, server.posts = {}, []
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            fixture = fixtures(db)
            browser, uid, channel, customer, quote, invoice = fixture
            for _ in range(4):
                sale(browser, customer, quote, invoice)
            report(warm=True)
            runs = [("sync", 8032, 0), ("sync", 8032, 4), ("balanced", 8032, 4),
                    ("balanced", 8032, 80), ("sync", 8032, 80),
                    ("sync", 8048, 80), ("balanced", 8048, 80), ("balanced", 8048, 0)]
            if release.version_info[0] == 18:
                runs.reverse()
            failures = {}
            for seq, (mode, port, rate) in enumerate(runs):
                errors = phase(db, fixture, server, seq, mode, port, rate)
                if errors:
                    failures[seq] = errors
            browser.close()
            domain = [("partner_id", "=", customer), ("state", "=", "draft")]
            expected = 4 + SAMPLES * len(runs)
            orders = db["sale.order"].search(domain)
            invoices = db["account.move"].search(domain)
            check(len(orders) == len(orders.order_line) == expected
                  and len(invoices) == len(invoices.invoice_line_ids) == expected + 6,
                  "Draft or item count mismatch")
            check(not failures, failures)
            report(done=True, quotes=len(orders), invoices=len(invoices))
        finally:
            server.shutdown()


if "env" in globals():
    main(env)
