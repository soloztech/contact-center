# License AGPL-3.0-or-later
"""Direct chats with both transports installed. Block every external HTTP request."""
from unittest.mock import Mock, patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from odoo.addons.contact_center_whatsapp.wire import Invalid


PEER = "pn:990000000099"
JID = PEER[3:] + "@s.whatsapp.net"
STAMP = 1798100000123
POLL = dict(kind="poll", title="Choose", options=["A", "B"], multiple=True)


@tagged("post_install", "-at_install")
class TestAdapterActions(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        stop = patch("requests.sessions.Session.request", side_effect=AssertionError("No HTTP"))
        network = stop.start()
        cls.addClassCleanup(stop.stop)
        cls.addClassCleanup(network.assert_not_called)
        user = new_test_user(cls.env, login="cc_action_test", groups="contact_center.group_agent")
        cls.panel = cls.env["cc.inbox"].with_user(user)
        cls.routes = []
        for provider, owner in (("wuzapi", "990000000008"), ("evolution", "990000000009")):
            server = cls.env["cc.server"].sudo().create(
                dict(provider=provider, name="Test", url="https://example.invalid")
            )
            box = cls.env["cc.inbox"].sudo().create(dict(name=provider, user_ids=[(4, user.id)]))
            route = cls.env["cc.%s.connection" % provider].sudo().create(dict(
                box_id=box.id, server_id=server.id, owner=owner, session=provider, instance_id=owner,
                enabled=True, allow_send=True,
            ))
            msg = route._event(dict(action="message", peer=PEER, direction="in", ref="FIRST", name="Guest", text="Hi"))
            cls.panel.perform(msg.cc_channel_id.id, "join")
            cls.routes.append((route, msg))

    def test_reaction_guard_and_reservation(self):
        Intent = self.env["cc.whatsapp.reaction"].sudo()
        for index, (route, msg) in enumerate(self.routes):
            key = str(index) * 32
            ch = msg.cc_channel_id
            args = ch.id, msg.id, "react", "👍", key
            with self.assertRaises(AccessError):
                self.panel.message_action(*args, provider="waha", route_revision=route.generation)
            with patch.object(type(Intent), "_schedule") as schedule:
                for _ in range(2):
                    self.assertEqual(self.panel.message_action(*args, route_revision=route.generation), "pending")
                schedule.assert_called_once()
            item = Intent.search([("message_id", "=", msg.id)]).ensure_one()
            if index:
                self.panel.perform(ch.id, "leave")
                self.assertFalse(item._reserve())
                self.assertEqual(item.state, "failed")
            else:
                self.assertEqual(item._reserve(), (PEER, "FIRST", False, "👍"))
                self.assertEqual(item.state, "unknown")
                self.assertFalse(item._reserve())
                self.assertEqual(self.panel.message_action(*args, route_revision=route.generation), "unknown")
            msg._cc_expire_content()
            self.assertFalse(item.exists())

    def test_reaction_event_order_and_protocol(self):
        for route, msg in self.routes:
            api = route._protocol
            uid = route.instance_id
            if route._provider == "wuzapi":
                key = dict(remoteJID=route.owner + "@s.whatsapp.net", ID="FIRST", fromMe=True)
                event = dict(Info=dict(ID="SECOND", Chat=JID, Sender=JID, IsFromMe=False, IsGroup=False),
                             Message=dict(reactionMessage=dict(key=key, text="👍", senderTimestampMS=STAMP)))
                data = dict(type="Message", instanceName=route.session, userID=uid, event=event)
                client = Mock(return_value=dict(success=True, data=dict(Id="FIRST", Timestamp=STAMP // 1000)))
            else:
                key = dict(remoteJid=JID, id="FIRST", fromMe=False)
                row = dict(instanceId=uid, key=dict(key, id="SECOND"),
                           message=dict(reactionMessage=dict(key=key, text="👍", senderTimestampMs=STAMP)))
                data = dict(instance=route.session, sender=route.owner + "@s.whatsapp.net",
                            event="messages.upsert", data=row)
                client = Mock(return_value=dict(row, key=dict(row["key"], fromMe=True)))
            item, = api.decode(data, route.session, route.owner, instance_id=uid)
            self.assertEqual((item["target"], item["direction"]), ("in", "in"))
            for _ in range(2):
                route._event(item)
            ch = msg.cc_channel_id
            row, = self.panel.get_messages(ch.id)
            self.assertTrue(row["can_react"])
            self.assertEqual(row["reactions"][0]["emoji"], "👍")
            route._event(dict(item, stamp=STAMP + 1, emoji=""))
            route._event(item)
            self.assertFalse(self.panel.get_messages(ch.id)[0]["reactions"])
            self.assertEqual(ch.cc_latest_id, msg)
            stamp = api.actions.react(client, route.session, PEER, "FIRST", False, "👍", uid)
            self.assertEqual(stamp // 1000, STAMP // 1000)
            self.assertEqual(client.call_count, 1)
            with self.assertRaises(Invalid):
                api.actions.react(client, route.session, "group:123", "FIRST", False, "👍", uid)
            self.assertEqual(client.call_count, 1)

    def test_forward_same_provider_only(self):
        for index, (route, msg) in enumerate(self.routes):
            peer = "pn:990000000077"
            second = route._event(dict(action="message", peer=peer, direction="in", ref="SECOND", text="New"))
            other = second.cc_channel_id
            self.panel.perform(other.id, "join")
            target = dict(id=other.id, destination=peer, box_id=other.cc_box_id.id,
                          box=other.cc_box_id.name, group=False, name=other.name,
                          source_revision=route.generation, route_revision=route.generation)
            args = "Hi", False, target, str(index) * 32
            for field in ("source_revision", "route_revision"):
                with self.assertRaises(UserError):
                    self.panel.forward_message(msg.cc_channel_id.id, msg.id, "Hi", False,
                                               dict(target, **{field: "stale"}), args[-1])
            wrong_route, wrong = self.routes[1-index]
            with self.assertRaises(AccessError):
                self.panel.forward_message(wrong.cc_channel_id.id, wrong.id, "Hi", False,
                                           dict(target, source_revision=wrong_route.generation), args[-1])
            with patch.object(type(route), "_schedule") as schedule:
                for _ in range(2):
                    self.panel.forward_message(msg.cc_channel_id.id, msg.id, *args)
                schedule.assert_called_once()
            self.assertEqual(other.cc_latest_id._cc_text(), "Hi")

    def test_polls_reserve_and_expire(self):
        (wuz, first), (evo, second) = self.routes
        panel = self.panel
        ch = second.cc_channel_id
        key = "a" * 32
        with self.assertRaises(UserError):
            panel.send_interactive(first.cc_channel_id.id, PEER, key, dict(POLL, multiple=False), route_revision=wuz.generation)
        with self.assertRaises(UserError):
            panel.send_interactive(ch.id, PEER, key, dict(POLL, options=["A", "a"]), route_revision=evo.generation)
        with patch.object(type(evo), "_schedule") as schedule:
            for _ in range(2):
                self.assertEqual(panel.send_interactive(ch.id, PEER, key, POLL, route_revision=evo.generation), "pending")
            schedule.assert_called_once()
            with self.assertRaises(UserError):
                panel.send_interactive(ch.id, PEER, key, dict(POLL, multiple=False), route_revision=evo.generation)
        msg = ch.cc_latest_id
        self.assertEqual(evo._reserve(msg)[3], POLL)
        self.assertFalse(evo._reserve(msg))
        client = Mock(return_value=dict(instanceId=evo.instance_id, key=dict(id="VOTE", fromMe=True, remoteJid=JID)))
        native = evo._protocol.send(client, evo.session, PEER, "Choose", None, POLL, False, instance_id=evo.instance_id)
        client.assert_called_once_with("POST", "/message/sendPoll/evolution",
                                       dict(number=JID, name="Choose", values=["A", "B"], selectableCount=0))
        evo._confirm(msg, native)
        row = panel.get_messages(ch.id)[-1]
        self.assertTrue(row["poll"]["untracked"])
        self.assertFalse(row["poll"]["can_vote"] or row["forwardable"] or row["quotable"])
        msg._cc_expire_content()
        self.assertFalse(msg.cc_wa_poll)
        client = Mock(return_value=dict(success=True, data=dict(Id="SEND")))
        wuz._protocol.send(client, wuz.session, "group:12345", "Choose", None,
                           dict(POLL, multiple=False), "SEND", instance_id=wuz.instance_id)
        client.assert_called_once_with("POST", "/chat/send/poll",
                                       dict(group="12345@g.us", header="Choose", options=["A", "B"], Id="SEND"))

    def test_observe_keeps_controls_read_only_and_clears_on_revoke(self):
        route, first = self.routes[1]
        ch = first.cc_channel_id
        msg = route._event(dict(action="message", direction="in", peer=PEER, ref="POLL",
                                name="Guest", text=POLL["title"], poll=POLL))
        route._event(dict(action="react", direction="in", peer=PEER, ref="POLL",
                          target="in", stamp=STAMP, emoji="👍"))
        Intent = self.env["cc.whatsapp.reaction"].sudo()
        with patch.object(type(Intent), "_schedule"):
            self.panel.message_action(ch.id, first.id, "react", "👍", "e" * 32, route_revision=route.generation)
        item = Intent.search([("message_id", "=", first.id)]).ensure_one()
        route.allow_send = False
        row = self.panel.get_messages(ch.id)[-1]
        self.assertEqual([o["name"] for o in row["poll"]["options"]], POLL["options"])
        self.assertEqual(row["reactions"][0]["emoji"], "👍")
        self.assertFalse(row.get("can_react") or row["quotable"] or row["forwardable"])
        route.allow_send = True
        self.assertFalse(item._reserve())
        self.assertEqual(item.state, "failed")
        route._event(dict(action="revoke", direction="in", peer=PEER, ref="POLL"))
        self.assertTrue(msg.cc_revoked)
        self.assertFalse(msg.cc_wa_poll or msg.cc_wa_reactions)
