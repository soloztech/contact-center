# License AGPL-3.0-or-later
import hmac
import json
import os
from contextlib import contextmanager
from datetime import timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from psycopg2.errors import SerializationFailure

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.waha import delivery
from odoo.addons.contact_center_whatsapp.waha.gows import history_text
from odoo.addons.contact_center_whatsapp.waha.transport import Client


@tagged("post_install", "-at_install")
class WahaCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tech = new_test_user(cls.env, login="cc_tech", groups="contact_center.group_manager")
        cls.agent = new_test_user(cls.env, login="cc_agent", groups="contact_center.group_agent")
        cls.box = (
            cls.env["cc.inbox"].sudo().create({"name": "Inbox", "user_ids": [(4, cls.agent.id)]})
        )
        cls.server = (
            cls.env["cc.server"]
            .with_user(cls.tech)
            .create({"provider": "waha", "name": "Host", "url": "https://example.invalid"})
        )
        cls.owner = "990000000001@c.us"
        cls.route = (
            cls.env["cc.waha.connection"]
            .with_user(cls.tech)
            .create(
                {"session": "fixture", "owner": cls.owner, "box_id": cls.box.id,
                 "server_id": cls.server.id, "enabled": True}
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

    def prepare_send(self):
        msg = self.process(self.event())
        agent = self.box.with_user(self.agent)
        ch = msg.cc_channel_id
        agent.perform(ch.id, "join")
        return agent, ch, {
            "key": "a" * 32, "text": "Teste & 1 < 2\nlinha 2", "reply_to": msg.id,
            "route_revision": self.route.generation,
        }

    def review_admin(self):
        admin = new_test_user(
            self.env, login="cc_review_admin", groups="contact_center.group_agent,base.group_system"
        )
        self.box.write({"user_ids": [(4, admin.id)]})
        return admin

    def review_rows(self, admin, *messages):
        # The browser opens this list in a separate RPC after the event has committed.
        # Mail 18's custom _search flushes its access columns only.
        self.env["mail.message"].flush_model(
            ["cc_channel_id", "cc_revoked", "cc_direction", "cc_sender_id", "cc_state", "cc_media_state"]
        )
        action = self.env.ref("contact_center.action_tech_pending").with_user(admin).run()
        domain = action["domain"] + [("id", "in", [msg.id for msg in messages])]
        return self.env["mail.message"].with_user(admin).with_context(**action["context"]).search_read(
            domain, ["cc_review_box_id", "cc_review_minutes", "cc_review_hint", "cc_state", "cc_media_state"]
        )

    def _reserve(self, msg, ref="R"):
        with patch.dict(
            os.environ, {self.route.api_ref: "fixture", self.route.origin_ref: self.server.url}
        ):
            return msg._reserve(self.route._client(), ref, False)


class TestWaha(WahaCase):
    def test_configuration_grant_revoke_and_delegate(self):
        admin = self.env.ref("contact_center.group_manager")
        delegate = self.env.ref("contact_center.group_manage_groups")
        menus = {
            self.env.ref("contact_center.menu_" + name).id
            for name in ("servers", "connections")
        }
        self.assertFalse(self.env.ref("contact_center_whatsapp_waha.group_waha",
                                      raise_if_not_found=False))
        with self.assertRaises(AccessError):
            self.box.with_user(self.tech)._authorized()
        with self.assertRaises(AccessError):
            self.route.with_user(self.tech)._require_recovery()
        user = self.agent
        user.sudo().write({"groups_id": [(4, delegate.id)]})
        for command, allowed in [(None, False), (4, True), (3, False), (4, True)]:
            if command:
                user.sudo().write({"groups_id": [(command, admin.id)]})
            ctx = self.env["ir.ui.menu"].with_user(user)
            visible = menus.intersection(ctx._visible_menu_ids(False))
            self.assertEqual(visible, menus if allowed else set())
            self.assertIn(delegate, user.groups_id)
            self.assertEqual("waha_connection_ids" in self.box.with_user(user).fields_get(), allowed)
            for record in (self.server, self.route):
                if allowed:
                    self.assertTrue(record.with_user(user).read(["display_name"]))
                else:
                    with self.assertRaises(AccessError):
                        record.with_user(user).read(["display_name"])

    def _ad_event(self, ref, *, text="Hello", out=False, **changes):
        ev = self.event(ref, out=out)
        ad = dict(sourceType="ad", sourceID="900001", title="Sample", body="Offer",
                  sourceURL="https://www.instagram.com/p/Example/?tracking=private#fragment",
                  thumbnailURL="https://example.invalid/track", ctwaClid="private")
        ad.update(changes)
        ev["payload"]["body"] = text
        ev["payload"]["_data"]["Message"] = {
            "extendedTextMessage": {"text": text, "contextInfo": {"externalAdReply": ad}}
        }
        return ev

    def test_origin_scoped_to_message_history_and_rights(self):
        panel = self.box.with_user(self.agent)
        with patch("requests.sessions.Session.request", side_effect=AssertionError) as network:
            first = self.process(self._ad_event("first", title="Sample\u202e \x00text"))
            self.process(self._ad_event("first", title="Replay"))
            ch = first.cc_channel_id
            latest = self.process(self._ad_event("second", text="", sourceURL="https://example.invalid/"))
            self.process(self.event("ordinary"))
            rows = panel.get_messages(ch.id)
            expected = dict(confirmed=True, title="Sample text", body="Offer",
                            platform="Instagram", url="https://www.instagram.com/p/Example/")
            self.assertEqual(rows[0]["body"], "Hello")
            self.assertEqual(rows[0]["origin"], expected)
            self.assertEqual(first.cc_origin, expected)
            self.assertEqual(panel.history_context(ch.id, first.id)[0]["origin"], expected)
            self.assertTrue(rows[1]["body"])
            self.assertFalse(rows[1]["origin"]["url"])
            self.assertFalse(rows[2]["origin"])
            self.assertEqual(panel.latest_origin(ch.id)["message_id"], latest.id)
            self.process(self.update("second"))
            self.assertFalse(latest.cc_origin)
            self.assertEqual(panel.latest_origin(ch.id), dict(expected, message_id=first.id, date=rows[0]["date"]))
            self.box.write({"user_ids": [(3, self.agent.id)]})
            with self.assertRaises(AccessError):
                panel.latest_origin(ch.id)
            network.assert_not_called()

    def test_origin_signals_no_inference_or_unsafe_links(self):
        hint = self.process(self._ad_event("hint", sourceID="", sourceType="post", showAdAttribution=True,
                                           sourceURL="https://www.instagram.com@example.invalid/p/1"))
        self.assertFalse(hint.cc_origin["confirmed"])
        self.assertFalse(hint.cc_origin["url"])
        self.assertFalse(self.process(self._ad_event("empty", text="", sourceID="")))
        self.assertFalse(self.process(self._ad_event("out", out=True)).cc_origin)
        self.assertFalse(self.process(self._ad_event("mixed", sourceApp="facebook")).cc_origin)
        self.assertFalse(self.process(self._ad_event("plain", sourceType="post")).cc_origin)
        for key in ("quoted", "forwarded"):
            ev = self._ad_event(key)
            ext = ev["payload"]["_data"]["Message"]["extendedTextMessage"]
            if key == "quoted":
                ext["contextInfo"] = {"quotedMessage": {"extendedTextMessage": dict(ext)}}
            else:
                ext["contextInfo"]["isForwarded"] = True
            self.assertFalse(self.process(ev).cc_origin)
        hint._cc_expire_content()
        self.assertFalse(hint.cc_origin)
        self.process(self._ad_event("hint"))
        self.assertFalse(self.box.with_user(self.agent).latest_origin(hint.cc_channel_id.id))

    def test_contact_suggestions_only_remote_phone(self):
        self.route.allow_send = True
        msg = self.process(self.event(peer="000123@lid", alt=None))
        cid = msg.cc_channel_id.id
        panel = self.box.with_user(self.agent)
        panel.perform(cid, "join")
        self.assertFalse(panel.contact_options(cid)["phone"])
        Partner = self.env["res.partner"].sudo()
        company = Partner.create(
            {"name": "Central", "is_company": True, "phone": "+99 (000) 0000-002"}
        )
        person = Partner.create(
            {"name": "Visitor", "mobile": "990000000002", "parent_id": company.id}
        )
        Partner.create({"name": "Other phone", "mobile": "9900000000021"})
        self.assertEqual(self.process(self.event()), msg)
        with patch("requests.request", side_effect=AssertionError("unexpected HTTP")):
            opts = panel.contact_options(cid)
            self.assertEqual(opts["phone"], "+990000000002")
            self.assertEqual({row["id"] for row in opts["rows"]}, {company.id, person.id})
            self.assertFalse(opts["current"])
            before = panel.get_panel()["conversations"][0]["destination"]
            panel.set_contact(cid, False, person.id)
            self.assertEqual(self.process(self.event()), msg)
            self.assertEqual(panel.get_panel()["conversations"][0]["destination"], before)

    def test_provider_comes_from_server(self):
        self.assertEqual(self.server.provider, "waha")
        self.assertEqual(self.route.provider, self.server.provider)
        with self.assertRaises(ValidationError):
            self.server.write({"provider": "other"})
        for menu, title in (("servers", "Servidores"), ("connections", "Conexões")):
            self.assertEqual(self.env.ref("contact_center.menu_" + menu).name, title)
            self.assertEqual(self.env.ref("contact_center." + menu).name, title)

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
            self.env["cc.server"]
            .with_user(self.tech)
            .create({"provider": "waha", "name": "Other", "url": "https://other.invalid"})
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

    def test_same_session_and_message_in_two_companies(self):
        other = self.env["res.company"].sudo().create({"name": "Second company"})
        for user in (self.tech, self.agent):
            user.sudo().write({"company_ids": [(4, other.id)]})
        tech = self.env["cc.waha.connection"].with_user(self.tech)
        ctx = tech.with_context(allowed_company_ids=[other.id])
        server = ctx.env["cc.server"].create({"provider": "waha", "name": "Other", "url": "https://b.invalid"})
        box = ctx.env["cc.inbox"].sudo().create({"name": "Other", "user_ids": [(4, self.agent.id)]})
        self.assertEqual(ctx._default_server(), server.id)
        self.assertEqual(tech.with_company(self.box.company_id)._default_server(), self.server.id)
        second = ctx.create({
            "box_id": box.id, "owner": "990000000003@c.us",
            "session": self.route.session, "enabled": True,
        }).sudo()
        self.assertEqual(second.server_id, server)
        self.assertFalse(ctx.search([("id", "=", self.route.id)]))
        signed = dict(self.event(), me={"id": second.owner})
        raw = json.dumps(signed).encode()
        headers = {
            "X-Webhook-Hmac-Algorithm": "sha512",
            "X-Webhook-Hmac": hmac.digest(b"other-secret", raw, "sha512").hex(),
        }
        with patch.dict(os.environ, {
            second.secret_ref: "other-secret", second.api_ref: "b", second.origin_ref: server.url,
            self.route.api_ref: "a", self.route.origin_ref: self.server.url,
        }):
            self.assertEqual(self.route._client().api_key, "a")
            self.assertEqual(second._client().api_key, "b")
            with self.assertRaises(PermissionError):
                self.process(signed, second)
            with self.assertRaises(PermissionError):
                self.route._ingest(raw, headers)
            first = self.process(self.event())
            duplicate = second._ingest(raw, headers)
            self.assertEqual(second._ingest(raw, headers), duplicate)
            self.assertEqual(self.process(self.event()), first)
        self.assertEqual(first.cc_channel_id.cc_box_id, self.box)
        self.assertEqual(duplicate.cc_channel_id.cc_box_id, box)
        for own, hidden in ((first, duplicate), (duplicate, first)):
            company = own.cc_channel_id.cc_box_id.company_id
            panel = box.with_user(self.agent).with_context(allowed_company_ids=[company.id])
            self.assertTrue(panel.get_messages(own.cc_channel_id.id))
            with self.assertRaises(AccessError):
                panel.get_messages(hidden.cc_channel_id.id)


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

    def test_temporary_direct_text_not_retained(self):
        for flag in ("IsEphemeral", "IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension"):
            ev = self.event(flag)
            ev["payload"]["_data"][flag] = True
            self.assertFalse(self.process(ev))
        for ev in (self.event(), self.update("X", text="Temporary")):
            ev["payload"]["_data"]["Message"] = {
                "extendedTextMessage": {"contextInfo": {"expiration": 120}}
            }
            self.assertFalse(self.process(ev))
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])
        self.assertFalse(
            self.env["cc.waha.delta"].sudo().search_count([("connection_id", "=", self.route.id)])
        )

    def test_dispatch_retries_only_local_serialization_conflicts(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        for key, conflicts, expected, attempts, posts in (
            ("a", (2, 4), "sent", 5, 1),          # Reservation and final result both roll back.
            ("b", (2, 3, 4), "pending", 4, 0),    # No durable reservation.
            ("c", (3, 4, 5), "uncertain", 5, 1),  # Durable ID, but the outcome could not commit.
        ):
            msg = self._intent(ch, key)
            ref = "SEND" + key
            calls = []

            @contextmanager
            def cursor():
                # Simulate a transaction failing on exit, including rollback of its writes.
                with self.env.cr.savepoint():
                    calls.append(len(calls) + 1)
                    yield self.env.cr
                    if calls[-1] in conflicts:
                        raise SerializationFailure()

            reply = {"id": "true_990000000002@c.us_" + ref, "ack": 1}
            with patch.dict(os.environ, {self.route.api_ref: "fake", self.route.origin_ref: self.server.url}), \
                    patch.object(Client, "verify") as verify, \
                    patch.object(Client, "new_id", return_value=ref) as new_id, \
                    patch.object(Client, "request", return_value=reply) as http, \
                    patch.object(delivery._logger, "error") as error:
                delivery._dispatch(SimpleNamespace(cursor=cursor), msg.id, False)
                self.assertEqual(len(calls), attempts)
                self.assertEqual(msg.cc_state, expected)
                self.assertEqual(msg.cc_external_id, ref if posts else False)
                verify.assert_called_once()
                new_id.assert_called_once()
                self.assertEqual(http.call_count, posts)
                if posts:
                    self.assertEqual(http.call_args.args[0], "/api/sendText")
                    self.assertEqual(http.call_args.args[1]["id"], ref)
                self.assertEqual(error.call_count, int(expected != "sent"))

    def test_review_pending_uncertain_and_reconciled(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        admin = self.review_admin()
        with self.assertRaises(AccessError):
            msg.with_user(self.agent).read(["cc_review_hint"])
        with patch.object(type(msg), "_after_commit") as callback:
            row, = self.review_rows(admin, msg)
            self.assertEqual(row["cc_state"], "pending")
            self.assertEqual(row["cc_review_box_id"][0], self.box.id)
            self.assertTrue(row["cc_review_hint"])
            self._reserve(msg, "X_1")
            row, = self.review_rows(admin, msg)
            self.assertEqual(row["cc_state"], "uncertain")
            self.assertIn("Conciliar", row["cc_review_hint"])
            self.process(self.ack())
            self.assertFalse(self.review_rows(admin, msg))
            callback.assert_not_called()

    def test_check_after_failure_is_also_local(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        self._reserve(msg, "X_1")
        self.process(self.ack(ack=-1))
        self.assertEqual(msg.cc_state, "failed")
        with patch.object(type(msg), "_after_commit") as callback:
            self.box.with_user(self.agent).perform(ch.id, "check", msg.id)
            callback.assert_not_called()

    def test_revoked_quote_cancels_only_unreserved_reply(self):
        self.route.allow_send = True
        quote = self.process(self.event("quoted"))
        ch = quote.cc_channel_id
        agent = self.box.with_user(self.agent)
        agent.perform(ch.id, "join")
        for key in ("a", "b"):
            agent.perform(ch.id, "send", {
                "text": "Reply", "key": key * 32, "reply_to": quote.id,
                "route_revision": self.route.generation,
            })
            if key == "a":
                reserved = ch.cc_latest_id
                self._reserve(reserved, "reserved")
        pending = ch.cc_latest_id
        self.process(self.update("quoted"))
        self.assertEqual(reserved.cc_state, "uncertain")
        self.assertEqual(pending.cc_state, "failed")
        self.assertFalse(self._reserve(pending, "stop"))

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

    def test_mode_and_key(self):
        agent, ch, payload = self.prepare_send()
        self.assertEqual(agent.get_panel()["boxes"][0]["mode"], "observe")
        with self.assertRaises(UserError):
            agent.perform(ch.id, "send", payload)
        self.route.allow_send = True
        with self.assertRaises(UserError):
            agent.perform(ch.id, "send", "stale simulation")
        payload["route_revision"] = agent.get_panel()["boxes"][0]["route_revision"]
        self.assertEqual(payload["route_revision"], self.route.generation)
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

    def test_send_requires_current_route_revision(self):
        self.route.allow_send = True
        agent, ch, payload = self.prepare_send()
        incoming = ch.cc_latest_id
        self.route.enabled = False
        self.route.write({"enabled": True, "allow_send": True})
        self.assertNotEqual(payload["route_revision"], self.route.generation)
        with patch.object(type(incoming), "_after_commit") as schedule:
            with self.assertRaises(UserError):
                agent.perform(ch.id, "send", payload)
            payload.pop("route_revision")
            with self.assertRaises(UserError):
                agent.perform(ch.id, "send", payload)
            schedule.assert_not_called()
            self.assertEqual(ch.cc_latest_id, incoming)
            payload["route_revision"] = self.route.generation
            agent.perform(ch.id, "send", payload)
            schedule.assert_called_once()
            self.assertEqual(ch.cc_latest_id.cc_state, "pending")
            self.route.allow_send = False
            self.route.allow_send = True
            with self.assertRaises(ValidationError):
                agent.perform(ch.id, "send", dict(payload, route_revision=self.route.generation))
            schedule.assert_called_once()

    def test_pending_author_after_transfer(self):
        self.route.allow_send = True
        agent, ch, payload = self.prepare_send()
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
        self.route.allow_send = True
        agent, ch, payload = self.prepare_send()
        other = self.process(self.event("other", "990000000003@c.us", "000124@lid"))
        with self.assertRaises(AccessError):
            agent.perform(ch.id, "send", dict(payload, reply_to=other.id))
        self.process(self.update("native"))
        with self.assertRaises(AccessError):
            agent.perform(ch.id, "send", payload)

    def test_native_id_reservation_and_early_echo(self):
        self.route.allow_send = True
        agent, ch, payload = self.prepare_send()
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
        from odoo.addons.contact_center_whatsapp.waha.transport import Unconfirmed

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
        self.route.allow_send = True
        agent, ch, payload = self.prepare_send()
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

    def _mutation(self, ref, peer, alt=None, text=None):
        event = self.update(ref, text)
        data = event["payload"] if text else event["payload"]["after"]
        data["from"] = peer
        data["_data"]["Info"].update(Chat=peer, Sender=peer, SenderAlt=alt)
        return event

    def _intent(self, ch, key="b"):
        agent = self.box.with_user(self.agent)
        agent.perform(ch.id, "join")
        agent.perform(ch.id, "send", {
            "key": key * 32, "text": "Test", "route_revision": self.route.generation,
        })
        return ch.cc_latest_id

    def test_late_address_reconciles_other_ids(self):
        lid = "000123@lid"
        deleted = self.process(self.event("A", alt=None))
        edited = self.process(self.event("B", alt=None))
        outgoing = self.process(self.event("C", alt=None, out=True))
        self.process(self._mutation("A", lid))
        self.process(self._mutation("B", lid, text="replacement"))
        self.process(self.ack("C", peer=lid))
        self.process(self._mutation("D", lid))
        self.process(self.ack("C", peer="00991@lid"))
        self.process(self.event("E"))
        self.assertTrue(deleted.cc_revoked)
        self.assertIn("replacement", edited.body)
        self.assertEqual(outgoing.cc_state, "read")
        self.assertFalse(self.process(self.event("D", alt=None)))
        pending = self.env["cc.waha.delta"].sudo().search([("connection_id", "=", self.route.id)])
        self.assertCountEqual(pending.mapped("ref"), ["D", "C"])
        self.assertFalse(pending.filtered("revoked").replacement)

    def test_updates_can_prove_pairs(self):
        for i, text in enumerate(("fixed", None)):
            lid, phone = f"10{i}@lid", f"900{i}@c.us"
            first = self.process(self.event("A", lid, None))
            ch = first.cc_channel_id
            self.process(self._mutation("A", lid, phone, text))
            self.assertEqual(len(self.route._addresses(ch)), 2)
            self.assertEqual(self.process(self.event("B", phone, None)).cc_channel_id, ch)
            self.assertEqual(first.cc_episode_id, ch.cc_episode_id)
        self.process(self._mutation("late", "333@lid", "3333@c.us", "fixed"))
        ch = self.process(self.event("unrelated", "3333@c.us", None)).cc_channel_id
        self.assertEqual(len(self.route._addresses(ch)), 2)

    def _conflict(self, event):
        from odoo.addons.contact_center.inbox import AddressConflict

        # Match the controller: catch inside the savepoint. Odoo's
        # assertRaises rolls it back and would erase the review.
        with self.env.cr.savepoint():
            try:
                self.process(event)
            except AddressConflict:
                return
            self.fail("Disputed addresses accepted")

    def test_conflict_holds_old_and_new_intents(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        for _i in range(2):
            self._conflict(self.event("bad", alt="00123@lid"))
        agent = self.box.with_user(self.agent)
        self.assertTrue(agent.get_panel()["conversations"][0]["blocked"])
        self.assertFalse(self._reserve(msg))
        with self.assertRaises(UserError):
            self._intent(ch, "c")
        agent.perform(ch.id, "note", "Internal only")
        other = self.process(self.event("x", "999@c.us", "888@lid")).cc_channel_id
        self.assertTrue(self._reserve(self._intent(other, "e"), "separate"))
        review = self.env["cc.address.review"].sudo().search([("box_id", "=", self.box.id)])
        self.assertEqual(len(review), 1)
        with self.assertRaises(AccessError):
            review.with_user(self.agent).action_keep_separate()
        self.assertFalse(review.with_user(self.tech).search([("id", "=", review.id)]))
        self.agent.sudo().write(
            {"groups_id": [(4, self.env.ref("contact_center.group_manager").id)]}
        )
        review.with_user(self.agent).action_keep_separate()
        self.assertEqual(review.reviewer_id, self.agent)
        self.assertEqual(msg.cc_state, "pending")
        self.assertFalse(msg.cc_external_id)
        self.assertTrue(self._reserve(msg))

    def test_review_does_not_lose_known_receipts_or_claim_new_aliases(self):
        msg = self.process(self.event("X_1", out=True))
        self._conflict(self.event("bad", alt="00123@lid"))
        prefix = self.route._addresses(msg.cc_channel_id)[0].rsplit(":", 2)[0]
        self.env["cc.address.review"].sudo()._block(self.box, {prefix + ":lid:00123"})
        self._conflict(self.event("alone", peer="00123@lid", alt=None))
        self._conflict(self.event("pair", peer="999999000003@c.us", alt="00123@lid"))
        self.assertEqual(self.box.with_user(self.agent).get_panel()["conversations"][0]["id"], msg.cc_channel_id.id)
        self.assertEqual(self.process(self.ack()), msg)
        self.assertEqual(msg.cc_state, "read")
        self.assertEqual(self.process(self.event("valid", alt=None)).cc_channel_id, msg.cc_channel_id)
        self.assertEqual(len(self.route._addresses(msg.cc_channel_id)), 2)
        self.assertEqual(self.env["cc.alias"].sudo().search_count([("box_id", "=", self.box.id)]), 2)

    def test_existing_channels_not_merged(self):
        self.route.allow_send = True
        left = self.process(self.event(alt=None)).cc_channel_id
        right = self.process(self.event(peer="000123@lid", alt=None)).cc_channel_id
        self._conflict(self.event("bad"))
        self.assertNotEqual(left, right)
        for ch in (left, right):
            with self.assertRaises(UserError):
                self._intent(ch)

    def test_unknown_echo_waits_for_proof(self):
        self.route.allow_send = True
        ch = self.process(self.event(alt=None)).cc_channel_id
        msg = self._intent(ch)
        self.assertTrue(self._reserve(msg))
        for _i in range(2):
            self.assertFalse(self.process(self.event("R", "000123@lid", None, True)))
        self.assertEqual(msg.cc_state, "uncertain")
        self.assertEqual(len(self.box.with_user(self.agent).get_panel()["conversations"]), 1)
        self.process(self.event("link"))
        self.assertEqual(msg.cc_state, "accepted")
        self.assertEqual(msg.author_id, self.agent.partner_id)
        self.assertEqual(
            self.env["mail.message"].sudo().search([("cc_external_id", "=", "R")]), msg
        )
        other = self.process(self.event("R", "999@c.us", None, True))
        self.assertNotEqual(other, msg)
        self.assertFalse(other.cc_sender_id)

    def test_destination_pinned_at_intent(self):
        self.route.allow_send = True
        ch = self.process(self.event(peer="000123@lid", alt=None)).cc_channel_id
        msg = self._intent(ch)
        self.process(self.event("pair"))
        packet, peers = self._reserve(msg)
        self.assertEqual(packet["chatId"], "000123@lid")
        self.assertIn("pn:990000000002", peers)
        with self.assertRaises(UserError):
            self.box.with_user(self.agent).perform(
                ch.id, "send", {"text": "Test", "key": "c" * 32, "destination": "pn:999",
                                "route_revision": self.route.generation}
            )

    def test_failure_recalculates_demand(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        first = self._intent(ch)
        self._reserve(first, "X_1")
        first._cc_progress("accepted")
        self.assertFalse(ch.cc_due)
        self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)
        self.process(self.ack(ack=-1))
        self.assertEqual(first.cc_state, "failed")
        self.assertTrue(ch.cc_due)
        self.assertFalse(ch.cc_episode_id.last_agent_id)
        second = self._intent(ch, "e")
        second._cc_progress("delivered")
        second._cc_progress("failed")
        self.assertEqual(second.cc_state, "delivered")
        self.assertFalse(ch.cc_due)
        self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)

    def test_check_after_delivery_only_refreshes_the_panel(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        self._reserve(msg, "X_1")
        panel = self.box.with_user(self.agent)
        self.assertTrue(self._row(msg)["can_check"])
        other = new_test_user(self.env, login="cc_stale_other", groups="contact_center.group_agent")
        self.box.write({"user_ids": [(4, other.id)]})
        for ack in (2, 3, 4):
            self.process(self.ack(ack=ack))
            self.assertFalse(self._row(msg)["can_check"])
            self.assertFalse(msg._allowed(True))
            with patch.object(type(msg), "_after_commit") as callback:
                panel.perform(ch.id, "check", msg.id)
                callback.assert_not_called()
            with self.assertRaises(AccessError):
                self.box.with_user(other).perform(ch.id, "check", msg.id)
            with self.assertRaises(AccessError):
                panel.perform(ch.id, "resume", msg.id)

    def test_late_incoming_name_replaces_only_provisional_label(self):
        sent = self.process(self.event("out", peer="000123@lid", alt=None, out=True))
        ch = sent.cc_channel_id
        self.assertEqual(ch.name, "WhatsApp 0123")
        visitor = ch.cc_guest_id
        event = self.event("response")
        event["payload"]["_data"]["Info"]["PushName"] = "Customer"
        with patch("requests.request", side_effect=AssertionError("unexpected HTTP")):
            msg = self.process(event)
            self.assertEqual(ch.name, "Customer")
            self.assertEqual(msg.author_guest_id, visitor)
            self.assertEqual(visitor.name, "Customer")
            self.assertFalse(ch.cc_partner_id)
            self.assertEqual(self.process(event), msg)
            self.process(self.event("later"))
            self.assertEqual(ch.name, "Customer")

    def test_phone_label_not_replaced_by_another_fallback_or_outgoing_name(self):
        ch = self.box._new_channel("+990000000002", {"whatsapp:pn:990000000001:pn:990000000002"})
        incoming = self.event()
        incoming["payload"]["_data"]["Info"]["PushName"] = ""
        self.process(incoming)
        self.process(self.event("echo", out=True))
        self.assertEqual(ch.name, "+990000000002")
        self.process(self.event("new"))
        self.assertEqual(ch.name, "Name")

    def test_check_closed_no_resume(self):
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        self._reserve(msg, "X_1")
        agent = self.box.with_user(self.agent)
        agent.perform(ch.id, "resolve")
        self.assertTrue(
            next(m["can_check"] for m in agent.get_messages(ch.id) if m["id"] == msg.id)
        )
        with patch.object(type(msg), "_after_commit") as schedule:
            agent.perform(ch.id, "check", msg.id)
            schedule.assert_called_once_with(check=True)
        self.assertFalse(ch.cc_episode_id)
        self.assertFalse(msg._allowed(False))
        self.assertTrue(msg._allowed(True))
        self.box._receive("whatsapp:pn:990000000001:pn:990000000002", "", "More", "new")
        self.process(self.ack())
        self.assertTrue(ch.cc_due)
        self.assertFalse(ch.cc_episode_id.last_agent_id)
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            agent.perform(ch.id, "check", msg.id)

    def test_quote_late_and_direction(self):
        reply = self.event("quote")
        reply["payload"]["replyTo"] = {"id": "A", "participant": self.owner, "body": "not trusted"}
        cited = self.process(reply)
        self.assertFalse(cited.cc_quote_id)
        wrong = self.process(self.event("A"))
        self.assertFalse(cited.cc_quote_id)
        data = self.box.with_user(self.agent).get_messages(cited.cc_channel_id.id)
        row = next(row for row in data if row["id"] == cited.id)
        self.assertEqual(row["quote"], "Referência indisponível")
        right = self.process(self.event("A", out=True))
        self.assertEqual(cited.cc_quote_id, right)
        peer = self.event("peer-quote")
        peer["payload"]["replyTo"] = {"id": "A", "participant": "000123@lid"}
        self.assertEqual(self.process(peer).cc_quote_id, wrong)
        with self.assertRaises(AccessError):
            cited.with_user(self.agent).read(["cc_quote_ref"])

    def test_quote_ambiguity_and_late_alias(self):
        target = self.process(self.event("A", alt=None))
        reply = self.event("quote", alt=None)
        reply["payload"]["replyTo"] = {"id": "A", "participant": "000123@lid"}
        cited = self.process(reply)
        self.assertFalse(cited.cc_quote_id)
        unknown = self.event("other-quote", alt=None)
        unknown["payload"]["replyTo"] = {"id": "A"}
        bare = self.process(unknown)
        self.assertEqual(bare.cc_quote_id, target)
        self.process(self.event("link"))
        self.assertEqual(cited.cc_quote_id, target)
        self.process(self.event("A", out=True))
        self.assertFalse(bare.cc_quote_id)
        self.assertEqual(cited.cc_quote_id, target)

    def test_quote_never_learns_a_foreign_identity(self):
        self.process(self.event("A"))
        for i, who in enumerate(["990000000003@c.us", "123@g.us", "status@broadcast"]):
            event = self.event("ref%d" % i)
            event["payload"]["replyTo"] = {"id": "A", "participant": who}
            msg = self.process(event)
            self.assertFalse(msg.cc_quote_id)
        self.assertEqual(len(self.route._addresses(msg.cc_channel_id)), 2)
        status = self.event("status-quote")
        status["payload"]["replyTo"] = {"id": "A", "participant": "990000000002@c.us"}
        status["payload"]["_data"]["Message"] = {
            "extendedTextMessage": {"contextInfo": {"remoteJID": "status@broadcast"}}
        }
        self.assertFalse(self.process(status).cc_quote_id)

    def test_edit_tie_is_not_an_order(self):
        msg = self.process(self.event("A"))
        for action, body in [("z", "first edit"), ("a", "second edit"), ("zzz", "third")]:
            edit = self.update("A", body)
            edit["payload"]["_data"]["Info"]["ID"] = action
            self.process(edit)
            self.assertIn("first edit", msg.body)
        self.process(self.update("A"))
        self.process(self.update("A", "never restore"))
        self.assertTrue(msg.cc_revoked)
        self.assertNotIn("first edit", msg.body)

    def test_observer_cannot_be_second_sender(self):
        from odoo.tools import mute_logger
        from psycopg2 import IntegrityError

        second = self.env["cc.inbox"].sudo().create({"name": "Observer"})
        mirror = self.route.copy(
            {
                "session": "mirror",
                "owner": "990000000001:4@s.whatsapp.net",
                "box_id": second.id,
                "enabled": True,
            }
        )
        self.route.allow_send = True
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            mirror.allow_send = True
            self.env.flush_all()
        self.assertTrue(mirror.enabled)
        self.assertFalse(mirror.allow_send)
        self.route.allow_send = False
        mirror.allow_send = True
        self.assertTrue(mirror.connection_id.outbound)
        self.assertEqual(mirror.connection_id.account, "pn:990000000001")

    def test_shared_sender_map_rechecked_before_reservation(self):
        account = "whatsapp:pn:990000000001"

        def mapping(name):
            return patch.dict(
                os.environ,
                {"CC_SENDERS": json.dumps({account: f"{name}:waha:{self.route.connection_id.id}"})},
            )

        with mapping("another_database"), self.assertRaises(ValidationError):
            self.route.allow_send = True
        with mapping(self.env.cr.dbname):
            self.route.allow_send = True
            ch = self.process(self.event()).cc_channel_id
            msg = self._intent(ch)
        with mapping("another_database"):
            self.assertFalse(self._reserve(msg))
            self.assertEqual(self.box._delivery_modes()[self.box.id], "observe")
        with patch.dict(os.environ, {"CC_SENDERS": "{invalid"}):
            self.assertFalse(self._reserve(msg))

    def test_unseen_alternate_must_not_apply_foreign_revocation(self):
        self.route.allow_send = True
        # The LID isn't bound to a channel yet, but a prior deletion proves
        # it was used with a different phone. Do not consume that tombstone.
        self.process(self._mutation("A", "000123@lid", "990000000003@c.us"))
        msg = self.process(self.event("A", alt=None))
        self._conflict(self.event("link"))
        self.assertFalse(msg.cc_revoked)
        self.assertEqual(len(self.route._addresses(msg.cc_channel_id)), 1)
        self.assertTrue(self.box.with_user(self.agent).get_panel()["conversations"][0]["blocked"])
        self.assertFalse(self.process(self.event("A", "990000000003@c.us", "000123@lid")))

    def test_inbox_notice_tracks_config_without_http(self):
        tech_box = self.box.with_user(self.tech)
        agent_box = self.box.with_user(self.agent)
        with patch("requests.request", side_effect=AssertionError("unexpected HTTP")):
            self.assertIn("WAHA · fixture", tech_box.delivery_notice)
            self.assertIn("Recepção habilitada. Envio bloqueado", tech_box.delivery_notice)
            self.assertNotIn("Sem conector", tech_box.delivery_notice)
            self.assertNotIn("fixture", agent_box.delivery_notice)
            with self.assertRaises(AccessError):
                agent_box.read(["waha_connection_ids"])
            self.route.allow_send = True
            self.assertIn("envio real habilitados", tech_box.delivery_notice)
            self.assertEqual(agent_box._delivery_modes()[self.box.id], "live")
            self.route.enabled = False
            self.assertIn("Conexão desativada", tech_box.delivery_notice)
            self.route.session = "changed"
            self.assertIn("WAHA · changed", tech_box.delivery_notice)
            self.box.active = False
            self.assertIn("Caixa arquivada", tech_box.delivery_notice)

    def test_inbox_notice_obeys_sender_map(self):
        self.route.allow_send = True
        with patch.dict(os.environ, {"CC_SENDERS": "{}"}):
            self.assertIn("Envio bloqueado", self.box.with_user(self.tech).delivery_notice)

    def _open_phone(self, number="+99 (000) 000-0002", box=None, user=None):
        return self.box.with_user(user or self.agent).start_conversation(
            (box or self.box).id, number
        )

    def _lookup(self, reply=None):
        from odoo.addons.contact_center_whatsapp.waha.transport import Client

        self.route.allow_send = True
        env = patch.dict(
            os.environ, {self.route.api_ref: "fixture", self.route.origin_ref: self.server.url}
        )
        env.start()
        self.addCleanup(env.stop)
        self.queries = []

        def serve(path, body=None):
            self.assertIsNone(body)
            self.queries.append(path)
            if path == "/api/sessions/fixture":
                return {
                    "name": "fixture",
                    "status": "WORKING",
                    "me": {"id": self.owner, "lid": "99999@lid"},
                }
            if path == "/api/fixture/lids/pn/990000000002":
                return {"pn": "990000000002@c.us", "lid": "000123@lid"}
            self.assertEqual(path, "/api/contacts/check-exists?phone=990000000002&session=fixture")
            return reply or {
                "numberExists": True,
                "chatId": "000123@lid",
                "pn": "990000000002@c.us",
            }

        ctx = patch.object(Client, "request", side_effect=serve)
        ctx.start()
        self.addCleanup(ctx.stop)

    def test_start_opens_but_never_sends(self):
        self._lookup()
        agent = self.box.with_user(self.agent)
        self.assertTrue(agent.get_panel()["boxes"][0]["can_start"])
        with patch.object(type(self.env["mail.message"]), "_after_commit") as send:
            result = self._open_phone()
            self.assertEqual(len(self.queries), 2)
            self.assertEqual(agent.get_messages(result["id"]), [])
            self.assertEqual(self._open_phone(), result)
            (row,) = agent.get_panel(result["id"])["conversations"]
            self.assertFalse(row["due"] or row["resolved"] or row["archived"])
            self.assertEqual(row["member_ids"], [self.agent.id])
            self.assertEqual(row["destination"], "pn:990000000002")
            send.assert_not_called()
            agent.perform(
                result["id"],
                "send",
                {"text": "User confirmed", "key": "d" * 32, "destination": row["destination"],
                 "route_revision": self.route.generation},
            )
            send.assert_called_once()
        self.assertEqual(len(agent.get_messages(result["id"])), 1)

    def test_start_joins_existing_lid_and_preserves_history(self):
        msg = self.process(self.event(peer="000123@lid", alt=None))
        ch = msg.cc_channel_id
        agent = self.box.with_user(self.agent)
        agent.perform(ch.id, "join")
        agent.perform(ch.id, "archive")
        agent.perform(ch.id, "resolve")
        self._lookup({"numberExists": True, "chatId": "990000000002@c.us"})
        self.assertEqual(self._open_phone()["id"], ch.id)
        self.assertNotEqual(msg.cc_episode_id, ch.cc_episode_id)
        self.assertEqual(len(self.route._addresses(ch)), 2)
        (row,) = agent.get_panel()["conversations"]
        self.assertFalse(row["archived"])
        self.assertEqual(row["destination"], "lid:000123")
        self.assertEqual(agent.get_messages(ch.id)[0]["id"], msg.id)

    def test_start_scopes_and_syntax_before_network(self):
        with self.assertRaises(AccessError):
            self._open_phone()
        self._lookup()
        foreign = self.env["cc.inbox"].sudo().create({"name": "Foreign"})
        with self.assertRaises(AccessError):
            self._open_phone(box=foreign)
        with self.assertRaises(AccessError):
            self._open_phone(user=self.tech)
        for bad in ("", None, "+0 12345678", "111@g.us", "111@lid", "123", "1?session=other"):
            with self.assertRaises(ValidationError):
                self._open_phone(bad)
        self.assertEqual(self.queries, [])

    def test_start_rejects_unconfirmed_and_own_address(self):
        response = {"numberExists": False}
        self._lookup(response)
        for change in (
            {"numberExists": False},
            {"numberExists": True, "chatId": "99999@lid", "pn": "990000000002@c.us"},
            {"numberExists": True, "chatId": "990000000003@c.us", "pn": "990000000003@c.us"},
            {"numberExists": True, "chatId": "000123@lid", "pn": None},
        ):
            response.update(change)
            with self.assertRaises(UserError):
                self._open_phone()
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])

    def test_start_conflict_creates_review_not_another_conversation(self):
        self.process(self.event(alt="100@lid"))
        self._lookup()
        self.assertEqual(self._open_phone(), {"blocked": True})
        rows = self.box.with_user(self.agent).get_panel()["conversations"]
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["blocked"])

    def _device_event(self, ref, source="app", stamp=None):
        event = self.event(ref, out=True)
        dt = stamp or fields.Datetime.now()
        seconds = int(dt.replace(tzinfo=timezone.utc).timestamp())
        event["timestamp"] = seconds * 1000
        payload = event["payload"]
        payload.update(timestamp=seconds, source=source, ack=2)
        payload["_data"]["Info"].update(Sender="99999:7@lid", SenderAlt="")
        return event

    def _row(self, msg):
        data = self.box.with_user(self.agent).get_messages(msg.cc_channel_id.id)
        return next(row for row in data if row["id"] == msg.id)

    def test_external_device_without_operator_is_not_dropped(self):
        incoming = self.process(self.event("question"))
        msg = self.process(self._device_event("unassigned"))
        self.assertFalse(msg.author_id or msg.author_guest_id or msg.cc_sender_id)
        self.assertEqual(self._row(msg)["author"], "")
        self.assertEqual(self._row(msg)["external_source"], "external_device")
        self.assertEqual(msg.cc_channel_id, incoming.cc_channel_id)
        self.assertFalse(msg.cc_channel_id.cc_due)
        self.assertTrue(msg.cc_channel_id.cc_episode_id)
        self.route.technical_author_id = self.agent
        self.assertEqual(self.process(self._device_event("unassigned")), msg)
        self.assertFalse(msg.author_id)

    def test_device_author_is_not_a_panel_send(self):
        self.route.with_user(self.tech).technical_author_id = self.agent
        incoming = self.process(self.event("question"))
        with (
            patch("requests.request", side_effect=AssertionError("no network")),
            patch.object(type(incoming), "_after_commit") as dispatch,
        ):
            msg = self.process(self._device_event("assigned"))
            dispatch.assert_not_called()
        self.assertEqual(msg.author_id, self.agent.partner_id)
        self.assertEqual(self._row(msg)["author"], self.agent.name)
        self.assertFalse(msg.cc_sender_id or msg.cc_send_key)
        self.assertEqual(msg.cc_connection_id, self.route.connection_id)
        self.assertFalse(self._row(msg)["can_check"] or self._row(msg)["can_resume"])
        self.assertFalse(msg.cc_channel_id.channel_member_ids)
        self.assertFalse(msg.cc_channel_id.cc_due)
        self.assertEqual(msg.cc_episode_id, incoming.cc_episode_id)
        self.assertFalse(msg.cc_episode_id.last_agent_id)
        self.assertEqual(incoming.author_guest_id, msg.cc_channel_id.cc_guest_id)
        self.assertFalse(incoming.author_id)
        self.route.technical_author_id = False
        self.assertEqual(self.process(self._device_event("assigned")), msg)
        self.assertEqual(msg.author_id, self.agent.partner_id)
        self.assertFalse(self.process(self._device_event("next")).author_id)

    def test_device_author_must_be_eligible(self):
        outside = new_test_user(self.env, login="cc_unrelated", groups="contact_center.group_agent")
        self.assertEqual(self.route.eligible_author_ids, self.agent)
        for user in (outside, self.tech):
            with self.assertRaises(ValidationError):
                self.route.with_user(self.tech).technical_author_id = user
        with self.assertRaises(AccessError):
            self.route.with_user(self.agent).write({"technical_author_id": self.agent.id})
        self.route.technical_author_id = self.agent
        # Like the webhook transaction, observe the persisted cutoff, not
        # a deferred recompute that could cross a second after the fixture.
        self.route.flush_recordset(["technical_author_since"])
        original = self.process(self._device_event("before"))
        self.box.write({"user_ids": [(3, self.agent.id), (4, outside.id)]})
        self.assertFalse(self.process(self._device_event("removed")).author_id)
        with self.assertRaises(AccessError):
            original.with_user(self.agent).read(["body"])
        self.assertEqual(original.author_id, self.agent.partner_id)
        self.route.technical_author_id = outside
        outside.sudo().active = False
        self.assertFalse(self.process(self._device_event("inactive")).author_id)

    def test_technical_author_never_overrides_sender_or_metrics(self):
        other = new_test_user(
            self.env, login="cc_other_writer", groups="contact_center.group_agent"
        )
        self.box.write({"user_ids": [(4, other.id)]})
        self.route.technical_author_id = other
        self.route.allow_send = True
        ch = self.process(self.event()).cc_channel_id
        msg = self._intent(ch)
        self._reserve(msg, "echo")
        self.assertEqual(self.process(self._device_event("echo")), msg)
        self.assertEqual(msg.author_id, self.agent.partner_id)
        self.assertEqual(msg.cc_sender_id, self.agent)
        self.assertFalse(msg.cc_external_source)
        self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)
        device = self.process(self._device_event("another"))
        self.assertEqual(device.author_id, other.partner_id)
        self.assertEqual(ch.cc_episode_id.last_agent_id, self.agent)
        self.assertNotIn(other.partner_id, ch.channel_member_ids.partner_id)

    def test_no_technical_author_without_device_evidence(self):
        self.route.technical_author_id = self.agent
        for ref, source in [("api", "api"), ("unknown", None), ("wrong", "app")]:
            event = self._device_event(ref, source)
            if ref == "wrong":
                event["payload"]["_data"]["Info"]["Sender"] = "990000000003@c.us"
            msg = self.process(event)
            self.assertFalse(msg.author_id)
            self.assertEqual(
                msg.cc_external_source, "external_api" if source == "api" else "unknown"
            )
        self.assertFalse(self.process(self.event("in")).author_id)

    def test_technical_author_cutoff_and_recovery(self):
        self.route.technical_author_id = self.agent
        since = self.route.technical_author_since
        for ref, stamp in [("past", since - timedelta(days=2)), ("current", since)]:
            event = self._device_event(ref, stamp=stamp)
            event["payload"]["_data"].update(IsReal=True, Message={"conversation": "Hello"})
            event["payload"]["id"] = "true_990000000002@c.us_" + ref
            values = history_text(event["payload"], event["me"], self.route.owner)
            msg = self.route._apply_event(values, origin="recovery")
            self.assertEqual(
                msg.author_id.id, self.agent.partner_id.id if ref == "current" else False
            )
            self.assertEqual(msg.cc_external_source, "external_device")

    def test_retention_unmatched_edits_are_separate_and_technical_only(self):
        self.process(self.update("absent", "Never show this body"))
        self.assertFalse(self.box.with_user(self.agent)._retention_exceptions())
        self.agent.sudo().write(
            {
                "groups_id": [
                    (4, self.env.ref(group).id)
                    for group in (
                        "base.group_system",
                        "contact_center.group_manager",
                    )
                ]
            }
        )
        notes = self.box.with_user(self.agent)._retention_exceptions()
        self.assertEqual(len(notes), 1)
        self.assertIn("1", notes[0])
        self.assertNotIn("Never show", notes[0])

    def test_repeated_settled_receipts_do_not_write_the_channel(self):
        msg = self.process(self.event("X_1", out=True))
        other = self.process(self.event("X_1", peer="999007@c.us", alt=None, out=True))
        ch = msg.cc_channel_id
        original = (ch.cc_due, ch.cc_latest_id, ch.cc_episode_id)
        with patch.object(type(ch), "_cc_lock", side_effect=AssertionError("channel write")):
            for ack in (2, 2, 3, 1, 3):
                self.assertEqual(self.process(self.ack(ack=ack)), msg)
        self.assertEqual(msg.cc_state, "read")
        self.assertEqual(other.cc_state, "accepted")
        self.assertEqual((ch.cc_due, ch.cc_latest_id, ch.cc_episode_id), original)
        self.route._update_message(msg, True, False, False, False)
        self.process(self.ack(ack=4))
        self.assertTrue(msg.cc_revoked)
        self.assertEqual(msg.cc_state, "read")

    def test_reserved_id_with_early_revocation_still_reconciles(self):
        self.route.allow_send = True
        panel, ch, payload = self.prepare_send()
        panel.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        event = self.event("operation", out=True)
        event.update(
            event="message.revoked", payload={"after": event["payload"], "revokedMessageId": "X_1"}
        )
        self.assertFalse(self.process(event))
        self._reserve(msg, "X_1")
        msg._cc_progress("accepted")
        self.process(self.ack())
        self.assertTrue(msg.cc_revoked)
        self.assertFalse(self.env["cc.waha.delta"].sudo().search([("ref", "=", "X_1")]))

    def test_settled_receipt_metadata_without_second_read(self):
        msg = self.process(self.event("X_1", out=True))
        channel_id = msg.cc_channel_id.id
        msg.cc_media_expired = True
        for ack in (2, 2):
            self.env.invalidate_all()
            receipt = self.process(self.ack(ack=ack))
            before = self.env.cr.sql_log_count
            self.assertEqual(receipt.cc_channel_id.id, channel_id)
            self.assertEqual(receipt.cc_state, "delivered")
            self.assertFalse(receipt.cc_expired)
            self.assertTrue(receipt.cc_media_expired)
            self.assertEqual(self.env.cr.sql_log_count, before)
            self.assertFalse(self.env.cache.contains(receipt, receipt._fields["body"]))

    def test_settled_receipt_narrow_hint_only_on_progress(self):
        msg = self.process(self.event("X_1", out=True))
        with patch.object(type(self.env["bus.bus"]), "_sendone") as notify:
            self.process(self.ack(ack=2))
            notify.assert_called_once_with(self.agent.partner_id, "cc.receipt", {})
            notify.reset_mock()
            self.process(self.ack(ack=2))
            self.process(self.ack(ack=1))
            notify.assert_not_called()
            self.assertEqual(msg.cc_state, "delivered")
            msg.cc_state = "uncertain"
            self.process(self.ack())
            notify.assert_called_once_with(self.agent.partner_id, "cc.refresh", {})

    def test_receipt_snapshot_visibility_and_fallback(self):
        panel = self.box.with_user(self.agent)
        msg = self.process(self.event("X_1", out=True))
        ch = msg.cc_channel_id
        other = self.process(self.event("X_1", peer="999007@c.us", alt=None, out=True))
        self.process(self.ack(ack=2))
        self.assertEqual(panel.get_receipt_states(ch.id, [msg.id]), [[msg.id, "delivered"]])
        self.assertFalse(panel.get_receipt_states(ch.id, [msg.id, other.id]))
        self.assertFalse(panel.get_receipt_states(ch.id, self.process(self.event("in")).ids))
        for ids in ([], [True], [-1], ["1"], [msg.id] * 501, "bad"):
            with self.assertRaises(ValidationError):
                panel.get_receipt_states(ch.id, ids)
        self.route._update_message(msg, True, False, False, False)
        self.assertFalse(panel.get_receipt_states(ch.id, msg.ids))
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            panel.get_receipt_states(other.cc_channel_id.id, other.ids)

    def test_receipt_lookup_scoped_to_route_and_direction(self):
        sent = self.process(self.event("X_1", out=True))
        received = self.process(self.event("X_1"))
        other = self.env["cc.inbox"].sudo().create({"name": "Other"})
        conn = self.route.copy(
            {"box_id": other.id, "session": "mirror", "owner": self.owner, "enabled": True}
        )
        with patch.dict(os.environ, {conn.secret_ref: "fixture-only"}):
            event = self.event("X_1", out=True)
            event["session"] = conn.session
            mirror = self.process(event, conn)
            self.process(self.ack())
            self.assertEqual(sent.cc_state, "read")
            self.assertEqual(received.cc_state, "received")
            self.assertEqual(mirror.cc_state, "accepted")

    def test_receipt_does_not_claim_import_or_another_chat(self):
        # The original transport is unknown. A same-ID output in another
        # chat on the current connection is not a fallback for this receipt.
        peer = "whatsapp:pn:990000000001:pn:990000000002"
        imported = self.box._receive(
            peer, "Imported", "Old", "X_1", direction="out", origin="import"
        )
        other = "990000000003@c.us"
        live = self.process(self.event("X_1", other, "000124@lid", out=True))
        for level in (3, 3, 2):
            self.assertFalse(self.process(self.ack(ack=level)))
        self.assertEqual(live.cc_state, "accepted")
        self.assertEqual(self.process(self.ack(peer=other)), live)
        self.assertEqual(live.cc_state, "read")

        # Learning the original chat's LID also exercises deferred reconciliation.
        self.process(self.event("proof"))
        self.assertFalse(imported.cc_connection_id)
        self.assertEqual(imported.cc_state, "accepted")
        pending = self.env["cc.waha.delta"].sudo().search([
            ("connection_id", "=", self.route.id), ("ref", "=", "X_1"),
        ]).ensure_one()
        self.assertEqual((pending.peer, pending.state), (peer, "read"))

    def test_late_receipt_sees_unflushed_early_delta(self):
        msg = self.process(self.event("X_1", out=True))
        pending = (
            self.env["cc.waha.delta"]
            .sudo()
            .create(
                dict(
                    connection_id=self.route.id,
                    ref="X_1",
                    direction="out",
                    peer="whatsapp:pn:990000000001:pn:990000000002",
                    revoked=True,
                )
            )
        )
        self.process(self.ack())
        self.assertTrue(msg.cc_revoked)
        self.assertFalse(pending.exists())

    def test_receipt_snapshot_only_in_the_current_company(self):
        msg = self.process(self.event("X_1", out=True))
        other = self.env["res.company"].sudo().create({"name": "Other enterprise"})
        self.agent.sudo().write({"company_ids": [(4, other.id)]})
        panel = self.box.with_user(self.agent).with_context(
            allowed_company_ids=[other.id, self.box.company_id.id]
        )
        with self.assertRaises(AccessError):
            panel.get_receipt_states(msg.cc_channel_id.id, msg.ids)

    def test_receipt_snapshot_requires_all_targets_still_settled(self):
        panel = self.box.with_user(self.agent)
        first = self.process(self.event("X_1", out=True))
        second = self.process(self.event("X_2", out=True))
        cid = first.cc_channel_id.id
        self.assertEqual(
            panel.get_receipt_states(cid, [second.id, first.id]),
            [[first.id, "accepted"], [second.id, "accepted"]],
        )
        for state in ("uncertain", "pending", "failed", "unknown"):
            second.cc_state = state
            self.assertFalse(panel.get_receipt_states(cid, [first.id, second.id]))
