# License AGPL-3.0-or-later
"""WuzAPI 1.0.9, JSON webhooks and WhatsApp messages."""
import base64
import hmac
import re
from datetime import datetime

from odoo.addons.contact_center_whatsapp.groups import group, jid as to_jid, member
from odoo.addons.contact_center_whatsapp.recovery import media_info
from odoo.addons.contact_center_whatsapp.wire import Invalid, content, peer, phone, ref

from . import actions, groups

CAPS = ("participants", "mentions", "forward", "react", "poll", "poll_group",
        "start", "text", "native_preview", "reply", "receipts", "image", "audio", "audio_no_caption", "video", "file")
_MEDIA = {"pdf": "document", "file": "document", "image": "image", "audio": "audio", "video": "video"}


def authenticate(raw, headers, secret):
    signature = headers.get("x-hmac-signature") or headers.get("X-Hmac-Signature")
    if not secret or not isinstance(signature, str) or not signature.isascii():
        raise Invalid()
    if not hmac.compare_digest(hmac.digest(secret.encode(), raw, "sha256").hex(), signature):
        raise Invalid()


def _data(result):
    if (not isinstance(result, dict) or result.get("success") is not True
            or not isinstance(result.get("data"), dict)):
        raise Invalid()
    return result["data"]


def verify(call, session, owner, *, instance_id):
    data = _data(call("GET", "/session/status"))
    if (not instance_id or data.get("id") != instance_id
            or data.get("connected") is not True or data.get("loggedIn") is not True
            or data.get("name") != session or phone(data.get("jid")) != owner):
        raise Invalid()


def lookup(call, session, number):
    users = _data(call("POST", "/user/check", {"Phone": [number]})).get("Users")
    if not isinstance(users, list) or len(users) != 1 or not isinstance(users[0], dict):
        raise Invalid()
    item = users[0]
    if item.get("IsInWhatsapp") is not True or item.get("Query") not in (number, "+" + number):
        raise Invalid()
    jid = item.get("JID")
    if isinstance(jid, str) and re.fullmatch(r"[1-9][0-9]{4,19}@lid", jid):
        # A LID from /user/check alone is not proof of the typed phone.
        pair = _data(call("GET", "/user/lid/" + number))
        if pair.get("lid") != jid or phone(pair.get("jid")) != number:
            raise Invalid()
        return "pn:" + number, peer(jid)
    if phone(jid) != number:
        raise Invalid()
    return "pn:" + number, None


def _stamp(raw):
    if not isinstance(raw, str):
        raise Invalid()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise Invalid() from None
    if not dt.tzinfo or not 0 < dt.timestamp() < 10**10:
        raise Invalid()
    return int(dt.timestamp())


def _locator(item, message):
    """Signed metadata only. Never use a sender-controlled media host."""
    limit = 100_000_000 if item["media"]["kind"] in ("file", "pdf", "video") else 16 * 1024 * 1024
    metadata = media_info(item, message, limit=limit)
    if not metadata:
        return
    kind, part = metadata
    path = part.get("directPath", "")
    if (len(path) > 2048 or ".." in path or not re.fullmatch(
            r"/(?:o1/)?v/[A-Za-z0-9./_~-]+(?:\?[A-Za-z0-9./_?%&=+~-]+)?", path)):
        return
    if any(len(base64.b64decode(part[key], validate=True)) != 32
           for key in ("mediaKey", "fileSHA256", "fileEncSHA256")):
        return
    item["media"].update(format=kind, locator=dict(
        Url="https://mmg.whatsapp.net" + path, DirectPath=path, Mimetype=part["mimetype"],
        MediaKey=part["mediaKey"], FileLength=part["fileLength"],
        FileSHA256=part["fileSHA256"], FileEncSHA256=part["fileEncSHA256"],
    ))


def decode(data, session, owner, *, instance_id):
    if (not isinstance(data, dict) or not instance_id or data.get("userID") != instance_id
            or not session or data.get("instanceName") != session):
        raise Invalid()
    receipt = data.get("type") == "ReadReceipt"
    if not receipt and data.get("type") != "Message":
        return []
    event = data.get("event")
    if not isinstance(event, dict):
        raise Invalid()
    info = event if receipt else event.get("Info")
    if not isinstance(info, dict) or not isinstance(info.get("Chat"), str):
        raise Invalid()
    grouped = info["Chat"].endswith("@g.us")
    if (grouped != bool(info.get("IsGroup")) or info["Chat"].endswith(("@broadcast", "@newsletter"))
            or (grouped and (receipt or not info.get("Timestamp")))):
        return []
    out = info.get("IsFromMe")
    if type(out) is not bool:
        raise Invalid()
    if receipt:
        state = data.get("state")
        if (out or state not in ("Delivered", "Read")
                or event.get("Type") not in (None, "read" if state == "Read" else "")):
            return []
        state = state.lower()
    if grouped:
        author = member(info["Sender"], info.get("SenderAlt"))
        if (author == "pn:" + owner) != out and author.startswith("pn:"):
            raise Invalid()
        base = dict(peer=group(info["Chat"]), direction="out" if out else "in", author=author)
    else:
        remote = peer(info["Chat"])
        alt = info.get("RecipientAlt" if out else "SenderAlt")
        addresses = {remote, peer(alt)} if alt else {remote}
        own = "pn:" + owner
        if own in addresses or len({a.split(":")[0] for a in addresses}) != len(addresses):
            raise Invalid()
        if out:
            senders = {peer(info.get("Sender"))}
            if info.get("SenderAlt"):
                senders.add(peer(info["SenderAlt"]))
            # Some device echoes expose only the owner LID. Never use it as a peer alias.
            if senders & addresses or any(key.startswith("pn:") and key != own for key in senders):
                raise Invalid()
        elif peer(info.get("Sender")) not in addresses:
            raise Invalid()
        base = dict(peer=remote, aliases=list(addresses - {remote}), direction="out" if receipt or out else "in")
    if receipt:
        ids = event.get("MessageIDs")
        if not isinstance(ids, list) or not ids:
            raise Invalid()
        return [dict(base, action="ack", ref=key, state=state) for key in dict.fromkeys(map(ref, ids))]

    if any(event.get(k) for k in ("IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension", "IsEphemeral")):
        return []
    msg = event.get("Message")
    if not isinstance(msg, dict):
        raise Invalid()
    if info.get("Timestamp"):
        base["timestamp"] = _stamp(info["Timestamp"])
    control = msg.get("protocolMessage")
    if isinstance(control, dict):
        if grouped:
            return []
        kind = control.get("type")
        if type(kind) is not int or kind not in (0, 14):
            return []
        # The protocol key is relative to the author. Use the outer sender's direction.
        key = control.get("key")
        if not isinstance(key, dict):
            raise Invalid()
        base["ref"] = ref(key.get("ID"))
        if kind == 0:
            return [dict(base, action="revoke")]
        edited = content(control.get("editedMessage") or {})
        if not edited or not edited["text"] or "timestamp" not in base:
            return []
        return [dict(base, action="edit", text=edited["text"])]

    name = info.get("PushName")
    base.update(ref=ref(info.get("ID")), name=name if not out and isinstance(name, str) else "")
    if special := actions.decode(msg, base, owner):
        return [special]
    item = content(msg)
    if not item:
        return []
    if item["media"] and data.get("base64"):
        if not isinstance(data["base64"], str):
            raise Invalid()
        item["media"]["base64"] = data["base64"]
    elif item["media"]:
        try:
            _locator(item, msg)
        except (TypeError, KeyError, ValueError, AttributeError):
            pass  # Preserve the message even if its attachment cannot be downloaded.
    return [dict(base, action="message", **item)]


def validate(text, quoted, kind, *, grouped=False):
    # WuzAPI converts these tokens to actual recipients even without explicit selections.
    if grouped and re.search(r"(?<!\w)@(?:everyone\b|[0-9]+\b)", text, re.I):
        raise Invalid()
    if (kind and kind not in _MEDIA) or (kind == "audio" and text):
        raise Invalid()
    if quoted and quoted.get("direction") not in ("in", "out"):
        raise Invalid()


def send(call, session, destination, text, quoted, media, reserved, *, instance_id, mentions=(),
         link_preview=False):
    if link_preview and (quoted or media or mentions):
        raise Invalid()
    if media and media["kind"] == "poll":
        return actions.send_poll(call, session, destination, media, reserved, instance_id)
    kind = media and media["kind"]
    validate(text, quoted, kind)
    # Explicit JIDs prevent bare numeric LIDs from being interpreted as phone numbers.
    jid = to_jid(destination)
    if not instance_id:
        raise Invalid()
    body = dict(Phone=jid, Id=ref(reserved))
    method = "text"
    if media:
        method = _MEDIA[kind]
        mime = media["mime"]
        body[method.title()] = "data:" + mime + ";base64," + media["base64"]
        if method == "audio":
            body.update(ptt=False, mimetype=mime)
        else:
            body.update(MimeType=mime, Caption=text)
        if method == "document":
            body["FileName"] = media["name"]
    else:
        body["Body"] = text
        if link_preview:
            body["LinkPreview"] = True
    if quoted:
        author = quoted["owner"] + "@s.whatsapp.net" if quoted["direction"] == "out" else jid
        body["ContextInfo"] = dict(stanzaID=ref(quoted["ref"]), participant=author)
        body["QuotedMessage"] = dict(conversation=quoted["text"])
    if mentions:
        if not destination.startswith("group:") or quoted or media:
            raise Invalid()
        body["ContextInfo"] = {"MentionedJID": mentions}
    response = _data(call("POST", "/chat/send/" + method, body))
    if response.get("Id") != reserved:
        raise Invalid()
    return reserved
