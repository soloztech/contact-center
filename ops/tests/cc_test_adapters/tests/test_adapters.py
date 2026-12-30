# License AGPL-3.0-or-later
"""Exercise the operator RPC and actual ORM of all three installed connectors."""
from base64 import b64encode
from unittest.mock import Mock, patch

from psycopg2 import IntegrityError

from odoo.addons.contact_center import link_preview
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, tagged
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
        cls.servers = {
            provider: cls.env["cc.server"].sudo().create(
                dict(provider=provider, name="Test", url="https://example.invalid")
            )
            for provider in ("wuzapi", "evolution", "waha")
        }
        cls.wuz = cls._connect("wuzapi", cls._box("W"), "990000000001")
        cls.evo = cls._connect("evolution", cls._box("E"), "990000000002")
        cls.wa = cls.env["cc.waha.connection"].sudo().create(dict(
            box_id=cls._box("A").id, server_id=cls.servers["waha"].id,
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
        values = dict(box_id=box.id, server_id=cls.servers[provider].id, owner=owner,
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

    def test_base64_unpreviewable_media(self):
        raw = b"original audio"
        media = dict(mime="audio/ogg", kind="voice", name="voice.oga", base64=b64encode(raw).decode())
        for route in (self.wuz, self.evo):
            msg = route._event(self._incoming("FALLBACK", media=media))
            f = msg._cc_file()
            self.assertEqual((msg.cc_media_kind, f.name, f.raw), ("file", "voice_oga.bin", raw))
            self.assertEqual(f.mimetype, "application/octet-stream")
            self.assertFalse(f.public or f.access_token)
            for idx, encoded in enumerate(("invalid|base64", b64encode(b"MZfile").decode())):
                msg = route._event(self._incoming("UNSAFE%d" % idx, media=dict(media, base64=encoded)))
                self.assertEqual(msg.cc_media_state, "unsupported")
                self.assertFalse(msg.attachment_ids)

    def test_single_configuration_by_provider_and_company(self):
        manager = new_test_user(self.env, login="manager_cc", groups="contact_center.group_manager")
        system = new_test_user(self.env, login="system_cc", groups="base.group_system,contact_center.group_agent")
        both = new_test_user(self.env, login="both_cc", groups="base.group_system,contact_center.group_manager")
        Server, Route = self.env["cc.server"], self.env["cc.connection"]
        other = self.env["res.company"].sudo().create({"name": "Outside"})
        Server.sudo().create(dict(
            name="Remote", company_id=other.id, provider="waha", url="https://other.invalid"
        ))
        for user, providers in (
            (manager, {"waha"}), (system, {"wuzapi", "evolution"}), (both, set(self.servers)),
        ):
            menus = self.env["ir.ui.menu"].with_user(user).load_menus(False)
            setup = menus[self.env.ref("contact_center.admin_root").id]["children"]
            self.assertEqual(self.env.ref("contact_center.menu_boxes").id in setup, user != system)
            for key, model in (("servers", Server), ("connections", Route)):
                menu = self.env.ref("contact_center.menu_" + key)
                self.assertIn(menu.id, setup)
                self.assertEqual(menu.action.res_model, model._name)
            servers = Server.with_user(user).search([])
            self.assertEqual(set(servers.mapped("provider")), providers)
            self.assertNotIn(other.id, servers.company_id.ids)
            routes = Route.with_user(user).search([])
            self.assertEqual(set(routes.mapped("provider")), providers)
            for route in routes:
                server = route.server_id
                self.assertEqual(server.provider, route.provider)
                create = server.action_new_connection()
                self.assertEqual(create["context"]["default_server_id"], server.id)
                action = route.action_configure()
                self.assertEqual(action["res_model"], create["res_model"])
                adapter = self.env[action["res_model"]].with_user(user).browse(action["res_id"])
                self.assertEqual(adapter.connection_id.id, route.id)
                self.assertEqual(adapter.session, route.session)
                self.assertEqual(adapter._cc_provider_label, route.provider_name)
                self.assertTrue(adapter._check_company_auto)
                self.assertEqual(adapter.enabled, route.enabled)
                self.assertIn('name="server_id"', adapter.get_view(view_type="form")["arch"])
                with self.assertRaises(AccessError):
                    route.write({"outbound": False})
        with self.assertRaises(AccessError):
            self.servers["wuzapi"].with_user(manager).action_new_connection()
        with self.assertRaises(AccessError):
            self.wa.connection_id.with_user(system).action_configure()
        with self.assertRaises(AccessError):
            Server.with_user(self.agent).search([])
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self.wa.copy(dict(box_id=self._box("C").id, server_id=self.servers["wuzapi"].id,
                              session="invalid", owner="990000000006@c.us"))

    def test_create_from_shared_server_form(self):
        user = new_test_user(self.env, login="form_cc", groups="base.group_system,contact_center.group_manager")
        for provider, server in self.servers.items():
            action = server.with_user(user).action_new_connection()
            form = Form(self.env[action["res_model"]].with_user(user).with_context(**action["context"]))
            self.assertEqual(form.server_id.id, server.id)
            form.box_id = self._box("New " + provider).with_user(user)
            form.session = "test" + provider
            form.owner = "990000000083" + ("@c.us" if provider == "waha" else "")
            if provider != "waha":
                form.instance_id = "newinstance"
            adapter = form.save()
            self.assertFalse(adapter.enabled or adapter.connection_id.outbound)
            self.assertEqual(adapter.connection_id.server_id.id, server.id)

    def _send(self, route, key="a", **changes):
        ch = self._channel(route)
        value = dict(key=key * 32, provider=route.connection_id.provider, route_revision=route.generation,
                     text="First", destination=PEER, reply_to=False)
        with patch.object(type(route), "_schedule") as schedule:
            self.panel.perform(ch.id, "send", dict(value, **changes))
        return ch.cc_latest_id, schedule.call_count

    def test_provider_generated_preview_is_bound_to_the_operator_choice(self):
        url = "https://example.com/news"
        html = b'<head><meta property="og:title" content="News"></head>'
        text = "Veja " + url
        for route, key, plain, flag in [(self.wuz, "a", "b", "LinkPreview"),
                                        (self.evo, "c", "d", "linkPreview")]:
            ch = self._channel(route)
            args = (ch.id, PEER, url, route.connection_id.provider, route.generation)
            with patch.object(link_preview, "_fetch", return_value=(url, html, "text/html")) as fetch:
                with self.assertRaises(AccessError):
                    self.panel.preview_link(ch.id, "pn:123", url, *args[3:])
                card = self.panel.preview_link(*args)
                fetch.assert_called_once()
            self.assertEqual(card["title"], "News")
            self.assertTrue(card["proof"])
            with self.assertRaises(UserError):
                self._send(route, key, text=text, link_url=url, link_card=dict(card, proof="invalid"))
            with self.assertRaises(UserError):
                self._send(route, key, text=text+"x", link_url=url+"x", link_card=dict(card, url=url+"x"))
            values = dict(text=text, link_url=url, link_card=card)
            msg, calls = self._send(route, key, **values)
            self.assertEqual(calls, 1)
            self.assertEqual(self._send(route, key, **values), (msg, 0))
            with self.assertRaises(UserError):
                self._send(route, key, text=text)
            self.assertTrue(msg.cc_wa_link_preview)
            original = route._reserve(msg)
            self.assertTrue(original)
            self.assertFalse(route._reserve(msg))
            bare, count = self._send(route, plain, text=text)
            self.assertEqual(count, 1)
            self.assertFalse(bare.cc_wa_link_preview)
            for item, reserved in ((msg, original), (bare, route._reserve(bare))):
                if route == self.wuz:
                    result = dict(success=True, data={"Id": reserved[4]})
                else:
                    result = dict(instanceId=route.instance_id, key=dict(
                        id="RETURNED", fromMe=True, remoteJid="990000000099@s.whatsapp.net"))
                call = Mock(return_value=result)
                route._protocol.send(call, route.session, *reserved, instance_id=route.instance_id,
                                     link_preview=bool(item.cc_wa_link_preview))
                call.assert_called_once()
                packet = call.call_args.args[2]
                self.assertEqual(packet.get("Body", packet.get("text")), text)
                self.assertIs(packet.get(flag, False), item == msg)
                self.assertNotIn("proof", packet)
                self.assertNotIn("image", packet)

    def test_panel_mixed_and_single_provider(self):
        data = self.panel.get_panel()
        rows = {r["box_id"]: r for r in data["conversations"]}
        self.assertEqual(len(rows), 3)
        for route in (self.wa, self.wuz, self.evo):
            box = next(b for b in data["boxes"] if b["id"] == route.box_id.id)
            self.assertEqual((box["provider"], box["mode"]), (route.connection_id.provider, "live"))
            self.assertEqual(rows[box["id"]]["destination"], PEER)
            self.assertIn("text", box["capabilities"])
            self.assertEqual(box["route_revision"], route.generation)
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

    def test_conflicting_existing_addresses_block_panel_and_send(self):
        self.panel.perform(self._channel(self.wa).id, "join")
        for route in (self.wa, self.wuz, self.evo):
            ch = self._channel(route)
            ch._cc_bind([route._prefix() + "lid:990000000011"])
            self.assertFalse(route._blocked(route._addresses(ch)))
            kind = "pn:" if route == self.wuz else "lid:"
            ch._cc_bind([route._prefix() + kind + "990000000012"])
            self.assertFalse(route._phone(route._addresses(ch)))
            with self.assertRaises(UserError):
                self._send(route)
        rows = self.panel.get_panel()["conversations"]
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertTrue(row["blocked"])
            self.assertFalse(row.get("destination") or row.get("can_photo"))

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
            self.panel.message_action(ch.id, ch.cc_latest_id.id, "react", "👍", "c" * 32, provider="wuzapi", route_revision=self.evo.generation)
        with self.assertRaises(AccessError):
            self.panel.send_interactive(ch.id, PEER, "e" * 32,
                                        dict(kind="poll", title="Time?", options=["AM", "PM"]), provider="wuzapi", route_revision=self.evo.generation)
        self.assertEqual(len(self.panel.get_messages(ch.id)), 1)

    def test_reconfigured_route_blocks_previous_tab(self):
        for route in (self.wuz, self.evo):
            ch = self._channel(route)
            old = route.generation
            route.allow_send = False
            route.allow_send = True
            self.assertNotEqual(route.generation, old)
            for revision in (None, old):
                with self.assertRaises(UserError):
                    self._send(route, route_revision=revision)
                with self.assertRaises(UserError):
                    self._send(route, text="", upload=dict(name="sample.pdf", raw=PDF), route_revision=revision)
                with self.assertRaises(UserError):
                    self.panel.message_action(ch.id, ch.cc_latest_id.id, "react", "👍", "e" * 32,
                                              route_revision=revision)
                with self.assertRaises(UserError):
                    self.panel.send_interactive(ch.id, PEER, "d" * 32, dict(kind="poll"), route_revision=revision)
            with self.assertRaises(AccessError):
                self.panel.communication(ch.id, PEER, old, "typing")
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

    def test_early_events_follow_verified_aliases_only(self):
        lid = "lid:990000000088"
        media = dict(kind="pdf", name="sample.pdf", mime="application/pdf", base64=b64encode(PDF).decode())
        for route in (self.wuz, self.evo):
            route._event(self._incoming("PAIR", aliases=[lid]))
            for peer, original in ((PEER, lid), (lid, PEER)):
                ref = "EARLY_" + peer.split(":")[0]
                route._event(dict(action="revoke", direction="in", peer=peer, ref=ref))
                route._event(dict(action="ack", direction="out", peer=peer, ref=ref, state="read"))
                document = self._incoming(ref, media=media)
                other = route._event(dict(document, peer="pn:990000000077"))
                msg = route._event(dict(document, peer=original))
                echo = route._event(dict(action="message", direction="out", peer=original, ref=ref, text="Echo"))
                self.assertTrue(msg.cc_revoked)
                self.assertFalse(msg.attachment_ids)
                self.assertEqual(echo.cc_state, "read")
                self.assertFalse(other.cc_revoked)
                self.assertEqual(other._cc_file().raw, PDF)
                row = next(r for r in self.panel.get_messages(msg.cc_channel_id.id) if r["id"] == msg.id)
                self.assertTrue(row["revoked"])
                self.assertFalse(row["media"])
                self.assertFalse(self.env["cc.whatsapp.receipt"].sudo().search_count([
                    ("connection_id", "=", route.connection_id.id), ("ref", "=", ref),
                ]))

    def test_late_verified_link_reconciles_only_matching_pending_events(self):
        lid, phone = "lid:990000000088", "pn:990000000077"
        media = dict(kind="pdf", name="sample.pdf", mime="application/pdf", base64=b64encode(PDF).decode())
        for route in (self.wuz, self.evo):
            route._event(dict(action="revoke", direction="in", peer=phone, ref="DOC"))
            route._event(dict(action="ack", direction="out", peer=phone, ref="ACK", state="read"))
            route._event(dict(action="revoke", direction="in", peer=phone, ref="NEXT"))
            doc = route._event(dict(self._incoming("DOC", media=media), peer=lid))
            other = route._event(self._incoming("DOC"))
            echo = route._event(dict(action="message", direction="out", peer=lid, ref="ACK", text="Echo"))
            self.assertEqual(doc._cc_file().raw, PDF)
            self.assertEqual(echo.cc_state, "accepted")
            if route == self.wuz:
                route._event(dict(self._incoming("PROOF", aliases=[phone]), peer=lid))
            else:
                with patch.object(type(route), "_client"), patch.object(type(route), "_verify"), patch.object(
                        route._protocol, "lookup", return_value=(phone, lid)):
                    self.panel.start_conversation(route.box_id.id, phone[3:])
            self.assertTrue(doc.cc_revoked)
            self.assertFalse(doc._cc_file())
            self.assertEqual(echo.cc_state, "read")
            self.assertFalse(other.cc_revoked)
            self.assertTrue(route._event(dict(self._incoming("NEXT"), peer=lid)).cc_revoked)

    def test_reconcile_committed_race_without_republishing(self):
        receipts = self.env["cc.whatsapp.receipt"].sudo()
        for route in (self.wuz, self.evo):
            media = dict(kind="pdf", name="sample.pdf", mime="application/pdf", base64=b64encode(PDF).decode())
            doc = route._event(self._incoming("RACE", media=media))
            route._remember(route._prefix() + PEER, "in", {"RACE": "revoked", "OTHER": "revoked"})
            route._remember(route._prefix() + PEER, "out", {"RACE": "read"})
            self.env.flush_all()
            receipts._cron_reconcile()
            self.assertTrue(doc.cc_revoked)
            self.assertFalse(doc._cc_file())
            self.assertFalse(route._event(self._incoming("RACE", media=media)))
            self.assertFalse(doc._cc_file())
            self.assertEqual(receipts.search_count([("connection_id", "=", route.connection_id.id)]), 2)
            self.assertTrue(route._event(self._incoming("OTHER")).cc_revoked)

    def test_conflicting_update_cannot_delete_or_acknowledge(self):
        lid, unknown = "lid:990000000088", "lid:990000000077"
        for route in (self.wuz, self.evo):
            route._event(self._incoming("PAIR", aliases=[lid]))
            for peer, alternate in ((PEER, unknown), (unknown, PEER)):
                ref = "BAD_" + peer.split(":")[0]
                delete = dict(action="revoke", direction="in", peer=peer, aliases=[alternate], ref=ref)
                ack = dict(delete, action="ack", direction="out", state="read")
                route._event(delete)
                route._event(ack)
                self.assertFalse(self.env["cc.whatsapp.receipt"].sudo().search_count([
                    ("connection_id", "=", route.connection_id.id), ("ref", "=", ref),
                ]))
                msg = route._event(dict(self._incoming(ref), peer=lid))
                echo = route._event(dict(action="message", direction="out", peer=lid, ref=ref, text="Echo"))
                route._event(delete)
                route._event(ack)
                self.assertFalse(msg.cc_revoked)
                self.assertEqual(echo.cc_state, "accepted")
                route._event(dict(ack, peer=PEER, aliases=[lid]))
                self.assertEqual(echo.cc_state, "read")
                self.assertEqual(set(route._addresses(msg.cc_channel_id)), {route._prefix() + k for k in (PEER, lid)})

    def test_conflicting_alias_cannot_consume_early_deletion(self):
        lid = "lid:990000000088"
        for route in (self.wuz, self.evo):
            route._event(dict(self._incoming("OTHER"), peer=lid))
            route._event(dict(action="revoke", direction="in", peer=PEER, ref="CONFLICT"))
            with self.assertRaises(AddressConflict):
                route._event(self._incoming("CONFLICT", aliases=[lid]))
            self.assertFalse(route._event(dict(self._incoming("CONFLICT"), peer=lid)).cc_revoked)
            self.assertTrue(route._event(self._incoming("CONFLICT")).cc_revoked)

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
