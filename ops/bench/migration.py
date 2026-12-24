# License AGPL-3.0-or-later
"""T26. Rehearse a normalized legacy handoff on disconnected lab databases only.

No extractor, live identifiers or externally supplied files. Run the phases in
ops/migration.md. The two mig_* tables exist only in the disposable database.
"""
import os
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from reportlab.pdfgen.canvas import Canvas

from odoo import release
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.exceptions import AccessError


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def denied(call, *args):
    try:
        call(*args)
    except AccessError:
        return
    raise AssertionError("Access should have been denied")


def pdf(i):
    buf = BytesIO()
    page = Canvas(buf, invariant=1)
    page.drawString(45, 750, "Fixture %s" % i)
    page.save()
    return buf.getvalue()


# Local source ID, channel, direction, plain text, quoted source, file classes.
# Same second and same file bytes across inboxes are deliberate.
HISTORY = [
    (1, 0, "in", "One < two & three", None, ["chat"]),
    (2, 0, "out", "Invoice", 1, ["account.move"]),
    (3, 0, "note", "Internal", None, []),
    (4, 0, "in", "", None, []),  # deleted
    (5, 0, "out", "Bundle", None, ["chat"] * 50 + ["energy.bill", "energy.bill.statement"]),
    (6, 1, "in", "Second inbox", None, ["chat"]),
    (7, 2, "in", "Member one", None, []),
    (8, 2, "in", "Member two", 7, []),
    (9, 1, False, "Unknown direction", None, []),
]
DATE = datetime(2026, 5, 1, 23, 59, 59)
SOURCE = Path("/tmp/lab/mig-source")


def source_bytes(position):
    path = SOURCE / f"{position:02d}.pdf"
    require(path.is_file(), "Missing source file")
    raw = path.read_bytes()
    require(raw == pdf(position), "Source bytes changed")
    return raw


def seed(db):
    agent = db.ref("contact_center.group_agent").id
    finance = db.ref("account.group_account_invoice").id
    db["res.users"].create([
        dict(login=k, name=k, groups_id=[(6, 0, groups)])
        for k, groups in (("mig_fin", [agent, finance]), ("mig_support", [agent]), ("mig_other", [agent]))
    ])
    customer = db["res.partner"].create({"name": "Legacy customer"})
    journal = db["account.journal"].create({"name": "Lab", "type": "sale", "code": "MIG"})
    invoice = db["account.move"].create(dict(
        move_type="out_invoice", partner_id=customer.id, journal_id=journal.id,
    ))
    db["ir.attachment"].create(dict(
        name="legacy-invoice.pdf", res_model=invoice._name, res_id=invoice.id,
        raw=pdf(2), mimetype="application/pdf", public=False,
    ))
    db.cr.execute("""
        CREATE TABLE mig_history (
            source integer PRIMARY KEY, target integer UNIQUE NOT NULL REFERENCES mail_message
        );
        CREATE TABLE mig_file (
            source integer REFERENCES mig_history, position integer, owner text NOT NULL,
            digest text NOT NULL, target integer UNIQUE REFERENCES ir_attachment,
            PRIMARY KEY (source, position)
        )
    """)


def actors(db):
    return [db["res.users"].search([("login", "=", login)]).ensure_one()
            for login in ("mig_fin", "mig_support", "mig_other")]


def original(db):
    return db["ir.attachment"].search([
        ("res_model", "=", "account.move"), ("name", "=", "legacy-invoice.pdf"),
    ]).ensure_one()


def attach(db, source, msg, kinds):
    for pos, kind in enumerate(kinds, 1):
        raw = source_bytes(pos) if len(kinds) > 1 else pdf(2 if kind == "account.move" else 1)
        digest = sha256(raw).hexdigest()
        target = None
        # One visual slot per message. Preserve all unresolved positions and
        # their digests for reconciliation. Never expose a partial bundle.
        if len(kinds) == 1 and kind in ("chat", "account.move"):
            msg._cc_attach(dict(kind="pdf", raw=raw, name="history.pdf", mimetype="application/pdf"))
            file = msg._cc_file().ensure_one()
            target = file.id
            if kind == "account.move":
                src = original(db)
                invoice = db[kind].browse(src.res_id)
                require(invoice.partner_id == msg.cc_channel_id.cc_partner_id and
                        invoice.company_id == msg.cc_channel_id.cc_box_id.company_id and
                        not src.public and not src.access_token and src.raw == raw, "Wrong original")
                snap = db["cc.document.snapshot"].create(dict(
                    model=kind, record_id=src.res_id, partner=invoice.partner_id.id,
                    source_file_id=src.id, stamp=digest, checksum=file.checksum,
                ))
                file.write({"res_model": snap._name, "res_id": snap.id})
                msg.cc_snapshot_id = snap
        elif pos == 1:
            msg.write({"cc_media_kind": "file", "cc_media_state": "unavailable"})
        db.cr.execute("INSERT INTO mig_file VALUES (%s,%s,%s,%s,%s)",
                      [source, pos, kind, digest, target])


def transfer(db, interrupt=False):
    db.cr.execute("SELECT source,target FROM mig_history")
    known = dict(db.cr.fetchall())
    if known:
        return verify(db, known)
    finance, support, other = actors(db)
    a, b = db["cc.inbox"].create([
        dict(name="First", user_ids=[(6, 0, [finance.id, support.id])]),
        dict(name="Second", user_ids=[(6, 0, [other.id])]),
    ])
    one = a._new_channel("Direct", {"archive:1"})
    two = b._new_channel("Direct", {"archive:1"})
    group = a._new_channel("Group", {"archive:group"}, group=True)
    one.cc_partner_id = db["account.move"].browse(original(db).res_id).partner_id
    label = db["cc.label"].create(dict(name="Historical", color=3))
    one.cc_tag_ids = label
    for sid, index, direction, body, quote, kinds in HISTORY:
        ch = (one, two, group)[index]
        speaker = db["mail.guest"].create(dict(name=body, cc_box_id=a.id)) if ch == group else False
        msg = ch._cc_add(
            body, direction, history=True, participant=speaker,
            occurred_at=DATE + timedelta(seconds=sid // 3),
            partner=finance.partner_id.id if direction in ("out", "note") else False,
        )
        # Legacy IDs are not transport IDs. No accidental reply, retry or ACK.
        msg.write(dict(cc_state="received" if direction == "in" else False,
                       cc_quote_id=known.get(quote), cc_revoked=sid == 4))
        db.cr.execute("INSERT INTO mig_history VALUES (%s,%s)", [sid, msg.id])
        known[sid] = msg.id
        attach(db, sid, msg, kinds)
        if interrupt and sid == 5:
            # A source failure has no file to count as transferred or downloadable.
            absent = ch._cc_add("Old missing file", "in", history=True)
            absent.write({"cc_media_kind": "file", "cc_media_state": "unavailable"})
            require(not absent._cc_file() and absent._cc_media_info()["state"] == "unavailable",
                    "Missing original was marked ready")
            raise InterruptedError("Forced failure after files")
    return verify(db, known)


def verify(db, known):
    db.invalidate_all()
    require(set(known) == {r[0] for r in HISTORY}, "Partial source mapping")
    rows = {sid: db["mail.message"].browse(mid).exists().ensure_one() for sid, mid in known.items()}
    require(db["mail.message"].search_count([("cc_channel_id", "!=", False)]) == len(rows), "Duplicates")
    finance, support, other = actors(db)
    one, two, group = [rows[i].cc_channel_id for i in (1, 6, 7)]
    require(one != two and one.cc_box_id != two.cc_box_id and group.cc_box_id == one.cc_box_id
            and group.cc_is_group and not group.cc_partner_id, "Scope")
    require(one.cc_tag_ids.color == 3 and one.cc_tag_ids.name == "Historical", "Tag")
    require(rows[7].author_guest_id and rows[7].author_guest_id != rows[8].author_guest_id, "Speakers")
    require(not two.cc_partner_id and one.cc_partner_id and not rows[9].cc_direction, "Inferred link")
    db.cr.execute("SELECT source,position,owner,digest,target FROM mig_file ORDER BY 1,2")
    links = db.cr.fetchall()
    require([(s, i, k) for s, i, k, *_ in links] ==
            [(s, i, k) for s, *_, kinds in HISTORY for i, k in enumerate(kinds, 1)], "Missing links")
    for sid, pos, kind, digest, target in links:
        if sid == 5:
            require(not target and not rows[sid].attachment_ids and
                    digest == sha256(source_bytes(pos)).hexdigest(), "Unresolved file")
        else:
            file = rows[sid]._cc_file().ensure_one()
            require(target == file.id and not file.public and not file.access_token
                    and digest == sha256(file.raw).hexdigest()
                    and file.raw == pdf(2 if kind == "account.move" else 1), "Attachment integrity")
    for sid, index, direction, body, quote, _ in HISTORY:
        msg = rows[sid]
        ch = (one, two, group)[index]
        if direction in ("out", "note"):
            require(msg.author_id == finance.partner_id, "Changed author")
        if direction == "in" and not ch.cc_is_group:
            require(msg.author_guest_id == ch.cc_guest_id and not msg.author_id, "Changed visitor")
        require(msg.cc_channel_id == ch and msg.model == CHANNEL and msg.res_id == ch.id
                and msg.cc_direction == direction and msg._cc_text() == body
                and msg.date == DATE + timedelta(seconds=sid // 3)
                and msg.cc_quote_id.id == known.get(quote, False)
                and msg.cc_revoked == (sid == 4) and msg.is_internal == (direction == "note")
                and not (msg.cc_external_id or msg.cc_episode_id or ch.cc_episode_id
                         or ch.cc_latest_id or ch.cc_due), "History mismatch")
    require(not db["cc.preference"].search_count([]) and not db["cc.episode"].search_count([]),
            "Conversation activity")
    require(rows[1]._cc_file() != rows[6]._cc_file(), "Shared access to identical content")
    src = original(db)
    require(rows[2].cc_snapshot_id.source_file_id == src.id and src.raw == pdf(2), "Lost source")
    first = db["cc.inbox"].with_user(finance)
    limited = db["cc.inbox"].with_user(support)
    second = db["cc.inbox"].with_user(other)
    for panel, channel, order in ((first, one, range(1, 6)), (first, group, [7, 8]), (second, two, [6, 9])):
        page = panel.get_messages(channel.id)
        require([r["id"] for r in page] == [known[i] for i in order], "Order")
        require(not any(r[key] for r in page for key in ("quotable", "forwardable", "can_check", "can_resume")),
                "Transport controls on history")
    for panel, expected in [(first, [2, 1]), (limited, [1])]:
        files = panel.get_files(one.id)["items"]
        require([f["id"] for f in files] == [known[i] for i in expected], "PDF visibility")
    denied(limited.message_context, one.id, known[2])
    denied(second.get_messages, one.id)
    denied(first.get_files, two.id)
    # Match the controller's explicit attachment gate even on a warm ORM cache.
    denied(rows[1]._cc_file().with_user(other).check, "read")
    denied(rows[2]._cc_file().with_user(finance).check, "read")
    require(not db["cc.waha.work"].search_count([]) and not db["cc.waha.action"].search_count([])
            and not db["mail.mail"].search_count([]), "Unexpected outgoing action")
    return rows


def empty(db):
    db.cr.execute("SELECT (SELECT count(*) FROM mig_history), (SELECT count(*) FROM mig_file)")
    require(db.cr.fetchone() == (0, 0) and not db["cc.inbox"].with_context(active_test=False).search_count([])
            and not db["cc.document.snapshot"].search_count([])
            and not db["mail.message"].search_count([("cc_channel_id", "!=", False)])
            and original(db).raw == pdf(2), "Rollback mismatch")


def main(db):
    phase = os.environ.get("CC_PHASE")
    allowed = {"seed": "cc_test_migration", "load": "cc_test_migration",
               "verify": "cc_test_migration_after", "rollback": "cc_test_migration_before"}
    require(db.cr.dbname == allowed.get(phase)
            and not db["cc.waha.connection"].with_context(active_test=False).search_count([]),
            "Use an offline migration lab")
    if phase == "seed":
        require(not db["cc.inbox"].with_context(active_test=False).search_count([]), "Not empty")
        seed(db)
        db.cr.commit()
        empty(db)
    elif phase == "rollback":
        empty(db)
    else:
        if phase == "load":
            empty(db)
            SOURCE.mkdir(mode=0o700)
            for pos in range(1, 53):
                (SOURCE / f"{pos:02d}.pdf").write_bytes(pdf(pos))
            try:
                with db.cr.savepoint():
                    transfer(db, interrupt=True)
            except InterruptedError:
                empty(db)
            else:
                raise AssertionError("Missing interruption")
            transfer(db)
            db.cr.commit()
        else:
            db.cr.execute("SELECT count(*) FROM mig_history")
            require(db.cr.fetchone()[0] == len(HISTORY), "Missing restored history")
        rows = transfer(db)
        try:
            with db.cr.savepoint():
                db.cr.execute("UPDATE mig_file SET digest = 'bad' WHERE source=2")
                transfer(db)
        except ValueError as exc:
            require(str(exc) == "Attachment integrity", "Unexpected integrity error")
        else:
            raise AssertionError("Undetected manifest change")
        try:
            with db.cr.savepoint():
                # Revoking a team member is expected to notify, unlike the import.
                with patch.object(type(db["cc.inbox"]), "_notify_agents") as revoked:
                    rows[1].cc_channel_id.cc_box_id.write({"user_ids": [(3, actors(db)[0].id)]})
                    revoked.assert_called_once()
                denied(db["cc.inbox"].with_user(actors(db)[0]).get_messages, rows[1].res_id)
                raise InterruptedError()
        except InterruptedError:
            pass
        transfer(db)
        db.cr.execute("SELECT count(*) FROM mig_file WHERE target IS NULL")
        pending = db.cr.fetchone()[0]
        require(pending == 52, "Unresolved manifest")
        print("CC_MIGRATION_HOLD", pending, "links awaiting review", flush=True)
    db.cr.rollback()
    print("CC_MIGRATION_OK", release.version_info[0], phase, flush=True)


with patch("requests.sessions.Session.request", side_effect=AssertionError("External HTTP")), \
     patch.object(type(env["cc.inbox"]), "_notify_agents", side_effect=AssertionError("Notification")):
    main(env(context=dict(tracking_disable=True, mail_create_nolog=True, no_reset_password=True)))
