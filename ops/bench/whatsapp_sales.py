# License AGPL-3.0-or-later
"""Isolated Odoo ORM probe. Only in cc_test_trade. Commits synthetic drafts and messages.
Wall and Python thread CPU in ms, cursor SQL count. Includes a fresh cursor, create,
total check and commit. No HTTP, proxy, browser, cron, tax, payment or order confirmation.
Rate phases target 5 quotes/s, 4 events/s. Burst phases have no pacing on either thread.
"""
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from math import ceil
from statistics import median
from time import perf_counter, sleep, thread_time
from unittest.mock import patch
from uuid import uuid4

from odoo import SUPERUSER_ID, api, release


def report(label, operation, samples):
    def stats(col):
        xs = sorted(row[col] for row in samples)
        return [round(median(xs), 2), round(xs[ceil(.95 * len(xs)) - 1], 2)]
    print("CC_TRADE", label, operation, len(samples), "p50_p95_ms", *stats(2),
          "cpu_ms", *stats(3), "sql", *stats(4), flush=True)


def run(db):
    if (db.cr.dbname != "cc_test_trade" or "cc.debug.event" in db.registry
            or db["ir.module.module"].search_count([("name", "=", "contact_center_debug"),
                                                    ("state", "=", "installed")])):
        raise RuntimeError("Requires the disposable cc_test_trade database without diagnostic addon")
    registry = db.registry
    batch = uuid4().hex[:12]
    user = db["res.users"].with_context(no_reset_password=True).create(dict(
        name="Bench", login="trade_" + batch, groups_id=[(6, 0, [
            db.ref("sales_team.group_sale_salesman").id, db.ref("contact_center.group_agent").id])]))
    uid = user.id
    partner = db["res.partner"].create(dict(name="Synthetic buyer", user_id=uid)).id
    product = db["product.product"].create(dict(name="Bench service", type="service"))
    pid, unit = product.id, product.uom_id.id
    routes = {}
    secret = uuid4().hex
    jid = "990000000088@s.whatsapp.net"
    for kind in ("wuzapi", "evolution"):
        server = db["cc.server"].create(
            dict(provider=kind, name="Synthetic", url="https://example.invalid")
        )
        model = "cc.%s.connection" % kind
        box = db["cc.inbox"].create(dict(name=kind, user_ids=[(4, uid)]))
        owner = "99" + str(uuid4().int)[:11]
        iid = "42" if kind == "wuzapi" else str(uuid4())
        route = db[model].create(dict(box_id=box.id, server_id=server.id, owner=owner, session=batch,
                                      instance_id=iid, enabled=True, allow_send=False))
        os.environ["CC_%s_SECRET_%s" % (kind.upper(), route.route_id.upper())] = secret
        routes[kind] = model, route.id, owner, iid, route.connection_id.id
    db.cr.commit()

    def packet(kind, ref):
        model, rid, owner, iid, _ = routes[kind]
        stamp = datetime.now(timezone.utc).replace(microsecond=0)
        msg = dict(conversation="Bench")
        if kind == "wuzapi":
            info = dict(Chat=jid, Sender=jid, IsFromMe=False, IsGroup=False, ID=ref, Timestamp=stamp.isoformat())
            event = dict(type="Message", userID=iid, instanceName=batch, event=dict(Info=info, Message=msg))
        else:
            key = dict(id=ref, remoteJid=jid, fromMe=False)
            event = dict(event="messages.upsert", instance=batch, sender=owner + "@s.whatsapp.net",
                         data=dict(key=key, message=msg, instanceId=iid, messageTimestamp=int(stamp.timestamp())))
        raw = json.dumps(event).encode()
        headers = ({"x-hmac-signature": hmac.digest(secret.encode(), raw, "sha256").hex()}
                   if kind == "wuzapi" else {"X-CC-Webhook-Token": secret})
        return model, rid, raw, headers

    def stream(start, step, packets):
        samples = []
        for n, event in enumerate(packets):
            delay = start + n * step - perf_counter()
            if delay > 0:
                sleep(delay)
            t0, c0 = perf_counter(), thread_time()
            with registry.cursor() as cr:
                before = cr.sql_log_count
                if event:
                    model, rid, raw, headers = event
                    api.Environment(cr, SUPERUSER_ID, {})[model].browse(rid)._ingest(raw, headers)
                else:
                    line = dict(name="Bench", product_id=pid, product_uom_qty=2, price_unit=15,
                                product_uom=unit, tax_id=[(5, 0, 0)])
                    order = api.Environment(cr, uid, {})["sale.order"].create(dict(
                        partner_id=partner, order_line=[(0, 0, line)]))
                    if order.state != "draft" or len(order.order_line) != 1 or order.amount_total != 30:
                        raise ValueError("Unexpected draft amount or state")
                cr.commit()
                queries = cr.sql_log_count - before
            t1 = perf_counter()
            samples.append((t0, t1, 1000 * (t1 - t0), 1000 * (thread_time() - c0), queries))
        return samples

    print("CC_TRADE_BEGIN", release.version_info[0], "fresh_cursor_commit no_http no_debug",
          "rate=5_quotes_4_events_per_second burst=unpaced sample=20", flush=True)
    stream(0, 0, [None] * 3)
    for kind in routes:
        stream(0, 0, [packet(kind, "WARM")])
    # Separate paced and unpaced controls. A replay every eighth packet tests deduplication.
    with ThreadPoolExecutor(1) as pool:
        for kind, mode in [(None, "rate"), ("wuzapi", "rate"), ("evolution", "rate"),
                           ("evolution", "burst"), ("wuzapi", "burst"), (None, "burst")]:
            rate = mode == "rate"
            name = (kind or "idle") + "_" + mode
            refs = [mode + str(i if (i+1) % 8 else i-1) for i in range(16 if rate else 48)] if kind else []
            events = [packet(kind, ref) for ref in refs]
            start = perf_counter() + .05
            task = pool.submit(stream, start, .25 if rate else 0, events)
            sales = stream(start, .20 if rate else 0, [None] * 20)
            traffic = task.result()
            report(name, "sale", sales)
            if not kind:
                continue
            report(name, "ingest", traffic)
            overlap = sum(any(a < y and b > x for x, y, *_ in traffic) for a, b, *_ in sales)
            db.cr.rollback()
            messages = db["mail.message"].search([
                ("cc_connection_id", "=", routes[kind][-1]), ("cc_external_id", "in", refs)])
            found = messages.mapped("cc_external_id")
            lost, dup = len(set(refs) - set(found)), len(found) - len(set(found))
            elapsed = traffic[-1][1] - traffic[0][0]
            print("CC_TRADE_CHECK", name, "events", len(refs), "replay", len(refs)-len(set(refs)),
                  "lost", lost, "duplicate", dup, "quotes_overlapping", overlap, "ingest_s", round(elapsed, 3), flush=True)
            if lost or dup or len(messages.cc_channel_id) != 1:
                raise ValueError("Identity or count drift")
    db.cr.rollback()
    drafts = db["sale.order"].search([("partner_id", "=", partner), ("state", "=", "draft")])
    if len(drafts) != 123 or len(drafts.order_line) != 123 or sum(drafts.mapped("amount_total")) != 3690:
        raise ValueError("Committed draft count or total changed")
    print("CC_TRADE_OK", release.version_info[0], "drafts=123 total=3690", flush=True)


with patch.dict(os.environ), patch("requests.sessions.Session.request", side_effect=AssertionError("No HTTP")):
    run(env)
