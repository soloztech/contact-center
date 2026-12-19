# License AGPL-3.0-or-later
import hmac
import json
import os
import time
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..transport import Client, Unconfirmed

GROUP = "12077701@g.us"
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
            groups="contact_center.group_agent,contact_center_waha.group_waha",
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
            cls.env["cc.waha.server"]
            .sudo()
            .create({"name": "Test", "url": "https://example.invalid"})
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
        cls.admin = cls.conn.with_user(cls.manager)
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

    def permit(self, mode="receive"):
        self.admin.set_group_mode(GROUP, mode, 0)
        self.calls.clear()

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
        self.admin.set_group_mode(GROUP, "off")
        self.assertFalse(self.conn._can_capture(msg, generation))

    def test_technical_lists_require_admin_and_membership(self):
        self.permit()
        self.process(self.event())
        self.process(self.update("later"))
        for name in ("delta", "groups", "speakers", "pending", "outbox"):
            action = self.env.ref("contact_center_waha.action_tech_" + name)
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
        self.assertEqual(choices, [{"name": "Field team", "jid": GROUP, "mode": "off"}])
        self.assertFalse(self.admin.group_options()["rows"])
        self.assertFalse(self.panel.get_panel()["conversations"])
        self.assertEqual(self.env["mail.guest"].sudo().search_count([]), guest_count)
        self.assertFalse(
            self.env["cc.waha.delta"].sudo().search_count([("connection_id", "=", self.conn.id)])
        )

    def test_scope(self):
        with self.assertRaises(AccessError):
            self.conn.with_user(self.agent).set_group_mode(GROUP, "reply", 0)
        with self.assertRaises(UserError):
            self.admin.set_group_mode("9999@g.us", "reply", 0)
        self.permit()
        with self.assertRaises(AccessError):
            self.env["cc.waha.group"].with_user(self.manager).search([])
        self.box.user_ids = [(3, self.manager.id)]
        with self.assertRaises(AccessError):
            self.admin.group_options()
        with self.assertRaises(AccessError):
            self.admin.set_group_mode(GROUP, "reply")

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
        self.assertEqual(self.conn._addresses(ch), ["whatsapp:pn:990000000001:group:12077701"])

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
                a.cc_channel_id.id, "send", {"key": "b" * 32, "text": "Ambiguous", "reply_to": a.id}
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
        self.env["cc.waha.group"].sudo().create(
            {
                "connection_id": other.id,
                "name": "Private",
                "jid": GROUP,
                "mode": "receive",
                "since": a.date,
            }
        )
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
            self.panel.perform(ch.id, "send", {"key": "a" * 32, "text": "No"})
        self.panel.perform(ch.id, "note", "Team note")
        echo = self.process(self.event("echo", out=True))
        self.assertEqual(echo.cc_external_source, "external_device")
        self.assertFalse(echo.cc_sender_id)
        self.admin.set_group_mode(GROUP, "off")
        self.assertFalse(self.process(self.event("after")))
        self.assertEqual(len(self.panel.get_messages(ch.id)), 3)
        self.assertTrue(self.panel.get_panel()["conversations"][0]["read_only"])

    def test_revoke_before_reserve(self):
        self.permit("reply")
        ch = self.process(self.event()).cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "send", {"key": "b" * 32, "text": "May be cancelled"})
        msg = ch.cc_latest_id
        self.admin.set_group_mode(GROUP, "receive")
        self.assertFalse(msg._reserve(self.conn._client(), "x", False))
        self.assertEqual(msg.cc_state, "failed")
        self.admin.set_group_mode(GROUP, "reply")
        self.assertFalse(msg._allowed(False))

    def test_same_id_reserved_in_group_does_not_hide_direct(self):
        self.permit("reply")
        original = self.process(self.event())
        ch = original.cc_channel_id
        self.panel.perform(ch.id, "join")
        self.panel.perform(ch.id, "send", {"key": "c" * 32, "text": "Group"})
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
            ch.id, "send", {"key": "c" * 32, "text": "Reply", "reply_to": original.id}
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
        self.admin.set_group_mode(GROUP, "off")
        with self.assertRaises(UserError):
            self.admin.set_group_mode(GROUP, "receive")
        self.rows = []
        with self.assertRaises(UserError):
            self.admin.set_group_mode(GROUP, "receive", 0)
        self.rows = [{"Name": "Renamed", "JID": GROUP}]
        self.permit()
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
