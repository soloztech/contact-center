# License AGPL-3.0-or-later
"""Exercise route changes through the same operations the agent sees."""
from unittest.mock import patch
from uuid import uuid4

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger


PROVIDERS = ("waha", "wuzapi", "evolution")
PEER = "pn:990000000099"


@tagged("post_install", "-at_install")
class TestWhatsAppBridge(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        http = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP"))
        network = http.start()
        cls.addClassCleanup(http.stop)
        cls.addClassCleanup(network.assert_not_called)
        cls.agent, cls.colleague = [
            new_test_user(cls.env, login=login, groups="contact_center.group_agent")
            for login in ("bridge_agent", "bridge_colleague")
        ]
        cls.panel = cls.env["cc.inbox"].with_user(cls.agent)
        cls.servers = {
            provider: cls.env["cc.server"].sudo().create(
                dict(provider=provider, name=provider, url="https://example.invalid")
            ) for provider in PROVIDERS
        }

    def _connect(self, provider, owner, box=None, live=True):
        if not box:
            box = self.env["cc.inbox"].sudo().create(dict(
                name=provider, user_ids=[(4, self.agent.id), (4, self.colleague.id)],
            ))
        config = dict(box_id=box.id, server_id=self.servers[provider].id, session=provider + owner,
                      owner=owner, enabled=True, allow_send=live)
        if provider == "waha":
            config["owner"] += "@c.us"
        else:
            config["instance_id"] = owner
        return self.env[f"cc.{provider}.connection"].sudo().create(config)

    def test_bridge_registration_and_single_sender_per_inbox(self):
        registry = self.env["cc.connection"]._provider_models()
        base = type(self.env["cc.whatsapp.base"])
        current = None
        for i, provider in enumerate(PROVIDERS):
            owner = f"99000000001{i}"
            route = self._connect(provider, owner, current and current.box_id, live=not current)
            self.assertEqual(registry[provider], route._name)
            self.assertIsInstance(route, base)
            self.assertTrue(route._cc_whatsapp)
            self.assertEqual(route.connection_id.account, "pn:" + owner)
            if current:
                # Different accounts isolate inbox exclusivity from the account constraint.
                with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
                    route.allow_send = True
                    self.env.flush_all()
                self.assertEqual(route.box_id._live_adapter(), current)
                current.allow_send = False
                route.allow_send = True
            self.assertEqual(route.box_id._live_adapter(), route)
            current = route

    def _queue(self, panel, ch, route):
        panel.perform(ch.id, "send", dict(
            text="Reply", destination=PEER, key=uuid4().hex, route_revision=route.generation,
        ))
        msg = ch.cc_latest_id
        self.assertEqual(msg.cc_state, "pending")
        return msg

    def test_leave_and_disable_only_cancel_eligible_messages(self):
        colleague = self.panel.with_user(self.colleague)
        outstanding = []
        for i, provider in enumerate(PROVIDERS):
            route = self._connect(provider, f"99000000001{i}")
            initial = route.box_id._receive(route._prefix() + PEER, "Guest", "Hi", "IN",
                                            connection=route.connection_id)
            ch = initial.cc_channel_id
            for panel in (self.panel, colleague):
                panel.perform(ch.id, "join")
            held = self._queue(self.panel, ch, route)
            if provider == "waha":
                with patch.dict("os.environ", {
                    route.api_ref: "fixture", route.secret_ref: "fixture", route.origin_ref: route.server_id.url,
                }):
                    self.assertTrue(held._reserve(route._client(), "HELD", False))
            else:
                self.assertTrue(route._reserve(held))
            self.assertEqual(held.cc_state, "uncertain")
            mine = self._queue(self.panel, ch, route)
            theirs = self._queue(colleague, ch, route)
            self.panel.perform(ch.id, "leave")
            self.assertEqual(mine.cc_state, "failed")
            self.assertEqual(theirs.cc_state, "pending")
            self.assertEqual(held.cc_state, "uncertain")
            outstanding.append((route, theirs, held, held.cc_external_id))
        for route, theirs, held, reference in outstanding:
            self.assertEqual(theirs.cc_state, "pending")
            route.enabled = False
            self.assertEqual(theirs.cc_state, "failed")
            self.assertEqual((held.cc_state, held.cc_external_id), ("uncertain", reference))

    def test_handover_keeps_waha_reactions_without_transferring_controls(self):
        for i, provider in enumerate(("wuzapi", "evolution")):
            owner = f"99000000001{i}"
            old = self._connect("waha", owner)
            remote = old._prefix() + PEER
            original = old.box_id._receive(remote, "Guest", "Before", "OLD", connection=old.connection_id)
            ch = original.cc_channel_id
            self.panel.perform(ch.id, "join")
            old._apply_event(dict(
                action="message.reaction", native_id="OLD", direction="in", remote=remote,
                occurred_at=fields.Datetime.now(), operation="RX", reactor_out=False,
                stamp_ms=1798100000123, emoji="\U0001f44d",
            ))
            before, = self.panel.get_messages(ch.id)
            self.assertTrue(before["quotable"])
            self.assertEqual(before["reactions"][0]["emoji"], "\U0001f44d")
            old.allow_send = False
            active = self._connect(provider, owner, old.box_id)
            new = active._event(dict(action="message", peer=PEER, direction="in", ref="NEW",
                                     name="Guest", text="After"))
            self.assertEqual(new.cc_channel_id, ch)
            rows = {row["id"]: row for row in self.panel.get_messages(ch.id)}
            self.assertEqual(set(rows), {original.id, new.id})
            prior = rows[original.id]
            self.assertEqual(prior["reactions"], before["reactions"])
            self.assertEqual(prior["body"], before["body"])
            self.assertFalse(any(prior.get(k) for k in ("quotable", "forwardable", "can_react")))
            self.assertTrue(rows[new.id]["can_react"])
            self.assertFalse(rows[new.id]["reactions"])
            with self.assertRaises(AccessError):
                self.panel.message_action(ch.id, original.id, "react", "\U0001f44d", uuid4().hex,
                                          provider=provider, route_revision=active.generation)
