# License AGPL-3.0-or-later
from odoo.exceptions import AccessError

from .test_waha import WahaCase


def reaction(event, ref, emoji="👍", same=True, participant=None, ms=None, remote=None):
    event["event"] = "message.reaction"
    p = event["payload"]
    info = p["_data"]["Info"]
    chat = info["Chat"]
    key = dict(remoteJID=remote or chat, fromMe=same, ID=ref)
    if participant:
        key["participant"] = participant
    suffix = ""
    if info["IsGroup"]:
        suffix = "_" + (event["me"]["id"] if same else participant)
    else:
        p["id"] = f"{str(p['fromMe']).lower()}_{chat}_{info['ID']}"
    target = f"{str(same).lower()}_{key['remoteJID']}_{ref}{suffix}"
    p["reaction"] = {"messageId": target, "text": emoji}
    raw = {"key": key, "text": emoji}
    if ms:
        raw["senderTimestampMS"] = str(ms)
    p["_data"]["Message"] = {"reactionMessage": raw}
    p.pop("body")
    return event


class TestReaction(WahaCase):
    def history(self, msg):
        return self.box.with_user(self.agent).get_messages(msg.cc_channel_id.id)

    def test_early_alias_duplicate_and_removal(self):
        first = reaction(self.event("op_1"), "A_1", ms=1700000000001)
        self.assertFalse(self.process(first))
        self.assertFalse(self.box.with_user(self.agent).get_panel()["conversations"])
        msg = self.process(self.event("A_1", peer="000123@lid", alt=None))
        self.process(first)
        self.assertEqual(
            self.history(msg)[0]["reactions"], [dict(emoji="👍", authors=["Name"], mine=False)]
        )
        second = reaction(self.event("op2"), "A_1", "🎉", ms=1700000000002)
        self.process(second)
        self.process(first)
        self.assertEqual(self.history(msg)[0]["reactions"][0]["emoji"], "🎉")
        self.process(reaction(self.event("op3"), "A_1", "", ms=1700000000002))
        self.process(second)
        self.assertFalse(self.history(msg)[0]["reactions"])
        self.assertEqual(self.env["cc.waha.reaction"].sudo().search_count([]), 1)
        self.assertTrue(msg.cc_channel_id.cc_due)
        self.assertEqual(msg.cc_channel_id.cc_latest_id, msg)

    def test_direction_actor_and_revocation(self):
        incoming = self.process(self.event("same"))
        outgoing = self.process(self.event("same", out=True))
        self.assertEqual(
            self.process(reaction(self.event("a"), "same", same=False, remote=self.owner)), outgoing
        )
        self.assertEqual(
            self.process(reaction(self.event("b", out=True), "same", same=False)), incoming
        )
        self.process(reaction(self.event("c"), "same"))
        rows = {r["id"]: r["reactions"] for r in self.history(incoming)}
        self.assertCountEqual(rows[incoming.id][0]["authors"], ["Name", "Esta conta"])
        self.assertTrue(rows[incoming.id][0]["mine"])
        self.assertFalse(rows[outgoing.id][0]["mine"])
        self.process(self.update("same"))
        self.process(reaction(self.event("d"), "same", "😮"))
        self.assertFalse(self.history(incoming)[0]["reactions"])

    def test_reaction_does_not_reopen_or_mark_read(self):
        panel, ch, _ = self.prepare_send()
        panel.perform(ch.id, "resolve", ch.cc_latest_id.id)
        before = panel.get_panel()
        self.process(reaction(self.event("op"), "native"))
        self.assertFalse(ch.cc_episode_id)
        self.assertEqual(panel.get_panel(), before)
        with self.assertRaises(AccessError):
            self.env["cc.waha.reaction"].with_user(self.agent).search_read([])
        with self.assertRaises(AccessError):
            self.box.with_user(self.tech).get_messages(ch.id)

    def test_no_cross_peer_or_unsigned_or_malformed(self):
        msg = self.process(self.event())
        event = reaction(self.event("op"), "native")
        with self.assertRaises(PermissionError):
            self.process(event, tamper=True)
        for bad in (
            reaction(self.event("op"), "native", remote="123@lid"),
            reaction(self.event("op"), "native", emoji="hello"),
        ):
            with self.assertRaises(ValueError):
                self.process(bad)
        event["payload"]["reaction"]["messageId"] += "X"
        with self.assertRaises(ValueError):
            self.process(event)
        self.process(reaction(self.event("op", peer="123@lid", alt=None), "native"))
        self.assertFalse(self.history(msg)[0]["reactions"])

    def test_emoji_sequences_and_temporary_content(self):
        msg = self.process(self.event())
        for i, text in enumerate(["👩🏽‍💻", "🇧🇷", "❤️", "1️⃣"]):
            event = reaction(self.event(str(i)), "native", text, ms=1700000000000 + i)
            self.process(event)
            self.assertEqual(self.history(msg)[0]["reactions"][0]["emoji"], text)
        event = reaction(self.event("temp"), "native", "", ms=1700000000009)
        event["payload"]["_data"]["IsEphemeral"] = True
        self.assertFalse(self.process(event))
        self.assertEqual(self.history(msg)[0]["reactions"][0]["emoji"], "1️⃣")
        with self.assertRaises(ValueError):
            self.process(reaction(self.event("bad"), "native", "👍\u202e"))
