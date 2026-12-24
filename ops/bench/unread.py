# License AGPL-3.0-or-later
"""Run via odoo shell --no-http on a fresh disposable cc_test_unread[_old].

Commits 10,000 synthetic note threads and one conversation with a real ORM
write conflict. No network or external credentials. Drop the DB afterwards.
The four concurrent readers have different inbox scopes and personal states.
Reported pg_stat_database temporary-file deltas cover only the reader phase.
"""
from concurrent.futures import ThreadPoolExecutor
from math import ceil
from statistics import median
from threading import Barrier
from time import perf_counter, sleep, thread_time

from odoo import api, release
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.exceptions import UserError
from psycopg2.errors import SerializationFailure


SIZE = 2500  # per inbox
FIRST_ID = 10000000


def setup(db):
    cr = db.cr
    assert cr.dbname in ("cc_test_unread", "cc_test_unread_old")
    assert not db["cc.inbox"].with_context(active_test=False).search_count([])
    companies = [db.company.id, db["res.company"].create({"name": "Other lab"}).id]
    group = db.ref("contact_center.group_agent").id
    users = db["res.users"].with_context(no_reset_password=True).create([
        dict(name=f"Agent {i}", login=f"agent_unread{i}", company_id=companies[0],
             company_ids=[(6, 0, companies)], groups_id=[(6, 0, [group])])
        for i in range(2)
    ])
    boxes = db["cc.inbox"].create([
        dict(name=f"Box {i}", company_id=companies[i // 2],
             user_ids=[(6, 0, users[:1].ids if i % 2 else users.ids)])
        for i in range(4)
    ])
    box = boxes[0].with_context({}, allowed_company_ids=[companies[0]])
    msg = box._receive("test:1", "Concurrent", "Initial", "initial")
    cid = msg.cc_channel_id.id
    box.with_user(users[1]).perform(cid, "join")
    for user in users:
        box.with_user(user).perform(cid, "read", msg.id)
    db.flush_all()
    table = db[CHANNEL]._table
    cr.execute("""
        CREATE TEMP TABLE fixture ON COMMIT DROP AS
        SELECT %s + n AS id, (n-1) / %s AS bucket, n,
               TIMESTAMP '2025-04-01' + n * INTERVAL '1 second' AS stamp
          FROM generate_series(1, %s) AS n
    """, (FIRST_ID, SIZE, SIZE * 4))
    cr.execute(f"""
        INSERT INTO {table}
          (id, name, channel_type, group_public_id, active, create_date, cc_box_id, cc_is_group, cc_due)
        SELECT id, 'Conversation '||n, 'channel', %s, FALSE, stamp, (%s)[bucket+1], FALSE, FALSE
          FROM fixture
    """, (group, boxes.ids))
    cr.execute("INSERT INTO cc_episode (id,channel_id,opened_at) SELECT id,id,stamp FROM fixture")
    cr.execute("""
        INSERT INTO mail_message
          (id,date,model,res_id,cc_channel_id,cc_episode_id,message_type,is_internal,
           subtype_id,body,author_id,cc_direction)
        SELECT id,stamp,%s,id,id,id,'comment',TRUE,%s,'<p>Note '||n||'</p>',%s,'note'
          FROM fixture
    """, (CHANNEL, db.ref("mail.mt_note").id, users[0].partner_id.id))
    cr.execute(f"""
        UPDATE {table} c SET cc_latest_id=f.id, cc_latest_at=f.stamp, cc_episode_id=f.id
          FROM fixture f WHERE c.id=f.id
    """)
    # A reads 90 percent. B has no access to odd buckets and a different unread set.
    cr.execute("""
        INSERT INTO cc_preference (channel_id,user_id,read_through,archived)
        SELECT id,%s,CASE WHEN n %% 10 = 1 THEN 0 ELSE id END,FALSE FROM fixture
        UNION ALL
        SELECT id,%s,CASE WHEN n %% 10 IN (2,3,4) THEN 0 ELSE id END,FALSE
          FROM fixture WHERE bucket %% 2 = 0
    """, tuple(users.ids))
    for name in (table, "cc_preference", "mail_message"):
        cr.execute("ANALYZE " + name)
    cr.commit()
    return companies, users.ids, boxes.ids, cid, msg.id


def race(registry, uid, bid, cid, company):
    # Force two snapshots before either update. Replicate one HTTP serialization retry.
    gate = Barrier(2, timeout=30)
    context = {"allowed_company_ids": [company]}

    def writer(note):
        for attempt in (0, 1):
            try:
                with registry.cursor() as cr:
                    box = api.Environment(cr, uid, context)["cc.inbox"].browse(bid)
                    if not attempt:
                        cr.execute("SELECT id FROM cc_inbox WHERE id=%s", [bid])
                        gate.wait()
                    if note:
                        box.perform(cid, "note", "Concurrent note")
                    else:
                        box.sudo()._receive("test:1", "Concurrent", "Next", "next")
                return attempt
            except SerializationFailure:
                if attempt:
                    raise

    with ThreadPoolExecutor(max_workers=2) as pool:
        retries = sum(pool.map(writer, (True, False)))
    with registry.cursor() as cr:
        panel = api.Environment(cr, uid, context)["cc.inbox"]
        assert sorted(row["direction"] for row in panel.get_messages(cid)) == ["in", "in", "note"]
    print("CC_RACE", "retries", retries, flush=True)


def temporary(db):
    # Let the isolated PostgreSQL backends report their counters. Do not reset statistics.
    sleep(1.2)
    db.cr.rollback()
    db.cr.execute("SELECT temp_files,temp_bytes FROM pg_stat_database WHERE datname=current_database()")
    return db.cr.fetchone()


def read(registry, uid, companies, scope, expected, cid, gate):
    samples = []

    def page(unread, offset=0):
        with registry.cursor() as cr:
            panel = api.Environment(cr, uid, {"allowed_company_ids": companies})["cc.inbox"]
            count, wall, cpu = cr.sql_log_count, perf_counter(), thread_time()
            data = panel.get_panel(filters={"unread": unread}, offset=offset)
            samples.append((unread, (perf_counter()-wall)*1000, (thread_time()-cpu)*1000,
                            cr.sql_log_count-count))
        assert {box["id"] for box in data["boxes"]} == scope
        assert data["unread"] == len(expected)
        assert data["total"] == (len(expected) if unread else SIZE*len(scope) + bool(cid))
        assert data["offset"] == offset
        for row in data["conversations"]:
            assert row["box_id"] in scope and row["unread"] == (row["id"] in expected)
            if row["id"] == cid:
                assert row["due"] and row["unread"]
        return [row["id"] for row in data["conversations"]]

    page(False)
    samples.clear()
    gate.wait()
    page(False)
    seen = []
    while len(seen) < len(expected):
        ids = page(True, len(seen))
        assert ids
        seen.extend(ids)
    assert len(seen) == len(expected) and set(seen) == expected
    print("CC_SCOPE", uid, companies[0], len(scope), len(seen), flush=True)
    return samples


def revoke(registry, uid, bid, cid, company):
    context = {"allowed_company_ids": [company]}
    with registry.cursor() as cr:
        panel = api.Environment(cr, uid, context)["cc.inbox"]
        if not hasattr(panel, "set_priority"):
            return
        episode = panel._checked(cid).cc_episode_id.id
        # Start in the agent's authorized snapshot, then remove them in another transaction.
        with registry.cursor() as other:
            admin = api.Environment(other, 1, context)
            admin["cc.inbox"].browse(bid).write({"user_ids": [(3, uid)]})
        try:
            panel.set_priority(cid, episode, "urgent", "normal")
        except SerializationFailure:
            cr.rollback()
        else:
            cr.rollback()
            raise AssertionError("Stale priority change allowed after revocation")
    with registry.cursor() as cr:
        admin = api.Environment(cr, 1, context)
        assert not admin[CHANNEL].browse(cid).cc_priority
        assert not admin["cc.movement"].search_count([("action", "=", "priority")])
    print("CC_REVOCATION_OK", flush=True)


def main(db):
    companies, users, boxes, cid, old = setup(db)
    race(db.registry, users[1], boxes[0], cid, companies[0])
    with db.registry.cursor() as cr:
        panel = api.Environment(cr, users[0], {"allowed_company_ids": companies})["cc.inbox"]
        try:
            panel.perform(cid, "read", old)
        except UserError:
            pass
        else:
            raise AssertionError("Obsolete read cleared the pending message")
    before = temporary(db)
    gate = Barrier(4, timeout=60)
    with ThreadPoolExecutor(max_workers=4) as pool:
        readers = []
        for company in range(2):
            active = [companies[company], companies[1-company]]
            for user in range(2):
                buckets = range(2*company, 2*company + 2-user)
                scope = {boxes[b] for b in buckets}
                target = (2, 3, 4) if user else (1,)
                expected = {FIRST_ID + b*SIZE + k for b in buckets
                            for k in range(1, SIZE+1) if k % 10 in target}
                if not company:
                    expected.add(cid)
                readers.append(pool.submit(read, db.registry, users[user], active, scope, expected,
                                           None if company else cid, gate))
        samples = [row for task in readers for row in task.result()]
    after = temporary(db)
    for unread in (False, True):
        wall, cpu, sql = zip(*(r[1:] for r in samples if r[0] == unread))
        print("CC_TIMES", release.version_info[0], "unread" if unread else "all",
              "n", len(wall), "median_ms", round(median(wall), 2),
              "p95_ms", round(sorted(wall)[ceil(.95*len(wall))-1], 2),
              "cpu_ms", round(median(cpu), 2), "sql", min(sql), max(sql), flush=True)
    revoke(db.registry, users[1], boxes[0], cid, companies[0])
    print("CC_UNREAD_OK", "temp_files", after[0]-before[0], "temp_bytes", after[1]-before[1])


main(env)
