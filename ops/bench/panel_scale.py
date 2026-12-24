# License AGPL-3.0-or-later
"""Redirect into isolated odoo shell with contact_center and no external access.
Only disposable cc_scale_small (10k) / cc_scale_large (100k). First run commits
synthetic data with fixed IDs. Compare revisions on this same DB then drop it.
CC_SCALE: series, DB, case, response hash, total, samples after warm-up, medians
(wall and caller CPU in ms), min and max SQL count. Compare hashes first.
"""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from threading import Barrier
from time import perf_counter, thread_time

from odoo import api, release
from odoo.addons.contact_center.inbox import CHANNEL, MEMBER


def seed(db, size):
    cr, channel, member = db.cr, db[CHANNEL], db[MEMBER]
    tag = channel._fields["cc_tag_ids"]
    group = db.ref("contact_center.group_agent").id
    users = db["res.users"].with_context(no_reset_password=True).create([
        dict(name=f"Reader {i}", login=f"scale{i}", groups_id=[(6, 0, [group])])
        for i in range(3)
    ])
    boxes = db["cc.inbox"].create([
        dict(name=f"Box {i}", user_ids=[(6, 0, users.ids if not i else users[:2].ids)])
        for i in range(5)
    ])
    label = db["cc.label"].create({"name": "Label", "company_id": db.company.id})
    db.flush_all()
    cr.execute("""
        CREATE TEMPORARY TABLE fixture ON COMMIT DROP AS
        SELECT i, i + 10000000 AS id, TIMESTAMP '2025-04-01' + i * INTERVAL '1 second' AS stamp
          FROM generate_series(1, %s) n(i)
    """, (size,))
    cr.execute(f"""
        INSERT INTO {channel._table}
          (id, name, channel_type, group_public_id, active, create_date, cc_box_id, cc_is_group, cc_due)
        SELECT id, 'Conversation '||i, 'channel', %s, FALSE, stamp, (%s)[i %% 5 + 1],
               i %% 17 = 0, i %% 3 = 0
          FROM fixture
    """, (group, boxes.ids))
    cr.execute("INSERT INTO cc_episode (id,channel_id,opened_at) SELECT id,id,stamp FROM fixture")
    cr.execute("""
        INSERT INTO mail_message
          (id,date,model,res_id,cc_channel_id,cc_episode_id,message_type,is_internal,
           subtype_id,body,author_id,cc_direction)
        SELECT id, stamp, %s, id, id, id, 'comment', TRUE, %s,
               '<p>Note '||i||'</p>', %s, 'note'
          FROM fixture
    """, (CHANNEL, db.ref("mail.mt_note").id, users[1].partner_id.id))
    cr.execute(f"""
        UPDATE {channel._table} c
           SET cc_latest_id = f.id, cc_latest_at = f.stamp,
               cc_episode_id = CASE WHEN f.i % 7 != 0 THEN f.id END
          FROM fixture f WHERE c.id = f.id
    """)
    extra = ",new_message_separator" if release.version_info[0] >= 18 else ""
    separator = ",0" if extra else ""
    cr.execute(f"""
        INSERT INTO {member._table} (channel_id,partner_id,cc_active_episode_id{extra})
        SELECT id, %s, CASE WHEN i %% 7 != 0 THEN id END{separator}
          FROM fixture WHERE i %% 3 = 0
    """, (users[0].partner_id.id,))
    cr.execute(f"""
        INSERT INTO {tag.relation} ({tag.column1},{tag.column2})
        SELECT id,%s FROM fixture WHERE i %% 2 = 0
    """, (label.id,))
    cr.execute("""
        INSERT INTO cc_preference (channel_id,user_id,read_through,archived)
        SELECT id,%s,CASE WHEN i %% 4 != 0 THEN id ELSE 0 END, i %% 11 = 0 FROM fixture
    """, (users[0].id,))
    for table in (channel._table, member._table, tag.relation, "cc_preference", "mail_message"):
        cr.execute("ANALYZE " + table)
    cr.commit()


def read(registry, uid, filters, gate):
    with registry.cursor() as cr:
        panel = api.Environment(cr, uid, {})["cc.inbox"]
        if gate:
            gate.wait(timeout=30)
        q, wall, cpu = cr.sql_log_count, perf_counter(), thread_time()
        result = panel.get_panel(filters=filters)
        elapsed, cpu_ms = 1000 * (perf_counter() - wall), 1000 * (thread_time() - cpu)
        return result, elapsed, cpu_ms, cr.sql_log_count - q


def measure(db, uid, name, filters, rounds, readers=1):
    reference = None
    samples = []
    gate = Barrier(readers) if readers > 1 else None
    with ThreadPoolExecutor(max_workers=readers) as pool:
        for turn in range(rounds + 1):
            calls = [pool.submit(read, db.registry, uid, filters, gate) for _ in range(readers)]
            for call in calls:
                result, wall, cpu, sql = call.result()
                if reference is None:
                    reference = result
                assert result == reference, name
                if turn:
                    samples.append((wall, cpu, sql))
    wall, cpu, sql = zip(*samples)
    digest = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
    print("CC_SCALE", release.version_info[0], db.cr.dbname, name, digest,
          reference["total"], len(samples), round(median(wall), 2), round(median(cpu), 2),
          min(sql), max(sql), flush=True)


def main(db):
    size = {"cc_scale_small": 10000, "cc_scale_large": 100000}[db.cr.dbname]
    small = size == 10000
    if not db["cc.inbox"].with_context(active_test=False).search_count([]):
        seed(db, size)
    operator = db["res.users"].search([("login", "=", "scale0")])
    restricted = db["res.users"].search([("login", "=", "scale2")])
    assert operator and restricted
    measure(db, operator.id, "list", {}, 7 if small else 3)
    if small:
        measure(db, operator.id, "concurrent", {}, 5, 4)
        measure(db, operator.id, "unread", {"unread": True}, 3)
        measure(db, restricted.id, "restricted", {"query": "Note 9998"}, 2)
    measure(db, operator.id, "broad", {"query": "conversation"}, 3 if small else 2)
    measure(db, operator.id, "selective", {"query": "Note 9998"}, 3 if small else 2)
    measure(db, operator.id, "miss", {"query": "missing"}, 4 if small else 2)


main(env)
