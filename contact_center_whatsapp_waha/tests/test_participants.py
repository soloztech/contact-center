# License AGPL-3.0-or-later
import os
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError

from odoo.addons.contact_center_whatsapp.waha.gows import group_key, peer_prefix
from odoo.addons.contact_center_whatsapp.waha.transport import Client, Unconfirmed
from .test_waha import WahaCase


class TestParticipants(WahaCase):
    def setUp(self):
        super().setUp()
        group = "12090007@g.us"
        prefix = peer_prefix(self.owner) + group_key(group)
        policy = self.env["cc.group"].sudo().create(dict(
            box_id=self.box.id, key=prefix, name="Test", mode="receive",
        ))
        self.policy = self.route._cc_bind_group(policy)
        self.channel = self.box._new_channel("Test", {prefix}, group=True)
        self.policy._speaker({prefix + "/lid:123456", prefix + "/pn:990000000002"}, "Known")
        self.panel = self.box.with_user(self.agent)
        self.rows = [
            dict(id="123456@lid", pn="990000000002@c.us", role="admin"),
            dict(id="123457@lid", role="participant", name="Untrusted"),
            dict(id=self.owner, role="superadmin"),
        ]
        self.client = Client(self.server.url, self.route.session, self.owner, "fixture")
        for ctx in (
            patch.object(type(self.route), "_client", return_value=self.client),
            patch.object(Client, "request", side_effect=self.service),
        ):
            self.http = ctx.start()
            self.addCleanup(ctx.stop)

    def service(self, path, **kw):
        if path == "/api/sessions/fixture":
            return {"name": "fixture", "status": "WORKING", "me": {"id": self.owner}}
        self.assertEqual(path, "/api/fixture/groups/12090007%40g.us/participants/v2")
        self.assertIs(kw["expected"], list)
        return self.rows

    def detail(self):
        return self.panel.group_participants(self.channel.id)

    def age(self, seconds):
        self.policy.participant_cache = dict(
            self.policy.participant_cache,
            as_of=fields.Datetime.to_string(fields.Datetime.now() - timedelta(seconds=seconds)),
        )

    def test_read_only_detail_minimizes_data_and_shares_projection(self):
        models = ("mail.guest", "res.partner", "cc.waha.speaker")

        def counts():
            return [self.env[m].sudo().search_count([]) for m in models]

        before = counts()
        self.panel.get_panel()
        self.panel.get_messages(self.channel.id)
        self.http.assert_not_called()
        response = self.detail()
        self.assertFalse(response["error"])
        self.assertEqual(
            response["items"],
            [
                dict(name="Known", role="admin"),
                dict(name="Participante ••••3457", role="participant"),
                dict(name="Esta conta", role="superadmin"),
            ],
        )
        self.assertNotIn("@", str(self.policy.participant_cache))
        self.assertNotIn("990000000002", str(self.policy.participant_cache))
        self.assertEqual(counts(), before)
        self.assertEqual(self.detail(), response)
        self.assertEqual(self.http.call_count, 2)
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.detail()
        self.assertEqual(self.http.call_count, 2)

    def test_empty_result_ttl_and_policy_invalidation(self):
        self.rows = []
        self.assertEqual(self.detail()["items"], [])
        self.rows = [dict(id="123456@lid", role="admin")]
        self.age(850)
        self.assertFalse(self.detail()["items"])
        self.assertEqual(self.http.call_count, 2)
        self.age(901)
        self.assertEqual(len(self.detail()["items"]), 1)
        self.assertEqual(self.http.call_count, 4)
        self.policy.mode = "off"
        self.assertFalse(self.policy.participant_cache)
        with self.assertRaises(AccessError):
            self.detail()
        self.assertEqual(self.http.call_count, 4)

    def test_no_repeated_request_on_error_or_in_flight(self):
        with patch.object(type(self.policy), "_participant_claim", return_value=False):
            self.assertTrue(self.detail()["error"])
            self.http.assert_not_called()
        self.http.side_effect = Unconfirmed("429")
        self.assertTrue(self.detail()["error"])
        self.assertTrue(self.detail()["error"])
        self.assertEqual(self.http.call_count, 1)
        self.age(61)
        self.http.side_effect = self.service
        self.assertFalse(self.detail()["error"])
        self.assertEqual(self.http.call_count, 3)

    def test_permission_change_during_lookup(self):
        def revoke(path, **kw):
            result = self.service(path, **kw)
            if path.endswith("/participants/v2"):
                self.box.write({"user_ids": [(3, self.agent.id)]})
            return result

        self.http.side_effect = revoke
        with self.assertRaises(AccessError):
            self.detail()
        self.assertFalse(self.policy.participant_cache)

    def test_direct_contact_and_history_need_no_remote_lookup(self):
        for number in range(100):
            cid = self.process(self.event(ref=f"text{number}")).cc_channel_id.id
        self.panel.perform(cid, "join")
        detail = self.panel.get_panel(filters={"kind": "direct", "query": "Hello"})
        self.assertEqual([row["id"] for row in detail["conversations"]], [cid])
        self.assertEqual(len(self.panel.get_messages(cid, limit=100)), 100)
        for _ in range(2):
            self.assertEqual(self.panel.contact_options(cid)["phone"], "+990000000002")
        self.box.write({"user_ids": [(3, self.agent.id)]})
        with self.assertRaises(AccessError):
            self.panel.contact_options(cid)
        self.http.assert_not_called()

    def test_direct_photo_denies_result_after_revocation(self):
        cid = self.process(self.event(alt=None)).cc_channel_id.id

        def revoke(path, **kw):
            if path == "/api/sessions/fixture":
                return self.service(path, **kw)
            self.assertEqual(path, "/api/contacts/profile-picture?contactId=990000000002%40c.us&session=fixture")
            self.box.write({"user_ids": [(3, self.agent.id)]})
            return {}

        self.http.side_effect = revoke
        with patch.dict(os.environ, {"CC_WAHA_PHOTOS_" + self.route.route_id.upper(): "1"}):
            with self.assertRaises(AccessError):
                self.panel.profile_photo(cid)
        self.assertEqual(self.http.call_count, 2)

    def test_no_guesses_or_unrelated_channels(self):
        direct = self.process(self.event()).cc_channel_id
        with self.assertRaises(AccessError):
            self.panel.group_participants(direct.id)
        self.http.assert_not_called()
        self.rows = [dict(id="123456@lid", pn="990000000009@c.us", role="participant")]
        self.assertNotIn("Known", str(self.detail()))
        self.age(901)
        self.rows.append(dict(id="123456@lid", role="admin"))
        self.assertTrue(self.detail()["error"])
