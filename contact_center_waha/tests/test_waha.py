# License AGPL-3.0-or-later
import hmac
import json
import os
from unittest.mock import patch

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests.common import TransactionCase, new_test_user


class TestWaha(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tech = new_test_user(cls.env, login="cc_tech", groups="contact_center_waha.group_waha")
        cls.agent = new_test_user(cls.env, login="cc_agent", groups="contact_center.group_agent")
        cls.box = (
            cls.env["cc.inbox"].sudo().create({"name": "Inbox", "user_ids": [(4, cls.agent.id)]})
        )
        cls.server = (
            cls.env["cc.waha.server"]
            .with_user(cls.tech)
            .create({"name": "Host", "url": "https://example.invalid"})
        )
        cls.owner = "990000000001@c.us"
        cls.route = (
            cls.env["cc.waha.connection"]
            .with_user(cls.tech)
            .create(
                {"session": "fixture", "owner": cls.owner, "box_id": cls.box.id, "enabled": True}
            )
            .sudo()
        )

    def setUp(self):
        super().setUp()
        ctx = patch.dict(os.environ, {self.route.secret_ref: "fixture-only"})
        ctx.start()
        self.addCleanup(ctx.stop)

    def event(self, ref="native", peer="990000000002@c.us", alt="000123@lid", out=False):
        info = {
            "Chat": peer,
            "IsFromMe": out,
            "IsGroup": False,
            "ID": ref,
            "PushName": "Name",
            "Sender": self.owner if out else peer,
            "SenderAlt": "99999@lid" if out else alt,
            "RecipientAlt": alt if out else "",
        }
        return {
            "session": "fixture",
            "event": "message.any",
            "engine": "GOWS",
            "timestamp": 1700000000000,
            "me": {"id": self.owner, "lid": "99999@lid"},
            "payload": {
                "timestamp": 1700000000,
                "_data": {"Info": info},
                "fromMe": out,
                "from": peer,
                "body": "Hello",
            },
        }

    def process(self, event, route=None, tamper=False):
        raw = json.dumps(event).encode()
        headers = {
            "X-Webhook-Hmac-Algorithm": "sha512",
            "X-Webhook-Hmac": hmac.digest(b"fixture-only", raw, "sha512").hex(),
        }
        return (route or self.route)._ingest(raw + (b" " if tamper else b""), headers)

    def test_alias_replay_and_own_echo(self):
        msg = self.process(self.event())
        self.assertEqual(self.process(self.event(peer="000123@lid", alt=None)), msg)
        self.assertEqual(
            self.process(self.event(peer="990000000002:4@s.whatsapp.net", alt=None)), msg
        )
        self.assertEqual(msg.cc_external_id, "native")
        self.assertEqual(
            self.env["cc.alias"].sudo().search_count([("channel_id", "=", msg.cc_channel_id.id)]), 2
        )
        echo = self.process(self.event(out=True))
        self.assertEqual(echo.cc_channel_id, msg.cc_channel_id)
        self.assertNotEqual(echo, msg)
        self.assertEqual(echo.cc_direction, "out")
        self.assertFalse(echo.author_guest_id)
        self.assertFalse(echo.cc_episode_id.last_agent_id)

    def test_technical_isolation(self):
        self.assertEqual(self.server, self.route.server_id)
        msg = self.process(self.event())
        self.assertTrue(self.route.with_user(self.tech).read(["secret_ref"]))
        with self.assertRaises(AccessError):
            msg.with_user(self.tech).read(["body"])
        with self.assertRaises(AccessError):
            self.route.with_user(self.agent).read(["session"])
        with self.assertRaises(AccessError):
            msg.with_user(self.agent).read(["cc_external_id"])
        self.assertTrue(msg.with_user(self.agent).read(["body"]))

    def test_authentication(self):
        with self.assertRaises(PermissionError):
            self.process(self.event(), tamper=True)
        for field, value in [
            ("session", "other"),
            ("me", {"id": "99999@c.us"}),
            ("engine", "other"),
        ]:
            event = self.event()
            event[field] = value
            with self.assertRaises(PermissionError):
                self.process(event)
        self.route.enabled = False
        with self.assertRaises(PermissionError):
            self.process(self.event())

    def test_ambiguous_address(self):
        self.process(self.event())
        with self.assertRaises(ValidationError):
            self.process(self.event("conflict", peer="990000000003@c.us"))
        with self.assertRaises(ValueError):
            self.process(self.event(alt="99999@lid"))
        self.process(self.event("b", peer="00124@lid", alt=None))
        with self.assertRaises(ValidationError):
            self.process(self.event("conflict", alt="00124@lid"))

    def test_skip_and_replay_after_close(self):
        msg = self.process(self.event())
        ch = msg.cc_channel_id
        for action in ("join", "resolve"):
            self.box.with_user(self.agent).perform(ch.id, action)
        for peer in ["status@broadcast", "001234@g.us", "news@newsletter"]:
            self.assertFalse(self.process(self.event(peer=peer)))
        self.assertFalse(self.process(dict(self.event(), event="message.ack")))
        self.assertEqual(self.process(self.event()), msg)
        self.process(self.event("echo", out=True))
        late = self.event("earlier")
        late["payload"]["timestamp"] -= 60
        self.assertFalse(self.process(late).cc_episode_id)
        self.assertFalse(ch.cc_episode_id)

    def test_scope_across_boxes(self):
        other = self.env["cc.inbox"].sudo().create({"name": "Different"})
        conn = self.route.copy(
            {"box_id": other.id, "session": "second", "owner": "990000000003@c.us", "enabled": True}
        )
        ev = dict(self.event(), session="second", me={"id": conn.owner})
        with patch.dict(os.environ, {conn.secret_ref: "fixture-only"}):
            self.assertNotEqual(
                self.process(self.event()).cc_channel_id, self.process(ev, conn).cc_channel_id
            )

    def test_two_servers_and_rotation(self):
        second = (
            self.env["cc.waha.server"]
            .with_user(self.tech)
            .create({"name": "Other", "url": "https://other.invalid"})
        )
        self.assertFalse(self.env["cc.waha.connection"].with_user(self.tech)._default_server())
        other = self.env["cc.inbox"].sudo().create({"name": "Other inbox"})
        route = self.route.copy(
            {
                "server_id": second.id,
                "box_id": other.id,
                "session": "fixture",
                "owner": "990000000003@c.us",
                "enabled": True,
            }
        )
        self.assertNotEqual(route.secret_ref, self.route.secret_ref)
        self.assertNotEqual(route.webhook_path, self.route.webhook_path)
        event = dict(self.event(), me={"id": route.owner})
        with patch.dict(os.environ, {route.secret_ref: "rotated"}):
            with self.assertRaises(PermissionError):
                self.process(event, route)
            raw = json.dumps(event).encode()
            headers = {
                "X-Webhook-Hmac-Algorithm": "sha512",
                "X-Webhook-Hmac": hmac.digest(b"rotated", raw, "sha512").hex(),
            }
            msg = route._ingest(raw, headers)
            self.assertEqual(msg.cc_channel_id.cc_box_id, other)
            with self.assertRaises(PermissionError):
                self.route._ingest(raw, headers)
        self.assertEqual(self.process(self.event()).cc_channel_id.cc_box_id, self.box)

    def test_lid_first(self):
        initial = self.process(self.event(peer="0011@lid", alt=None))
        for _ in range(10):
            self.assertEqual(self.process(self.event(alt="0011@lid")), initial)
            self.assertEqual(self.process(self.event(alt=None)), initial)
        self.assertEqual(
            self.env["mail.message"]
            .sudo()
            .search_count([("cc_channel_id", "=", initial.cc_channel_id.id)]),
            1,
        )

    def ack(self, ref="X_1", ack=3, peer="990000000002@c.us"):
        data = self.event(out=True)
        data["event"] = "message.ack"
        data["payload"] = {
            "id": f"true_{peer}_{ref}",
            "from": peer,
            "fromMe": True,
            "ack": ack,
            "_data": {
                "IsGroup": False,
                "IsFromMe": False,
                "Chat": peer,
                "MessageIDs": ["other", ref],
            },
        }
        return data

    def update(self, ref, text=None, stamp=1700000001):
        event = self.event("operation")
        payload = event["payload"]
        payload["timestamp"] = stamp
        if text is None:
            event.update(
                event="message.revoked",
                payload={"after": payload, "before": None, "revokedMessageId": ref},
            )
        else:
            event["event"] = "message.edited"
            payload.update(body=text, editedMessageId=ref)
        return event

    def test_ack_batch_and_lid(self):
        msg = self.process(self.event("X_1", out=True))
        self.assertEqual(self.process(self.ack(peer="000123@lid")), msg)
        self.assertEqual(msg.cc_state, "read")
        for status in [1, 2, 3, -1, 99]:
            self.process(self.ack(ack=status))
            self.assertEqual(msg.cc_state, "read")
        self.process(self.ack(ack=4))
        self.assertEqual(msg.cc_state, "played")
        other = self.process(self.event("other", out=True))
        self.assertEqual(other.cc_state, "accepted")
        inconsistent = self.ack()
        inconsistent["payload"]["_data"]["MessageIDs"] = ["other"]
        with self.assertRaises(ValueError):
            self.process(inconsistent)

    def test_early_receipt(self):
        self.process(self.ack())
        self.process(self.ack(ack=2))
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])
        msg = self.process(self.event("X_1", out=True))
        self.assertEqual(msg.cc_state, "read")
        self.assertFalse(
            self.env["cc.waha.delta"].sudo().search_count([("connection_id", "=", self.route.id)])
        )
        self.assertFalse(msg.cc_sender_id)
        self.assertFalse(msg.author_id)

    def test_revocation_tombstone(self):
        self.process(self.update("early"))
        self.process(self.update("early", "must stay deleted"))
        self.assertFalse(self.process(self.event("early")))
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])
        self.assertFalse(
            self.env["cc.waha.delta"]
            .sudo()
            .search([("connection_id", "=", self.route.id)])
            .replacement
        )
        with self.assertRaises(AccessError):
            self.env["cc.waha.delta"].with_user(self.tech).search([])

    def test_edit_and_revoke(self):
        self.process(self.update("original", "New <html>", 1700000010))
        msg = self.process(self.event("original"))
        self.assertIn("New &lt;html&gt;", msg.body)
        self.process(self.update("original", "Old"))
        self.assertNotIn("Old", msg.body)
        reply = self.event("response")
        reply["payload"]["replyTo"] = {"id": "original", "body": "untrusted"}
        follow = self.process(reply)
        self.assertEqual(follow.cc_quote_id, msg)
        self.process(self.update("original"))
        self.assertTrue(msg.cc_revoked)
        self.assertFalse(msg.cc_edited_at)
        self.process(self.update("original", "Should not return", 1700000020))
        self.assertEqual(self.process(self.event("original")), msg)
        self.assertNotIn("Should not return", msg.body)
        data = self.box.with_user(self.agent).get_messages(msg.cc_channel_id.id)
        self.assertTrue(data[0]["revoked"])
        self.assertFalse(data[0]["quotable"])
        self.assertNotIn("untrusted", data[1]["quote"])

    def test_same_id_different_peers(self):
        first = self.process(self.event("X_1", out=True))
        second = self.process(self.event("X_1", "990000000003@c.us", "000124@lid", out=True))
        other = self.process(self.event("X_1"))
        self.process(self.ack())
        self.assertEqual(first.cc_state, "read")
        self.assertEqual(second.cc_state, "accepted")
        self.assertEqual(other.cc_state, "received")
        self.process(self.update("X_1"))
        self.assertFalse(first.cc_revoked)
        self.assertFalse(second.cc_revoked)
        self.assertTrue(other.cc_revoked)

    def prepare_send(self):
        msg = self.process(self.event())
        agent = self.box.with_user(self.agent)
        ch = msg.cc_channel_id
        agent.perform(ch.id, "join")
        return agent, ch, {"key": "a" * 32, "text": "Teste & 1 < 2\nlinha 2", "reply_to": msg.id}

    def test_mode_and_key(self):
        agent, ch, payload = self.prepare_send()
        self.assertEqual(agent.get_panel()["boxes"][0]["mode"], "observe")
        with self.assertRaises(UserError):
            agent.perform(ch.id, "send", payload)
        self.route.allow_send = True
        with self.assertRaises(UserError):
            agent.perform(ch.id, "send", "stale simulation")
        agent.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        self.assertEqual(msg.cc_state, "pending")
        self.assertTrue(ch.cc_due)
        self.assertFalse(msg.cc_external_id)
        self.assertEqual(msg._plain(), payload["text"])
        agent.perform(ch.id, "send", payload)
        self.assertEqual(ch.cc_latest_id, msg)
        with self.assertRaises(ValidationError):
            agent.perform(ch.id, "send", dict(payload, text="changed"))
        self.assertTrue(agent.get_messages(ch.id)[-1]["can_resume"])
        self.assertTrue(msg._allowed(False))
        self.route.enabled = False
        self.route.write({"enabled": True, "allow_send": True})
        self.assertFalse(msg._allowed(False))
        self.assertEqual(msg.cc_state, "failed")

    def test_pending_author_after_transfer(self):
        agent, ch, payload = self.prepare_send()
        self.route.allow_send = True
        user = new_test_user(self.env, login="cc_second", groups="contact_center.group_agent")
        self.box.write({"user_ids": [(4, user.id)]})
        agent.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        agent.perform(ch.id, "transfer", user.id)
        self.assertFalse(msg._allowed(False))
        agent.perform(ch.id, "join")
        self.assertFalse(msg._allowed(False))
        with self.assertRaises(AccessError):
            self.box.with_user(user).perform(ch.id, "resume", msg.id)

    def test_foreign_quote(self):
        agent, ch, payload = self.prepare_send()
        self.route.allow_send = True
        other = self.process(self.event("other", "990000000003@c.us", "000124@lid"))
        with self.assertRaises(AccessError):
            agent.perform(ch.id, "send", dict(payload, reply_to=other.id))
        self.process(self.update("native"))
        with self.assertRaises(AccessError):
            agent.perform(ch.id, "send", payload)

    def test_native_id_reservation_and_early_echo(self):
        agent, ch, payload = self.prepare_send()
        self.route.allow_send = True
        agent.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        with patch.dict(
            os.environ,
            {self.route.api_ref: "fixture-token", self.route.origin_ref: self.server.url},
        ):
            client = self.route._client()
            packet, peers = msg._reserve(client, "X_1", False)
            self.assertEqual(packet["reply_to"], "false_990000000002@c.us_native")
            self.assertEqual(packet["text"], payload["text"])
            self.assertEqual(msg.cc_state, "uncertain")
            self.assertFalse(msg._reserve(client, "X_2", False))
            self.assertEqual(msg, self.process(self.ack()))
            self.assertEqual(msg, self.process(self.event("X_1", out=True)))
            msg._cc_progress("accepted")
            self.assertEqual(msg.cc_state, "read")
            self.assertEqual(msg.author_id, self.agent.partner_id)
            self.assertFalse(ch.cc_due)
            self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)

    def test_pinned_origin(self):
        from ..transport import Unconfirmed

        with patch.dict(
            os.environ,
            {
                self.route.api_ref: "fixture-token",
                self.route.origin_ref: "https://different.invalid",
            },
        ):
            with self.assertRaises(Unconfirmed):
                self.route._client()

    def test_alternate_revoked_first(self):
        self.process(self.update("gone"))
        self.assertFalse(self.process(self.event("gone", "000123@lid", None)))
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])

    def test_late_ack_preserves_due(self):
        agent, ch, payload = self.prepare_send()
        self.route.allow_send = True
        agent.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        msg.write({"cc_external_id": "X_1", "cc_state": "uncertain"})
        self.box._receive("whatsapp:pn:990000000001:pn:990000000002", "", "More", "new")
        self.process(self.ack())
        self.assertTrue(ch.cc_due)
        self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)
        agent.perform(ch.id, "send", dict(payload, key="b" * 32))
        pending = ch.cc_latest_id
        agent.perform(ch.id, "resolve")
        self.assertEqual(pending.cc_state, "failed")
