# License AGPL-3.0-or-later
"""Evolution API 2.3.7, WhatsApp Baileys, individual and group chats."""
import hmac
from urllib.parse import quote

from odoo.addons.contact_center_whatsapp.groups import group, jid as to_jid, member
from odoo.addons.contact_center_whatsapp.wire import Invalid, content, peer, phone, ref


from . import actions, groups

CAPS = ("participants", "mentions", "forward", "react", "poll", "poll_multiple",
        "start", "text", "native_preview", "reply", "receipts", "image", "audio", "video", "voice", "voice_no_reply", "file")
_MESSAGES = ("messages.upsert", "send.message")
_EDITS = ("messages.edited", "send.message.update")
_RECEIPTS = {"SERVER_ACK": "sent", "DELIVERY_ACK": "delivered", "READ": "read", "PLAYED": "played"}


def authenticate(raw, headers, secret):
    # Dedicated webhook credential. Neither the instance key in JSON nor a body signature.
    token = headers.get("X-CC-Webhook-Token") or headers.get("x-cc-webhook-token")
    if not secret or not isinstance(token, str) or not hmac.compare_digest(token.encode(), secret.encode()):
        raise Invalid()


def _object(value):
    if not isinstance(value, dict):
        raise Invalid()
    return value


def _one(rows):
    if not isinstance(rows, list) or len(rows) != 1:
        raise Invalid()
    return _object(rows[0])


def verify(call, session, owner, *, instance_id):
    name = quote(session, safe="")
    state = _object(_object(call("GET", "/instance/connectionState/" + name)).get("instance"))
    if state.get("instanceName") != session or state.get("state") != "open":
        raise Invalid()
    row = _one(call("GET", "/instance/fetchInstances?instanceName=" + name))
    if (
        not instance_id or row.get("id") != instance_id or row.get("name") != session
        or row.get("integration") != "WHATSAPP-BAILEYS" or row.get("connectionStatus") != "open"
        or phone(row.get("ownerJid")) != owner
    ):
        raise Invalid()


def lookup(call, session, number):
    row = _one(call("POST", "/chat/whatsappNumbers/" + quote(session, safe=""), {"numbers": [number]}))
    if row.get("exists") is not True or row.get("number") != number or phone(row.get("jid")) != number:
        raise Invalid()
    return "pn:" + number, None


def _timestamp(value, milliseconds=False):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 14:
        value = int(value)
    if milliseconds and isinstance(value, dict):  # protobuf Long
        high, low = value.get("high"), value.get("low")
        if type(high) is not int or type(low) is not int or not -(1 << 31) <= low < (1 << 31):
            raise Invalid()
        value = (high << 32) | (low & 0xffffffff)
    if type(value) is not int:
        raise Invalid()
    seconds = value // 1000 if milliseconds else value
    if not 0 < seconds < 10**10:
        raise Invalid()
    return seconds


def decode(data, session, owner, *, instance_id):
    if (not instance_id or _object(data).get("instance") != session
            or phone(data.get("sender")) != owner):
        raise Invalid()
    event = data.get("event")
    if event not in (*_MESSAGES, *_EDITS, "messages.update", "messages.delete"):
        return []
    rows = data.get("data")
    result = []
    for row in rows if isinstance(rows, list) else [rows]:
        # Raw Baileys protocol edits and flat deletion keys carry no instanceId.
        row = _object(row)
        raw = event in _EDITS or (event == "messages.delete" and "key" not in row)
        if row.get("instanceId", instance_id if raw else None) != instance_id:
            raise Invalid()
        entry = _decode_item(event, row)
        if entry:
            result.append(entry)
    return result


def _decode_item(event, row):
    if event in _EDITS:
        operation = row.get("type")
        if isinstance(operation, bool) or operation not in (0, 14, "MESSAGE_EDIT", "REVOKE"):
            return
    key = _object(row.get("key", row))
    jid = key.get("remoteJid")
    grouped = isinstance(jid, str) and jid.endswith("@g.us")
    if isinstance(jid, str) and jid.endswith(("@broadcast", "@newsletter")):
        return
    if grouped and (event not in _MESSAGES or not row.get("messageTimestamp")):
        return
    mine = key.get("fromMe")
    if type(mine) is not bool or (event.startswith("send.") and not mine):
        raise Invalid()
    identifier = row.get("keyId") if event == "messages.update" else key.get("id")
    contact = group(jid) if grouped else peer(jid)
    item = dict(direction="out" if mine else "in", peer=contact, ref=ref(identifier))
    if grouped and not mine:
        participant = key.get("participant") or row.get("participant")
        if not participant:
            return
        item["author"] = member(participant, key.get("participantAlt"))
    if not grouped and key.get("remoteJidAlt"):
        alt = peer(key["remoteJidAlt"])
        if alt != contact:
            if alt.startswith("pn:") == contact.startswith("pn:"):
                raise Invalid()
            item["aliases"] = [alt]
    if event == "messages.update":
        status = row.get("status")
        if mine and row.get("pollUpdates") is None and isinstance(status, str) and status in _RECEIPTS:
            return dict(item, action="ack", state=_RECEIPTS[status])
        return
    if event == "messages.delete":
        if row.get("status") == "DELETED":
            return dict(item, action="revoke")
        return
    if event in _EDITS:
        if operation in (0, "REVOKE"):
            return dict(item, action="revoke")
        edited = content(_object(row.get("editedMessage")))
        if edited and edited["text"] and not edited["media"]:
            return dict(item, action="edit", text=edited["text"], timestamp=_timestamp(row.get("timestampMs"), True))
        return
    message = _object(row.get("message"))
    if row.get("messageTimestamp") is not None:
        item["timestamp"] = _timestamp(row["messageTimestamp"])
    name = row.get("pushName")
    item["name"] = name if not mine and isinstance(name, str) else ""
    if special := actions.decode(message, item):
        return special
    parsed = content(message)
    if not parsed:
        return
    # Baileys text is flattened by prepareMessage; its context lives beside message.
    if row.get("contextInfo"):
        target = _object(row["contextInfo"]).get("stanzaId")
        if target:
            parsed["quote"] = ref(target)
    if parsed["media"] and message.get("base64"):
        parsed["media"]["base64"] = message["base64"]
    return dict(item, action="message", **parsed)


def validate(text, quoted, kind, *, grouped=False):
    # audioWhatsapp ignores captions and quotes. A quote without a body can
    # also be silently discarded when the provider lacks its original.
    if kind == "voice" and (text or quoted):
        raise Invalid()
    if quoted and (not quoted.get("text") or quoted.get("direction") not in ("in", "out")):
        raise Invalid()


def send(call, session, destination, text, quoted, media, reserved, *, instance_id, mentions=(),
         link_preview=False):
    if link_preview and (quoted or media or mentions):
        raise Invalid()
    if media and media["kind"] == "poll":
        return actions.send_poll(call, session, destination, media, reserved, instance_id)
    validate(text, quoted, media and media["kind"])
    # Full JIDs bypass the provider's country-specific rewriting of bare numbers.
    jid = to_jid(destination)
    if not instance_id or reserved:
        raise Invalid()
    body = dict(number=jid)
    if mentions:
        if not destination.startswith("group:") or quoted or media:
            raise Invalid()
        body["mentioned"] = mentions
    if quoted:
        body["quoted"] = {
            "key": dict(remoteJid=jid, id=ref(quoted["ref"]), fromMe=quoted["direction"] == "out"),
            "message": {"conversation": quoted["text"]},
        }
    if not media:
        route = "sendText"
        body.update(text=text, linkPreview=link_preview)
    elif media["kind"] == "voice":
        route = "sendWhatsAppAudio"
        body.update(audio=media["base64"], encoding=True)
    else:
        route = "sendMedia"
        kind = "document" if media["kind"] in ("file", "pdf") else media["kind"]
        if kind not in ("document", "video", "image", "audio"):
            raise Invalid()
        body.update(mediatype=kind, media=media["base64"], caption=text)
        # Evolution re-encodes images as JPEG, then infers MIME from fileName.
        if kind != "image":
            body.update(mimetype=media["mime"], fileName=media["name"])
    result = _object(call("POST", f"/message/{route}/" + quote(session, safe=""), body))
    key = _object(result.get("key"))
    address = group if destination.startswith("group:") else peer
    if (result.get("instanceId") != instance_id or key.get("fromMe") is not True
            or address(key.get("remoteJid")) != destination or result.get("status") == "ERROR"):
        raise Invalid()
    return ref(key.get("id"))
