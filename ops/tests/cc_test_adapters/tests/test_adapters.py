# License AGPL-3.0-or-later
"""Exercise the operator RPC and actual ORM of all three installed connectors."""
from base64 import b64encode
from unittest.mock import patch

from psycopg2 import IntegrityError

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user
from odoo.tools import mute_logger


PEER = "pn:990000000099"
PDF = b"%PDF-1.5\nexample\n%%EOF"


@tagged("post_install", "-at_install")
class TestAdapters(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        http = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP"))
        network = http.start()
        cls.addClassCleanup(http.stop)
        cls.addClassCleanup(network.assert_not_called)
        cls.agent = new_test_user(cls.env, login="adapter_agent", groups="contact_center.group_agent")
        cls.panel = cls.env["cc.inbox"].with_user(cls.agent)
        server = dict(name="Test", url="https://example.invalid")
        cls.server = cls.env["cc.whatsapp.server"].sudo().create(server)
        cls.wuz = cls._connect("wuzapi", cls._box("W"), "990000000001")
        cls.evo = cls._connect("evolution", cls._box("E"), "990000000002")
        cls.wa = cls.env["cc.waha.connection"].sudo().create(dict(
            box_id=cls._box("A").id, server_id=cls.env["cc.waha.server"].sudo().create(server).id,
            session="test", owner="990000000003@c.us", enabled=True, allow_send=True,
        ))
        cls.wa.box_id._receive("whatsapp:pn:990000000003:" + PEER, "Guest", "Hi", "IN",
                               connection=cls.wa.connection_id)
        for route in (cls.wuz, cls.evo):
            route._event(cls._incoming())
            cls.panel.perform(cls._channel(route).id, "join")

    @classmethod
    def _box(cls, name):
        return cls.env["cc.inbox"].sudo().create(dict(name=name, user_ids=[(4, cls.agent.id)]))

    @classmethod
    def _connect(cls, provider, box, owner):
        values = dict(box_id=box.id, server_id=cls.server.id, owner=owner,
                      session=provider + owner, enabled=True, allow_send=True)
        if provider == "evolution":
            values["instance_id"] = "9054bed5-a87b-4914-8afc-6804e2808c15"
        else:
            values["instance_id"] = owner[-1:]
        return cls.env["cc.%s.connection" % provider].sudo().create(values)

    @staticmethod
    def _incoming(ref="IN", **extra):
        return dict(action="message", peer=PEER, direction="in", ref=ref, name="Guest", text="Hi", **extra)

    @classmethod
    def _channel(cls, route):
        key = "whatsapp:" + route.connection_id.account + ":" + PEER
        return cls.env["cc.alias"].sudo().search([
            ("box_id", "=", route.box_id.id), ("key", "=", key),
        ]).channel_id.ensure_one()

    def _send(self, route, key="a", **changes):
        ch = self._channel(route)
        value = dict(key=key * 32, provider=route.connection_id.provider,
                     text="First", destination=PEER, reply_to=False)
        with patch.object(type(route), "_schedule") as schedule:
            self.panel.perform(ch.id, "send", dict(value, **changes))
        return ch.cc_latest_id, schedule.call_count

    def test_panel_mixed_and_single_provider(self):
        data = self.panel.get_panel()
        rows = {r["box_id"]: r for r in data["conversations"]}
        self.assertEqual(len(rows), 3)
        for route in (self.wa, self.wuz, self.evo):
            box = next(b for b in data["boxes"] if b["id"] == route.box_id.id)
            self.assertEqual((box["provider"], box["mode"]), (route.connection_id.provider, "live"))
            self.assertEqual(rows[box["id"]]["destination"], PEER)
            self.assertIn("text", box["capabilities"])
        for route in (self.wuz, self.evo):
            with patch.object(type(route), "_client") as client, patch.object(type(route), "_verify") as verify, \
                    patch.object(route._protocol, "lookup", return_value=(PEER, None)) as lookup:
                opened = self.panel.start_conversation(route.box_id.id, "+" + PEER[3:])
                verify.assert_called_once_with(client.return_value)
                lookup.assert_called_once_with(client.return_value, route.session, PEER[3:])
                self.assertEqual(opened["id"], self._channel(route).id)
                row, = self.panel.get_messages(opened["id"])
                self.assertTrue(row["quotable"])
                self.assertTrue(row["forwardable"])
        self.wa.box_id.write({"user_ids": [(3, self.agent.id)]})
        self.wuz.box_id.write({"user_ids": [(3, self.agent.id)]})
        self.assertEqual([b["provider"] for b in self.panel.get_panel()["boxes"]], ["evolution"])
        with self.assertRaises(AccessError):
            self._send(self.wuz)

    def test_start_with_verified_lid_reuses_channel_and_blocks_conflicts(self):
        route = self.wuz
        lid, phone = "lid:990000000077", "pn:990000000078"
        existing = route._event(dict(self._incoming("LID"), peer=lid)).cc_channel_id
        with patch.object(type(route), "_client"), patch.object(type(route), "_verify"), patch.object(
                route._protocol, "lookup", return_value=(phone, lid)) as lookup:
            for _attempt in range(2):
                result = self.panel.start_conversation(route.box_id.id, phone[3:])
                self.assertEqual(result["id"], existing.id)
            self.assertEqual(route._addresses(existing), [route._prefix() + p for p in (phone, lid)])
            lookup.return_value = (PEER, lid)
            self.assertEqual(self.panel.start_conversation(route.box_id.id, PEER[3:]), {"blocked": True})
            self.assertNotEqual(self._channel(route), existing)

    def test_stale_browser_cannot_react_or_send_poll_through_replacement(self):
        ch = self._channel(self.evo)
        with self.assertRaises(AccessError):
            self.panel.message_action(ch.id, ch.cc_latest_id.id, "react", "👍", "c" * 32, provider="wuzapi")
        with self.assertRaises(AccessError):
            self.panel.send_interactive(ch.id, PEER, "e" * 32,
                                        dict(kind="poll", title="Time?", options=["AM", "PM"]), provider="wuzapi")
        self.assertEqual(len(self.panel.get_messages(ch.id)), 1)

    def test_quote_double_click_receipt_and_replay(self):
        for route, key in ((self.wuz, "a"), (self.evo, "b")):
            ch = self._channel(route)
            parent = ch.cc_latest_id
            route._event(self._incoming())
            msg, calls = self._send(route, key, reply_to=parent.id)
            self.assertEqual(calls, 1)
            self.assertEqual(self._send(route, key, reply_to=parent.id), (msg, 0))
            self.assertEqual(msg.cc_connection_id, route.connection_id)
            self.assertEqual(msg.cc_quote_id, parent)
            self.assertEqual(msg.cc_sender_id, self.agent)
            self.assertEqual(msg.cc_state, "pending")
            with self.assertRaises(UserError):
                self._send(route, key, text="Changed", reply_to=parent.id)
            self.assertTrue(route._reserve(msg))
            self.assertEqual(msg.cc_state, "uncertain")
            self.assertFalse(route._reserve(msg))
            ref = msg.cc_external_id or "PROVIDER_ID"
            route._confirm(msg, ref)
            route._event(dict(action="message", direction="out", peer=PEER, ref=ref, name="Me", text="First"))
            for state in ("read", "delivered", "read"):
                route._event(dict(action="ack", direction="out", peer=PEER, ref=ref, state=state))
            self.assertEqual(self.panel.get_receipt_states(ch.id, [msg.id]), [[msg.id, "read"]])
            self.assertEqual(len(self.panel.get_messages(ch.id)), 2)
            self.assertEqual(msg.author_id, self.agent.partner_id)

    def test_receipts_refresh_once_per_changed_batch(self):
        route = self.wuz
        for ref in ("ONE", "TWO"):
            route._event(dict(action="message", direction="out", peer=PEER, ref=ref, name="Me", text="First"))
        with patch.object(type(self.env["bus.bus"]), "_sendone") as notify:
            route._receipts([PEER], {"ONE": "read", "TWO": "delivered"})
            notify.assert_called_once()
            route._receipts([PEER], {"ONE": "delivered", "TWO": "delivered"})
            notify.assert_called_once()

    def test_evolution_echo_before_confirmation_does_not_claim_equal_text(self):
        first, _ = self._send(self.evo)
        second, _ = self._send(self.evo, "b")
        self.assertTrue(self.evo._reserve(first))
        self.assertTrue(self.evo._reserve(second))
        self.evo._event(dict(action="message", direction="out", peer=PEER,
                             ref="ECHO", name="Me", text="First"))
        self.evo._confirm(second, "ECHO")
        self.assertEqual(first.cc_state, "uncertain")
        self.assertFalse(first.cc_external_id)
        self.assertFalse(self.evo._reserve(first))
        rows = self.panel.get_messages(first.cc_channel_id.id)
        self.assertEqual(len(rows), 3)
        confirmed = self.env["mail.message"].sudo().search([
            ("cc_channel_id", "=", first.cc_channel_id.id), ("cc_external_id", "=", "ECHO"),
        ]).ensure_one()
        self.assertEqual(confirmed.cc_send_key, "b" * 32)
        self.assertEqual(confirmed.author_id, self.agent.partner_id)

    def test_early_receipt_is_bound_to_its_route_and_peer(self):
        self.wuz._event(dict(action="ack", direction="out", peer=PEER, ref="EARLY", state="read"))
        event = dict(action="message", direction="out", peer=PEER, ref="EARLY", name="Me", text="Hello")
        other = self.evo._event(dict(event))
        foreign_peer = self.wuz._event(dict(event, peer="pn:990000000077"))
        expected = self.wuz._event(dict(event))
        self.assertEqual([other.cc_state, foreign_peer.cc_state, expected.cc_state],
                         ["accepted", "accepted", "read"])

    def test_stale_route_wrong_peer_and_cross_box_requests(self):
        other = self._channel(self.evo).cc_latest_id
        for bad in (dict(provider="evolution"), dict(destination="pn:990000000088"),
                    dict(reply_to=other.id), dict(mentions=["unsupported"])):
            with self.assertRaises(UserError):
                self._send(self.wuz, **bad)
        self._send(self.wuz)
        with self.assertRaises(UserError):
            self._send(self.evo)

    def test_no_reservation_after_leave_or_generation_change(self):
        first, _ = self._send(self.wuz)
        second, _ = self._send(self.evo, "b")
        self.panel.perform(first.cc_channel_id.id, "leave")
        self.evo.allow_send = False
        self.evo.allow_send = True
        for route, msg in ((self.wuz, first), (self.evo, second)):
            self.assertFalse(route._reserve(msg))
            self.assertEqual(msg.cc_state, "failed")
            self.assertFalse(msg.cc_external_id)

    def test_late_ack_after_handover_keeps_one_thread(self):
        old = self._channel(self.evo)
        self.evo._event(dict(action="message", direction="out", peer=PEER, ref="OLD", name="Me", text="Old"))
        initial = old.cc_latest_id
        self.evo.allow_send = False
        active = self._connect("wuzapi", self.evo.box_id, self.evo.owner)
        active._event(dict(action="message", direction="out", peer=PEER, ref="NEW", name="Me", text="New"))
        current = old.cc_latest_id
        for ref in ("NEW", "OLD"):
            self.evo._event(dict(action="ack", direction="out", peer=PEER, ref=ref, state="read"))
        self.assertEqual(initial.cc_state, "read")
        self.assertEqual(current.cc_state, "accepted")
        self.assertEqual(current.cc_connection_id, active.connection_id)
        self.assertEqual(self._channel(active), old)
        with self.assertRaises(AccessError):
            self._send(active, provider="evolution")

    def test_same_account_cannot_send_from_two_providers(self):
        with mute_logger("odoo.sql_db"), self.assertRaises(IntegrityError), self.env.cr.savepoint():
            self._connect("wuzapi", self._box("conflict"), self.evo.owner)
            self.env.flush_all()

    def test_inbound_pdf_private_and_duplicate_safe(self):
        media = dict(kind="pdf", mime="application/pdf", name="sample.pdf",
                     base64=b64encode(PDF).decode("ascii"))
        for route in (self.evo, self.wuz):
            for _ in range(2):
                route._event(self._incoming("DOC", media=dict(media)))
            msg = self._channel(route).cc_latest_id
            self.assertEqual(msg.cc_media_state, "ready")
            self.assertEqual(msg._cc_file().raw, PDF)
            self.assertFalse(msg.attachment_ids.public or msg.attachment_ids.access_token)
            self.assertEqual(len(self.panel.get_messages(msg.cc_channel_id.id)), 2)
            msg._cc_expire_content(media_only=True)
            route._event(self._incoming("DOC", media=dict(media)))
            self.assertEqual(msg.cc_media_state, "expired")
            self.assertFalse(msg.attachment_ids)

    def test_revoke_before_original_does_not_publish_media(self):
        media = dict(kind="pdf", name="deleted.pdf", mime="application/pdf", base64=b64encode(PDF).decode())
        for route in (self.wuz, self.evo):
            peer = "pn:990000000077"
            tombstone = dict(action="revoke", peer=peer, direction="in", ref="GONE")
            route._event(tombstone)
            route._event(tombstone)
            self.assertFalse(self.env["cc.alias"].sudo().search_count([("box_id", "=", route.box_id.id),
                                                                      ("key", "=", route._prefix() + peer)]))
            msg = route._event(dict(tombstone, action="message", name="Guest", text="Deleted", media=media))
            self.assertTrue(msg.cc_revoked)
            self.assertFalse(msg.attachment_ids)
            route._event(dict(tombstone, action="message", name="Guest", text="Deleted", media=media))
            self.assertFalse(msg.attachment_ids)
            self.assertNotIn("Deleted", msg._cc_text())

    def test_reservation_checks_team_and_filestore(self):
        msg, _ = self._send(self.wuz)
        with patch.object(type(self.wuz.box_id), "_lock_team_access", side_effect=AccessError("Revoked")):
            self.assertFalse(self.wuz._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")
        msg, _ = self._send(self.evo, "b", text="", upload=dict(name="test.pdf", raw=PDF))
        file = msg._cc_file()
        self.assertTrue(file)
        # ir.attachment.write recomputes the checksum. Simulate a storage mismatch.
        file.flush_recordset(["checksum"])
        self.env.cr.execute("UPDATE ir_attachment SET checksum=%s WHERE id=%s", ["0" * 40, file.id])
        file.invalidate_recordset(["checksum"])
        self.assertEqual(file.checksum, "0" * 40)
        self.assertFalse(self.evo._reserve(msg))
        self.assertEqual(msg.cc_state, "failed")

    def test_quotation_revalidated_at_reservation_and_private_during_echo(self):
        if "sale.order" not in self.panel._document_types():
            self.skipTest("Optional Sales bridge is not installed.")
        self.agent.sudo().write({"groups_id": [(4, self.env.ref("sales_team.group_sale_salesman").id)]})
        buyer = self.env["res.partner"].create(dict(name="Buyer", mobile="+" + PEER[3:], user_id=self.agent.id))
        product = self.env["product.product"].create(dict(name="Service", type="service"))

        def queue(route, ch, order):
            link = ("sale.order", order.id, ch.id, buyer.id)
            preview = self.panel.preview_document_pdf(*link)
            Report = type(self.env["ir.actions.report"])
            with patch.object(Report, "_render_qweb_pdf", return_value=(PDF, "pdf")) as render, \
                    patch.object(type(route), "_schedule") as schedule:
                for _ in range(2):
                    self.panel.send_document_pdf(*link, preview["stamp"], preview["key"], True)
                render.assert_called_once_with("sale.action_report_saleorder", res_ids=order.ids)
                schedule.assert_called_once()
            msg = ch.cc_latest_id
            self.assertEqual(msg.cc_connection_id, route.connection_id)
            self.assertEqual(msg.cc_snapshot_id.stamp, preview["stamp"])
            self.assertEqual(msg.with_user(self.agent)._cc_file().raw, PDF)
            return msg

        for route in (self.wuz, self.evo):
            ch = self._channel(route)
            self.panel.set_contact(ch.id, False, buyer.id)
            order = self.env["sale.order"].create(dict(
                partner_id=buyer.id, user_id=self.agent.id,
                order_line=[(0, 0, dict(product_id=product.id, price_unit=19.50))],
            ))
            stale = queue(route, ch, order)
            order.order_line.write(dict(price_unit=9.75, product_uom_qty=2))
            self.assertFalse(route._reserve(stale))
            self.assertEqual(stale.cc_state, "failed")
            self.assertFalse(stale.cc_external_id)
            msg = queue(route, ch, order)
            _, _, _, media, reserved = route._reserve(msg)
            self.assertEqual(media["base64"], b64encode(PDF).decode("ascii"))
            self.assertFalse(route._reserve(msg))
            ref = reserved or "PDF_ECHO"
            # A second route may observe the same bytes with only a device alias.
            other = self.evo if route == self.wuz else self.wuz
            external = other._event(dict(action="message", peer="lid:990000000022", direction="out",
                                         ref=ref, name="Me", text="", media=media))
            self.assertEqual(external.cc_media_state, "unavailable")
            self.assertFalse(external.attachment_ids)
            echo = route._event(dict(action="message", peer=PEER, direction="out", ref=ref,
                                     name="Me", text="", media=media))
            if route == self.evo:
                self.assertEqual(echo.cc_media_state, "unavailable")
                self.assertFalse(echo.attachment_ids)
            else:
                self.assertEqual(echo, msg)
            route._confirm(msg, ref)
            self.assertEqual(ch.cc_latest_id, msg)
            self.assertEqual(msg.cc_external_id, ref)
            self.assertEqual(msg.attachment_ids.res_model, "cc.document.snapshot")
            self.assertEqual(len(self.panel.get_messages(ch.id)), 3)
