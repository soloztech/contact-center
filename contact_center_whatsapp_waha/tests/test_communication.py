# License AGPL-3.0-or-later
import os
import time
from contextlib import nullcontext
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.contact_center_whatsapp.waha.transport import Client, Unconfirmed
from .test_waha import WahaCase

PEER = "990000000002@c.us"
PATH = "/api/fixture/labels/chats/990000000002%40c.us"


class TestCommunication(WahaCase):
    def setUp(self):
        super().setUp()
        self.panel, self.ch, params = self.prepare_send()
        self.incoming = params["reply_to"]
        self.route.allow_send = True
        self.flag = "CC_WAHA_COMMUNICATION_" + self.route.route_id.upper()
        self.features = "presence,signal,seen,labels,labels_add"
        ctx = patch.dict(os.environ, {
            self.flag: self.features, self.route.api_ref: "fixture", self.route.origin_ref: self.server.url,
        })
        ctx.start()
        self.addCleanup(ctx.stop)
        self.token = self.route._communication_options()["token"]
        self.destination = "pn:990000000002"
        self.catalog = [
            dict(id="1", name="Orçamento", type=5), dict(id="2", name="Entrega", type=4),
            dict(id="3", name="Favoritos", type=3), dict(id="4", name="Outra equipe"),
        ]
        self.linked = [self.catalog[0], self.catalog[2]]
        self.presence = dict(id=PEER, presences=[dict(participant=PEER, lastKnownPresence="online")])
        self.requests = []
        self.writes = []
        mock = patch.object(Client, "request", side_effect=self.service)
        mock.start()
        self.addCleanup(mock.stop)

    def service(self, path, body=None, *, expected=dict, method=None):
        self.requests.append(path)
        if path == "/api/sessions/fixture":
            return dict(name="fixture", status="WORKING", me=dict(id=self.owner))
        if body is not None:
            self.assertIsNone(expected)
            self.writes.append((method or "POST", path, body))
            if method == "PUT":
                keys = {row["id"] for row in body["labels"]}
                self.linked = [r for r in self.catalog if r["id"] in keys]
            return True
        if path == "/api/fixture/presence/990000000002%40c.us":
            return self.presence
        if path == "/api/fixture/labels":
            return self.catalog
        if path == PATH:
            return self.linked
        self.fail("Unexpected provider request")

    def action(self, action, value=None):
        self.env.flush_all()
        # TransactionCase fixtures are uncommitted and invisible on a second connection.
        # Run the full authorization check again against this test transaction.
        with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
            return self.panel.communication(
                self.ch.id, self.destination, self.token, action, value
            )

    def test_opt_in_route_and_no_network_on_refresh(self):
        for disabled in ("", "unknown,labels_add"):
            with patch.dict(os.environ, {self.flag: disabled}):
                box = self.panel.get_panel(filters={})["boxes"][0]
                self.assertNotIn("communication", box["capabilities"])
                self.assertFalse(box.get("communication"))
                with self.assertRaises(AccessError):
                    self.action("presence")
        box = self.panel.get_panel(filters={})["boxes"][0]
        self.assertIn("communication", box["capabilities"])
        opts = box["communication"]
        self.assertEqual(opts["token"], self.token)
        self.assertEqual(set(opts["features"]), set(self.features.split(",")))
        self.assertFalse(self.requests)
        self.route.allow_send = False
        self.route.allow_send = True
        with self.assertRaises(AccessError):
            self.action("typing")
        self.assertFalse(self.requests)

    def test_only_scoped_presence_and_no_global_status(self):
        self.assertEqual(self.action("presence"), "online")
        self.presence["presences"][0]["lastKnownPresence"] = "recording"
        self.assertEqual(self.action("presence"), "recording")
        self.presence["presences"] = []
        self.assertEqual(self.action("presence"), "unknown")
        self.presence["id"] = self.owner
        with self.assertRaises(UserError):
            self.action("presence")
        for status in ("online", "offline", "played", "startTyping"):
            with self.assertRaises(ValidationError):
                self.action(status)
        for signal in ("typing", "recording", "paused"):
            self.assertTrue(self.action(signal))
            self.assertEqual(self.writes[-1], (
                "POST", "/api/fixture/presence", dict(chatId=PEER, presence=signal),
            ))
        self.assertEqual(len(self.writes), 3)

    def test_explicit_read_only_with_concrete_incoming_id(self):
        self.panel.perform(self.ch.id, "read")
        self.assertFalse(self.requests)
        for bad in (False, True, [], "native", 0):
            with self.assertRaises(ValidationError):
                self.action("seen", bad)
        self.panel.perform(self.ch.id, "note", "interno")
        other = self.process(self.event("second", peer="990000000009@c.us", alt=None))
        for mid in (self.ch.cc_latest_id.id, other.id):
            with self.assertRaises(AccessError):
                self.action("seen", mid)
        self.assertTrue(self.action("seen", self.incoming))
        self.assertEqual(self.writes, [("POST", "/api/sendSeen", dict(
            chatId=PEER, session="fixture", type="read", messageIds=["false_" + PEER + "_native"],
        ))])
        self.env["mail.message"].sudo().browse(self.incoming).cc_revoked = True
        with self.assertRaises(AccessError):
            self.action("seen", self.incoming)
        self.assertEqual(len(self.writes), 1)

    def test_group_read_requires_author_and_reply_permission(self):
        group = "12077701@g.us"
        policy = self.env["cc.group"].sudo().create(dict(
            box_id=self.box.id, key="whatsapp:pn:990000000001:group:12077701", name="Time",
            since=fields.Datetime.now(), mode="reply",
        ))
        self.route._cc_bind_group(policy)
        event = self.event("A1", peer=group)
        stamp = int(time.time())
        event["timestamp"] = stamp * 1000
        payload = event["payload"]
        payload.update(
            id=f"false_{group}_A1_{PEER}", timestamp=stamp, participant=PEER, source="app",
        )
        payload["_data"]["Info"].update(IsGroup=True, Sender=PEER)
        payload["_data"].update(IsReal=True, Message={"conversation": "Hello"})
        msg = self.process(event)
        self.ch = msg.cc_channel_id
        self.panel.perform(self.ch.id, "join")
        self.destination = "group:12077701"
        with self.assertRaises(AccessError):
            self.action("presence")
        self.assertTrue(self.action("seen", msg.id))
        self.assertEqual(self.writes, [("POST", "/api/sendSeen", dict(
            chatId=group, session="fixture", type="read", participant="000123@lid",
            messageIds=[f"false_{group}_A1_000123@lid"],
        ))])
        policy.mode = "receive"
        with self.assertRaises(AccessError):
            self.action("seen", msg.id)
        self.assertEqual(len(self.writes), 1)

    def test_membership_rechecked_before_sending(self):
        def leave():
            self.panel.perform(self.ch.id, "leave")
            self.env.flush_all()

        with patch.object(Client, "verify", side_effect=leave), self.assertRaises(AccessError):
            self.action("typing")
        self.assertFalse(self.writes)

    def test_denied_after_leave_or_invalid_destination(self):
        with self.assertRaises(AccessError):
            self.panel.communication(self.ch.id, "pn:990000000009", self.token, "typing")
        self.panel.perform(self.ch.id, "leave")
        with self.assertRaises(AccessError):
            self.action("seen", self.incoming)
        self.assertFalse(self.requests)

    def labels(self):
        quote, shipment = self.env["cc.label"].sudo().create([
            dict(name="Orçamento"), dict(name="Entrega"),
        ])
        self.panel.perform(self.ch.id, "tag", shipment.id)
        return quote, shipment

    def test_import_and_export_are_explicit_and_additive(self):
        quote, shipment = self.labels()
        preview = self.action("labels")
        self.assertEqual([item["id"] for item in preview["items"]], ["1", "2"])
        self.assertEqual(self.ch.cc_tag_ids.ids, shipment.ids)
        self.assertTrue(self.action("import_label", dict(id="1", stamp=preview["stamp"])))
        self.assertEqual(set(self.ch.cc_tag_ids.ids), {quote.id, shipment.id})
        self.assertFalse(self.writes)
        preview = self.action("labels")
        self.assertTrue(self.action("labels_add", dict(id="2", stamp=preview["stamp"])))
        self.assertEqual(self.writes, [
            ("PUT", PATH, {"labels": [{"id": "1"}, {"id": "2"}, {"id": "3"}]}),
        ])
        with self.assertRaises(UserError):
            self.action("labels_add", dict(id="2", stamp=preview["stamp"]))
        self.assertEqual(len(self.writes), 1)

    def test_label_conflict_rejects_stale_state_and_no_write_without_opt_in(self):
        self.labels()
        value = dict(id="2", stamp=self.action("labels")["stamp"])
        self.linked.append(self.catalog[3])
        with self.assertRaises(UserError):
            self.action("labels_add", value)
        with patch.dict(os.environ, {self.flag: "labels"}):
            self.token = self.route._communication_options()["token"]
            with self.assertRaises(AccessError):
                self.action("labels_add", dict(id="2", stamp=self.action("labels")["stamp"]))
        self.assertFalse(self.writes)

    def test_partial_write_never_retries_and_does_not_modify_local_tags(self):
        _, shipment = self.labels()
        self.catalog[1]["type"] = 16
        value = dict(id="2", stamp=self.action("labels")["stamp"])

        def partial(path, *args, **kw):
            result = self.service(path, *args, **kw)
            if kw.get("method") == "PUT":
                self.linked = [self.catalog[1]]
            return result

        with patch.object(Client, "request", side_effect=partial), self.assertRaises(UserError):
            self.action("labels_add", value)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.ch.cc_tag_ids.ids, shipment.ids)

    def test_last_read_changed_abort_and_timeout_never_retries(self):
        self.labels()
        value = dict(id="2", stamp=self.action("labels")["stamp"])
        checks = []

        def change(path, *args, **kw):
            if path == PATH:
                checks.append(path)
                if len(checks) == 2:
                    self.linked.append(self.catalog[3])
            return self.service(path, *args, **kw)

        with patch.object(Client, "request", side_effect=change), self.assertRaises(UserError):
            self.action("labels_add", value)
        self.assertFalse(self.writes)
        with patch.object(Client, "request", side_effect=[self.service("/api/sessions/fixture"), Unconfirmed()]) as send:
            with self.assertRaises(UserError):
                self.action("seen", self.incoming)
            self.assertEqual(send.call_count, 2)
