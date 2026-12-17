# License AGPL-3.0-or-later
"""Direct text only. No address is inferred from a name, and no HTTP calls are made."""

import hmac
import json
import re
from datetime import datetime, timezone


def jid(raw):
    match = isinstance(raw, str) and re.fullmatch(
        r"([0-9]{1,32})(?::[0-9]+)?@(c\.us|s\.whatsapp\.net|lid)", raw
    )
    if not match:
        raise ValueError("Invalid direct address")
    return ("lid:" if match[2] == "lid" else "pn:") + match[1]


ACK = {-1: "failed", 0: "accepted", 1: "sent", 2: "delivered", 3: "read", 4: "played"}
EVENTS = ("message.any", "message.ack", "message.edited", "message.revoked")


def native(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,200}", value)
        or value in (".", "..")
    ):
        raise ValueError("Invalid message ID")
    return value


def sent_id(value):
    direction, address, ref = value.split("_", 2)
    if direction != "true":
        raise ValueError("Not an outgoing message")
    return jid(address), native(ref)


def peer_prefix(owner):
    return "whatsapp:" + jid(owner) + ":"


def ack_state(value):
    return ACK.get(value, "unknown") if type(value) is int else "unknown"


def decode(raw, headers, key, session, owner):
    sig = headers.get("X-Webhook-Hmac", "")
    if not key or headers.get("X-Webhook-Hmac-Algorithm") != "sha512" or not sig.isascii():
        raise PermissionError
    if not hmac.compare_digest(hmac.digest(key, raw, "sha512").hex(), sig):
        raise PermissionError
    event = json.loads(raw)
    if event["session"] != session or event["engine"] != "GOWS":
        raise PermissionError
    return _normalize(event, owner)


def _normalize(event, owner):
    action = event["event"]
    if action not in EVENTS:
        return None
    me = event["me"]
    if jid(me["id"]) != jid(owner):
        raise PermissionError
    own = {jid(me[k]) for k in ("id", "lid") if me.get(k)}
    prefix = peer_prefix(owner)
    p = event["payload"]
    data = p["after"] if action == "message.revoked" else p
    receipt = action == "message.ack"
    if receipt and data.get("fromMe") is False:
        return None
    info = data["_data"] if receipt else data["_data"]["Info"]
    if info["IsGroup"] is not False or info["Chat"].endswith(
        ("@g.us", "@broadcast", "@newsletter")
    ):
        return None
    remote = jid(info["Chat"])
    out = data["fromMe"]
    if not isinstance(out, bool) or jid(data["from"]) != remote or remote in own:
        raise ValueError("Inconsistent peer")
    if receipt:
        peer, ref = sent_id(data["id"])
        # GOWS reverses the sender flag, and emits one webhook per item in the batch.
        if (
            peer != remote
            or info["IsFromMe"] is not False
            or not isinstance(info["MessageIDs"], list)
            or ref not in info["MessageIDs"]
        ):
            raise ValueError("Inconsistent receipt")
        return dict(
            action=action,
            remote=prefix + remote,
            native_id=ref,
            direction="out",
            state=ack_state(data.get("ack")),
        )
    if out is not info["IsFromMe"]:
        raise ValueError("Inconsistent direction")
    alt = info.get("RecipientAlt" if out else "SenderAlt")
    keys = {remote, jid(alt)} if alt else {remote}
    if not out and jid(info["Sender"]) not in keys:
        raise ValueError("Unrelated sender")
    if own & keys or len({k.split(":")[0] for k in keys}) != len(keys):
        raise ValueError("Unconfirmed addresses")
    stamp = int(data["timestamp"])
    if stamp <= 0 or stamp > int(event["timestamp"]) // 1000 + 300:
        raise ValueError("Invalid date")
    date = datetime.fromtimestamp(stamp, timezone.utc).replace(tzinfo=None)
    target = {"message.revoked": "revokedMessageId", "message.edited": "editedMessageId"}.get(
        action
    )
    ref = native(p[target] if target else info["ID"])
    values = dict(
        action=action,
        remote=prefix + remote,
        aliases=[prefix + k for k in keys - {remote}],
        native_id=ref,
        direction="out" if out else "in",
        occurred_at=date,
    )
    if action == "message.revoked":
        return values
    body = data.get("body")
    if data.get("hasMedia") or not isinstance(body, str) or not body.strip():
        return None
    if len(body) > 65536 or "\x00" in body:
        raise ValueError("Invalid body")
    values["text"] = body
    if action == "message.edited":
        return values
    name = info.get("PushName") if not out else None
    values["name"] = (
        name[:120] if isinstance(name, str) and name.strip() else "WhatsApp " + remote[-4:]
    )
    if out:
        # GOWS compares devices, not people. "app" can also be another bridge.
        source = data.get("source")
        values["external_source"] = "external_api" if source == "api" else "unknown"
        if source == "app":
            try:
                if jid(info.get("Sender")) in own:
                    values["external_source"] = "external_device"
            except ValueError:
                pass  # Keep the message without inferring its operator.
        values["state"] = ack_state(data.get("ack")) if data.get("ack") is not None else "accepted"
    reply = data.get("replyTo")
    if isinstance(reply, dict) and reply.get("id"):
        # Never learn a new peer from a quoted participant or a forwarded status.
        try:
            target_id = native(reply["id"])
            who = jid(reply["participant"]) if reply.get("participant") else False
            author = "out" if who in own else prefix + who if who else False
            content = data["_data"].get("Message") or {}
            for item in content.values():
                ctx = item.get("contextInfo") if isinstance(item, dict) else None
                remote_jid = ctx and ctx.get("remoteJID")
                if remote_jid and jid(remote_jid) not in keys:
                    author = "invalid"
            values["quote"] = (target_id, author)
        except (ValueError, AttributeError):
            values["quote"] = ("?", "invalid")
    return values


def history_text(data, me, owner):
    """Normalize an authenticated REST result, not a client-supplied webhook."""
    raw = data.get("_data") or {}
    info = raw.get("Info") or {}
    if raw.get("IsReal") is not True or data.get("hasMedia") or data.get("isGroupStatus"):
        return None
    if any(
        raw.get(k)
        for k in ("IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension", "IsEphemeral", "IsEdit")
    ):
        return None
    message = raw.get("Message") or {}
    extended = message.get("extendedTextMessage") or {}
    text = message.get("conversation") or extended.get("text")
    if (
        not text
        or text != data.get("body")
        or (extended.get("contextInfo") or {}).get("expiration")
    ):
        return None
    if info.get("IsGroup") is not False or info.get("Chat", "").endswith(
        ("@broadcast", "@newsletter", "@g.us")
    ):
        return None
    if jid(info["Chat"]) in {jid(me[k]) for k in ("id", "lid") if me.get(k)}:
        return None
    direction, peer, ref = data["id"].split("_", 2)
    if (
        direction != str(data["fromMe"]).lower()
        or jid(peer) != jid(info["Chat"])
        or ref != info["ID"]
    ):
        raise ValueError("History identity mismatch")
    return _normalize(
        {"event": "message.any", "timestamp": data["timestamp"] * 1000, "me": me, "payload": data},
        owner,
    )
