# License AGPL-3.0-or-later
import base64
import hashlib
import hmac
import json
import os
import time
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from odoo import SUPERUSER_ID, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.waha import media
from odoo.addons.contact_center_whatsapp.waha.gows import history_item
from odoo.addons.contact_center_whatsapp.waha.transport import Client, Unconfirmed

GROUP = "12077701@g.us"
GROUP_KEY = "whatsapp:pn:990000000001:group:12077701"
PERSON = "990000000002@c.us"
ALT = "000123@lid"


@tagged("post_install", "-at_install")
class TestGroups(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env,
            login="group_setup",
            groups="contact_center.group_agent,contact_center.group_manager",
        )
        cls.agent = new_test_user(
            cls.env, login="group_operator", groups="contact_center.group_agent"
        )
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Team", "user_ids": [(6, 0, [cls.manager.id, cls.agent.id])]})
        )
        cls.server = (
            cls.env["cc.server"]
            .sudo()
            .create({"provider": "waha", "name": "Test", "url": "https://example.invalid"})
        )
        cls.conn = (
            cls.env["cc.waha.connection"]
            .sudo()
            .create(
                {
                    "box_id": cls.box.id,
                    "owner": "990000000001@c.us",
                    "server_id": cls.server.id,
                    "session": "test",
                    "enabled": True,
                    "allow_send": True,
                }
            )
        )
        cls.admin = cls.conn.connection_id.with_user(cls.manager)
        cls.panel = cls.box.with_user(cls.agent)

    def setUp(self):
        super().setUp()
        self.rows = [
            {"Name": "Field team", "JID": GROUP, "Participants": [{"name": "Never return"}]},
            {"Name": "Private", "JID": "90000@g.us", "IsEphemeral": True},
        ]
        self.calls = []
        for ctx in (
            patch.dict(
                os.environ,
                {
                    self.conn.api_ref: "fixture",
                    self.conn.secret_ref: "key",
                    self.conn.origin_ref: self.server.url,
                },
            ),
            patch.object(Client, "request", side_effect=self.service),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def service(self, path, body=None, **kw):
        self.calls.append(path)
        if path == "/api/sessions/test":
            return {
                "name": "test",
                "status": "WORKING",
                "me": {"id": self.conn.owner, "lid": "999@lid"},
            }
        if path.startswith("/api/test/groups?"):
            self.assertIn("exclude=participants", path)
            return self.rows
        self.fail("Unexpected request")

    def event(self, ref="A_1", sender=PERSON, alt=ALT, name="Visitor", out=False):
        actor = self.conn.owner if out else sender
        info = dict(
            IsGroup=True,
            Chat=GROUP,
            Sender=actor,
            SenderAlt="" if out else alt,
            IsFromMe=out,
            ID=ref,
            PushName=name,
        )
        stamp = int(time.time())
        return {
            "session": "test",
            "engine": "GOWS",
            "me": {"id": self.conn.owner, "lid": "999@lid"},
            "timestamp": stamp * 1000,
            "event": "message.any",
            "payload": {
                "timestamp": stamp,
                "id": f"{str(out).lower()}_{GROUP}_{ref}_{actor}",
                "body": "Hello",
                "from": GROUP,
                "participant": actor,
                "fromMe": out,
                "source": "app",
                "_data": {"Info": info, "IsReal": True, "Message": {"conversation": "Hello"}},
            },
        }

    def process(self, event, conn=None):
        conn = conn or self.conn
        raw = json.dumps(event).encode()
        with patch.dict(os.environ, {conn.secret_ref: "key"}):
            return conn._ingest(
                raw,
                {
                    "X-Webhook-Hmac-Algorithm": "sha512",
                    "X-Webhook-Hmac": hmac.digest(b"key", raw, "sha512").hex(),
                },
            )

    def update(self, ref, author=PERSON, body=None):
        e = self.event("operation")
        p = e["payload"]
        p["_data"]["Message"] = {
            "protocolMessage": {
                "key": {"ID": ref, "participant": author, "fromMe": False, "remoteJID": GROUP}
            }
        }
        if body:
            e["event"] = "message.edited"
            p.update(editedMessageId=ref, body=body)
        else:
            e.update(event="message.revoked", payload={"after": p, "revokedMessageId": ref})
        return e

    def access(self, mode, configured="auto", *, key=GROUP_KEY, policy=None, offset=0):
        self.box.with_user(self.manager).set_group_access(
            self.box.id, key, mode, policy or self.box.group_policy, configured, offset,
        )

    def permit(self, mode="receive"):
        self.access(mode)
        self.calls.clear()

    def test_restore_group_checks_original_speaker_and_policy(self):
        self.permit()
        self.manager.sudo().write({"groups_id": [(4, self.env.ref("base.group_system").id)]})
        raw = b"%PDF-1.5\nfixture\n%%EOF"
        event = self.event("X_1")
        row = event["payload"]
        row.update(hasMedia=True, body="", media={"url": "/api/files/test/X_1.pdf"})
        row["_data"]["Message"] = {"documentMessage": {
            "fileName": "a.pdf", "mimetype": "application/pdf", "fileLength": len(raw),
            "fileSHA256": base64.b64encode(hashlib.sha256(raw).digest()).decode(),
        }}
        self.assertFalse(history_item(row, event["me"], self.conn.owner))
        with patch.object(type(self.conn), "_defer", return_value=False):
            msg = self.process(event)
        msg.cc_media_state = "unsupported"
        admin = msg.with_user(self.manager)
        self.assertTrue(admin.cc_retry_capture)
        with patch.object(type(self.conn), "_defer", return_value=True) as defer:
            admin.action_cc_retry_capture()
        params = defer.call_args.args[-1]
        registry = SimpleNamespace(cursor=lambda: nullcontext(self.env.cr))

        def run(data):
            with patch.object(Client, "verify", return_value=event["me"]), patch.object(
                Client, "request", return_value=data
            ), patch.object(Client, "history", return_value=[data]), patch.object(
                Client, "download", return_value=raw
            ) as download:
                media._capture_one(registry, self.conn.id, self.conn.generation, msg.id, "X_1", params)
            return download

        other = self.event("X_1", sender="990000000004@c.us", alt="")["payload"]
        other.update(timestamp=row["timestamp"], hasMedia=True, body="", media=row["media"])
        other["_data"]["Message"] = row["_data"]["Message"]
        run(other).assert_not_called()
        self.assertFalse(msg.attachment_ids)
        msg.cc_media_state = "pending"
        with patch.object(type(self.conn), "_group_for_channel", return_value=False):
            run(row).assert_not_called()
        self.assertFalse(msg.attachment_ids)
        msg.cc_media_state = "pending"
        run(row).assert_called_once()
        self.assertEqual(msg._cc_file().raw, raw)

    def test_box_pauses_groups_only_and_resumes_without_backfill(self):
        self.permit("reply")
        policy = self.conn._group(GROUP)
        policy.since -= timedelta(minutes=2)
        self.box.group_policy = "selected"
        self.assertLess(policy.since, fields.Datetime.now() - timedelta(minutes=1))
        ch = self.process(self.event()).cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "send", {
            "key": "e" * 32, "text": "Pending", "route_revision": self.conn.generation,
        })
        pending = ch.cc_latest_id
        with patch.object(fields.Datetime, "now", return_value=policy.since):
            self.box.group_policy = "none"
        self.assertEqual(pending.cc_state, "failed")
        self.assertEqual(policy.mode, "reply")
        self.assertEqual(self.admin.group_options()["group_policy"], "none")
        self.assertEqual(self.admin.group_options()["rows"][0]["mode"], "off")
        self.assertEqual(self.admin.group_options()["rows"][0]["configured"], "reply")
        with self.assertRaises(AccessError):
            self.access("receive", "reply")
        with self.assertRaises(UserError):
            self.admin.group_options(0)
        self.assertFalse(self.process(self.event("paused")))
        self.assertFalse(self.process(self.update("A_1", body="Ignored")))
        self.assertFalse(self.process(self.group_receipt()))
        self.assertFalse(self.process(self.event("echo", out=True)))
        (row,) = self.panel.get_panel()["conversations"]
        self.assertEqual((row["group_mode"], row["read_only"]), ("off", True))
        self.assertEqual(self.panel.get_messages(ch.id)[0]["body"], "Hello")
        with self.assertRaises(AccessError):
            self.panel.group_participants(ch.id)
        with self.assertRaises(AccessError):
            self.panel.perform(ch.id, "send", {
                "key": "d" * 32, "text": "Blocked", "route_revision": self.conn.generation,
            })
        direct = self.event("direct")
        payload = direct["payload"]
        payload.update({"from": PERSON, "id": "false_" + PERSON + "_direct"})
        payload["_data"]["Info"].update(IsGroup=False, Chat=PERSON)
        self.assertFalse(self.process(direct).cc_channel_id.cc_is_group)
        self.box.group_policy = "selected"
        gap = self.event("gap")
        gap["payload"]["timestamp"] -= 60
        self.assertFalse(self.process(gap))
        self.assertEqual(self.process(self.event("after")).cc_channel_id, ch)
        self.assertEqual(policy.mode, "reply")
        self.assertFalse(pending._allowed(False))
        self.assertFalse(self.calls)

    def test_box_rechecks_group_before_queue_and_when_executing(self):
        self.permit()
        with patch.object(type(self.box), "_cc_uses_queue", return_value=True), patch.object(
            type(self.box), "_cc_enqueue", return_value=True
        ) as enqueue:
            self.assertFalse(self.process(self.event("queued")))
            self.box.group_policy = "none"
            self.assertFalse(self.process(self.event("ignored")))
        enqueue.assert_called_once()
        item = self.env["cc.waha.work"].sudo().browse(enqueue.call_args.args[-1])
        self.box.with_user(SUPERUSER_ID)._cc_execute("waha", "inbound", item.id)
        self.assertFalse(item.exists())
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertFalse(self.env["cc.waha.work"].sudo().search_count([
            ("connection_id", "=", self.conn.id),
        ]))

    def test_capture_rechecks_group_authorization(self):
        def voice(ref):
            event = self.event(ref)
            payload = event["payload"]
            payload.update(hasMedia=True, body="", media={"url": f"/api/files/test/{ref}.oga"})
            payload["_data"]["Message"] = {
                "audioMessage": {"mimetype": "audio/ogg", "PTT": True, "fileSHA256": "A" * 43 + "="}
            }
            return event

        self.assertFalse(self.process(voice("before")))
        self.permit()
        msg = self.process(voice("after"))
        self.assertTrue(msg)
        generation = self.conn.generation
        self.assertTrue(self.conn._can_capture(msg, generation))
        self.box.group_policy = "none"
        self.assertFalse(self.conn._can_capture(msg, generation))
        self.access("off", "receive")
        self.box.group_policy = "selected"
        self.assertFalse(self.conn._can_capture(msg, generation))

    def test_technical_lists_require_admin_and_membership(self):
        self.permit()
        self.process(self.event())
        self.process(self.update("later"))
        for name in ("delta", "groups", "speakers", "pending", "outbox"):
            module = "contact_center" if name in ("pending", "outbox") else "contact_center_whatsapp_waha"
            action = self.env.ref(module + ".action_tech_" + name)
            with self.assertRaises(AccessError):
                action.with_user(self.manager).run()
        self.manager.sudo().write({"groups_id": [(4, self.env.ref("base.group_system").id)]})
        scopes = []
        for model, domain in [
            ("cc.waha.group", [("connection_id", "=", self.conn.id)]),
            ("cc.waha.speaker", [("group_id.connection_id", "=", self.conn.id)]),
            ("cc.waha.delta", [("connection_id", "=", self.conn.id)]),
        ]:
            record = self.env[model].with_user(self.manager).search(domain, limit=1)
            self.assertTrue(record.read(["create_date"]))
            with self.assertRaises(AccessError):
                record.unlink()
            scopes.append(record)
        self.box.write({"user_ids": [(3, self.manager.id)]})
        for record in scopes:
            with self.assertRaises(AccessError):
                record.read(["create_date"])

    def test_group_is_not_a_partner(self):
        self.permit()
        ch = self.process(self.event()).cc_channel_id
        self.panel.perform(ch.id, "join")
        with self.assertRaises(AccessError):
            self.panel.contact_options(ch.id)
        with self.assertRaises(AccessError):
            self.panel.set_contact(ch.id, False, self.agent.partner_id.id)
        self.assertFalse(self.panel._commercial_context(ch.id)[0])

    def test_no_automatic_admission_or_contact_import(self):
        guest_count = self.env["mail.guest"].sudo().search_count([])
        self.assertFalse(self.process(self.event()))
        self.assertFalse(self.process(self.update("X")))
        self.assertFalse(self.admin.group_options()["rows"])
        self.assertFalse(self.calls)
        choices = self.admin.group_options(0)["rows"]
        self.assertEqual(choices, [{"name": "Field team", "jid": GROUP, "mode": "off", "configured": "auto"}])
        self.assertFalse(self.admin.group_options()["rows"])
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertEqual(self.env["mail.guest"].sudo().search_count([]), guest_count)
        self.assertFalse(
            self.env["cc.waha.delta"].sudo().search_count([("connection_id", "=", self.conn.id)])
        )

    def test_scope(self):
        with self.assertRaises(AccessError):
            self.panel.set_group_access(self.box.id, GROUP_KEY, "reply", "selected", "auto")
        with self.assertRaises(UserError):
            self.access("reply", key="whatsapp:pn:990000000001:group:9999")
        self.permit()
        with self.assertRaises(AccessError):
            self.env["cc.waha.group"].with_user(self.manager).search([])
        self.box.user_ids = [(3, self.manager.id)]
        with self.assertRaises(AccessError):
            self.admin.group_options()
        with self.assertRaises(AccessError):
            self.access("reply", "receive")

    def test_participant_is_not_a_channel_or_an_agent(self):
        self.permit()
        msg = self.process(self.event())
        self.assertEqual(self.process(self.event(sender=ALT, alt=None)), msg)
        second = self.process(self.event("A_2", sender=ALT, alt=PERSON))
        self.assertEqual(msg.author_guest_id, second.author_guest_id)
        self.assertFalse(msg.author_id)
        ch = msg.cc_channel_id
        self.assertTrue(ch.cc_is_group)
        self.assertEqual(ch.name, "Field team")
        self.assertFalse(ch.cc_guest_id or ch.channel_member_ids)
        self.assertEqual(msg.author_guest_id.name, "Visitor")
        self.assertFalse(self.calls)
        self.assertEqual(self.panel.get_messages(ch.id)[0]["author"], "Visitor")
        (row,) = self.panel.get_panel()["conversations"]
        self.assertEqual(row["kind"], "group")
        self.assertTrue(row["read_only"])
        filtered = self.panel.get_panel(ch.id, filters={"kind": "direct"})
        self.assertFalse(filtered["conversations"])
        self.assertEqual(filtered["focus"], row)
        self.assertFalse(self.calls)
        self.assertEqual(self.conn._addresses(ch), [GROUP_KEY])

    def test_same_id_different_people_quote_and_revocation(self):
        self.permit("reply")
        a = self.process(self.event())
        b = self.process(self.event(sender="123456@lid", alt=None, name="Another"))
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.author_guest_id, b.author_guest_id)
        self.assertEqual(a.cc_channel_id, b.cc_channel_id)
        for i, (person, target) in enumerate(
            [(PERSON, a), (ALT, a), ("123456@lid", b), (None, False)]
        ):
            ev = self.event(f"reply{i}")
            ev["payload"]["replyTo"] = {"id": "A_1", "participant": person}
            self.assertEqual(self.process(ev).cc_quote_id.id, target.id if target else False)
        self.panel.perform(a.cc_channel_id.id, "join")
        with self.assertRaises(UserError):
            self.panel.perform(
                a.cc_channel_id.id, "send", {
                    "key": "b" * 32, "text": "Ambiguous", "reply_to": a.id,
                    "route_revision": self.conn.generation,
                }
            )
        self.process(self.update("A_1", body="Edited"))
        self.assertIn("Edited", a.body)
        self.assertNotIn("Edited", b.body)
        self.process(self.update("A_1", author="123456@lid"))
        self.assertTrue(b.cc_revoked)
        self.assertFalse(a.cc_revoked)
        self.assertEqual(self.process(self.event()), a)

    def test_same_name_is_not_the_same_author(self):
        self.permit()
        first = self.process(self.event("first"))
        self.process(self.event("second", sender="123456@lid", alt=None, name="Visitor"))
        rows = self.panel.get_messages(first.cc_channel_id.id)
        self.assertEqual(rows[0]["author"], rows[1]["author"])
        self.assertNotEqual(rows[0]["author_key"], rows[1]["author_key"])

    def test_tombstone_and_late_quote(self):
        self.permit()
        self.assertFalse(self.process(self.update("early")))
        self.assertFalse(self.process(self.event("early")))
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertFalse(self.env["cc.waha.speaker"].sudo().search_count([]))
        reply = self.event("reply", sender="1234@lid", alt=None)
        reply["payload"]["replyTo"] = {"id": "later", "participant": ALT}
        msg = self.process(reply)
        self.assertFalse(msg.cc_quote_id)
        later = self.process(self.event("later"))
        self.assertEqual(msg.cc_quote_id, later)

    def test_no_cross_account_deduplication(self):
        self.permit()
        a = self.process(self.event())
        box = self.env["cc.inbox"].sudo().create({"name": "Private"})
        other = self.conn.copy(
            {"session": "other", "owner": "2134@c.us", "enabled": True, "box_id": box.id}
        )
        ev = self.event()
        ev.update(session="other", me={"id": other.owner})
        self.assertFalse(self.process(ev, other))
        policy = self.env["cc.group"].sudo().create(dict(
            box_id=box.id, key="whatsapp:pn:2134:group:12077701", name="Private",
            mode="receive", since=a.date,
        ))
        other._cc_bind_group(policy)
        self.box.group_policy = "none"
        self.assertFalse(self.process(self.event("ignored")))
        b = self.process(ev, other)
        self.assertNotEqual(a.cc_channel_id, b.cc_channel_id)
        self.assertNotEqual(a.author_guest_id, b.author_guest_id)
        with self.assertRaises(AccessError):
            self.panel.get_messages(b.cc_channel_id.id)

    def test_receive_only_and_disable(self):
        self.permit()
        ch = self.process(self.event()).cc_channel_id
        self.panel.perform(ch.id, "join")
        with self.assertRaises(AccessError):
            self.panel.perform(ch.id, "send", {
                "key": "a" * 32, "text": "No", "route_revision": self.conn.generation,
            })
        self.panel.perform(ch.id, "note", "Team note")
        echo = self.process(self.event("echo", out=True))
        self.assertEqual(echo.cc_external_source, "external_device")
        self.assertFalse(echo.cc_sender_id)
        self.access("off", "receive")
        self.assertFalse(self.process(self.event("after")))
        self.assertEqual(len(self.panel.get_messages(ch.id)), 3)
        self.assertTrue(self.panel.get_panel()["conversations"][0]["read_only"])

    def test_revoke_before_reserve(self):
        self.permit("reply")
        ch = self.process(self.event()).cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "send", {
            "key": "b" * 32, "text": "May be cancelled", "route_revision": self.conn.generation,
        })
        msg = ch.cc_latest_id
        self.access("receive", "reply")
        self.assertFalse(msg._reserve(self.conn._client(), "x", False))
        self.assertEqual(msg.cc_state, "failed")
        self.access("reply", "receive")
        self.assertFalse(msg._allowed(False))

    def test_same_id_reserved_in_group_does_not_hide_direct(self):
        self.permit("reply")
        original = self.process(self.event())
        ch = original.cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "send", {
            "key": "c" * 32, "text": "Group", "route_revision": self.conn.generation,
        })
        ch.cc_latest_id._reserve(self.conn._client(), "shared_ref", False)
        event = self.event("shared_ref", out=True)
        p = event["payload"]
        p.update({"from": PERSON, "id": "true_" + PERSON + "_shared_ref"})
        p["_data"]["Info"].update(IsGroup=False, Chat=PERSON)
        direct = self.process(event)
        self.assertTrue(direct)
        self.assertNotEqual(direct.cc_channel_id, ch)
        self.assertFalse(direct.cc_channel_id.cc_is_group)
        self.assertEqual(original.author_guest_id.cc_box_id, self.box)

    def test_outbound_quote_echo_and_no_aggregate_receipt(self):
        self.permit("reply")
        original = self.process(self.event())
        ch = original.cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(
            ch.id, "send", {"key": "c" * 32, "text": "Reply", "reply_to": original.id,
                            "route_revision": self.conn.generation}
        )
        msg = ch.cc_latest_id
        client = self.conn._client()
        payload, peers = msg._reserve(client, "reply_1", False)
        self.assertEqual(payload["chatId"], GROUP)
        self.assertEqual(payload["reply_to"], "false_12077701@g.us_A_1_000123@lid")
        with patch.object(
            Client,
            "request",
            return_value={"id": "true_12077701@g.us_reply_1_990000000001@c.us", "ack": 3},
        ):
            self.assertEqual(client.deliver(payload, peers, False), "sent")
        with (
            patch.object(
                Client,
                "request",
                return_value={"id": "true_12077702@g.us_reply_1_990000000001@c.us"},
            ),
            self.assertRaises(Unconfirmed),
        ):
            client.deliver(payload, peers, False)
        echo = self.event("reply_1", out=True)
        echo["payload"]["ack"] = 3
        self.assertEqual(self.process(echo), msg)
        self.assertEqual(msg.author_id, self.agent.partner_id)
        self.assertEqual(msg.cc_state, "sent")
        self.assertFalse(self.process(dict(echo, event="message.ack.group")))
        self.assertEqual(msg.cc_state, "sent")

    def test_conflicting_alias_and_foreign_group(self):
        self.permit()
        msg = self.process(self.event())
        with self.assertRaises(ValidationError):
            self.process(self.event("bad", alt="999123@lid"))
        for key in ("isGroupStatus", "hasMedia"):
            event = self.event("excluded")
            event["payload"][key] = True
            self.assertFalse(self.process(event))
        self.assertEqual(len(self.panel.get_messages(msg.cc_channel_id.id)), 1)

    def test_reactivate_only_from_current_list_and_ignore_gap(self):
        self.permit()
        self.access("off", "receive")
        with self.assertRaises(ValidationError):
            self.access("receive", "off", offset=-1)
        self.rows = []
        with self.assertRaises(UserError):
            self.access("receive", "off")
        self.rows = [{"Name": "Renamed", "JID": GROUP}]
        self.access("receive", "off")
        previous = self.event()
        previous["payload"]["timestamp"] -= 60
        self.assertFalse(self.process(previous))
        self.assertEqual(self.process(self.event()).cc_channel_id.name, "Renamed")

    def test_ignore_inconsistent_sender_and_disappearing_text(self):
        self.permit()
        event = self.event()
        event["payload"]["id"] = "false_" + GROUP + "_A_1_321@lid"
        self.assertFalse(self.process(event))
        event = self.event()
        event["payload"]["_data"]["Message"] = {
            "extendedTextMessage": {"contextInfo": {"expiration": 900}}
        }
        self.assertFalse(self.process(event))
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertEqual(
            self.process(self.event(name="")).author_guest_id.name, "Participante 0002"
        )

    def test_direct_recovery_does_not_report_group_as_missing(self):
        self.permit()
        msg = self.process(self.event())
        wiz = (
            self.env["cc.waha.recovery"]
            .with_user(self.manager)
            .create(
                {
                    "connection_id": self.conn.id,
                    "start": msg.date,
                    "stop": msg.date,
                }
            )
        )
        with patch.object(Client, "history", return_value=[]):
            wiz.action_preview()
        self.assertIn("Só no Odoo: 0", wiz.summary)
        self.assertFalse(wiz.fingerprint)

    def test_expired_reactions_are_scoped_to_group_author(self):
        from .test_reactions import reaction

        self.permit()
        first = self.process(self.event())
        other = "990000000009@c.us"
        second = self.process(self.event(sender=other, alt=None, name="B"))
        self.assertEqual(self.process(reaction(self.event("op1"), "A_1")), first)
        self.assertEqual(self.process(reaction(self.event("op2", other, None), "A_1")), second)
        first.date = fields.Datetime.now() - timedelta(days=2)
        self.box.write({"retention_enabled": True, "retention_group_days": 1})
        self.box._run_retention_batch()
        self.assertTrue(first.cc_expired)
        self.assertFalse(second.cc_expired)
        self.assertFalse(self.process(reaction(self.event("op3"), "A_1")))
        rows = self.env["cc.waha.reaction"].sudo().search([("connection_id", "=", self.conn.id)])
        self.assertEqual(rows.mapped("operation"), ["op2"])
        self.assertFalse(self.calls)

    def test_reactor_is_not_the_target_author(self):
        from .test_reactions import reaction

        other = "990000000009@c.us"
        early = reaction(self.event("op", other, None, "B"), "A_1", same=False, participant=PERSON)
        self.assertFalse(self.process(early))
        self.permit()
        early["payload"]["timestamp"] = int(time.time())
        self.assertFalse(self.process(early))
        a = self.process(self.event())
        b = self.process(self.event(sender=other, alt=None, name="B"))
        self.process(reaction(self.event("op2"), "A_1"))
        rows = {r["id"]: r["reactions"] for r in self.panel.get_messages(a.cc_channel_id.id)}
        self.assertCountEqual(rows[a.id][0]["authors"], ["B", "Visitor"])
        self.assertFalse(rows[b.id])
        self.assertFalse(self.calls)

    def test_reaction_group_policy_before_and_after_intent(self):
        self.permit()
        msg = self.process(self.event())
        ch = msg.cc_channel_id
        self.panel.perform(ch.id, "join")
        with patch.dict(os.environ, {"CC_WAHA_ACTIONS_" + self.conn.route_id.upper(): "1"}):
            with self.assertRaises(AccessError):
                self.panel.message_action(
                    ch.id, msg.id, "react", "👏", "f" * 32, route_revision=self.conn.generation,
                )
            self.access("reply", "receive")
            self.panel.message_action(
                ch.id, msg.id, "react", "👏", "f" * 32, route_revision=self.conn.generation,
            )
            item = self.env["cc.waha.action"].sudo().search([("message_id", "=", msg.id)])
            self.access("off", "reply")
            self.assertEqual(item.state, "failed")
            self.assertFalse(item._reserve(self.conn._client(), "👏"))
            self.assertFalse(self.panel.get_messages(ch.id)[0]["can_react"])

    def group_receipt(self, reader=PERSON, level=2, alt=None, ref="A_1"):
        from datetime import datetime, timezone

        event = self.event(out=True)
        info = dict(
            Chat=GROUP,
            IsGroup=True,
            IsFromMe=False,
            Sender=reader,
            SenderAlt=alt,
            MessageIDs=["unrelated", ref],
            Timestamp=datetime.now(timezone.utc).isoformat(),
            MessageSender=self.conn.owner,
        )
        event.update(
            event="message.ack.group",
            payload=dict(
                id=f"true_{GROUP}_{ref}_{self.conn.owner}",
                participant=reader,
                to=reader,
                fromMe=True,
                ack=level,
                _data=info,
                **{"from": GROUP},
            ),
        )
        return event

    def test_group_receipts_early_aliases_and_duplicate(self):
        self.permit()
        early = self.group_receipt(level=3)
        self.assertFalse(self.process(early))
        self.assertFalse(self.panel.get_panel()["conversations"])
        msg = self.process(self.event(out=True))
        ch = msg.cc_channel_id
        before = self.panel.get_panel()
        self.process(early)
        self.process(self.group_receipt(ALT))
        self.process(self.group_receipt(alt=ALT))
        self.process(self.group_receipt(reader="990000000013@c.us"))
        self.process(self.group_receipt(level=2))
        self.assertEqual(self.panel.get_panel(), before)
        self.assertEqual(
            self.panel.get_messages(ch.id)[0]["group_receipts"], dict(delivered=2, read=1, played=0)
        )
        self.box.group_policy = "none"
        self.assertEqual(
            self.panel.get_messages(ch.id)[0]["group_receipts"], dict(delivered=2, read=1, played=0)
        )
        self.assertNotIn(msg.cc_state, ("read", "delivered", "played"))
        self.assertFalse(self.env["cc.waha.speaker"].sudo().search([]))
        self.assertFalse(self.calls)
        with self.assertRaises(AccessError):
            self.env["cc.waha.group.receipt"].with_user(self.agent).search_read([])

    def test_group_receipt_rejects_self_foreign_disabled_and_unrelated(self):
        self.assertFalse(self.process(self.group_receipt()))
        self.permit()
        msg = self.process(self.event(out=True))
        self.assertFalse(self.process(self.group_receipt(reader=self.conn.owner)))
        bad = self.group_receipt()
        bad["payload"]["id"] = f"true_{GROUP}_A_1_{PERSON}"
        self.assertFalse(self.process(bad))
        bad = self.group_receipt()
        bad["payload"]["_data"]["MessageIDs"] = ["other"]
        with self.assertRaises(ValueError):
            self.process(bad)
        self.access("off", "receive")
        self.assertFalse(self.process(self.group_receipt()))
        self.assertNotIn("group_receipts", self.panel.get_messages(msg.cc_channel_id.id)[0])

    def test_group_receipt_never_marks_incoming_and_hides_revoked(self):
        self.permit()
        incoming = self.process(self.event())
        outgoing = self.process(self.event(out=True))
        outgoing.cc_media_kind = "voice"
        self.process(self.group_receipt(level=4))
        rows = {r["id"]: r for r in self.panel.get_messages(incoming.cc_channel_id.id)}
        self.assertNotIn("group_receipts", rows[incoming.id])
        self.assertEqual(rows[outgoing.id]["group_receipts"], dict(delivered=1, read=1, played=1))
        self.conn._update_message(outgoing, True, False, False, False)
        self.assertFalse(
            any(r.get("group_receipts") for r in self.panel.get_messages(incoming.cc_channel_id.id))
        )

    def test_group_status_never_uses_direct_snapshot(self):
        self.permit()
        msg = self.process(self.event(out=True))
        self.assertFalse(self.panel.get_receipt_states(msg.cc_channel_id.id, msg.ids))

    def test_automatic_groups_are_read_only_and_not_selected(self):
        self.assertEqual(self.box.group_policy, "selected")
        with self.assertRaises(AccessError):
            self.panel.write({"group_policy": "all"})
        self.box.group_policy = "all"
        old = self.event("before")
        old["payload"]["timestamp"] -= 60
        self.assertFalse(self.process(old))
        self.assertFalse(self.conn._group(GROUP, configured=True))
        msg = self.process(self.event())
        self.assertEqual(self.process(self.event()), msg)
        ch = msg.cc_channel_id
        self.panel.perform(ch.id, "join")
        (row,) = self.panel.get_panel()["conversations"]
        self.assertEqual((row["group_mode"], row["read_only"]), ("receive", True))
        with self.assertRaises(AccessError):
            self.panel.perform(ch.id, "send", {
                "key": "e" * 32, "text": "Blocked", "route_revision": self.conn.generation,
            })
        with patch.dict(os.environ, {"CC_WAHA_GROUP_ADMIN_" + self.conn.route_id.upper(): "1"}):
            with self.assertRaises(AccessError):
                self.admin.change_group("subject", GROUP, "Blocked", "", "f" * 32, True)
        self.box.group_policy = "selected"
        self.assertFalse(self.process(self.event("not_selected")))
        self.assertEqual(self.panel.get_panel()["conversations"][0]["group_mode"], "off")
        self.box.group_policy = "except"
        self.assertEqual(self.process(self.event("allowed")).cc_channel_id, ch)
        self.assertFalse(self.calls)

    def test_exception_before_first_message_survives_all(self):
        self.box.group_policy = "except"
        with self.assertRaises(UserError):
            self.access("off", key="whatsapp:pn:990000000001:group:9999")
        self.access("off")
        self.calls.clear()
        self.assertFalse(self.process(self.event("blocked")))
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.box.group_policy = "all"
        self.assertTrue(self.process(self.event("all")))
        self.assertTrue(self.panel.get_panel()["conversations"][0]["read_only"])
        self.box.group_policy = "except"
        self.assertFalse(self.process(self.event("blocked_again")))
        self.assertFalse(self.calls)
        self.access("receive", "off")
        self.assertTrue(self.process(self.event("allowed")))
        self.box.group_policy = "selected"
        self.assertTrue(self.process(self.event("explicit")))

    def test_explicit_reply_survives_inbox_policy_changes(self):
        self.permit("reply")
        for policy in ("all", "except", "none", "selected"):
            self.box.group_policy = policy
            self.assertEqual(bool(self.process(self.event(policy))), policy != "none")
            (row,) = self.panel.get_panel()["conversations"]
            self.assertEqual(row["read_only"], policy == "none")
        self.assertFalse(self.calls)

    def test_queued_automatic_group_rechecks_selection(self):
        self.box.group_policy = "except"
        with patch.object(type(self.box), "_cc_uses_queue", return_value=True), patch.object(
            type(self.box), "_cc_enqueue", return_value=True
        ) as enqueue:
            self.assertFalse(self.process(self.event("auto")))
            self.box.group_policy = "selected"
            self.assertFalse(self.process(self.event("ignored")))
        enqueue.assert_called_once()
        work = self.env["cc.waha.work"].sudo().browse(enqueue.call_args.args[-1])
        self.box.with_user(SUPERUSER_ID)._cc_execute("waha", "inbound", work.id)
        self.assertFalse(work.exists())
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertFalse(self.calls)

    def test_automatic_tombstone_and_continuous_cutoff(self):
        self.box.group_policy = "except"
        self.assertFalse(self.process(self.update("removed")))
        self.assertFalse(self.process(self.event("removed")))
        self.assertFalse(self.panel.get_panel()["conversations"])
        group = self.conn._group(GROUP)
        group.since -= timedelta(minutes=2)
        delayed = self.event("delayed")
        delayed["payload"]["timestamp"] -= 30
        self.box.group_policy = "all"
        self.assertTrue(self.process(delayed))
        self.assertFalse(self.calls)

    def test_automatic_policy_requires_route_admin_and_verified_reply(self):
        manager = new_test_user(
            self.env, login="box_only", groups="contact_center.group_manager,contact_center.group_agent"
        )
        with self.assertRaises(AccessError):
            self.box.with_user(manager).write({"group_policy": "all"})
        self.box.write({"user_ids": [(4, manager.id)]})
        self.box.with_user(manager).write({"group_policy": "all"})
        self.assertEqual(self.box.group_policy, "all")
        self.box.with_user(self.manager).write({"group_policy": "except"})
        self.process(self.event())
        with self.assertRaises(ValidationError):
            self.access("reply", offset=-1)
        with self.assertRaises(UserError):
            self.access("off", policy="selected")
        self.assertFalse(self.calls)
        self.assertEqual(self.admin.group_options()["rows"][0]["configured"], "auto")
        self.access("reply")
        self.assertEqual(self.conn._group(GROUP).mode, "reply")
        self.box.group_policy = "all"
        with self.assertRaises(UserError):
            self.access("off", "reply")

    def test_group_directory_selects_without_importing(self):
        panel = self.box.with_user(self.manager)
        guests = self.env["mail.guest"].sudo()
        count = guests.search_count([])
        self.assertTrue(panel.get_panel()["boxes"][0]["can_manage_groups"])
        self.assertFalse(self.calls)
        page = panel.group_directory(self.box.id)
        (row,) = page["rows"]
        self.assertEqual((page["box_id"], page["policy"]), (self.box.id, "selected"))
        self.assertTrue(page["can_reply"])
        self.assertEqual((row["name"], row["configured"], row["mode"]), ("Field team", "auto", "off"))
        self.assertFalse(row["channel_id"])
        self.assertNotIn("Participants", row)
        self.assertNotIn("jid", row)
        self.assertNotIn("session", page)
        self.assertFalse(self.conn._group(GROUP, configured=True))
        self.assertEqual(guests.search_count([]), count)
        args = self.box.id, row["key"], "receive", page["policy"], row["configured"]
        # A group removed from this page since the lookup can no longer be selected.
        listing = self.rows
        self.rows = []
        with self.assertRaises(UserError):
            panel.set_group_access(*args)
        self.assertFalse(self.conn._group(GROUP, configured=True))
        self.rows = listing
        self.assertEqual(panel.set_group_access(*args)["mode"], "receive")
        self.assertFalse(panel.get_panel()["conversations"])
        self.assertEqual(guests.search_count([]), count)
        ch = self.process(self.event()).cc_channel_id
        self.assertEqual(panel.group_directory(self.box.id)["rows"][0]["channel_id"], ch.id)

    def test_group_menu_blocks_locally_and_rejects_stale_changes(self):
        self.permit("reply")
        panel = self.box.with_user(self.manager)
        channel = self.process(self.event()).cc_channel_id.id
        page = panel.group_directory(self.box.id, channel_id=channel)
        (row,) = page["rows"]
        self.assertEqual((row["channel_id"], row["configured"]), (channel, "reply"))
        target = self.box.id, row["key"]
        panel.set_group_access(*target, "receive", "selected", "reply", channel_id=channel)
        with self.assertRaises(UserError):
            panel.set_group_access(*target, "off", "selected", "reply", channel_id=channel)
        self.assertTrue(self.process(self.event("still_allowed")))
        self.box.group_policy = "except"
        with self.assertRaises(UserError):
            panel.set_group_access(*target, "off", "selected", "receive", channel_id=channel)
        blocked = panel.set_group_access(*target, "off", "except", "receive", channel_id=channel)
        self.assertEqual(blocked["mode"], "off")
        self.assertFalse(self.process(self.event("blocked")))
        self.assertEqual(len(self.panel.get_messages(channel)), 2)
        info = panel.group_directory(self.box.id, channel_id=channel)
        self.assertEqual(info["rows"][0]["configured"], "off")
        self.assertFalse(self.calls)

    def test_group_menu_checks_agent_and_membership_for_each_operation(self):
        self.permit()
        panel = self.box.with_user(self.manager)
        channel = self.process(self.event()).cc_channel_id.id
        page = panel.group_directory(self.box.id, channel_id=channel)
        key = page["rows"][0]["key"]
        self.assertFalse(self.panel.get_panel()["boxes"][0].get("can_manage_groups"))
        self.box.user_ids = [(3, self.manager.id)]
        for denied in (self.panel, panel):
            with self.assertRaises(AccessError):
                denied.group_directory(self.box.id)
            with self.assertRaises(AccessError):
                denied.group_directory(self.box.id, channel_id=channel)
            with self.assertRaises(AccessError):
                denied.set_group_access(self.box.id, key, "off", "selected", "receive", channel_id=channel)
        self.assertFalse(self.calls)
        self.assertTrue(self.process(self.event("unchanged")))

    def test_group_menu_binds_inbox_channel_and_key(self):
        self.permit()
        panel = self.box.with_user(self.manager)
        channel = self.process(self.event()).cc_channel_id.id
        direct = self.box._receive("direct", "Name", "Text", "direct1").cc_channel_id.id
        foreign = self.box.create({"name": "Private"})
        key = panel.group_directory(self.box.id, channel_id=channel)["rows"][0]["key"]
        with self.assertRaises(AccessError):
            panel.group_directory(foreign.id, channel_id=channel)
        for box_id, ref, ch in (
            (foreign.id, key, channel),
            (self.box.id, key, direct),
            (self.box.id, key + "1", channel),
        ):
            with self.assertRaises(AccessError):
                panel.set_group_access(box_id, ref, "off", "selected", "receive", channel_id=ch)
        self.assertTrue(self.process(self.event("unchanged")))
        self.assertFalse(self.calls)

    def test_group_menu_verifies_automatic_and_blocked_group_by_identity(self):
        self.box.group_policy = "except"
        panel = self.box.with_user(self.manager)
        channel = self.process(self.event()).cc_channel_id.id
        key = panel.group_directory(self.box.id, channel_id=channel)["rows"][0]["key"]
        self.assertFalse(self.calls)
        details = dict(JID="12077702@g.us", Name="Field team")

        def remote(path, body=None, **kw):
            self.assertIsNone(body)
            if path == "/api/test/groups/12077701%40g.us":
                return details
            return self.service(path, body, **kw)

        with patch.object(Client, "request", side_effect=remote):
            with self.assertRaises(UserError):
                panel.set_group_access(self.box.id, key, "reply", "except", "auto", channel_id=channel)
            details["JID"] = GROUP
            args = self.box.id, key
            reply = panel.set_group_access(*args, "reply", "except", "auto", channel_id=channel)
            self.assertEqual(reply["mode"], "reply")
            panel.set_group_access(*args, "off", "except", "reply", channel_id=channel)
            restored = panel.set_group_access(*args, "receive", "except", "off", channel_id=channel)
            self.assertEqual(restored["mode"], "receive")
        self.assertEqual(self.calls, ["/api/sessions/test"] * 3)
        self.assertEqual(self.process(self.event("restored")).cc_channel_id.id, channel)
