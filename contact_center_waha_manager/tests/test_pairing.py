# License AGPL-3.0-or-later
import base64
import os
from unittest.mock import patch

from odoo.addons.contact_center_whatsapp.waha.gows import EVENTS
from odoo.addons.contact_center_whatsapp.waha.transport import Client, Missing, Unconfirmed
from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


@tagged("post_install", "-at_install")
class TestPairing(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(
            cls.env, login="provision", groups="contact_center_waha_manager.group_provision"
        )
        cls.tech = new_test_user(cls.env, login="setup", groups="contact_center.group_manager")
        cls.op, cls.other = [
            new_test_user(cls.env, login=name, groups="contact_center.group_agent")
            for name in ("delegate", "reader")
        ]
        cls.box = (
            cls.env["cc.inbox"]
            .sudo()
            .create({"name": "Demo", "user_ids": [(6, 0, [cls.op.id, cls.other.id])]})
        )
        cls.server = (
            cls.env["cc.server"]
            .with_user(cls.admin)
            .create({"provider": "waha", "name": "Test", "url": "https://example.invalid"})
        )
        cls.conn = (
            cls.env["cc.waha.connection"]
            .with_user(cls.admin)
            .create(
                {
                    "box_id": cls.box.id,
                    "session": "demo",
                    "owner": "990000000001@c.us",
                    "server_id": cls.server.id,
                    "pair_user_ids": [(4, cls.op.id)],
                }
            )
        )

    def setUp(self):
        super().setUp()
        ctx = patch.dict(
            os.environ,
            {
                self.conn.secret_ref: "test",
                self.conn.admin_ref: "admin",
                self.conn.control_ref: "operator",
                self.conn.origin_ref: self.server.url,
                "CC_WAHA_CALLBACK_ORIGIN": "https://inbox.invalid",
            },
        )
        ctx.start()
        self.addCleanup(ctx.stop)
        self.remote = None
        self.owner = self.conn.owner
        self.posts = []
        self.expected_events = set(EVENTS)
        self.http = patch.object(Client, "request", side_effect=self.service)
        self.http.start()
        self.addCleanup(self.http.stop)

    def service(self, path, body=None):
        if body is not None:
            self.posts.append(path)
        if path == "/api/sessions/demo":
            if not self.remote:
                raise Missing()
            return self.remote
        if path == "/api/sessions":
            self.assertFalse(body["start"])
            self.assertEqual(set(body["config"]["webhooks"][0]["events"]), self.expected_events)
            self.remote = dict(body, status="STOPPED")
            raise Unconfirmed()  # accepted before timeout
        if path == "/api/sessions/demo/start":
            self.remote["status"] = "SCAN_QR_CODE"
            return {}
        if path == "/api/sessions/demo/me":
            return {"id": self.owner}
        if path == "/api/demo/auth/qr?format=image":
            return {
                "mimetype": "image/png",
                "data": base64.b64encode(b"\x89PNG\r\n\x1a\ntest").decode(),
            }
        self.fail("Unexpected request")

    def test_timeout_reconciled_without_second_create(self):
        for _ in range(2):
            self.conn.action_provision()
        self.assertEqual(self.posts, ["/api/sessions"])
        self.assertTrue(self.conn.managed)
        self.assertFalse(self.conn.enabled or self.conn.allow_send)
        self.remote = None
        with self.assertRaises(UserError):
            self.conn.action_provision()
        self.assertEqual(len(self.posts), 1)

    def test_never_claim_unrelated_session(self):
        self.remote = {
            "name": "demo",
            "status": "WORKING",
            "config": {"metadata": {"cc.route": "other"}},
        }
        with self.assertRaises(UserError):
            self.conn.action_provision()
        self.assertFalse(self.conn.managed)
        self.assertFalse(self.posts)

    def test_delegation_and_revocation(self):
        self.conn.action_provision()
        self.conn.action_start_pairing()
        operator = self.box.with_user(self.op)
        self.assertEqual(operator.pair_options(), [{"id": self.conn.id, "name": "Demo"}])
        for user in (self.other, self.tech):
            with self.assertRaises(AccessError):
                self.box.with_user(user).pair_status(self.conn.id)
        for action in ("action_provision", "action_start_pairing", "action_verify_account"):
            with self.assertRaises(AccessError):
                getattr(self.conn.with_user(self.op), action)()
        self.assertEqual(operator.pair_status(self.conn.id), "SCAN_QR_CODE")
        self.assertTrue(operator._pair_route(self.conn.id)._pair_qr())
        self.conn.pair_user_ids = [(5, 0, 0)]
        with self.assertRaises(AccessError):
            operator.pair_status(self.conn.id)
        self.conn.pair_user_ids = [(4, self.op.id)]
        self.box.write({"user_ids": [(3, self.op.id)]})
        self.assertFalse(operator.pair_options())

    def test_activation_only_after_verification(self):
        self.conn.action_provision()
        with self.assertRaises(UserError):
            self.conn.with_user(self.tech).enabled = True
        self.remote["status"] = "WORKING"
        self.owner = "222222@c.us"
        self.conn.action_verify_account()
        self.assertEqual(self.conn.admin_status, "MISMATCH")
        self.assertFalse(self.conn.enabled)
        self.owner = self.conn.owner
        self.conn.action_verify_account()
        self.assertTrue(self.conn.enabled)
        self.assertFalse(self.conn.allow_send)
        self.assertFalse(self.box.with_user(self.op).pair_options())
        with self.assertRaises(UserError):
            self.conn.action_start_pairing()

    def test_no_activation_if_signing_removed(self):
        self.conn.action_provision()
        self.remote["config"]["webhooks"][0].pop("hmac")
        with self.assertRaises(UserError):
            self.conn.action_verify_account()
        self.assertFalse(self.conn.enabled)

    def test_webhook_change_rejected(self):
        self.conn.action_provision()
        self.remote["config"]["webhooks"].append({"url": "https://other.invalid"})
        with self.assertRaises(UserError):
            self.conn.action_start_pairing()
        self.assertEqual(len(self.posts), 1)

    def test_expired_code(self):
        self.conn.action_provision()
        self.conn.action_start_pairing()
        self.remote["status"] = "FAILED"
        with self.assertRaises(UserError):
            self.box.with_user(self.op)._pair_route(self.conn.id)._pair_qr()

    def test_incomplete_webhook_blocks_pairing_without_modifying_session(self):
        self.conn.action_provision()
        events = self.remote["config"]["webhooks"][0]["events"]
        for name in ("message.ack.group", "message.reaction"):
            events.remove(name)
            with self.assertRaises(UserError):
                self.conn.action_start_pairing()
            self.assertNotIn(name, events)
        self.assertEqual(self.posts, ["/api/sessions"])

    def test_vote_subscription_is_opt_in_and_never_rewritten(self):
        flag = "CC_WAHA_INTERACTIVE_" + self.conn.route_id.upper()
        self.expected_events.update(("poll.vote", "poll.vote.failed",
                                     "event.response", "event.response.failed"))
        with patch.dict(os.environ, {flag: "1"}):
            self.conn.action_provision()
        self.conn.action_provision()
        events = self.remote["config"]["webhooks"][0]["events"]
        self.assertEqual(set(events), self.expected_events)
        events.remove("event.response")
        with self.assertRaises(UserError):
            self.conn.action_provision()
        events.remove("event.response.failed")
        with self.assertRaises(UserError):
            self.conn.action_provision()
        events.remove("poll.vote.failed")
        with self.assertRaises(UserError):
            self.conn.action_provision()
        self.assertEqual(self.posts, ["/api/sessions"])

    def test_enabling_polls_does_not_change_existing_subscription(self):
        self.conn.action_provision()
        flag = "CC_WAHA_INTERACTIVE_" + self.conn.route_id.upper()
        with patch.dict(os.environ, {flag: "1"}):
            self.conn.action_provision()
        self.assertEqual(self.remote["config"]["webhooks"][0]["events"], list(EVENTS))
        self.assertEqual(self.posts, ["/api/sessions"])
