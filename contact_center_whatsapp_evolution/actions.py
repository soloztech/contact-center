# License AGPL-3.0-or-later
"""Evolution 2.3.7. Baileys normalizes the target key to the connected account."""
from urllib.parse import quote

from odoo.addons.contact_center_whatsapp.actions import poll_message, reaction_message
from odoo.addons.contact_center_whatsapp.groups import jid as to_jid
from odoo.addons.contact_center_whatsapp.wire import Invalid, peer, ref


def decode(message, item):
    reaction = message.get("reactionMessage")
    if not reaction or item["peer"].startswith("group:"):
        return poll_message(message, item)
    key = reaction["key"]
    if peer(key.get("remoteJid")) not in {item["peer"], *item.get("aliases", ())}:
        return
    return reaction_message(item, reaction, key["id"], key.get("fromMe"))


def _send(call, session, operation, body, jid, instance_id):
    result = call("POST", "/message/" + operation + "/" + quote(session, safe=""), body)
    key = result["key"]
    if (not instance_id or result.get("instanceId") != instance_id or result.get("status") == "ERROR"
            or key.get("fromMe") is not True or key.get("remoteJid") != jid):
        raise Invalid()
    ref(key["id"])
    return result


def react(call, session, destination, target, own, emoji, instance_id):
    if destination.startswith("group:"):
        raise Invalid()
    jid = to_jid(destination)
    body = dict(key=dict(remoteJid=jid, id=ref(target), fromMe=own), reaction=emoji)
    result = _send(call, session, "sendReaction", body, jid, instance_id)
    event = decode(result["message"], dict(peer=destination, direction="out"))
    if (not event or event["ref"] != target or event["emoji"] != emoji
            or event["target"] != ("out" if own else "in")):
        raise Invalid()
    return event["stamp"]


def send_poll(call, session, destination, poll, reserved, instance_id):
    if reserved:
        raise Invalid()
    jid = to_jid(destination)
    payload = dict(number=jid, name=poll["title"], values=poll["options"],
                   selectableCount=0 if poll["multiple"] else 1)
    return _send(call, session, "sendPoll", payload, jid, instance_id)["key"]["id"]
