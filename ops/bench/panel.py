# License AGPL-3.0-or-later
"""Redirect into odoo shell --no-http on a fresh disposable cc_bench_* DB only.
Commits synthetic fixtures for independent readers. Drop DB after each run.
SQL counts per cursor, wall and caller thread CPU in ms, one Python process.
"""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from statistics import median
from threading import Barrier, Lock
from time import perf_counter, thread_time
from unittest.mock import patch

from odoo import api, release
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.addons.contact_center_whatsapp.waha.transport import Client

SIZE = 2000
ROUNDS = 5
OUTPUT = Lock()


def report(**values):
    with OUTPUT:
        print("CC_BENCH", json.dumps(dict(series=release.version, **values)), flush=True)


def check(ok, reason):
    if not ok:
        raise AssertionError(reason)


def recovery(db, uid):
    box = db["cc.inbox"].create(dict(name="Gap", user_ids=[(6, 0, [uid])]))
    server = db["cc.server"].create(dict(provider="waha", name="Mock", url="https://example.invalid"))
    conn = db["cc.waha.connection"].create(dict(
        owner="901@c.us", session="support", server_id=server.id, box_id=box.id, enabled=True,
    ))
    wiz = db["cc.waha.recovery"].with_user(uid).create(dict(
        connection_id=conn.id, start=datetime(2023, 11, 14, 22, 13, 20),
        stop=datetime(2023, 11, 14, 22, 43, 20),
    ))
    rows = []
    peer = "902@c.us"
    for i in range(31):
        ref = "GAP%03d" % i
        info = dict(ID=ref, Chat=peer, Sender=peer, IsGroup=False, IsFromMe=False)
        rows.append({
            "timestamp": 1700000000 + i * 60, "from": peer, "fromMe": False,
            "ack": 2, "id": "false_" + peer + "_" + ref, "body": "Synthetic",
            "_data": dict(Info=info, Message={"conversation": "Synthetic"}, IsReal=True),
        })

    def serve(path, body=None, **kw):
        check(body is None, "Unexpected write")
        if path == "/api/sessions/support":
            return dict(name="support", me=dict(id="901@c.us", lid="1001@lid"), status="WORKING")
        check(path.startswith("/api/support/chats/all/messages?") and all(
            s in path for s in ("downloadMedia=false", "timestamp.gte=1700000000",
                                "timestamp.lte=1700001800")), "Unexpected history request")
        return rows

    def snapshot():
        msgs = db["mail.message"].search([("cc_channel_id.cc_box_id", "=", box.id)])
        return sorted((m.cc_external_id, m.id) for m in msgs)

    fake = {conn.origin_ref: server.url, conn.api_ref: "mock", conn.secret_ref: "mock"}
    before = []
    with patch.dict(os.environ, fake), patch.object(Client, "request", side_effect=serve):
        for attempt in (1, 2):
            start = perf_counter()
            wiz.action_preview()
            check(snapshot() == before, "Preview changed history")
            wiz.action_apply()
            current = snapshot()
            check([key for key, _ in current] == ["GAP%03d" % i for i in range(31)],
                  "Missing or repeated native IDs")
            check(not before or before == current, "Local IDs changed on replay")
            report(case="mock_gap_30min", attempt=attempt, ids=len(current),
                   wall_ms=round((perf_counter() - start) * 1000, 2))
            before = current


def seed(db, users):
    box = db["cc.inbox"].create(dict(name="Bench", user_ids=[(6, 0, users.ids)]))
    group = db.ref("contact_center.group_agent").id
    subtype = db.ref("mail.mt_note").id
    ids = []
    for start in range(0, SIZE, 200):
        channels = db[CHANNEL].with_context(tracking_disable=True).create([
            dict(name="Bench %04d" % i, channel_type="channel", group_public_id=group,
                 cc_box_id=box.id) for i in range(start, min(start + 200, SIZE))
        ])
        channels.channel_member_ids.unlink()
        ids.extend(channels.ids)
        episodes = db["cc.episode"].create([dict(channel_id=c) for c in channels.ids])
        notes = db["mail.message"].create([
            dict(model=CHANNEL, res_id=c, cc_channel_id=c, cc_episode_id=e,
                 message_type="comment", is_internal=True, subtype_id=subtype,
                 body="Synthetic note", author_id=users[-1].partner_id.id, cc_direction="note")
            for c, e in zip(channels.ids, episodes.ids)
        ])
        db.flush_all()
        db.cr.execute(f"""
            UPDATE {channels._table} c SET cc_latest_id=m.id, cc_episode_id=m.cc_episode_id,
                   cc_latest_at=m.date FROM mail_message m
             WHERE m.id IN %s AND c.id=m.cc_channel_id
        """, [tuple(notes.ids)])
        db["cc.preference"].create([
            dict(channel_id=c, user_id=uid, read_through=m)
            for i, (c, m) in enumerate(zip(channels.ids, notes.ids), start)
            for n, uid in enumerate(users.ids) if i % 4 < n
        ])
        db.invalidate_all()
    for table in (db[CHANNEL]._table, "cc_preference", "mail_message"):
        db.cr.execute("ANALYZE " + table)
    db.cr.commit()
    return ids


def measure(registry, users, ids, parallel):
    gate = Barrier(len(users)) if parallel else None

    def reader(n, uid):
        unread = {cid for i, cid in enumerate(ids) if i % 4 >= n}
        for case in ("metadata", "list", "unread"):
            samples = []
            for turn in range(ROUNDS + 1):
                with registry.cursor() as cr:
                    panel = api.Environment(cr, uid, {})["cc.inbox"]
                    if gate:
                        gate.wait(timeout=30)
                    q, start, cpu = cr.sql_log_count, perf_counter(), thread_time()
                    if case == "metadata":
                        domain = panel._panel_domain(panel._authorized(), {})
                        rows = panel._panel_metadata(domain, "")
                        count = sum(bool(row[4]) for row in rows)
                    else:
                        data = panel.get_panel(filters={"unread": case == "unread"})
                        count = data["unread"]
                    sample = (cr.sql_log_count - q, (perf_counter() - start) * 1000,
                              (thread_time() - cpu) * 1000)
                    check(count == len(unread), "Incorrect personal count")
                    if case != "metadata":
                        total = count if case == "unread" else len(ids)
                        page = data["conversations"]
                        check(data["total"] == total and len(page) == min(total, data["limit"]),
                              "Incorrect page size")
                        check(all(bool(r["unread"]) == (r["id"] in unread)
                                  and (case != "unread" or r["unread"]) for r in page),
                              "Incorrect page flags")
                    if turn:
                        samples.append(sample)
            sql, wall, cpu_ms = zip(*samples)
            report(case=case, readers=len(users) if parallel else 1, operator=n,
                   unread=count, rounds=ROUNDS, sql_range=[min(sql), max(sql)],
                   wall_median_ms=round(median(wall), 2), wall_max_ms=round(max(wall), 2),
                   cpu_median_ms=round(median(cpu_ms), 2))

    if parallel:
        with ThreadPoolExecutor(max_workers=len(users)) as pool:
            list(pool.map(reader, range(len(users)), users))
    else:
        for n, uid in enumerate(users):
            reader(n, uid)


def main(db):
    check(db.cr.dbname.startswith("cc_bench_"), "Use a disposable cc_bench_* database")
    check(not db["cc.inbox"].with_context(active_test=False).search_count([]),
          "Requires fresh disposable database")
    groups = [db.ref("contact_center.group_agent").id]
    Users = db["res.users"].with_context(no_reset_password=True)
    manager = Users.create(dict(name="Gap", login="bench_gap", groups_id=[
        (6, 0, groups + [db.ref("contact_center.group_manager").id])]))
    recovery(db, manager.id)
    db.cr.rollback()
    users = Users.create([dict(name="Bench %s" % i, login="bench_%s" % i,
                               groups_id=[(6, 0, groups)]) for i in range(4)])
    start = perf_counter()
    ids = seed(db, users)
    report(case="seed", channels=len(ids), notes=len(ids), seconds=round(perf_counter()-start, 2))
    for parallel in (False, True):
        measure(db.registry, users.ids, ids, parallel)


main(env)
