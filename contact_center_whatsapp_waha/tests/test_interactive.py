# License AGPL-3.0-or-later
import base64
import io
import os
import time
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from psycopg2.errors import SerializationFailure

from odoo.addons.contact_center import link_preview
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.contact_center_whatsapp.waha.actions import _dispatch
from odoo.addons.contact_center_whatsapp.waha.interactive import _build, _encode, incoming_card
from odoo.addons.contact_center_whatsapp.waha.transport import Client
from .test_waha import WahaCase


class TestInteractive(WahaCase):
    def setUp(self):
        super().setUp()
        self.panel, self.ch, _ = self.prepare_send()
        self.route.allow_send = True
        self.flag = "CC_WAHA_INTERACTIVE_" + self.route.route_id.upper()
        ctx = patch.dict(
            os.environ,
            {self.flag: "1", self.route.api_ref: "fixture", self.route.origin_ref: self.server.url},
        )
        ctx.start()
        self.addCleanup(ctx.stop)
        self.client = self.route._client()
        self.poll = dict(kind="poll", title="Horário?", options=["Manhã", "Tarde"])
        self.destination = "pn:990000000002"

    def send(self, data, key="b"):
        return self.panel.send_interactive(
            self.ch.id, self.destination, key * 32, data, route_revision=self.route.generation,
        )

    def latest(self):
        return self.env["cc.waha.action"].sudo().search(
            [("user_id", "=", self.agent.id)], order="id desc", limit=1
        )

    def receive_poll(self):
        event = self.event("P_1")
        event["payload"]["body"] = None
        event["payload"]["_data"]["Message"] = dict(
            pollCreationMessageV3=dict(
                name="Horário?", selectableOptionsCount=1,
                options=[dict(optionName=v) for v in self.poll["options"]],
            )
        )
        return self.process(event)

    def vote(self, options, stamp=1700000001000, out=False, failed=False):
        event = self.event("V", out=out)
        payload = event["payload"]
        raw = payload.pop("_data")
        raw["Message"] = dict(pollUpdateMessage=dict(
            senderTimestampMS=stamp, pollCreationMessageKey={"ID": "P_1"}
        ))
        event.update(
            event="poll.vote.failed" if failed else "poll.vote",
            timestamp=stamp,
            payload=dict(
                poll=dict(fromMe=False, id="false_990000000002@c.us_P_1"),
                vote=dict(payload, timestamp=stamp, selectedOptions=options),
                _data=raw,
            ),
        )
        return event

    def test_delivery_reserves_before_effect_and_preserves_reference(self):
        for key, data, path in (
            ("b", self.poll, "sendPoll"),
            ("c", dict(kind="location", title="Porta", latitude=0, longitude=-1), "sendLocation"),
            ("d", dict(kind="contact", title="Ana", phone="+559999999999"), "sendContactVcard"),
        ):
            self.assertEqual(self.send(data, key), "pending")
            msg = self.ch.cc_latest_id
            self.assertEqual(self.send(data, key), "pending")
            self.assertEqual(self.ch.cc_latest_id, msg)
            packet, peers = self._reserve(msg, key)
            self.assertFalse(self._reserve(msg, key))
            self.assertNotIn("text", packet)
            with patch.object(Client, "request", return_value={"id": "true_990000000002@c.us_" + key}) as post:
                self.client.deliver(packet, peers, False)
            self.assertEqual(post.call_args.args[0], "/api/" + path)
            self.assertEqual(post.call_args.args[1]["id"], key)
            self.assertNotIn("_cc_interactive", post.call_args.args[1])
        with self.assertRaises(ValidationError):
            self.send(dict(self.poll, options=["Hoje", "Amanhã"]))

    def test_permissions_and_revalidation(self):
        with patch.dict(os.environ, {self.flag: "0"}), self.assertRaises(AccessError):
            self.send(self.poll)
        with self.assertRaises(AccessError):
            self.panel.send_interactive(
                self.ch.id, "pn:000", "b" * 32, self.poll, route_revision=self.route.generation,
            )
        self.send(self.poll)
        msg = self.ch.cc_latest_id
        with patch.dict(os.environ, {self.flag: "0"}):
            self.assertFalse(self._reserve(msg))
        self.panel.perform(self.ch.id, "leave")
        self.assertFalse(self._reserve(msg))
        with self.assertRaises(AccessError):
            self.send(self.poll, "c")

    def test_retention_clears_ballots_and_blocks_replay(self):
        poll = self.receive_poll()
        self.assertEqual(self.process(self.vote(["Manhã"])), poll)
        self.panel.perform(self.ch.id, "resolve")
        poll.cc_episode_id.write({"opened_at": poll.date, "closed_at": poll.date})
        self.box.write({"retention_enabled": True, "retention_direct_days": 1})
        self.box._run_retention_batch()
        self.assertTrue(poll.cc_expired)
        self.assertEqual(self.receive_poll(), poll)
        self.assertFalse(self.process(self.vote(["Tarde"], 1700000002000)))
        self.assertFalse(poll.cc_interactive or poll.body)
        self.assertFalse(self.env["cc.waha.work"].sudo().search_count([
            ("connection_id", "=", self.route.id), ("card_ref", "=", "P_1"),
        ]))

    def test_votes_replace_clear_and_revoke_without_creating_messages(self):
        self.assertFalse(self.process(self.vote(["Manhã"])))
        poll = self.receive_poll()
        latest = self.ch.cc_latest_id
        self.assertEqual(poll.cc_interactive["ballots"]["in"]["selected"], ["Manhã"])
        self.assertFalse(self.process(self.vote(["Manhã"])))
        self.assertFalse(self.process(self.vote(["Manhã"])))
        self.assertFalse(self.process(self.vote(["Outra"], 1700000002000)))
        self.process(self.vote(["Tarde"], 1700000002000))
        self.process(self.vote([], 1700000003000, failed=True))
        self.assertFalse(self.process(self.vote(["Manhã"], 1700000001500)))
        row = next(r for r in self.panel.get_messages(self.ch.id) if r["id"] == poll.id)
        self.assertEqual([opt["votes"] for opt in row["poll"]["options"]], [0, 1])
        self.assertTrue(row["poll"]["failed"])
        self.assertNotIn("ballots", row["poll"])
        self.process(self.vote([], 1700000004000))
        self.assertFalse(poll.cc_interactive["ballots"]["in"]["selected"])
        self.assertEqual(self.ch.cc_latest_id, latest)
        self.process(self.update("P_1"))
        self.assertFalse(poll.cc_interactive)
        self.assertFalse(self.process(self.vote(["Manhã"], 1700000005000)))

    def rsvp(self, choice="GOING", stamp=1700000001234, out=False):
        event = self.event("R", out=out)
        event.update(event="event.response" if choice else "event.response.failed",
                     timestamp=stamp)
        p = event["payload"]
        peer = p["from"] if out else self.owner
        p["timestamp"] = stamp // 1000
        p["eventResponse"] = (dict(response=choice, timestampMs=stamp, extraGuestCount=2)
                              if choice else None)
        p["eventCreationKey"] = dict(id="false_" + peer + "_E_1", fromMe=False)
        p["_data"]["Message"] = dict(encEventResponseMessage=dict(
            eventCreationMessageKey=dict(ID="E_1", remoteJID=peer, fromMe=False)))
        return event

    def invite(self, out=True):
        event = self.event("E_1", out=out)
        event["payload"]["_data"]["Message"] = dict(
            eventMessage=dict(name="Festa", startTime=1800000000))
        return self.process(event)

    def test_rsvp_replaces_and_preserves_last_known_on_failure(self):
        invite = self.invite()
        latest = self.ch.cc_latest_id
        self.assertEqual(self.process(self.rsvp()), invite)
        self.assertFalse(self.process(self.rsvp()))
        self.process(self.rsvp(None, 1700000002000))
        self.assertFalse(self.process(self.rsvp("MAYBE", 1700000001500)))

        def summary():
            row = next(r for r in self.panel.get_messages(self.ch.id) if r["id"] == invite.id)
            self.assertNotIn("ballots", row)
            return row["rsvp"]

        self.assertIn("Acompanhantes (2)", summary())
        self.assertIn("sem confirmação", summary())
        self.process(self.rsvp("MAYBE", 1700000002000))
        self.assertEqual(summary(), "Talvez (1)")
        self.process(self.rsvp("NOT_GOING", 1700000003000))
        self.assertEqual(summary(), "Não vai (1)")
        self.assertEqual(self.ch.cc_latest_id, latest)

    def test_rsvp_before_invite_is_private_and_scoped(self):
        self.assertFalse(self.process(self.rsvp()))
        self.assertFalse(self.process(self.rsvp("MAYBE", 1700000001000)))
        waiting = self.env["cc.waha.work"].sudo().search([
            ("connection_id", "=", self.route.id), ("card_ref", "=", "E_1"),
        ])
        self.assertEqual(len(waiting), 2)
        self.assertNotIn("_data", waiting[0].params)
        other = self.event("E_1", peer="990000000009@c.us", alt=None, out=True)
        other["payload"]["_data"]["Message"] = dict(
            eventMessage=dict(name="Outro", startTime=1800000000))
        self.assertNotIn("ballots", self.process(other).cc_interactive)
        self.assertEqual(len(waiting.exists()), 2)
        invite = self.invite()
        self.assertEqual(invite.cc_interactive["ballots"]["in"]["response"], "GOING")
        self.assertFalse(waiting.exists())

    def test_rsvp_scope_and_revocation(self):
        invite = self.invite(out=False)
        self.assertFalse(self.process(self.rsvp()))
        bad = self.rsvp(out=True)
        bad["payload"]["eventCreationKey"]["id"] = "false_990000000003@c.us_E_1"
        self.assertFalse(self.process(bad))
        self.assertFalse(self.process(self.rsvp("UNKNOWN", out=True)))
        self.assertNotIn("ballots", invite.cc_interactive)
        self.assertEqual(self.process(self.rsvp(out=True)), invite)
        self.assertIn("out", invite.cc_interactive["ballots"])
        self.process(self.update("E_1"))
        self.assertFalse(self.process(self.rsvp("MAYBE", 1700000003000, out=True)))

    def _allow_group(self):
        policy = self.env["cc.group"].sudo().create(dict(
            box_id=self.box.id, key="whatsapp:pn:990000000001:group:12077701", name="Grupo",
            mode="reply", since="2023-01-01 00:00:00",
        ))
        self.route._cc_bind_group(policy)

    def test_group_rsvp_checks_invite_author(self):
        group, author = "12077701@g.us", "990000000002@c.us"
        self._allow_group()
        event = self.event("E_1", peer=group, alt=None)
        raw = event["payload"]["_data"]
        raw["Info"].update(IsGroup=True, Sender=author)
        raw["Message"] = dict(eventMessage=dict(name="Festa", startTime=1800000000))
        invite = self.process(event)
        vote = self.rsvp()
        p = vote["payload"]
        p["from"] = group
        p["_data"]["Info"].update(IsGroup=True, Chat=group, Sender="990000000003@c.us")
        key = p["_data"]["Message"]["encEventResponseMessage"]["eventCreationMessageKey"]
        key.update(remoteJID=group, participant=author)
        p["eventCreationKey"]["id"] = "false_" + group + "_E_1_990000000004@c.us"
        self.assertFalse(self.process(vote))
        p["eventCreationKey"]["id"] = "false_" + group + "_E_1_" + author
        self.assertEqual(self.process(vote), invite)
        self.assertEqual(len(invite.cc_interactive["ballots"]), 1)

    def test_vote_confirmation_scope_and_once(self):
        poll = self.receive_poll()
        data = dict(kind="vote", message_id=poll.id, votes=["Manhã"])
        with self.assertRaises(ValidationError):
            self.send(dict(data, votes=["Manhã", "Tarde"]))
        with self.assertRaises(AccessError):
            self.send(dict(data, message_id=0))
        self.send(data)
        item = self.latest()
        value = _encode(dict(pollMessageId="P_1", votes=["Manhã"]))
        packet = item._reserve(self.client, value)
        self.assertFalse(item._reserve(self.client, value))
        with patch.object(Client, "request", return_value={"id": "true_990000000002@c.us_V"}) as post:
            self.client.message_action(*packet)
            self.assertEqual(post.call_args.args[0], "/api/sendPollVote")
        self.assertEqual(self.send(data), "unknown")
        self.process(self.vote(["Manhã"], int(time.time() * 1000), out=True))
        self.assertEqual(item.state, "confirmed")

    def test_actions_without_caller_ids(self):
        stream = io.BytesIO()
        Image.new("RGB", (10, 10)).save(stream, format="PNG")
        image = base64.b64encode(stream.getvalue()).decode()
        original = self.ch.cc_latest_id
        for key, data, path in (
            ("b", dict(kind="list", title="Opções", options=["A"]), "/api/sendList"),
            ("c", dict(kind="event", title="Festa", start=int(time.time()) + 3600),
             "/api/fixture/events"),
            ("d", dict(kind="link", title="Site", url="https://example.invalid", image=image),
             "/api/send/link-custom-preview"),
        ):
            self.send(data, key)
            value = _encode(_build(data["kind"], data))
            action = self.latest()
            self.assertFalse(action._reserve(self.client, "{}"))
            with patch.dict(os.environ, {self.flag: "0"}):
                self.assertFalse(action._reserve(self.client, value))
            packet = action._reserve(self.client, value)
            self.assertFalse(action._reserve(self.client, value))
            reply = {"id": "true_990000000002@c.us_new_" + key}
            with patch.object(Client, "request", return_value=reply) as post:
                response = self.client.message_action(*packet)
                self.assertEqual(post.call_args.args[0], path)
                self.assertNotIn("id", post.call_args.args[1])
            self.assertEqual(self.ch.cc_latest_id, original)
            original = action._record_outgoing(response, value)
            self.assertEqual(original, self.ch.cc_latest_id)
            self.assertEqual(original.cc_external_id, "new_" + key)
            self.assertEqual(original.cc_sender_id, self.agent)
            self.assertEqual(original.author_id, self.agent.partner_id)
            self.assertEqual(original.cc_state, "accepted")
            self.assertEqual(original.cc_interactive, {"kind": data["kind"]})
            if data["kind"] == "link":
                self.assertEqual(original._plain(), data["url"])

    def list_action(self):
        data = dict(kind="list", title="Setor", options=["Vendas", "Suporte"])
        self.send(data)
        return self.latest(), _encode(_build("list", data))

    def early_ack(self, ref):
        peer = "000123@lid"
        event = self.event(out=True)
        event.update(event="message.ack", payload={
            "id": f"true_{peer}_{ref}", "from": peer, "fromMe": True, "ack": 3,
            "_data": dict(IsGroup=False, IsFromMe=False, Chat=peer, MessageIDs=[ref]),
        })
        self.assertFalse(self.process(event))

    def test_list_receipt_before_id_and_local_retry_without_second_post(self):
        action, value = self.list_action()
        self.early_ack("LIST_1")
        calls = []

        @contextmanager
        def cursor():
            with self.env.cr.savepoint():
                calls.append(len(calls) + 1)
                yield self.env.cr
                if len(calls) == 3:
                    raise SerializationFailure()

        registry = SimpleNamespace(cursor=cursor)
        reply = {"id": "true_990000000002@c.us_LIST_1"}
        with patch.object(Client, "verify"), patch.object(Client, "request", return_value=reply) as send:
            _dispatch(registry, action.id, value)
            _dispatch(registry, action.id, value)
            send.assert_called_once()
        self.assertEqual(action.state, "confirmed")
        msg = self.ch.cc_latest_id
        self.assertEqual(msg.cc_state, "read")
        self.assertEqual(msg.cc_sender_id, self.agent)
        self.assertIn("Vendas", msg._plain())
        self.assertEqual(msg._plain().count("Setor"), 1)
        echo = self.event("LIST_1", out=True)
        echo["payload"]["_data"]["Message"] = dict(
            listMessage=dict(title="Other", sections=[], contextInfo=dict(expiration=7776000))
        )
        self.assertFalse(self.process(echo))
        self.assertIn("Vendas", msg._plain())
        self.assertEqual(self.env["mail.message"].sudo().search_count([
            ("cc_channel_id", "=", self.ch.id), ("cc_external_id", "=", "LIST_1")]), 1)

    def test_list_signed_echo_before_or_after_http_is_one_message(self):
        action, value = self.list_action()
        self.assertTrue(action._reserve(self.client, value))
        packet = _build("list", dict(title="Setor", options=["Vendas", "Suporte"]))
        echo = self.event("LIST_2", out=True)
        echo["payload"].update(source="api", body=None, ack=2)
        echo["payload"]["_data"]["Message"] = dict(listMessage=packet["message"])
        first = self.process(echo)
        msg = action._record_outgoing("true_000123@lid_LIST_2", value)
        self.assertEqual(first, msg)
        self.assertEqual(msg.cc_sender_id, self.agent)
        self.assertFalse(msg.cc_external_source)
        self.assertEqual(self.process(echo), msg)
        self.assertEqual(msg.cc_state, "delivered")

    def test_api_link_echo_preserves_original_text(self):
        uri = "https://example.invalid"
        body = "Veja " + uri + " por favor."
        echo = self.event("LINK", out=True)
        echo["payload"].update(source="api", body=body)
        echo["payload"]["_data"]["Message"] = dict(
            extendedTextMessage=dict(title="Example", matchedText=uri, text=body))
        msg = self.process(echo)
        self.assertEqual(msg._plain(), body)
        self.assertEqual(msg.cc_interactive, {"kind": "link"})

    def test_list_collision_never_claims_or_advances_another_message(self):
        action, value = self.list_action()
        packet = _build("list", dict(title="Setor", options=["Vendas", "Suporte"]))
        for ref in ("IN", "DEVICE", "AUTHOR", "OTHER"):
            echo = self.event(ref, out=ref != "IN")
            echo["payload"].update(source="app" if ref == "DEVICE" else "api", body=None)
            card = dict(packet["message"], title="Outro") if ref == "OTHER" else packet["message"]
            echo["payload"]["_data"]["Message"] = dict(listMessage=card)
            msg = self.process(echo)
            if ref == "AUTHOR":
                msg.write({"cc_sender_id": self.tech.id, "author_id": self.tech.partner_id.id})
            original = (msg.cc_sender_id, msg.author_id, msg._plain(), msg.cc_state)
            if ref == "IN":
                reply = {"id": "true_990000000002@c.us_IN"}
                registry = SimpleNamespace(cursor=lambda: nullcontext(self.env.cr))
                with patch.object(Client, "verify"), patch.object(Client, "request", return_value=reply) as post:
                    _dispatch(registry, action.id, value)
                    post.assert_called_once()
            else:
                self.assertFalse(action._record_outgoing("true_990000000002@c.us_" + ref, value))
            self.assertEqual(action.state, "unknown")
            self.assertEqual((msg.cc_sender_id, msg.author_id, msg._plain(), msg.cc_state), original)
            self.assertEqual(self.env["mail.message"].sudo().search_count([
                ("cc_channel_id", "=", self.ch.id), ("cc_external_id", "=", ref)]), 1)

    def test_list_invalid_result_stays_unknown_and_does_not_resend(self):
        original = self.ch.cc_latest_id
        action, value = self.list_action()
        reply = {"id": "true_990000000007@c.us_BAD"}
        with patch.object(Client, "verify"), patch.object(Client, "request", return_value=reply) as send, \
                patch("odoo.addons.contact_center_whatsapp.waha.actions._logger.warning"):
            registry = SimpleNamespace(cursor=lambda: nullcontext(self.env.cr))
            _dispatch(registry, action.id, value)
            _dispatch(registry, action.id, value)
            send.assert_called_once()
        self.assertEqual(action.state, "unknown")
        self.assertEqual(self.ch.cc_latest_id, original)

    def test_list_rechecks_identity_digest_access_and_generation(self):
        action, value = self.list_action()
        self.assertTrue(action._reserve(self.client, value))
        ref = "true_990000000002@c.us_I_1"
        for wrong in ("true_999@lid_I_1", "true_990000000002@c.us_undefined"):
            self.assertFalse(action._record_outgoing(wrong, value))
        self.assertFalse(action._record_outgoing(ref, "{}"))
        self.assertFalse(action._record_outgoing(ref))
        self.panel.perform(self.ch.id, "leave")
        self.assertFalse(action._record_outgoing(ref, value))
        self.panel.perform(self.ch.id, "join")
        self.route.allow_send = False
        self.route.allow_send = True
        self.assertFalse(action._record_outgoing(ref, value))

    def test_confirmed_historic_list_only_restores_a_generic_marker(self):
        latest = self.ch.cc_latest_id
        action, value = self.list_action()
        self.assertTrue(action._reserve(self.client, value))
        action.state = "confirmed"
        self.early_ack("OLD_LIST")
        ref = "true_990000000002@c.us_OLD_LIST"
        msg = action._record_outgoing(ref)
        self.assertEqual(msg._plain(), "Lista enviada")
        self.assertEqual(msg.cc_state, "read")
        self.assertEqual(msg.cc_interactive, {"kind": "list"})
        self.assertEqual(msg, action._record_outgoing(ref))
        self.assertFalse(action._record_outgoing("true_990000000002@c.us_SECOND_LIST"))
        self.assertFalse(self.env["mail.message"].sudo().search_count([
            ("cc_channel_id", "=", self.ch.id), ("cc_external_id", "=", "SECOND_LIST")]))
        self.assertEqual(self.ch.cc_latest_id, latest)

    def test_fallback_card_preserves_text_and_skips_remote_metadata(self):
        url = "https://example.com/ajuda"
        text = "Confira aqui " + url
        values = dict(key="d"*32, text=text, link_url=url, destination=self.destination,
                      route_revision=self.route.generation)
        with patch.object(Client, "request", side_effect=AssertionError("No HTTP in composer")):
            self.panel.perform(self.ch.id, "send", values)
            self.panel.perform(self.ch.id, "send", values)
        action = self.latest()
        self.assertEqual(action.kind, "link")
        with self.assertRaises(ValidationError):
            plain = values.copy()
            plain.pop("link_url")
            self.panel.perform(self.ch.id, "send", plain)
        from odoo.addons.contact_center_whatsapp.waha.interactive import _link_preview
        data = _link_preview(text, link_preview.checked_card(text, url, None))
        self.assertEqual(data["text"], text)
        self.assertEqual(data["preview"]["title"], "example.com")
        self.assertNotIn("url", data["preview"]["image"])
        self.assertTrue(action._reserve(self.client, _encode(data)))
        for bad in ("https://127.0.0.1", "http://example.org", "https://x.internal",
                    "https://test@example.org", "https://example.org:9876", url + " " + url):
            with self.assertRaises(ValidationError):
                link_preview.checked_card(bad, bad, None)
        with self.assertRaises(ValidationError):
            self.panel.perform(self.ch.id, "send", dict(values, key="e"*32, reply_to=self.ch.cc_latest_id.id))

    def test_native_preview_sends_once_with_original_text_and_local_image(self):
        from odoo.addons.contact_center_whatsapp.waha.interactive import _link_preview

        url = "https://example.com/post?a=1&b=2"
        text = "Olha só " + url + "\nObrigado!"
        html = """<html><head><meta property="og:title" content="Título &amp; teste">
        <meta property="og:description" content="Uma&#10; descrição">
        <meta property="og:image" content="../capa.png"></head></html>""".encode()
        image = io.BytesIO()
        Image.new("RGB", (800, 400)).save(image, format="PNG")
        initial = self.ch.cc_latest_id
        with patch.object(link_preview, "_fetch", side_effect=[
            ("https://cdn.example.com/news/post", html, "text/html; charset=UTF-8"),
            ("https://cdn.example.com/capa.png", image.getvalue(), "image/png"),
        ]) as fetch:
            card = self.panel.preview_link(self.ch.id, self.destination, url, "waha", self.route.generation)
            self.assertEqual(card["title"], "Título & teste")
            self.assertEqual(card["description"], "Uma descrição")
            self.assertEqual(fetch.call_args.args[0], "https://cdn.example.com/capa.png")
            self.assertEqual(card["url"], url)
            with Image.open(io.BytesIO(base64.b64decode(card["image"]))) as im:
                self.assertEqual((im.format, im.size), ("JPEG", (480, 240)))
            self.assertEqual(initial, self.ch.cc_latest_id)
            self.assertFalse(self.latest())
            values = dict(text=text, link_url=url, link_card=card, destination=self.destination,
                          provider="waha", key="e" * 32, route_revision=self.route.generation)
            self.panel.perform(self.ch.id, "send", values)
            self.panel.perform(self.ch.id, "send", values)
            with self.assertRaises(ValidationError):
                self.panel.perform(self.ch.id, "send", dict(values, link_card=dict(card, title="Outro")))
            action = self.latest()
            value = _encode(_link_preview(text, link_preview.checked_card(text, url, card)))
            packet = action._reserve(self.client, value)
            self.assertFalse(action._reserve(self.client, value))
            with patch.object(Client, "request", return_value={"id": "true_990000000002@c.us_PREVIEW"}) as post:
                ref = self.client.message_action(*packet)
                post.assert_called_once()
                path, body = post.call_args.args
                self.assertEqual(path, "/api/send/link-custom-preview")
                self.assertEqual(body["text"], text)
                self.assertEqual(body["preview"]["url"], url)
                self.assertEqual(body["preview"]["title"], card["title"])
                self.assertEqual(body["preview"]["description"], card["description"])
                self.assertNotIn("url", body["preview"]["image"])
            self.assertEqual(action._record_outgoing(ref, value)._plain(), text)
            self.assertEqual(fetch.call_count, 2)

    def test_preview_is_scoped_before_fetch(self):

        url = "https://example.com/page"
        with patch.object(link_preview, "_fetch") as fetch:
            with self.assertRaises(AccessError):
                self.panel.preview_link(self.ch.id, "pn:111", url, "waha", self.route.generation)
            with self.assertRaises(AccessError):
                self.panel.preview_link(self.ch.id, self.destination, url, "other", self.route.generation)
            with patch.dict(os.environ, {self.flag: "0"}):
                html = b'<head><meta property="og:title" content="News"></head>'
                fetch.return_value = (url, html, "text/html")
                card = self.panel.preview_link(self.ch.id, self.destination, url, "waha", self.route.generation)
                self.assertEqual(card["title"], "News")
                fetch.assert_called_once()
                fetch.reset_mock()
                self.panel.perform(self.ch.id, "send", dict(
                    text=url, key="c"*32, link_url=url, link_card=card, provider="waha",
                    destination=self.destination, route_revision=self.route.generation))
                self.assertFalse(self.latest())
                self.assertEqual(self.ch.cc_latest_id._plain(), url)
            self.env["ir.config_parameter"].sudo().set_param("mail.link_preview_throttle", "0")
            self.assertFalse(self.panel.preview_link(self.ch.id, self.destination, url, "waha", self.route.generation))
            self.panel.perform(self.ch.id, "leave")
            with self.assertRaises(AccessError):
                self.panel.preview_link(self.ch.id, self.destination, url, "waha", self.route.generation)
            fetch.assert_not_called()

    def test_preview_failure_and_untrusted_data(self):
        from odoo.addons.contact_center_whatsapp.waha.interactive import _link_preview

        url = "https://example.com/news"
        args = (self.ch.id, self.destination, url, "waha", self.route.generation)
        with patch.object(link_preview, "_fetch", side_effect=TimeoutError):
            self.assertFalse(self.panel.preview_link(*args))
        html = b'<head><meta property="og:title" content="News"><meta property="og:image" content="/x"></head>'
        with patch.object(link_preview, "_fetch", side_effect=[
            (url, html, "text/html"), (url, b"broken", "image/png"),
        ]):
            card = self.panel.preview_link(*args)
        self.assertFalse(card["image"])
        preview = _link_preview(url, link_preview.checked_card(url, url, card))["preview"]
        self.assertEqual(preview["title"], "News")
        self.assertTrue(preview["image"]["data"])
        for bad in (dict(card, url=url+"2"), dict(card, title="broken\nline"),
                    dict(card, image={"url": url}), dict(card, title="x"*256), dict(card, extra="bad")):
            with self.assertRaises(ValidationError):
                link_preview.checked_card(url, url, bad)

    def test_invalid_values_and_summaries(self):
        for data in (
            dict(self.poll, options=["A", "A"]),
            dict(self.poll, options=["A"] * 13),
            dict(kind="contact", title="Ana\nEND:VCARD", phone="+559999999999"),
            dict(kind="location", title="Aqui", latitude=91, longitude=0),
            dict(kind="event", title="Evento", start=1),
            dict(kind="link", title="Inseguro", url="file:///etc/passwd"),
            dict(kind="link", title="Remoto", url="https://example.invalid", image={"url": "xx"}),
        ):
            with self.assertRaises(ValidationError):
                self.send(data)
        for key, content, text in (
            ("locationMessage", dict(degreesLatitude=0, degreesLongitude=-1), "0, -1"),
            ("contactMessage", dict(displayName="Ana", vcard="TEL:+559999999999"), "+559999999999"),
            ("listResponseMessage", dict(title="Azul"), "Azul"),
            ("eventMessage", dict(name="Festa", startTime="1700000000"), "Festa"),
            ("extendedTextMessage", dict(title="Site", matchedText="URL", text="URL"), "Site"),
        ):
            card = incoming_card({"_data": {"Message": {key: content}}})
            self.assertIn(text, card["text"])

    def test_group_voter_scope_and_ambiguous_author(self):
        group, author = "12077701@g.us", "990000000002@c.us"
        self._allow_group()
        event = self.event("P_1", peer=group, alt=None)
        payload = event["payload"]
        raw = payload["_data"]
        raw["Info"].update(IsGroup=True, Sender=author)
        raw["Message"] = dict(pollCreationMessage=dict(
            name="Horário?", options=[dict(optionName=v) for v in self.poll["options"]]
        ))
        early = self.vote(["Manhã"])
        data = early["payload"]
        data["vote"]["from"] = group
        data["_data"]["Info"].update(IsGroup=True, Chat=group, Sender="990000000003@c.us")
        data["poll"]["id"] = "false_" + group + "_P_1_990000000004@c.us"
        self.assertFalse(self.process(early))
        poll = self.process(event)
        self.assertNotIn("ballots", poll.cc_interactive)
        ch = poll.cc_channel_id
        self.panel.perform(ch.id, "join")
        vote = self.vote(["Tarde"])
        p = vote["payload"]
        p["vote"]["from"] = group
        p["_data"]["Info"].update(IsGroup=True, Chat=group, Sender="990000000003@c.us")
        p["poll"]["id"] = "false_" + group + "_P_1_" + author
        key = p["_data"]["Message"]["pollUpdateMessage"]["pollCreationMessageKey"]
        key["participant"] = "990000000004@c.us"
        self.assertFalse(self.process(vote))
        key.update(participant=author, remoteJID="12099999@g.us")
        self.assertFalse(self.process(vote))
        key["remoteJID"] = group
        self.assertEqual(self.process(vote), poll)
        self.assertEqual(len(poll.cc_interactive["ballots"]), 1)
        # A second author can reuse a native ID in a group. GOWS only votes by ID.
        raw["Info"]["Sender"] = "990000000004@c.us"
        other = self.process(event)
        self.assertNotEqual(poll, other)
        ballot, = other.cc_interactive["ballots"].values()
        self.assertEqual(ballot["selected"], ["Manhã"])
        with self.assertRaises(AccessError):
            self.panel.send_interactive(
                ch.id, "group:12077701", "c" * 32,
                dict(kind="vote", message_id=poll.id, votes=["Manhã"]),
                route_revision=self.route.generation,
            )
        with self.assertRaises(AccessError):
            self.panel.send_interactive(
                ch.id, "group:12077701", "d" * 32,
                dict(kind="list", title="Opções", options=["A"]),
                route_revision=self.route.generation,
            )

    def test_own_group_poll_accepts_only_proven_owner_alias(self):
        group = "12077701@g.us"
        self._allow_group()
        event = self.event("P_1", peer=group, alt=None, out=True)
        raw = event["payload"]["_data"]
        raw["Info"].update(IsGroup=True, Sender=self.owner)
        raw["Message"] = dict(pollCreationMessage=dict(
            name="Hora", options=[dict(optionName=v) for v in self.poll["options"]]
        ))
        poll = self.process(event)
        vote = self.vote(self.poll["options"][:1])
        data = vote["payload"]
        data["vote"]["from"] = group
        data["_data"]["Info"].update(IsGroup=True, Chat=group, Sender="990000000002@c.us")
        data["poll"].update(fromMe=True, id="true_" + group + "_P_1_" + self.owner)
        key = data["_data"]["Message"]["pollUpdateMessage"]["pollCreationMessageKey"]
        key.update(remoteJID=group, participant="77777@lid")
        self.assertFalse(self.process(vote))
        key["participant"] = vote["me"]["lid"]
        self.assertEqual(self.process(vote), poll)
        self.assertEqual(len(poll.cc_interactive["ballots"]), 1)

    def test_votes_require_matching_target_and_signature(self):
        poll = self.receive_poll()
        bad = self.vote(["Manhã"])
        bad["payload"]["poll"]["id"] = "false_990000000003@c.us_P_1"
        self.assertFalse(self.process(bad))
        with self.assertRaises(PermissionError):
            self.process(self.vote(["Manhã"]), tamper=True)
        self.assertNotIn("ballots", poll.cc_interactive)
