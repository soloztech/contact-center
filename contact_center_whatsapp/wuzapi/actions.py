# License AGPL-3.0-or-later
"""WuzAPI 1.0.9. Reaction keys in Whatsmeow are relative to the sender."""
from odoo.addons.contact_center_whatsapp.actions import poll_message, reaction_message
from odoo.addons.contact_center_whatsapp.groups import jid as to_jid
from odoo.addons.contact_center_whatsapp.wire import Invalid, peer, ref


def decode(message, item, owner):
    reaction = message.get("reactionMessage")
    if not reaction or item["peer"].startswith("group:"):
        return poll_message(message, item)
    key = reaction["key"]
    mine = item["direction"] == "out"
    expected = {item["peer"], *item.get("aliases", ())} if mine else {"pn:" + owner}
    if key.get("remoteJID") and peer(key["remoteJID"]) not in expected:
        return
    target = key.get("fromMe")
    if type(target) is not bool:
        return
    return reaction_message(item, reaction, key["ID"], target if mine else not target)


def _send(call, path, body, expected):
    result = call("POST", path, body)
    if result.get("success") is not True or result["data"]["Id"] != expected:
        raise Invalid()
    return result["data"]


def react(call, session, destination, target, own, emoji, instance_id):
    if not instance_id or target.startswith("me:") or destination.startswith("group:"):
        raise Invalid()
    payload = dict(Phone=to_jid(destination), Id=("me:" if own else "") + ref(target),
                   Body=emoji or "remove")
    stamp = _send(call, "/chat/react", payload, target)["Timestamp"]
    if type(stamp) is not int or not 0 < stamp < 10**10:
        raise Invalid()
    return stamp * 1000


def send_poll(call, session, destination, poll, reserved, instance_id):
    if not instance_id or not destination.startswith("group:") or poll["multiple"]:
        raise Invalid()
    payload = dict(group=to_jid(destination), header=poll["title"],
                   options=poll["options"], Id=ref(reserved))
    _send(call, "/chat/send/poll", payload, reserved)
    return reserved
