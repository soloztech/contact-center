# License AGPL-3.0-or-later
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo import fields
from odoo.addons.contact_center import link_preview
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger


@tagged("post_install", "-at_install")
class TestConnector(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.agent, cls.other = [
            new_test_user(cls.env, login=login, groups="contact_center.group_agent")
            for login in ("fixture_member", "fixture_peer")
        ]
        cls.box = cls.env["cc.inbox"].sudo().create(
            {"name": "Fixture", "user_ids": [(4, cls.agent.id)]}
        )
        cls.routes = cls.env["cc.connection"].sudo()
        cls.route = cls.routes.create(dict(
            box_id=cls.box.id, provider="fixture", network="fixture", account="opaque", outbound=True,
        ))
        cls.env["cc.fixture"].sudo().create({"connection_id": cls.route.id})
        cls.peer = "fixture:!visitor"
        cls.incoming = cls.box._receive(cls.peer, "Guest", "First", "IN", connection=cls.route)
        cls.ch = cls.incoming.cc_channel_id
        cls.panel = cls.box.with_user(cls.agent)
        cls.panel.perform(cls.ch.id, "join")

    def test_routing_and_visibility(self):
        panel = self.panel.get_panel(filters={})
        self.assertEqual(len(panel["boxes"]), 1)
        self.assertEqual(panel["boxes"][0]["mode"], "live")
        self.assertCountEqual(panel["boxes"][0]["capabilities"], ["start", "text"])
        self.assertEqual(self.panel.start_conversation(self.box.id, self.peer)["id"], self.ch.id)
        row = self.panel.get_messages(self.ch.id)[0]
        self.assertFalse(row.get("quotable") or row.get("forwardable"))
        self.assertEqual(self.incoming.cc_connection_id, self.route)
        with self.assertRaises(AccessError):
            self.incoming.with_user(self.agent).read(["cc_connection_id"])

    def test_media_review_uses_original_connector_capability(self):
        admin = new_test_user(
            self.env, login="fixture_review",
            groups="base.group_system,contact_center.group_agent,contact_center.group_manager",
        )
        self.box.write({"user_ids": [(4, admin.id)]})
        adapter = self.box._live_adapter()
        msg = self.box._receive(
            self.peer, "Guest", "Photo", "MEDIA", connection=self.route,
            generation=adapter.generation, media_kind="image",
        )
        msg.cc_media_state = "unavailable"
        msg.flush_recordset()
        msg = msg.with_user(admin)
        action = self.env.ref("contact_center.action_tech_pending").with_user(admin).run()
        self.assertEqual(action["res_model"], "mail.message")
        self.assertIn(msg, msg.with_context(**action["context"]).search(action["domain"]))

        calls = []

        def recover(conn, message, ticket=None):
            calls.append((conn.id, message.id, ticket))
            return True

        with patch.object(type(adapter), "_cc_recover_media", recover, create=True):
            self.assertFalse(msg.cc_retry_capture)
            with self.assertRaises(UserError):
                msg.action_cc_retry_capture()
            self.assertFalse(calls)
            self.route.outbound = False  # Recovery belongs to the original connection, even in observation mode.
            with patch.object(type(adapter), "_cc_capabilities", return_value=["start", "text", "recover_media"]):
                msg.invalidate_recordset(["cc_retry_capture", "cc_review_hint"])
                self.assertTrue(msg.cc_retry_capture)
                msg.action_cc_retry_capture()
                adapter.generation = "replacement"
                with self.assertRaises(UserError):
                    msg.action_cc_retry_capture()
                self.assertEqual(calls, [(adapter.id, msg.id, None)])

    def test_text_and_revocation(self):
        panel = self.panel.get_panel(filters={})
        row = panel["conversations"][0]
        self.assertEqual(row["destination"], self.peer)
        value = dict(key="a" * 32, text="Local only", destination=row["destination"], reply_to=False, provider="fixture")
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "send", value)
        value["route_revision"] = panel["boxes"][0]["route_revision"]
        with self.assertRaises(AccessError):
            self.panel.perform(self.ch.id, "send", dict(value, provider="another"))
        with self.assertRaises(AccessError):
            self.panel.perform(self.ch.id, "send", dict(value, upload=dict(raw=b"bytes", name="a.pdf")))
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "send", dict(value, destination="fixture:!other"))
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "send", dict(value, reply_to=self.incoming.id))
        for _ in range(2):
            self.panel.perform(self.ch.id, "send", value)
        self.assertEqual(len(self.panel.get_messages(self.ch.id)), 2)
        sent = self.ch.cc_latest_id
        self.assertEqual((sent.cc_connection_id, sent.cc_direction), (self.route, "out"))
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.panel.perform(self.ch.id, "send", dict(value, key="b" * 32))
        self.assertEqual(self.ch.cc_latest_id, sent)

    def test_draft_keeps_original_route_on_restore(self):
        args = self.ch.id, self.ch.cc_episode_id.id
        old = self.panel.get_panel()["boxes"][0]["route_revision"]
        self.panel.save_draft(*args, 0, "Draft", False, "live", old)
        self.box._live_adapter().generation = "replacement"
        self.assertEqual(self.panel.get_draft(*args)["route_revision"], old)
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "send", dict(key="a" * 32, text="Draft", destination=self.peer,
                                                         route_revision=old))
        self.assertEqual(self.panel.get_draft(*args)["body"], "Draft")

    def test_common_preview_with_text_only_connector(self):
        url = "https://example.com/sample"
        rev = self.box._live_adapter().generation
        args = (self.ch.id, self.peer, url, "fixture", rev)
        html = b'<head><meta property="og:title" content="Example"></head>'
        with patch.object(link_preview, "_fetch", return_value=(url, html, "text/html")) as fetch:
            with self.assertRaises(UserError):
                self.panel.preview_link(*args[:-1], "obsolete")
            with self.assertRaises(AccessError):
                self.panel.preview_link(self.ch.id, "wrong", url, "fixture", rev)
            with self.assertRaises(AccessError):
                self.panel.preview_link(self.ch.id, self.peer, url, "other", rev)
            with self.assertRaises(AccessError):
                self.box.with_user(self.other).preview_link(*args)
            self.panel.perform(self.ch.id, "leave")
            with self.assertRaises(AccessError):
                self.panel.preview_link(*args)
            fetch.assert_not_called()
            self.panel.perform(self.ch.id, "join")
            self.ch.cc_latest_id = False
            card = self.panel.preview_link(*args)
            self.assertEqual(card["title"], "Example")
            self.assertFalse(self.ch.cc_latest_id)
            text = "Veja " + url
            values = dict(key="d"*32, text=text, destination=self.peer, provider="fixture",
                          link_url=url, link_card=card, route_revision=rev)
            for attempt in range(2):
                self.panel.perform(self.ch.id, "send", values)
            self.assertEqual(len(self.panel.get_messages(self.ch.id)), 2)
            self.assertEqual(self.ch.cc_latest_id._cc_text(), text)
            self.route.outbound = False
            with self.assertRaises(AccessError):
                self.panel.preview_link(*args)
            fetch.assert_called_once()

    def test_disabled_route_never_simulates(self):
        self.route.outbound = False
        self.assertEqual(self.panel.get_panel(filters={})["boxes"][0]["mode"], "observe")
        with self.assertRaises(UserError):
            self.panel.perform(self.ch.id, "send", {"key": "c" * 32, "text": "Denied"})
        self.assertEqual(self.ch.cc_latest_id, self.incoming)

    def test_shared_sender_map_fails_closed(self):
        with patch.dict("os.environ", CC_SENDERS="{}"):
            self.assertFalse(self.panel._live_adapter())
        target = f"{self.env.cr.dbname}:fixture:{self.route.id}"
        with patch.dict("os.environ", CC_SENDERS='{"fixture:opaque":"' + target + '"}'):
            self.assertEqual(self.panel._live_adapter().connection_id, self.route)

    def test_adding_agent_preserves_pending(self):
        pending = self.ch._cc_add("Queued", "out", self.agent.partner_id.id)
        pending.write({"cc_state": "pending", "cc_connection_id": self.route.id})
        self.box.write({"user_ids": [(4, self.other.id)]})
        self.assertEqual(pending.cc_state, "pending")

    def test_one_sender_per_box_and_account(self):
        second = self.env["cc.inbox"].sudo().create({"name": "Secondary"})
        for box, account in [(self.box, "another"), (second, self.route.account)]:
            with self.subTest(box=box.id), mute_logger("odoo.sql_db"), self.assertRaises(
                IntegrityError
            ), self.env.cr.savepoint():
                self.routes.create(dict(
                    box_id=box.id, provider="another", network="fixture", account=account, outbound=True,
                ))
                self.env.flush_all()

    def _waha(self):
        if "cc.waha.connection" not in self.env:
            self.skipTest("Requires the optional WAHA connector.")
        box = self.env["cc.inbox"].sudo().create({"name": "WA", "user_ids": [(4, self.agent.id)]})
        server = self.env["cc.server"].sudo().create(
            {"provider": "waha", "name": "WA", "url": "https://example.invalid"}
        )
        return self.env["cc.waha.connection"].sudo().create(dict(
            box_id=box.id, server_id=server.id, session="trial", owner="990000000001@c.us",
            enabled=True, allow_send=True,
        ))

    def test_mixed_panel_and_separate_focus(self):
        wa = self._waha()
        wa.box_id._receive("whatsapp:pn:990000000001:pn:990000000002", "WA", "First", "IN",
                           connection=wa.connection_id)
        data = self.panel.get_panel(filters={})
        rows = {row["box_id"]: row for row in data["conversations"]}
        self.assertEqual(rows[wa.box_id.id]["destination"], "pn:990000000002")
        self.assertEqual(rows[self.box.id]["destination"], self.peer)
        queue = self.panel.get_panel(self.ch.id, filters={"view": "queue"})
        self.assertEqual(queue["focus"]["destination"], self.peer)

    def test_waha_ack_does_not_claim_other_transport(self):
        wa = self._waha()
        peer = "whatsapp:pn:990000000001:pn:990000000002"
        original = wa.box_id._receive(peer, "Guest", "Old", "OLD", direction="out", connection=wa.connection_id)
        wa.write({"allow_send": False})
        route = self.routes.create(dict(
            box_id=wa.box_id.id, provider="fixture", network=wa.connection_id.network,
            account=wa.connection_id.account, outbound=True,
        ))
        self.env["cc.fixture"].sudo().create({"connection_id": route.id})
        latest = wa.box_id._receive(peer, "Guest", "New", "NEW", direction="out", connection=route)
        self.assertEqual(original.cc_channel_id, latest.cc_channel_id)
        for ref in ("OLD", "NEW", "OLD"):
            wa._apply_event(dict(action="message.ack", remote=peer, direction="out", native_id=ref,
                                 state="delivered", occurred_at=fields.Datetime.now()))
        self.assertEqual(original.cc_state, "delivered")
        self.assertEqual(original.cc_connection_id, wa.connection_id)
        self.assertEqual(latest.cc_state, "accepted")
        self.assertEqual(latest.cc_connection_id, route)
