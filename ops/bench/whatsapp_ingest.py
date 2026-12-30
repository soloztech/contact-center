# License AGPL-3.0-or-later
"""Ingest-only probe. Shell, disposable DB, no provider or network requests and no commit."""
import os
import time
import json
import hmac
from uuid import uuid4
from unittest.mock import patch
from statistics import median
from datetime import datetime, timezone
from math import ceil
from odoo.tests.common import new_test_user


def run(env):
    assert env.cr.dbname.startswith(("cc_test_", "cc_bench_"))
    assert "cc.wuzapi.connection" in env.registry and "cc.evolution.connection" in env.registry
    session = uuid4().hex[:12]
    secret = uuid4().hex
    op = new_test_user(env, login="load_" + session, groups="contact_center.group_agent")
    for provider in ("evolution", "wuzapi"):
        server = env["cc.server"].sudo().create(
            dict(provider=provider, name="synthetic", url="https://example.invalid")
        )
        wuz = provider == "wuzapi"
        box = env["cc.inbox"].sudo().create(dict(name=provider, user_ids=[(4, op.id)]))
        owner = "99" + str(uuid4().int)[:11]
        account = owner + "@s.whatsapp.net"
        jid = "990000000088@s.whatsapp.net"
        instance = "42" if wuz else str(uuid4())
        route = env["cc.%s.connection" % provider].sudo().create(dict(
            box_id=box.id, server_id=server.id, owner=owner, session=session, instance_id=instance, enabled=True))
        os.environ["CC_%s_SECRET_%s" % (provider.upper(), route.route_id.upper())] = secret
        now = datetime.now(timezone.utc).replace(microsecond=0)

        def make(num, outgoing=False, ack=False):
            ref = "ID" + str(num)
            text = {"conversation": "sample " + str(num)}
            if wuz:
                info = dict(ID=ref, Chat=jid, Sender=account if outgoing else jid, IsFromMe=outgoing,
                            IsGroup=False, Timestamp=now.isoformat())
                body = dict(userID=instance, instanceName=session)
                if ack:
                    body.update(type="ReadReceipt", event=dict(info, MessageIDs=[ref], Type="read"), state="Read")
                else:
                    body.update(type="Message", event=dict(Info=info, Message=text))
            else:
                row = dict(instanceId=instance, key=dict(id=ref, remoteJid=jid, fromMe=outgoing or ack),
                           messageTimestamp=int(now.timestamp()), message=text)
                if ack:
                    row.update(status="READ", keyId=ref)
                body = dict(event="messages.update" if ack else "messages.upsert",
                            data=row, sender=account, instance=session)
            raw = json.dumps(body).encode()
            headers = ({"x-hmac-signature": hmac.digest(secret.encode(), raw, "sha256").hex()}
                       if wuz else {"X-CC-Webhook-Token": secret})
            return raw, headers

        def measure(name, packets, rate=False):
            samples = []
            start = time.perf_counter()
            for n, packet in enumerate(packets):
                if rate:
                    time.sleep(max(0, start + n * 0.25 - time.perf_counter()))
                t0, c0, q0 = time.perf_counter(), time.thread_time(), env.cr.sql_log_count
                route._ingest(*packet)
                env.flush_all()
                samples.append([(time.perf_counter() - t0) * 1000, (time.thread_time() - c0) * 1000,
                                env.cr.sql_log_count - q0])
            p95 = sorted(samples)[ceil(len(samples) * 0.95) - 1][0]
            print("CC_INGEST", provider, name, len(samples), "wall_cpu_sql_medians",
                  *(round(median(col), 2) for col in zip(*samples)), "p95ms", round(p95, 2), flush=True)

        route._ingest(*make(0))
        env.flush_all()
        measure("4/s", [make(i) for i in range(1, 11)], True)
        measure("burst", [make(i) for i in range(11, 75)])
        measure("replay", [make(i) for i in range(11, 19)])
        measure("echo", [make(i, outgoing=True) for i in range(75, 83)])
        measure("ack", [make(i, ack=True) for i in range(75, 83)])
        rows = env["mail.message"].sudo().search([("cc_connection_id","=",route.connection_id.id)])
        assert len(rows) == 83 and len(rows.cc_channel_id) == 1
        assert len(rows.filtered(lambda m: m.cc_direction == "out" and m.cc_state == "read")) == 8
        print("CC_INGEST_OK", provider, "events=99 rows=83 ack=8 replay=8 duplicate=0", flush=True)


with patch.dict(os.environ), patch("requests.sessions.Session.request", side_effect=AssertionError("Network disabled")):
    try:
        run(env)
    finally:
        env.cr.rollback()
