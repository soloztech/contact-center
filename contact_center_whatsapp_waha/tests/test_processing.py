# License AGPL-3.0-or-later
import os
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from odoo import SUPERUSER_ID, fields
from odoo.exceptions import AccessError, UserError

from odoo.addons.contact_center_whatsapp.waha import delivery
from odoo.addons.contact_center_whatsapp.waha.transport import Client
from .test_waha import WahaCase


class TestDeferredWaha(WahaCase):
    def setUp(self):
        super().setUp()
        self.work = self.env["cc.waha.work"].sudo()
        self.system = self.box.with_user(SUPERUSER_ID)

    def queued(self):
        return patch.object(type(self.box), "_cc_uses_queue", return_value=True)

    def test_private_normalized_event(self):
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            with self.assertRaises(PermissionError):
                self.process(self.event(), tamper=True)
            enqueue.assert_not_called()
            self.assertFalse(self.process(self.event()))
        record_id = enqueue.call_args.args[-1]
        enqueue.assert_called_once_with("waha", "inbound", record_id)
        item = self.work.browse(record_id)
        self.assertNotIn("_data", item.params)
        self.assertNotIn("session", item.params)
        self.assertEqual(item.actor_id.id, SUPERUSER_ID)
        with self.assertRaises(AccessError):
            item.with_user(self.agent).read(["params"])
        with self.assertRaises(AccessError):
            self.box.with_user(self.agent)._cc_execute("waha", "inbound", record_id)
        with self.assertRaises(AccessError):
            self.system._cc_execute("waha", "media", record_id)
        other = self.system.create({"name": "Other"})
        with self.assertRaises(AccessError):
            other._cc_execute("waha", "inbound", record_id)
        self.system._cc_execute("waha", "inbound", record_id)
        self.assertFalse(item.exists())
        with self.assertRaises(UserError):
            self.system._cc_execute("waha", "inbound", record_id)
        self.assertEqual(self.process(self.event())._plain(), "Hello")

    def test_queued_edit_cannot_restore_expired_message(self):
        panel, ch, _ = self.prepare_send()
        msg = ch.cc_latest_id
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            self.process(self.update("native", "late edit"))
        item_id = enqueue.call_args.args[-1]
        panel.perform(ch.id, "resolve")
        msg.cc_episode_id.write({"opened_at": msg.date, "closed_at": msg.date + timedelta(days=1)})
        self.box.write({"retention_enabled": True, "retention_direct_days": 1})
        self.box._run_retention_batch()
        self.assertTrue(msg.cc_expired)
        self.system._cc_execute("waha", "inbound", item_id)
        self.assertFalse(self.work.browse(item_id).exists())
        self.assertEqual(self.process(self.event()), msg)
        self.assertFalse(msg.body or msg.cc_edited_at or ch.cc_episode_id)

    def test_direct_receipt_has_no_event_date(self):
        msg = self.process(self.event("ACK_1", out=True))
        event = self.event(out=True)
        peer = "990000000002@c.us"
        event.update(event="message.ack", payload={
            "id": "true_" + peer + "_ACK_1", "from": peer, "fromMe": True, "ack": 3,
            "_data": dict(IsGroup=False, IsFromMe=False, Chat=peer, MessageIDs=["ACK_1"]),
        })
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            self.assertFalse(self.process(event))
        self.system._cc_execute("waha", "inbound", enqueue.call_args.args[-1])
        self.assertEqual(msg.cc_state, "read")

    def test_address_conflict_holds_both_identifiers(self):
        self.process(self.event("one"))
        second = "990000000003@c.us"
        self.process(self.event("two", peer=second, alt="000456@lid"))
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            self.process(self.event("collision", peer=second))
        self.system._cc_execute("waha", "inbound", enqueue.call_args.args[-1])
        self.assertEqual(len(self.env["cc.address.review"]._blocked_keys(self.box)), 2)

    def test_input_expiration_and_scope(self):
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            self.process(self.event())
        item = self.work.browse(enqueue.call_args.args[-1])
        item.generation = "obsolete"
        with self.assertRaises(AccessError):
            self.system._cc_execute("waha", "inbound", item.id)
        self.env.cr.execute(
            "UPDATE cc_waha_work SET create_date=%s WHERE id=%s",
            [fields.Datetime.now() - timedelta(days=2), item.id],
        )
        item.invalidate_recordset(["create_date"])
        self.work._expire_inputs()
        self.assertFalse(item.exists())

    def test_queued_send_keeps_user_and_blocks_direct_resume(self):
        self.route.allow_send = True
        panel, ch, payload = self.prepare_send()
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            panel.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        item = self.work.browse(enqueue.call_args.args[-1])
        self.assertEqual(item.actor_id, self.agent)
        self.assertFalse(item.params)
        self.assertEqual(item.target_id, msg.id)
        self.assertEqual(item.operation, "send")
        with self.assertRaises(UserError):
            panel.perform(ch.id, "resume", msg.id)
        with self.assertRaises(AccessError):
            self.system._cc_execute("waha", "outbound", item.id)

    def test_queued_send_cannot_follow_session_or_server_change(self):
        self.route.allow_send = True
        panel, ch, payload = self.prepare_send()
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=True) as enqueue:
            panel.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        item = self.work.browse(enqueue.call_args.args[-1])
        replacement = self.server.sudo().copy({"url": "https://new.invalid"})
        self.route.enabled = False
        self.route.write({"session": "replacement", "server_id": replacement.id})
        self.route.write({"enabled": True, "allow_send": True})
        self.assertNotEqual(item.generation, self.route.generation)
        self.assertEqual(msg.cc_state, "failed")
        with patch.object(delivery, "_send") as send:
            with self.assertRaises(AccessError):
                panel._cc_execute("waha", "outbound", item.id)
            with self.assertRaises(AccessError):
                panel.perform(ch.id, "resume", msg.id)
            send.assert_not_called()
        self.assertFalse(msg.cc_external_id)

    def test_remote_owner_change_stops_before_new_id_and_post(self):
        self.route.allow_send = True
        panel, ch, payload = self.prepare_send()
        panel.perform(ch.id, "send", payload)
        msg = ch.cc_latest_id
        session = {"name": self.route.session, "status": "WORKING", "me": {"id": "903@c.us"}}
        with patch.dict(os.environ, {
            self.route.api_ref: "fake", self.route.origin_ref: self.server.url,
        }), patch.object(Client, "request", return_value=session) as http:
            delivery._dispatch(SimpleNamespace(cursor=lambda: nullcontext(self.env.cr)), msg.id, False)
            http.assert_called_once_with("/api/sessions/fixture")
        self.assertEqual(msg.cc_state, "pending")
        self.assertFalse(msg.cc_external_id)

    def test_admission_rolls_back_with_scheduler(self):
        with self.queued(), patch.object(type(self.box), "_cc_enqueue", return_value=False):
            with self.assertRaises(UserError), self.env.cr.savepoint():
                self.process(self.event())
        self.assertFalse(self.work.search_count([("connection_id", "=", self.route.id)]))
