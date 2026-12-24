# License AGPL-3.0-or-later
"""Replay a numeric, de-identified workload in a fresh cc_sample lab only.

Run with odoo shell --no-http, no cron, no egress. Pass /tmp/sample.json.
No legacy modules, source identifiers, addresses, names, bodies or actual files.
People: [key, commercial key, company, opportunities, orders, customer invoices].
Channels: [box, group, person or 0, inbound, outbound, unknown, safe single files,
other links, financial links]. Only the safe singles receive a synthetic PDF.
This measures cardinalities, not event order, contents, storage or byte throughput.
"""
import json
from io import BytesIO
from pathlib import Path
from statistics import median
from time import monotonic

from reportlab.pdfgen.canvas import Canvas
from odoo import release
from odoo.exceptions import AccessError
from odoo.addons.contact_center.inbox import CHANNEL


def check(condition, message):
    if not condition:
        raise ValueError(message)


def sample_people(db, people, seller):
    by_key = {}
    Partner = db["res.partner"]
    for top in (True, False):
        rows = [row for row in people if (row[0] == row[1]) == top]
        records = Partner.create([
            dict(name="Sample partner %d" % key, is_company=bool(company),
                 parent_id=False if top else by_key[entity])
            for key, entity, company, *_ in rows
        ])
        by_key.update((row[0], rec.id) for row, rec in zip(rows, records))
    if people:
        journal = db["account.journal"].create(dict(name="Sample", code="CCHML", type="sale"))
        for model, index, defaults in [
            ("crm.lead", 3, dict(name="Sample", type="opportunity", user_id=seller.id)),
            ("sale.order", 4, dict(user_id=seller.id)),
            ("account.move", 5, dict(move_type="out_invoice", journal_id=journal.id)),
        ]:
            vals = [dict(defaults, partner_id=by_key[row[0]]) for row in people for _ in range(row[index])]
            for i in range(0, len(vals), 100):
                db[model].create(vals[i:i+100])
    return by_key


def populate(db, channels, people, seller, reader):
    # Give the restricted reader a box different from a known media owner.
    media_box = next(r[0] for r in channels if r[6])
    keys = sorted({r[0] for r in channels}, key=lambda key: (key == media_box, key))
    boxes = db["cc.inbox"].create([
        dict(name="Lab %s" % key, user_ids=[(6, 0, [seller.id] + ([reader.id] if key == keys[0] else []))])
        for key in keys
    ])
    box_ids = dict(zip(keys, boxes.ids))
    by_key = sample_people(db, people, seller)
    cr = db.cr
    table = db[CHANNEL]._table
    db.flush_all()
    cr.execute("""CREATE TEMP TABLE workload(
        cid int PRIMARY KEY, box int, is_group bool, partner int,
        incoming int, outgoing int, unknown_count int, files int) ON COMMIT DROP""")
    data = [(10000000+i, box_ids[b], bool(g), by_key[p] if p else None, ni, no, nu, files)
            for i, (b, g, p, ni, no, nu, files, _, _) in enumerate(channels)]
    for i in range(0, len(data), 500):
        cr.execute("INSERT INTO workload VALUES " + ",".join(["%s"] * len(data[i:i+500])), data[i:i+500])
    cr.execute(f"""INSERT INTO {table}
        (id,channel_type,name,active,group_public_id,cc_box_id,cc_is_group,cc_partner_id,create_date)
        SELECT cid,'channel','Lab chat '||cid,true,%s,box,is_group,partner,now()
        FROM workload""", [db.ref("contact_center.group_agent").id])
    cr.execute("""INSERT INTO cc_episode(id,channel_id,opened_at)
        SELECT cid,cid,now()-interval '10 days' FROM workload""")
    cr.execute("""INSERT INTO mail_message
        (model,res_id,cc_channel_id,cc_episode_id,message_type,subtype_id,is_internal,
         date,body,author_id,cc_direction,cc_state,cc_media_kind,cc_media_state,cc_revoked)
        SELECT %s,cid,cid,cid,'comment',%s,false,
               timestamp '2026-01-01' + (cid %% 200000 + n)*interval '1 minute',
               'Sample entry '||n, CASE WHEN n > incoming AND n <= incoming+outgoing THEN %s END,
               CASE WHEN n<=incoming THEN 'in' WHEN n<=incoming+outgoing THEN 'out' END,
               CASE WHEN n<=incoming THEN 'received' WHEN n<=incoming+outgoing THEN 'simulated' END,
               CASE WHEN n<=files THEN 'pdf' END, CASE WHEN n<=files THEN 'ready' END,false
        FROM workload CROSS JOIN LATERAL generate_series(1,incoming+outgoing+unknown_count) n""",
        [CHANNEL, db.ref("mail.mt_comment").id, seller.partner_id.id])
    cr.execute(f"""UPDATE {table} ch SET cc_episode_id=ch.id, cc_latest_at=m.date, cc_latest_id=m.id
        FROM (SELECT DISTINCT ON (cc_channel_id) cc_channel_id,id,date FROM mail_message
              WHERE cc_channel_id IS NOT NULL ORDER BY cc_channel_id,date DESC,id DESC) m
        WHERE ch.id=m.cc_channel_id AND ch.id IN (SELECT cid FROM workload)""")
    cr.execute(f"""INSERT INTO cc_preference (user_id,channel_id,read_through)
        SELECT %s,id,cc_latest_id FROM {table} WHERE id IN (SELECT cid FROM workload) AND id %% 3=0""", [seller.id])
    # Use the same harmless bytes with a distinct private attachment per message.
    raw = BytesIO()
    canvas = Canvas(raw)
    canvas.drawString(50, 750, "Test only")
    canvas.save()
    template = db["ir.attachment"].create(dict(name="lab.pdf", raw=raw.getvalue(),
                                               mimetype="application/pdf", public=False))
    db.flush_all()
    cr.execute("""WITH linked AS (
        INSERT INTO ir_attachment
           (name,type,public,res_model,res_id,store_fname,checksum,mimetype,file_size,db_datas,description)
        SELECT a.name,a.type,false,m.model,m.res_id,a.store_fname,a.checksum,a.mimetype,a.file_size,
               a.db_datas,m.id::text
        FROM mail_message m CROSS JOIN ir_attachment a
        WHERE a.id=%s AND m.cc_channel_id IS NOT NULL AND m.cc_media_state='ready'
        RETURNING id,description
    ) INSERT INTO message_attachment_rel (message_id,attachment_id)
      SELECT description::integer,id FROM linked""", [template.id])
    for name in (table, "mail_message", "cc_preference", "message_attachment_rel"):
        cr.execute("ANALYZE " + name)
    db.invalidate_all()
    return boxes, data


def verify(db, channels, people, seller, reader, boxes, data):
    cr = db.cr
    table = db[CHANNEL]._table
    cr.execute("""SELECT count(*), count(*) FILTER(WHERE cc_direction IS NULL),
        count(*) FILTER(WHERE cc_state IN ('pending','uncertain'))
        FROM mail_message WHERE cc_channel_id IS NOT NULL""")
    totals = [sum(r[i] for r in channels) for i in range(3, 9)]
    check(cr.fetchone() == (sum(totals[:3]), totals[2], 0), "history totals")
    cr.execute("""SELECT count(*) FROM mail_message m JOIN message_attachment_rel r ON r.message_id=m.id
        JOIN ir_attachment a ON a.id=r.attachment_id WHERE m.cc_channel_id IS NOT NULL
        AND a.res_model=m.model AND a.res_id=m.res_id AND NOT a.public AND a.access_token IS NULL""")
    check(cr.fetchone()[0] == totals[3], "private links")
    cr.execute(f"""SELECT count(*) FROM {table} WHERE cc_box_id IS NOT NULL
        AND cc_latest_id IS NOT NULL AND mod(id,3) != 0""")
    unread = cr.fetchone()[0]
    panel = db["cc.inbox"].with_user(seller)
    limited = db["cc.inbox"].with_user(reader)
    tests = [("all", panel, {}, len(data)), ("unread", panel, {"unread": True}, unread),
             ("miss", panel, {"query": "Absent-text-fixture"}, 0),
             ("limited", limited, {}, sum(r[1] == boxes[0].id for r in data))]
    timings = {}
    for key, actor, filters, total in tests:
        elapsed = []
        for i in range(6):
            db.invalidate_all()
            start = monotonic()
            page = actor.get_panel(filters=filters)
            elapsed.append((monotonic()-start)*1000)
            check(page["total"] == total, key)
            if key == "all":
                check(page["unread"] == unread, "unread counter")
        timings[key] = round(median(elapsed[1:]), 1)
    private = next(row[0] for row in data if row[1] != boxes[0].id and row[-1])
    check(panel.get_messages(private), "history")
    check(panel.get_files(private)["items"], "gallery")
    try:
        limited.get_files(private)
    except AccessError:
        pass
    else:
        raise AssertionError("cross-inbox access")
    for model, index in (("crm.lead", 3), ("sale.order", 4), ("account.move", 5)):
        check(db[model].search_count([("partner_id.name", "=like", "Sample partner %")])
              == sum(row[index] for row in people), model)
    # Exercise the two directions without manufacturing partner links.
    checked = 0
    for model in ("crm.lead", "sale.order", "account.move"):
        if not people:
            break
        holders = {row[3] for row in data if row[3]}
        entities = db["res.partner"].browse(list(holders)).commercial_partner_id
        doc = panel.env[model].search([("partner_id", "in", list(holders | set(entities.ids))),
                                      ("company_id", "=", db.company.id)], limit=1)
        if not doc:
            continue
        choices = panel.document_conversations(model, doc.id)["params"]["choices"]
        check(choices and not any(row["pdf"] for row in choices), "disconnected route")
        ch = choices[0]
        pid = ch["partner"]
        entity = db["res.partner"].browse(pid).commercial_partner_id
        action = panel.commercial_documents(ch["id"], pid, entity.id, model, doc.id)
        check(action["resId"] == doc.id, "round trip")
        checked += 1
    check(not db["cc.waha.connection"].with_context(active_test=False).search_count([]), "live route")
    print("CC_SAMPLE", json.dumps(dict(
        series=release.version_info[0], boxes=len(boxes), channels=len(data), unread=unread,
        people=len(people), linked=sum(bool(row[2]) for row in channels),
        round_trips=checked, documents=[sum(row[i] for row in people) for i in range(3, 6)],
        messages=sum(totals[:3]), unknown=totals[2], private_files=totals[3],
        withheld=totals[4], financial=totals[5], median_ms=timings,
    )), flush=True)


def run(db):
    check(db.cr.dbname == "cc_sample" and not db["cc.inbox"].with_context(active_test=False).search_count([])
          and not db["cc.waha.connection"].with_context(active_test=False).search_count([]),
          "requires fresh, disconnected cc_sample")
    obj = json.loads(Path("/tmp/sample.json").read_text())
    channels, people = obj["channels"], obj["people"]
    for rows, width in ((channels, 9), (people, 6)):
        check(all(len(r) == width and all(type(x) is int and 0 <= x <= 100000 for x in r)
                  for r in rows), "numeric aggregates only")
    check(len({r[0] for r in channels}) >= 2 and any(r[6] for r in channels), "need two boxes and a file")
    check(all(r[6] <= sum(r[3:6]) and not (r[1] and r[2]) for r in channels), "invalid shape")
    check(sum(sum(r[3:6]) for r in channels) <= 500000, "workload too large")
    users = db["res.users"]
    agent = db.ref("contact_center.group_agent").id
    sales = db.ref("sales_team.group_sale_salesman").id
    accounting = db.ref("account.group_account_invoice").id
    seller, reader = users.create([
        dict(name=k, login=k, groups_id=[(6, 0, groups)])
        for k, groups in [("sample_seller", [agent, sales, accounting]), ("sample_reader", [agent])]
    ])
    boxes, data = populate(db, channels, people, seller, reader)
    verify(db, channels, people, seller, reader, boxes, data)


if "env" in globals():
    try:
        run(env(context=dict(tracking_disable=True, mail_create_nolog=True, no_reset_password=True)))
    finally:
        env.cr.rollback()
        env.cr.execute("SELECT count(*) FROM cc_inbox")
        check(not env.cr.fetchone()[0], "rollback")
        print("SAMPLE_ROLLBACK_OK", flush=True)
