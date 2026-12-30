# License AGPL-3.0-or-later
import base64
import os
from contextlib import nullcontext
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import requests
from PIL import Image

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.sql_db import db_connect
from odoo.tests.common import new_test_user

from odoo.addons.contact_center_whatsapp.waha.gows import group_key, peer_prefix
from odoo.addons.contact_center_whatsapp.waha.group_tools import _dispatch_group, _picture
from odoo.addons.contact_center_whatsapp.waha.transport import Client, Unconfirmed
from .test_waha import WahaCase


class TestGroupTools(WahaCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.manager = new_test_user(
            cls.env, login="group_change",
            groups="contact_center.group_agent,contact_center.group_manager",
        )
        cls.box.write({"user_ids": [(4, cls.manager.id)]})
        cls.route.allow_send = True
        prefix = peer_prefix(cls.owner) + group_key("12090007@g.us")
        policy = cls.env["cc.group"].sudo().create(dict(
            box_id=cls.box.id, key=prefix, name="Team", mode="reply",
        ))
        cls.policy = cls.route._cc_bind_group(policy)
        speaker, _changed = cls.policy._speaker(
            {prefix + "/lid:123456", prefix + "/pn:990000000002"}, "Maria Silva"
        )
        cls.channel = cls.box._receive(
            prefix, "Team", "Hello", "m1", group=True, participant=speaker.guest_id
        ).cc_channel_id
        cls.panel = cls.box.with_user(cls.agent)
        cls.panel.perform(cls.channel.id, "join")
        cls.admin = cls.route.connection_id.with_user(cls.manager)

    def setUp(self):
        super().setUp()
        self.people = [
            dict(id="123456@lid", pn="990000000002@c.us", role="participant"),
            dict(id="123457@lid", role="participant"),
            dict(id=self.owner, role="superadmin"),
        ]
        flags = {"CC_WAHA_" + name + "_" + self.route.route_id.upper(): "1"
                 for name in ("MENTIONS", "PHOTOS", "GROUP_ADMIN")}
        flags.update({self.route.api_ref: "fixture", self.route.origin_ref: self.server.url})
        for ctx in (patch.dict(os.environ, flags), patch.object(Client, "request", side_effect=self.get)):
            self.http = ctx.start()
            self.addCleanup(ctx.stop)

    def get(self, path, **kw):
        if path == "/api/sessions/fixture":
            return {"name": "fixture", "status": "WORKING", "me": {"id": self.owner}}
        if path == "/api/fixture/groups/12090007%40g.us/participants/v2":
            self.assertIs(kw["expected"], list)
            return self.people
        if path == "/api/contacts/check-exists?phone=990000000005&session=fixture":
            return dict(numberExists=True, chatId="123459@lid", pn="990000000005@c.us")
        if path == "/api/contacts/profile-picture?contactId=123456%40lid&session=fixture":
            return dict(profilePictureURL="https://pps.whatsapp.net/test")
        if path.endswith("/picture"):
            return dict(url="https://unexpected.invalid/test")
        self.fail("Unexpected request")

    def test_explicit_scoped_choices_and_native_payload(self):
        row = self.panel.get_panel()["conversations"][0]
        self.assertTrue(row["mentions"] and row["can_photo"])
        self.http.assert_not_called()
        choices = self.panel.group_people(self.channel.id)
        self.assertEqual([r["tag"] for r in choices], ["@Maria_Silva"])
        self.assertNotIn("990000000002", str(choices))
        self.assertNotIn("123456@", str(choices))
        data = dict(key="a" * 32, text="Olá @Maria_Silva! @Maria_Silva_2", mentions=[choices[0]["key"]],
                    route_revision=self.route.generation)
        self.panel.perform(self.channel.id, "send", data)
        msg = self.channel.cc_latest_id
        self.panel.perform(self.channel.id, "send", data)
        self.assertEqual(self.channel.cc_latest_id, msg)
        with self.assertRaises(ValidationError):
            self.panel.perform(self.channel.id, "send", dict(data, mentions=[]))
        payload, _peers = self._reserve(msg)
        self.assertEqual(payload["chatId"], self.policy.jid)
        self.assertEqual(payload["mentions"], ["990000000002@c.us"])
        self.assertEqual(payload["text"], "Olá @990000000002! @Maria_Silva_2")
        self.assertEqual(msg._plain(), data["text"])

    def test_reject_recipient_change_before_reservation(self):
        key = self.panel.group_people(self.channel.id)[0]["key"]
        data = dict(key="b" * 32, text="@Maria_Silva", mentions=[key],
                    route_revision=self.route.generation)
        for choices in (["990000000002@c.us"], [key, key]):
            with self.assertRaises(ValidationError):
                self.panel.perform(self.channel.id, "send", dict(data, mentions=choices))
        self.panel.perform(self.channel.id, "send", data)
        msg = self.channel.cc_latest_id
        self.people[0]["pn"] = "990000000003@c.us"
        self.assertFalse(self._reserve(msg))
        self.assertFalse(msg.cc_external_id)
        self.assertEqual(msg.cc_state, "failed")

    def test_disabled_features_and_read_only_group(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertNotIn("mentions", self.panel.get_panel()["conversations"][0])
            self.assertNotIn("can_admin", self.admin.group_options())
            with self.assertRaises(AccessError):
                self.panel.profile_photo(self.channel.id)
            with self.assertRaises(AccessError):
                self.admin.change_group("create", "", "New", "990000000005", "a" * 32, True)
        self.policy.mode = "receive"
        with self.assertRaises(AccessError):
            self.panel.group_people(self.channel.id)
        with self.assertRaises(AccessError):
            self.admin.change_group("subject", self.policy.jid, "New", "", "b" * 32, True)
        self.http.assert_not_called()

    def test_photo_in_progress_skips_http(self):
        key = self.panel.group_people(self.channel.id, photo=True)[0]["key"]
        self.http.reset_mock()
        with db_connect(self.env.cr.dbname).cursor() as other:
            other.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))",
                          [f"cc.photo:{self.channel.id}:{key}"])
            self.assertTrue(other.fetchone()[0])
            with self.assertRaisesRegex(UserError, "consultada"):
                self.panel.profile_photo(self.channel.id, key)
            with self.assertRaises(AccessError):
                self.panel.profile_photo(self.channel.id, "invalid")
            self.http.assert_not_called()
            # The group picture is a separate target, even in the same channel.
            with self.assertRaises(UserError):
                self.panel.profile_photo(self.channel.id)
            self.assertTrue(self.http.called)

    def _mock_local_photo(self):
        data = BytesIO()
        Image.new("RGB", (320, 160), color="red").save(data, "PNG")
        encoded = base64.b64encode(data.getvalue()).decode()

        def get(path, **kw):
            if path.endswith("/picture") or path.startswith("/api/contacts/profile-picture?"):
                return dict(cc_photo=encoded)
            return self.get(path, **kw)

        self.http.side_effect = get

    def test_group_avatar_requires_policy_and_expires_without_http(self):
        self._mock_local_photo()
        cid = self.channel.id
        self.panel.profile_photo(cid)
        self.http.reset_mock()
        url = self.panel.get_panel(filters={})["conversations"][0]["avatar"]
        version = url.rsplit("/", 1)[1]
        with Image.open(BytesIO(base64.b64decode(self.panel._avatar_bytes(cid, version)))) as thumb:
            self.assertEqual(thumb.size, (96, 48))
        cache = self.env["cc.waha.avatar"]
        with self.assertRaises(AccessError):
            cache.with_user(self.agent).search([])
        with patch.dict(os.environ, {"CC_WAHA_PHOTOS_" + self.route.route_id.upper(): "0"}):
            self.assertNotIn("avatar", self.panel.get_panel(filters={})["conversations"][0])
            with self.assertRaises(AccessError):
                self.panel._avatar_bytes(cid, version)
        with patch.object(fields.Datetime, "now", return_value=fields.Datetime.now() + timedelta(days=2)):
            self.assertFalse(self.panel._avatar_bytes(cid, version))
            self.assertNotIn("avatar", self.panel.get_panel(filters={})["conversations"][0])
            cache._expire_avatars()
        self.assertFalse(cache.sudo().search([("channel_id", "=", cid)]))
        self.http.assert_not_called()

    def test_cached_photo_cannot_follow_route_or_disabled_group(self):
        self._mock_local_photo()
        cid = self.channel.id
        self.panel.profile_photo(cid)
        version = self.panel.get_panel(filters={})["conversations"][0]["avatar"].rsplit("/", 1)[1]
        self.http.reset_mock()
        self.route.allow_send = False
        self.assertFalse(self.panel._avatar_bytes(cid, version))
        self.assertNotIn("avatar", self.panel.get_panel(filters={})["conversations"][0])
        self.box.group_policy = "none"
        with self.assertRaises(AccessError):
            self.panel._avatar_bytes(cid, version)
        self.http.assert_not_called()

    def test_direct_avatar_version_revocation_and_link(self):
        self._mock_local_photo()
        ch = self.process(self.event(alt=None)).cc_channel_id
        self.panel.profile_photo(ch.id)
        row = self.panel.get_panel(filters={"kind": "direct"})["conversations"][0]
        version = row["avatar"].rsplit("/", 1)[1]
        self.assertTrue(self.panel._avatar_bytes(ch.id, version))
        self.assertFalse(self.panel._avatar_bytes(self.channel.id, version))
        self.panel.profile_photo(ch.id)
        self.assertFalse(self.panel._avatar_bytes(ch.id, version))
        version = self.panel.get_panel(filters={"kind": "direct"})["conversations"][0]["avatar"].rsplit("/", 1)[1]
        partner = self.env["res.partner"].create({"name": "Local contact"})
        ch.sudo().cc_partner_id = partner
        self.assertFalse(self.panel._avatar_bytes(ch.id, version))
        self.panel.profile_photo(ch.id)
        self.assertFalse(partner.image_128)
        self.assertNotIn("avatar", self.panel.get_panel(filters={"kind": "direct"})["conversations"][0])
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.panel._avatar_bytes(ch.id, version)

    def test_photo_never_returns_a_remote_url(self):
        key = self.panel.group_people(self.channel.id, photo=True)[0]["key"]
        data = BytesIO()
        Image.new("RGB", (600, 300)).save(data, "PNG")
        with patch.object(requests, "get") as fetch:
            with self.assertRaises(UserError):
                self.panel.profile_photo(self.channel.id)
            fetch.assert_not_called()
            response = fetch.return_value.__enter__.return_value
            response.status_code = 200
            response.headers = {}
            response.raw = BytesIO(data.getvalue())
            photo = self.panel.profile_photo(self.channel.id, key)
            self.assertFalse(self.env["cc.waha.avatar"].sudo().search([("channel_id", "=", self.channel.id)]))
            with Image.open(BytesIO(base64.b64decode(photo))) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (384, 192)))
            self.assertIs(fetch.call_args[1]["allow_redirects"], False)
            response.raw = BytesIO(b"x" * (1024 * 1024 + 10))
            with self.assertRaises(Unconfirmed):
                _picture(dict(url="https://pps.whatsapp.net/large"), "url")

    def test_pause_rejects_queued_group_change_and_new_requests(self):
        self.admin.change_group("subject", self.policy.jid, "New", "", "e" * 32, True)
        item = self.env["cc.waha.group.change"].sudo().search([("user_id", "=", self.manager.id)])
        self.assertEqual(item.state, "pending")
        self.box.group_policy = "none"
        self.assertNotIn("can_admin", self.admin.group_options())
        with self.assertRaises(AccessError):
            self.admin.change_group("create", "", "New", "990000000005", "d" * 32, True)
        self.box.group_policy = "selected"
        self.assertEqual(item.state, "failed")
        with self.assertRaises(AccessError):
            item._actor()
        self.http.assert_not_called()

    def test_admin_requires_confirmation_remote_role_and_intent_key(self):
        params = ("promote", self.policy.jid, "", "990000000002", "c" * 32)
        with self.assertRaises(ValidationError):
            self.admin.change_group(*params, False)
        with self.assertRaises(AccessError):
            self.route.connection_id.with_user(self.agent).change_group(*params, True)
        for _ in range(2):
            self.assertEqual(self.admin.change_group(*params, True), "pending")
        self.http.assert_not_called()
        item = self.env["cc.waha.group.change"].sudo().search([("user_id", "=", self.manager.id)])
        self.assertEqual(len(item), 1)
        _client, path, body, method = item._prepare("", params[3])
        self.assertEqual(path, "/api/fixture/groups/12090007%40g.us/admin/promote")
        self.assertEqual(body, dict(participants=[dict(id="123456@lid")]))
        self.assertEqual(method, "POST")
        self.people[-1]["role"] = "participant"
        with self.assertRaises(AccessError):
            item._prepare("", params[3])
        self.policy.mode = "off"
        with self.assertRaises(AccessError):
            item._actor()

    def test_create_once_even_when_remote_answer_is_uncertain(self):
        self.admin.change_group("create", "", "New", "990000000005", "d" * 32, True)
        item = self.env["cc.waha.group.change"].sudo().search([("user_id", "=", self.manager.id)])
        calls = []

        def remote(path, body=None, **kw):
            if body:
                calls.append((path, body, item.state))
                raise Unconfirmed()
            return self.get(path, **kw)

        self.http.side_effect = remote
        registry = SimpleNamespace(cursor=lambda: nullcontext(self.env.cr))
        _dispatch_group(registry, item.id, "New", "990000000005")
        self.assertEqual(calls, [
            ("/api/fixture/groups", dict(name="New", participants=[dict(id="990000000005@c.us")]), "unknown")
        ])
        self.assertEqual(item.state, "unknown")
        self.assertEqual(self.admin.change_group("create", "", "New", "990000000005", "d" * 32, True), "unknown")
        with self.assertRaises(UserError):
            self.admin.change_group("create", "", "New", "990000000005", "e" * 32, True)
        self.assertEqual(self.admin.group_options()["result"], "unknown")

    def test_relay_image_is_validated_locally_without_network(self):
        data = BytesIO()
        Image.new("RGB", (128, 32)).save(data, "PNG")
        encoded = base64.b64encode(data.getvalue()).decode()
        with patch.object(requests, "get") as fetch:
            self.assertFalse(_picture(dict(cc_photo=False), "url"))
            thumbnail = _picture(dict(cc_photo=encoded), "profilePictureURL")
            with Image.open(BytesIO(base64.b64decode(thumbnail))) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (128, 32)))
            for bad in ("<svg>", "AA==", "A" * 1_500_000):
                with self.assertRaises(Unconfirmed):
                    _picture(dict(cc_photo=bad), "url")
            fetch.assert_not_called()

    def test_subject_requires_readback_from_the_same_group(self):
        self.admin.change_group("subject", self.policy.jid, "New", "", "f" * 32, True)
        item = self.env["cc.waha.group.change"].sudo().search([("user_id", "=", self.manager.id)])
        calls = []

        def remote(path, body=None, **kw):
            if body:
                calls.append((path, body, kw["method"]))
                return True
            if path == "/api/fixture/groups/12090007%40g.us":
                return dict(JID=self.policy.jid, Name="New")
            return self.get(path, **kw)

        self.http.side_effect = remote
        registry = SimpleNamespace(cursor=lambda: nullcontext(self.env.cr))
        _dispatch_group(registry, item.id, "New", "")
        self.assertEqual(calls, [
            ("/api/fixture/groups/12090007%40g.us/subject", dict(subject="New"), "PUT")
        ])
        self.assertEqual(item.state, "accepted")
        self.assertEqual(self.policy.name, "New")
        self.assertEqual(self.channel.name, "New")
