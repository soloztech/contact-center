# License AGPL-3.0-or-later
"""T14. Isolate direct receipts without HTTP, on disposable cc_bench_ack or cc_bench_ack_old.

Install contact_center_waha in an empty offline lab. Debug is optional.
Run via odoo shell --no-http. Real commits, no outgoing requests. Drop after use.
CPU and wall time include commit and callbacks. SQL counts the primary cursor only.
"""
import os
import sys
from time import perf_counter, thread_time
from unittest.mock import patch

import psycopg2

from odoo import SUPERUSER_ID, api, release

if "cc.debug.event" in env:
    from odoo.addons.contact_center_debug.waha import _TRACE, _snapshot

sys.path.insert(0, "/cc/ops/bench")
import erp

N = 100


def receive(registry, payload, debug):
    trace = {}
    mark = _TRACE.set(trace) if debug != "off" else None
    started, cpu = perf_counter(), thread_time()
    try:
        with registry.cursor() as cr:
            db = api.Environment(cr, SUPERUSER_ID, {})
            before = cr.sql_log_count
            routes = db["cc.waha.connection"]
            domain = [
                ("route_id", "=", erp.ROUTE), ("enabled", "=", True),
            ]
            fields = [name for name, field in routes._fields.items() if field.prefetch is True]
            route = routes.search_fetch(domain, fields, limit=1)
            with cr.savepoint():
                mid = route._ingest(*payload).id
            if debug != "off":
                with cr.savepoint(flush=False):
                    _snapshot(trace, 204, (perf_counter() - started) * 1000)
        sql = cr.sql_log_count - before
    finally:
        if mark is not None:
            _TRACE.reset(mark)
    return mid, perf_counter() - started, thread_time() - cpu, sql


def main(db):
    assert db.cr.dbname in ("cc_bench_ack", "cc_bench_ack_old")
    assert not db["cc.inbox"].with_context(active_test=False).search_count([])
    agent = db["res.users"].with_context(no_reset_password=True).create(dict(
        name="Bench", login="bench", groups_id=[(6, 0, [db.ref("contact_center.group_agent").id])],
    ))
    box = db["cc.inbox"].create(dict(name="Bench", user_ids=[(4, agent.id)]))
    server = db["cc.waha.server"].create(dict(name="Fake", url=erp.ORIGIN))
    route = db["cc.waha.connection"].create(dict(
        owner=erp.OWNER, session="fixture", server_id=server.id, box_id=box.id,
        route_id=erp.ROUTE, enabled=True,
    ))
    ch = route._ingest(*erp.signed("text", "FIRST")).cc_channel_id
    # Time only the existing notification connections. Never replace the database.
    connect = psycopg2.connect
    opens = []

    def timed_connect(*args, **kwargs):
        start, cpu = perf_counter(), thread_time()
        result = connect(*args, **kwargs)
        if kwargs.get("database") == "postgres":
            opens.append((perf_counter() - start, thread_time() - cpu))
        return result

    levels = ("off", "errors", "full") if "cc.debug.event" in db else ("off",)
    for index, debug in enumerate(levels):
        if debug != "off":
            route.debug_level = debug
        refs = [f"ACK{index}X{i}" for i in range(N + 5)]
        messages = db["mail.message"].create([
            dict(model=erp.CHANNEL, res_id=ch.id, cc_channel_id=ch.id,
                 cc_episode_id=ch.cc_episode_id.id, cc_external_id=ref,
                 cc_direction="out", cc_state="accepted", body="Bench", message_type="comment",
                 subtype_id=db.ref("mail.mt_comment").id)
            for ref in refs
        ])
        db.cr.commit()
        packets = [erp.signed("ack", ref) for ref in refs]
        for kind in ("advance", "repeat"):
            for packet in packets[:5]:
                receive(db.registry, packet, debug)
            opens.clear()
            with patch.object(psycopg2, "connect", timed_connect):
                rows = [receive(db.registry, packet, debug) for packet in packets[5:]]
            assert [row[0] for row in rows] == messages.ids[5:]
            wall, cpu, sql = zip(*(row[1:] for row in rows))
            print("CC_ACK", release.version_info[0], debug, kind, erp.stats(wall),
                  erp.stats(cpu), "sql", min(sql), max(sql),
                  "postgres", [erp.stats(x) for x in zip(*opens)], flush=True)
        db.cr.rollback()
        assert set(messages.mapped("cc_state")) == {"read"}
        expected = 2 * len(refs) if debug == "full" else 0
        if "cc.debug.event" in db:
            assert db["cc.debug.event"].search_count([]) == expected
    print("CC_ACK_OK")


with patch.dict(os.environ, {"CC_WAHA_HMAC_" + erp.ROUTE.upper(): "fixture-only"}):
    main(env)
