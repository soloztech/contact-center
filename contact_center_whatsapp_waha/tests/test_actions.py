# License AGPL-3.0-or-later
import os
import time
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, ValidationError

from odoo.tools import html2plaintext

from odoo.addons.contact_center_whatsapp.waha.transport import Unconfirmed
from .test_reactions import reaction
from .test_waha import WahaCase


class TestActions(WahaCase):
    def setUp(self):
        super().setUp()
        self.route.allow_send = True
        self.panel, self.ch, payload = self.prepare_send()
        self.incoming = self.ch.cc_latest_id
        self.flag = "CC_WAHA_ACTIONS_" + self.route.route_id.upper()
        ctx = patch.dict(
            os.environ,
            {self.flag: "1", self.route.api_ref: "fixture", self.route.origin_ref: self.server.url},
        )
        ctx.start()
        self.addCleanup(ctx.stop)
        self.client = self.route._client()
        self.panel.perform(self.ch.id, "send", payload)
        self.msg = self.ch.cc_latest_id
        self.msg._reserve(self.client, "ID_X", False)
        self.msg._cc_progress("sent")
        self.actions = self.env["cc.waha.action"].sudo()

    def request_action(self, kind="edit", value="novo", msg=None, key="b"):
        target = msg or self.msg
        return self.panel.message_action(
            self.ch.id, target.id, kind, value, key * 32, html2plaintext(target.body or ""),
            route_revision=self.route.generation,
        )

    def latest(self):
        return self.actions.search([("user_id", "=", self.agent.id)], order="id desc", limit=1)

    def test_retention_preserves_unconfirmed_action(self):
        self.request_action()
        item = self.latest()
        self.panel.perform(self.ch.id, "resolve")
        old = fields.Datetime.now() - timedelta(days=7)
        self.msg.date = old
        self.msg.cc_episode_id.write({"opened_at": old, "closed_at": old + timedelta(days=1)})
        self.box.write({"retention_enabled": True, "retention_direct_days": 1})
        for state in ("pending", "unknown", "accepted"):
            item.state = state
            self.box._run_retention_batch()
            self.assertFalse(self.msg.cc_expired)
        item.state = "confirmed"
        self.box._run_retention_batch()
        self.assertTrue(self.msg.cc_expired)

    def test_reserve_once_and_confirm_edit_only_on_echo(self):
        self.assertEqual(self.request_action(), "pending")
        self.assertEqual(self.request_action(), "pending")
        with self.assertRaises(ValidationError):
            self.request_action(value="outra")
        item = self.latest()
        packet = item._reserve(self.client, "novo")
        self.assertEqual(
            packet, ("edit", "990000000002@c.us", "true_990000000002@c.us_ID_X", "novo")
        )
        self.assertFalse(item._reserve(self.client, "novo"))
        self.assertEqual(self.request_action(), "unknown")
        self.assertNotEqual(self.msg._plain(), "novo")
        item.state = "accepted"
        self.assertEqual(self.panel.get_messages(self.ch.id)[-1]["action_status"], "accepted")
        event = self.event("op", out=True)
        event.update(event="message.edited", timestamp=int(time.time() * 1000))
        event["payload"].update(editedMessageId="ID_X", body="novo", timestamp=int(time.time()))
        self.process(event)
        self.assertEqual(self.msg._plain(), "novo")
        self.assertEqual(item.state, "confirmed")
        self.assertFalse(self.panel.get_messages(self.ch.id)[-1]["action_status"])

    def test_revalidate_membership_before_effect(self):
        self.request_action("delete", "")
        self.panel.perform(self.ch.id, "leave")
        self.assertFalse(self.latest()._reserve(self.client, ""))
        with self.assertRaises(AccessError):
            self.request_action("react", "👍", self.incoming, "c")
        self.assertFalse(self.panel.get_messages(self.ch.id)[-1]["can_edit"])

    def test_revalidate_destination_and_generation(self):
        self.request_action()
        item = self.latest()
        self.assertFalse(item._reserve(self.client, "unrelated"))
        with patch.dict(os.environ, {self.flag: "0"}):
            self.assertFalse(item._reserve(self.client, "novo"))
            with self.assertRaises(AccessError):
                self.request_action("delete", "", key="c")
        self.route.allow_send = False
        self.route.allow_send = True
        self.assertFalse(item._reserve(self.client, "novo"))

    def test_react_to_incoming_removal_and_echo(self):
        for key, value in [("b", "🔥"), ("c", "")]:
            self.request_action("react", value, self.incoming, key)
            item = self.latest()
            packet = item._reserve(self.client, value)
            self.assertEqual(packet[2], "false_990000000002@c.us_native")
            event = reaction(self.event(key, out=True), "native", value, same=False)
            event.update(timestamp=int(time.time() * 1000))
            event["payload"]["timestamp"] = int(time.time())
            self.process(event)
            self.assertEqual(item.state, "confirmed")
            self.assertEqual(bool(self.panel.get_messages(self.ch.id)[0]["reactions"]), bool(value))

    def test_refuse_note_foreign_and_external(self):
        external = self.process(self.event("device", out=True))
        self.panel.perform(self.ch.id, "note", "interno")
        other = self.process(self.event(peer="990000000009@c.us", alt=None))
        for msg in (external, self.incoming, other, self.ch.cc_latest_id):
            with self.assertRaises(AccessError):
                self.request_action("delete", "", msg)
        for msg in (other, self.ch.cc_latest_id):
            with self.assertRaises(AccessError):
                self.request_action("react", "👍", msg)
        with self.assertRaises(AccessError):
            self.actions.with_user(self.agent).search_read([])

    def test_deadlines_and_payload(self):
        for kind, value in [("edit", " "), ("delete", "x"), ("react", "not emoji"), ("x", "")]:
            with self.assertRaises(ValidationError):
                self.request_action(kind, value)
        self.msg.date = fields.Datetime.now() - timedelta(minutes=15)
        with self.assertRaises(AccessError):
            self.request_action()
        self.assertTrue(self.panel.get_messages(self.ch.id)[-1]["can_delete"])
        self.msg.date = fields.Datetime.now() - timedelta(days=2)
        with self.assertRaises(AccessError):
            self.request_action("delete", "")

    def test_unconfirmed_transport_no_retry_or_redirect(self):
        with patch("requests.request") as request:
            response = request.return_value
            response.status_code = 200
            response.json.return_value = {"id": "true_990000000005@c.us_other"}
            with self.assertRaises(Unconfirmed):
                self.client.message_action(
                    "edit", "990000000002@c.us", "true_990000000002@c.us_ID_X", "novo"
                )
            request.assert_called_once()
            args, kwargs = request.call_args
            self.assertEqual(args[0], "PUT")
            self.assertIn(
                "/chats/990000000002%40c.us/messages/true_990000000002%40c.us_ID_X", args[1]
            )
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(kwargs["json"], dict(text="novo", linkPreview=False))

    def test_stale_edit_and_revoked_target_cannot_be_reserved(self):
        self.request_action()
        item = self.latest()
        self.route._update_message(self.msg, False, fields.Datetime.now(), "Outro texto", False)
        self.assertFalse(item._reserve(self.client, "novo"))
        self.request_action("react", "👍", key="c")
        self.route._update_message(self.msg, True, False, False, False)
        self.assertFalse(self.latest()._reserve(self.client, "👍"))

    def test_another_active_operator_cannot_edit_or_delete(self):
        from odoo.tests.common import new_test_user

        other = new_test_user(self.env, login="cc_colleague", groups="contact_center.group_agent")
        self.box.write({"user_ids": [(4, other.id)]})
        second = self.box.with_user(other)
        second.perform(self.ch.id, "join")
        for kind, value in [("edit", "abc"), ("delete", "")]:
            with self.assertRaises(AccessError):
                second.message_action(
                    self.ch.id, self.msg.id, kind, value, "f" * 32, route_revision=self.route.generation,
                )
        self.assertEqual(
            second.message_action(
                self.ch.id, self.msg.id, "react", "👍", "f" * 32, route_revision=self.route.generation,
            ), "pending"
        )
        self.assertFalse(self.panel.get_messages(self.ch.id)[-1]["action_status"])

    def test_stale_dialog_and_parallel_attempts(self):
        with self.assertRaises(ValidationError):
            self.panel.message_action(
                self.ch.id, self.msg.id, "delete", "", "a" * 32, "desatualizada",
                route_revision=self.route.generation,
            )
        self.assertFalse(self.latest())
        self.request_action()
        item = self.latest()
        with self.assertRaises(ValidationError):
            self.request_action("delete", "", key="c")
        self.assertTrue(item._reserve(self.client, "novo"))
        with self.assertRaises(ValidationError):
            self.request_action(key="d")
        self.assertEqual(self.latest(), item)
