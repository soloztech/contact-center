# License AGPL-3.0-or-later
from datetime import timezone
import os
from unittest.mock import Mock, patch

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user


ROOM = "123456-7890@g.us"
DEST = "group:123456-7890"
VISITOR = "990000000099@s.whatsapp.net"


@tagged("post_install", "-at_install")
class TestAdapterGroups(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        http = patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP"))
        http.start()
        cls.addClassCleanup(http.stop)
        user = new_test_user(cls.env, login="group_operator",
                             groups="contact_center.group_agent,contact_center.group_manage_groups")
        cls.panel = cls.env["cc.inbox"].with_user(user)
        cls.routes = []
        for i, provider in enumerate(("wuzapi", "evolution")):
            server = cls.env["cc.server"].sudo().create(
                dict(provider=provider, name="Test", url="https://example.invalid")
            )
            box = cls.env["cc.inbox"].sudo().create(dict(name=provider, user_ids=[(4, user.id)]))
            cls.routes.append(cls.env[f"cc.{provider}.connection"].sudo().create(dict(
                box_id=box.id, server_id=server.id, owner=f"99000000000{i}", enabled=True, allow_send=True,
                session=provider, instance_id="fixture",
            )))

    def _incoming(self, route):
        stamp = fields.Datetime.now().replace(tzinfo=timezone.utc)
        if route._provider == "wuzapi":
            info = dict(Chat=ROOM, IsGroup=True, Sender=VISITOR, IsFromMe=False, PushName="Eva",
                        Timestamp=stamp.isoformat(), ID="G1")
            packet = dict(type="Message", instanceName=route.session, userID=route.instance_id,
                          event=dict(Info=info, Message={"conversation": "Test"}))
        else:
            key = dict(id="G1", fromMe=False, remoteJid=ROOM, participant=VISITOR)
            packet = dict(instance=route.session, event="messages.upsert", sender=route.owner + "@s.whatsapp.net",
                          data=dict(key=key, instanceId=route.instance_id, pushName="Eva",
                                    messageTimestamp=int(stamp.timestamp()), message={"conversation": "Test"}))
        row, = route._protocol.decode(packet, route.session, route.owner, instance_id=route.instance_id)
        return row

    def _call(self, method, path, body=None):
        if path == "/group/list":
            return dict(success=True, data=dict(Groups=[dict(JID=ROOM, Name="Room")]))
        if path == "/group/fetchAllGroups/evolution?getParticipants=false":
            return [dict(id=ROOM, subject="Room")]
        if path == "/group/info?groupJID=123456-7890%40g.us":
            return dict(success=True, data=dict(JID=ROOM, Name="Room", Participants=[
                dict(JID=VISITOR, IsAdmin=True), dict(JID="991122334455@lid")]))
        if path == "/group/findGroupInfos/evolution?groupJid=123456-7890%40g.us":
            return dict(id=ROOM, subject="Room", participants=[
                dict(id=VISITOR, admin="admin"), dict(id="991122334455@lid")])
        if path == "/user/avatar":
            self.assertEqual(body["Phone"], ROOM)
            return dict(success=True, data=dict(URL="https://unsafe.invalid/fake"))
        if path == "/chat/fetchProfilePictureUrl/evolution":
            self.assertEqual(body["number"], ROOM)
            return dict(wuid=ROOM, profilePictureUrl="https://unsafe.invalid/fake")
        self.fail("Unexpected provider request")

    def _waha(self, route):
        route.box_id.group_policy = "all"
        server = self.env["cc.server"].sudo().create(dict(
            provider="waha", name="Test", url="https://example.invalid",
        ))
        return self.env["cc.waha.connection"].sudo().create(dict(
            box_id=route.box_id.id, server_id=server.id, owner=route.owner + "@c.us",
            session=route._provider, enabled=True, allow_send=False,
        ))

    def _handover(self, waha_first):
        for route in self.routes:
            wa = self._waha(route)
            event = self._incoming(route)
            author = event["author"]

            def receive(source, ref, speaker):
                if source == route:
                    return route._event(dict(event, ref=ref, author=speaker))
                return wa._apply_event(dict(
                    action="message.any", native_id=ref, direction="in", occurred_at=fields.Datetime.now(),
                    remote=route._prefix() + DEST, group_jid=ROOM, speakers=[speaker], name="Eva", text="Test",
                ))

            if waha_first:
                route.allow_send = False
                wa.allow_send = True
            first, second = (wa, route) if waha_first else (route, wa)
            original = receive(first, "G1", author)
            first.allow_send = False
            second.allow_send = True
            self.assertFalse(receive(second, "G1", author))
            self.assertEqual(original.cc_connection_id, first.connection_id)
            other = receive(second, "G1", "pn:990000000088")
            self.assertEqual(other.cc_channel_id, original.cc_channel_id)
            self.assertNotEqual(other.author_guest_id, original.author_guest_id)
            self.assertEqual(receive(second, "G2", author).author_guest_id, original.author_guest_id)
            self.assertEqual(self.env["mail.message"].sudo().search_count([
                ("cc_channel_id", "=", original.cc_channel_id.id), ("cc_external_id", "=", "G1"),
            ]), 2)

    def test_group_handover_from_waha(self):
        self._handover(True)

    def test_group_handover_to_waha(self):
        self._handover(False)

    def test_group_rejects_conflicting_participants(self):
        route = self.routes[0]
        wa = self._waha(route)
        event = self._incoming(route)
        pn = route._event(event)
        lid = route._event(dict(event, author="lid:990000000099"))
        self.assertNotEqual(pn.author_guest_id, lid.author_guest_id)
        group = wa._admit_group(ROOM, fields.Datetime.now())
        key = group.policy_id.key + "/"
        keys = {key + event["author"], key + "lid:990000000099"}
        with self.assertRaises(ValidationError):
            group._speaker(keys, "Eva")
        person, _ = group._speaker({key + event["author"]}, "Eva")
        self.assertEqual(person.guest_id, pn.author_guest_id)
        with self.assertRaises(ValidationError):
            group._speaker(keys)
        self.assertFalse(person.lid)

    def test_policy_before_content_and_distinct_authors(self):
        for route in self.routes:
            box = route.box_id
            event = self._incoming(route)
            self.assertEqual((event["peer"], event["author"]), (DEST, "pn:990000000099"))
            self.assertFalse(route._event(event))
            self.assertFalse(box._group_record(route._prefix() + DEST))
            box.group_policy = "all"
            self.assertFalse(route._event(dict(event, timestamp=1)))
            event = self._incoming(route)
            msg = route._event(event)
            self.assertTrue(msg.cc_channel_id.cc_is_group)
            self.assertEqual(route._event(event), msg)
            other = route._event(dict(event, author="lid:9988112233"))
            self.assertNotEqual(other.author_guest_id, msg.author_guest_id)
            self.assertEqual(other.cc_channel_id, msg.cc_channel_id)
            ch = msg.cc_channel_id
            self.panel.perform(ch.id, "join")
            with self.assertRaises(AccessError):
                self.panel.perform(ch.id, "send", dict(key="a" * 32, destination=DEST, route_revision=route.generation, text="Test"))
            box.group_policy = "except"
            self.panel.set_group_access(box.id, route._prefix() + DEST, "off", "except", "auto", channel_id=ch.id)
            self.assertFalse(route._event(dict(event, ref="BLOCK")))
            with self.assertRaises(AccessError):
                self.panel.group_participants(ch.id)
            box.group_policy = "none"
            self.assertEqual(self.panel.group_directory(box.id)["rows"], [])
            self.assertFalse(route._event(dict(event, ref="OFF")))

    def test_directory_mentions_photo_and_cancellation(self):
        for i, route in enumerate(self.routes):
            box = route.box_id
            with patch.object(type(route), "_client", return_value=self._call), \
                    patch.object(type(route), "_verify"), patch.object(type(route), "_schedule") as schedule:
                directory = self.panel.group_directory(box.id)
                row, = directory["rows"]
                self.assertEqual(row["key"], route._prefix() + DEST)
                self.panel.set_group_access(box.id, row["key"], "reply", "selected", "auto")
                ch = route._event(self._incoming(route)).cc_channel_id
                self.panel.perform(ch.id, "join")
                current = next(r for r in self.panel.get_panel()["conversations"] if r["id"] == ch.id)
                self.assertEqual(current["destination"], DEST)
                self.assertTrue(current["mentions"])
                members = self.panel.group_participants(ch.id)["items"]
                self.assertEqual(members[0], dict(role="admin", name="Eva"))
                self.assertNotIn("991122334455", str(members))
                choice, = self.panel.group_people(ch.id)
                self.assertEqual(set(choice), {"key", "name", "tag"})
                self.assertNotIn("990000000099", str(choice))
                with self.assertRaises(AccessError):
                    self.panel.profile_photo(ch.id)
                key = f"CC_{route._provider.upper()}_PHOTOS_{route.route_id.upper()}"
                with patch.dict(os.environ, {key: "1"}), self.assertRaises(UserError):
                    self.panel.profile_photo(ch.id)
                text = "Hello " + choice["tag"]
                self.panel.perform(ch.id, "send", dict(key=str(i) * 32, destination=DEST, route_revision=route.generation, text=text,
                                                      mentions=[choice["key"]]))
                schedule.assert_called_once()
                msg = ch.cc_latest_id
                wire, targets = route._mention_targets(self._call, msg, text)
                self.assertEqual(targets, [VISITOR])
                call = Mock(return_value=dict(success=True, data=dict(Id="RESERVED")) if route._reserve_id else
                            dict(instanceId=route.instance_id, key=dict(remoteJid=ROOM, id="NEW", fromMe=True)))
                route._protocol.send(call, route.session, DEST, wire, None, None,
                                     "RESERVED" if route._reserve_id else False,
                                     instance_id=route.instance_id, mentions=targets)
                body = call.call_args.args[2]
                if route._reserve_id:
                    self.assertEqual(body["ContextInfo"]["MentionedJID"], targets)
                    with self.assertRaises(UserError):
                        self.panel.perform(ch.id, "send", dict(key="d" * 32, destination=DEST, route_revision=route.generation, text="@everyone"))
                else:
                    self.assertEqual(body["mentioned"], targets)
                self.panel.set_group_access(box.id, row["key"], "receive", "selected", "reply", channel_id=ch.id)
                self.assertEqual(msg.cc_state, "failed")
                self.assertFalse(route._reserve(msg))
                msg._cc_expire_content()
                self.assertFalse(msg.cc_wa_mention_keys)

    def test_access_lost_after_mention_lookup(self):
        for i, route in enumerate(self.routes):
            box = route.box_id
            box.group_policy = "all"
            ch = route._event(self._incoming(route)).cc_channel_id
            box._group_record(route._prefix() + DEST).write(dict(mode="reply"))
            self.panel.perform(ch.id, "join")
            with patch.object(type(route), "_client", return_value=self._call), \
                    patch.object(type(route), "_verify"), patch.object(type(route), "_schedule"):
                choice, = self.panel.group_people(ch.id)
                text = "Hi " + choice["tag"]
                self.panel.perform(ch.id, "send", dict(key=str(i) * 32, destination=DEST, route_revision=route.generation, text=text,
                                                       mentions=[choice["key"]]))
                msg = ch.cc_latest_id
                self.assertEqual(route._mention_targets(self._call, msg, text)[1], [VISITOR])
                self.panel.perform(ch.id, "leave")
                self.assertFalse(route._reserve(msg))
                self.assertEqual(msg.cc_state, "failed")
                self.assertFalse(msg.cc_external_id)
