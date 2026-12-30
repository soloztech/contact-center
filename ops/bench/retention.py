# License AGPL-3.0-or-later
"""T20 only. No production policy, scheduler, network or generic deletion API.

Run via Odoo shell without HTTP or cron. Seed a fresh cc_bench_retention,
clone DB + filestore to _before, expire, clone to _after. Keep both restores
offline. Reapply the journal to _before and verify _after. Keep one data_dir.
"""
import os
from datetime import timedelta
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from odoo import fields
from odoo.addons.contact_center import retention, retention_log
from odoo.addons.contact_center.media import prepare_file

BASE = "cc_bench_retention"
PHASE = os.environ.get("CC_PHASE")
if not __debug__ or not env.su or (env.cr.dbname, PHASE) not in (
    (BASE, "seed"), (BASE, "expire"), (BASE + "_before", "reapply"), (BASE + "_after", "verify"),
):
    raise RuntimeError("Requires an offline T20 fixture and its designated phase")

Box = env["cc.inbox"].with_context(active_test=False)
Route = env["cc.waha.connection"]
Message = env["mail.message"]
File = env["ir.attachment"]
Snapshot = env["cc.document.snapshot"]
Work = env["cc.waha.work"]
NOW = fields.Datetime.now()
PEER = "fixture-t20"
PRIVATE = prepare_file(b"%PDF-1.5\nT20private\n%%EOF", "T20-private.pdf")
SHARED = prepare_file(b"%PDF-1.5\nT20shared\n%%EOF", "T20-shared.pdf")
N = 500
# Fixed external ledger for the synthetic 30d/365d run. Never infer targets
# from current age when restoring a backup. These IDs are unique in this lab.
TARGETS = {"T20-in", "T20-invoice", "T20-last"} | {
    f"T20-{day}-{i}" for day in (96, 42) for i in range(N)
}
SCOPE = [("cc_channel_id", "!=", False)]


def seed():
    assert not Box.search_count([]) and not Route.search_count([]) and not Message.search_count(SCOPE)
    assert not env["cc.server"].search_count([("provider", "=", "waha")]) and not Snapshot.search_count([])
    groups = ["contact_center.group_agent", "contact_center.group_manager"]
    user = env["res.users"].with_context(no_reset_password=True).create(dict(
        name="T20", login="bench_t20", groups_id=[(6, 0, [env.ref(g).id for g in groups])],
    ))
    box = env["cc.inbox"].create(dict(name="T20", user_ids=[(4, user.id)]))
    panel = box.with_user(user)
    server = env["cc.server"].create(dict(provider="waha", name="T20", url="https://t20.invalid"))
    Route.create(dict(box_id=box.id, server_id=server.id, session="fixture", owner="901@c.us",
                      enabled=True, allow_send=False))
    label = env["cc.label"].create(dict(name="T20hold"))
    for peer, key, months in [(PEER, "T20-in", 26), ("other-t20", "T20-last", 14)]:
        old = NOW - relativedelta(months=months)
        msg = box._receive(peer, "T20", "EraseT20", key, occurred_at=old)
        ch = msg.cc_channel_id
        panel.perform(ch.id, "join")
        if peer == PEER:
            msg._cc_attach(PRIVATE)
            panel.set_favorite(ch.id, msg.id, True)
            copy = ch._cc_add("EraseT20", "out", native_id="T20-invoice", occurred_at=old)
            copy._cc_attach(SHARED)
            invoice_snapshot(copy, user)
            panel.perform(ch.id, "note", "KeepNote")
        panel.perform(ch.id, "resolve")
        msg.cc_episode_id.write(dict(opened_at=old, closed_at=old + timedelta(days=1)))
    reply = box._receive(PEER, "T20", "KeepReply", "T20-reply", occurred_at=NOW)
    reply.cc_quote_id = find("T20-in").id

    group = box._new_channel("T20bulk", {"t20bulk"}, group=True)
    vals = dict(model=group._name, res_id=group.id, cc_channel_id=group.id,
                message_type="comment", subtype_id=env.ref("mail.mt_comment").id,
                cc_direction="out", cc_state="accepted")
    for day in (96, 42, 9, 1):
        batch = Message.create([dict(vals, cc_external_id=f"T20-{day}-{i}",
                                body="EraseT20" if day > 30 else "KeepRecent",
                                date=NOW - timedelta(days=day)) for i in range(N)])
    group.cc_latest_id = batch[-1].id
    group._cc_add("KeepPending", "out", occurred_at=old).cc_state = "uncertain"
    # A shared M2M link must survive on its unexpired message.
    shared = find("T20-42-0")
    shared._cc_attach(SHARED)
    batch[-1].write(dict(attachment_ids=[(4, shared.attachment_ids.id)],
                         cc_media_kind="pdf", cc_media_state="ready"))
    hold = box._new_channel("T20held", {"t20held"}, group=True)
    hold.cc_tag_ids = [(4, label.id)]
    hold._cc_add("KeepHeld", "out", native_id="T20-held", occurred_at=old)._cc_attach(SHARED)


def invoice_snapshot(msg, user):
    journal = env["account.journal"].create(dict(name="T20", code="CCT20", type="sale"))
    invoice = env["account.move"].create(dict(move_type="out_invoice", journal_id=journal.id,
                                              partner_id=user.partner_id.id))
    original = File.create(dict(name="T20-original.pdf", raw=SHARED["raw"],
                                res_model=invoice._name, res_id=invoice.id))
    file = msg._cc_file()
    assert original.id != file.id and original.store_fname == file.store_fname
    snap = Snapshot.create(dict(model=invoice._name, record_id=invoice.id, partner=invoice.partner_id.id,
                                stamp="T20", checksum=file.checksum, source_file_id=original.id))
    file.write(dict(res_model=snap._name, res_id=snap.id))
    msg.cc_snapshot_id = snap.id


def find(key):
    return Message.search(SCOPE + [("cc_external_id", "=", key)]).ensure_one()


def preview():
    label = env["cc.label"].search([("name", "=", "T20hold")]).ensure_one()
    for days, groups in ((7, 3), (30, 2), (90, 1)):
        for months, direct in ((12, 3), (24, 2)):
            start = perf_counter()
            counts = panel._retention_counts(
                NOW - timedelta(days=days), NOW - relativedelta(months=months), label,
            )
            print("CC_T20 preview", days, months, counts, round((perf_counter() - start)*1000, 2))
            assert counts[True] == dict(candidate=N*groups, recent=N*(4-groups), pending=1, protected=1)
            # Count private copies, not the original or the shared file as recoverable bytes.
            expected = dict(candidate=direct, excluded=1, undated=1, files=2, bytes=len(PRIVATE["raw"]) + len(SHARED["raw"]))
            if direct < 3:
                expected["recent"] = 3 - direct
            assert counts[False] == expected
            assert counts[None] == dict(exclusive=1, bytes=len(PRIVATE["raw"]))


def expire_fixture():
    # Independently compare the exact fixture selection, including label and
    # pending controls, against the external list before changing any rows.
    allowed = Message.search(SCOPE + [
        ("cc_direction", "in", ["in", "out"]), ("cc_revoked", "=", False),
        ("cc_state", "in", ["accepted", "received"]), ("cc_channel_id.cc_tag_ids", "=", False),
        "|", "&", ("cc_channel_id.cc_is_group", "=", True), ("date", "<", NOW - timedelta(days=30)),
        "&", ("cc_channel_id.cc_is_group", "=", False),
        ("cc_episode_id.closed_at", "<", NOW - timedelta(days=365)),
    ])
    assert set(allowed.ids) == set(targets.ids)
    assert all(not m.cc_revoked and m._cc_text() == "EraseT20" for m in targets)
    assert panel.search_history(ch.id, "EraseT20")["items"] and panel.list_favorites(ch.id)["items"]
    assert any(m["body"] == "KeepReply" and m["quote"] == "EraseT20" for m in panel.get_messages(ch.id))
    snapshot = find("T20-invoice").cc_snapshot_id
    assert Snapshot.search([]) == snapshot and snapshot.stamp == "T20"
    assert snapshot.source_file_id == original.id and snapshot.record_id == original.res_id
    label = env["cc.label"].search([("name", "=", "T20hold")]).ensure_one()
    box.write(dict(retention_enabled=True, retention_group_days=30, retention_direct_days=365,
                   retention_keep_label_id=label.id))
    env.cr.commit()
    # A failed write must roll back the selected rows and private files.
    with patch.object(retention_log, "prepare", side_effect=OSError("T20 disk failure")) as write, \
            patch.object(retention._logger, "exception") as deferred:
        box._cron_retention()
    env.cr.rollback()
    write.assert_called_once()
    deferred.assert_called_once()
    assert not Message.search_count(SCOPE + [("cc_expired", "=", True)])
    assert inbound._cc_file().raw == PRIVATE["raw"] and snapshot.exists()
    print("CC_T20 disk failure rollback OK")
    start = perf_counter()
    box._cron_retention()
    env.cr.rollback()  # Refresh the snapshot after the scheduler's independent commits.
    print("CC_T20 elapsed ms", round((perf_counter() - start) * 1000, 2))
    assert set(Message.search(SCOPE + [("cc_expired", "=", True)]).ids) == set(targets.ids)


def check_restore_failures():
    """A missing batch requires an independent inventory. Exercise only a scratch copy."""
    source = retention_log.directory(env, BASE)
    with TemporaryDirectory() as tmp:
        restored = copytree(source, Path(tmp) / source.name)
        last = sorted(restored.iterdir())[-1]
        data = last.read_bytes()
        last.unlink()
        assert {p.name for p in source.iterdir()} - {p.name for p in restored.iterdir()} == {last.name}
        last.write_bytes(data + b" ")
        with patch.object(retention_log, "directory", return_value=restored):
            try:
                Box._reapply_retention(source_db=BASE)
            except ValueError as exc:
                assert "Corrupt retention batch" in str(exc)
            else:
                raise AssertionError("Damaged batch was accepted")
            assert not Message.search_count(SCOPE + [("cc_expired", "=", True)])
            last.write_bytes(data)
            # A deletion after the backup may cover a message the backup never saw.
            absent = Message.search([], order="id desc", limit=1).id + 1
            retention_log.publish(retention_log.prepare(restored, [(absent, "fixture", False)]))
            result = Box._reapply_retention(source_db=BASE)
            assert result == {"applied": len(TARGETS), "missing": 1}
            env.cr.rollback()
            assert inbound._cc_file().raw == PRIVATE["raw"] and not inbound.cc_expired
            print("CC_T20 inventory gap 1, corrupt batch refused, missing ID 1, rollback OK")


def replay():
    values = dict(remote=PEER, name="T20", text="EraseT20", native_id="T20-in",
                  action="message.any", direction="in", occurred_at=inbound.date, media={"kind": "pdf"})
    for origin in ("live", "recovery", "import"):
        assert route._apply_event(dict(values), origin=origin) == inbound
    assert route._apply_event(dict(values, action="message.edited", occurred_at=NOW)) == inbound
    work = Work.create(dict(connection_id=route.id, generation=route.generation, actor_id=env.uid,
                            operation="event", params=dict(values, occurred_at=inbound.date.isoformat())))
    box._cc_execute("waha", "inbound", work.id)
    assert not Work.search_count([]) and not env["cc.waha.delta"].search_count([])
    assert box._receive("t20bulk", "T20bulk", "EraseT20", "T20-96-0",
                        direction="out", group=True) == find("T20-96-0")


def verify():
    env.invalidate_all()
    assert Message.search_count(SCOPE) == 4*N + 7
    assert all(m.cc_expired and m.cc_revoked and not m.body and not m.attachment_ids and not m.cc_media_kind
               and not m.cc_media_state and not m.cc_snapshot_id for m in targets)
    assert not Message.search_count(SCOPE + [("body", "ilike", "EraseT20")])
    assert not panel.search_history(ch.id, "EraseT20")["items"] and not panel.list_favorites(ch.id)["items"]
    assert not panel.get_files(ch.id)["items"] and not Snapshot.search_count([])
    assert not File.search_count([("res_model", "=", Snapshot._name)])
    assert not File.search_count([("name", "=", PRIVATE["name"])])
    assert original.raw == SHARED["raw"] and not original.public and not original.access_token
    invoice = env["account.move"].browse(original.res_id).exists().ensure_one()
    assert invoice.move_type == "out_invoice" and invoice.state == "draft" and invoice.partner_id == user.partner_id
    latest = Message.search([("cc_channel_id", "=", ch.id)], order="date desc,id desc", limit=1)
    assert ch.cc_latest_id == latest and ch.cc_latest_at == latest.date
    items = panel.get_messages(ch.id)
    assert any(m["quote"] and m["body"] == "KeepReply" for m in items) and "EraseT20" not in str(items)
    assert any(m["body"] == "KeepNote" for m in items)
    last = find("T20-last")
    assert last.cc_channel_id.cc_latest_id == last and last._cc_preview() and "EraseT20" not in last._cc_preview()
    assert Message.search_count(SCOPE + [("cc_state", "=", "uncertain"), ("body", "ilike", "KeepPending")]) == 1
    for msg in (find("T20-held"), find(f"T20-1-{N-1}")):
        assert msg._cc_file().raw == original.raw and msg._cc_file() != original
        assert [i["id"] for i in panel.get_files(msg.cc_channel_id.id)["items"]] == [msg.id]
    env.cr.execute("""SELECT count(*) FROM pg_index WHERE indisready AND indisvalid
                      AND indrelid='mail_message'::regclass AND indexrelid::regclass::text IN
                      ('cc_history_page','cc_files_page','cc_transport_by_sender')""")
    assert env.cr.fetchone() == (3,)


if PHASE == "seed":
    seed()
box = Box.search([]).ensure_one()
user = box.user_ids.ensure_one()
route = Route.search([]).ensure_one()
assert box.name == "T20" and user.login == "bench_t20" and route.box_id == box
assert route.server_id.url == "https://t20.invalid" and not route.allow_send and not Work.search_count([])
assert Message.search_count(SCOPE) == 4*N + 7
panel = box.with_user(user)
inbound = find("T20-in")
ch = inbound.cc_channel_id
targets = Message.search(SCOPE + [("cc_external_id", "in", list(TARGETS))])
assert len(targets) == len(TARGETS) and set(targets.mapped("cc_external_id")) == TARGETS
original = File.search([("name", "=", "T20-original.pdf"), ("res_model", "=", "account.move")]).ensure_one()
if PHASE == "seed":
    preview()
else:
    checksum = File._compute_checksum(PRIVATE["raw"])
    path = File._full_path(checksum[:2] + "/" + checksum)
    if PHASE != "verify":
        assert os.path.isfile(path) and inbound._cc_file().checksum == checksum
        if PHASE == "expire":
            expire_fixture()
        else:
            check_restore_failures()
            assert not box.retention_enabled and not box.retention_direct_days
            start = perf_counter()
            result = Box._reapply_retention(source_db=BASE)
            print("CC_T20 restore ms", round((perf_counter() - start) * 1000, 2), result)
            assert result == {"applied": len(TARGETS), "missing": 0}
            assert not box.retention_enabled and not box.retention_direct_days
    assert Box._reapply_retention(source_db=BASE) == {"applied": 0, "missing": 0}
    verify()
    replay()
    verify()
    if PHASE != "verify":
        # Odoo's collector commits. Only run after all transactional checks pass.
        File._gc_file_store()
    assert not os.path.exists(path)
    original.invalidate_recordset(["raw"])
    assert original.raw == SHARED["raw"]
env.cr.commit()
print("CC_T20 OK", PHASE, 4*N + 7, len(TARGETS))
