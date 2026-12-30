# License AGPL-3.0-or-later
"""Direct and group text. No address is inferred from a name, and no HTTP calls are made."""

import base64
import hmac
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from odoo.addons.contact_center.media import MAX_RECEIVE, TYPES


def is_bot_chat(raw):
    # GOWS can present this as a phone in the outer envelope. Trust the native chat.
    return raw.endswith("@bot") and bool(re.fullmatch(r"[0-9]{1,32}@bot", raw))


def jid(raw):
    match = isinstance(raw, str) and re.fullmatch(
        r"([0-9]{1,32})(?::[0-9]+)?@(c\.us|s\.whatsapp\.net|lid)", raw
    )
    if not match:
        raise ValueError("Invalid direct address")
    return ("lid:" if match[2] == "lid" else "pn:") + match[1]


ACK = {-1: "failed", 0: "accepted", 1: "sent", 2: "delivered", 3: "read", 4: "played"}
EVENTS = ("message.any", "message.ack", "message.edited", "message.revoked",
          "message.reaction", "message.ack.group")


def native(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,200}", value)
        or value in (".", "..")
    ):
        raise ValueError("Invalid message ID")
    return value


def group_key(raw):
    if not isinstance(raw, str) or not re.fullmatch(r"[0-9]{1,32}(?:-[0-9]{1,20})?@g\.us", raw):
        raise ValueError("Invalid group address")
    return "group:" + raw.split("@")[0]


def sent_id(value):
    direction, address, ref = value.split("_", 2)
    if direction != "true":
        raise ValueError("Not an outgoing message")
    if address.endswith("@g.us"):
        # Serialized group IDs include the sender after the native ID.
        ref, sender = ref.rsplit("_", 1)
        jid(sender)
        return group_key(address), native(ref)
    return jid(address), native(ref)


def peer_prefix(owner):
    return "whatsapp:" + jid(owner) + ":"


def ack_state(value):
    return ACK.get(value, "unknown") if type(value) is int else "unknown"


def decode(raw, headers, key, session, owner, *, trace=None):
    sig = headers.get("X-Webhook-Hmac", "")
    if not key or headers.get("X-Webhook-Hmac-Algorithm") != "sha512" or not sig.isascii():
        raise PermissionError
    if not hmac.compare_digest(hmac.digest(key, raw, "sha512").hex(), sig):
        raise PermissionError
    event = json.loads(raw)
    if event["session"] != session or event["engine"] != "GOWS":
        raise PermissionError
    if trace is not None:
        trace["payload"] = event
    return _normalize(event, owner)


def _media(data, session, ref):
    """Use the native envelope, never media inside a quote. Do not retain the URL."""
    message = data["_data"].get("Message") or {}
    types = {
        "imageMessage": "image",
        "audioMessage": "audio",
        "documentMessage": "file",
        "videoMessage": "video",
        "ptvMessage": "ptv",
        "stickerMessage": "sticker",
    }
    matches = [(kind, message[k]) for k, kind in types.items() if isinstance(message.get(k), dict)]
    if len(matches) != 1:
        return None
    kind, node = matches[0]
    media = data.get("media") if isinstance(data.get("media"), dict) else {}
    mime = str(node.get("mimetype") or media.get("mimetype") or "").split(";")[0].strip().lower()
    if kind == "audio" and (node.get("PTT") is True or node.get("ptt") is True):
        kind = "voice"
    if kind == "file" and mime == "application/pdf":
        kind = "pdf"
    if kind == "image" and mime == "image/gif":
        kind = "gif"
    if kind == "video" and node.get("gifPlayback"):
        kind = "gif"
    result = dict(kind=kind, mime=mime)
    expected_kind = {"ptv": "video", "voice": "audio"}.get(kind, kind)
    if kind == "gif" and mime == "video/mp4":
        expected_kind = "video"
    if mime not in TYPES or TYPES[mime][0] != expected_kind:
        result["download_only"] = True
    try:
        size = int(node.get("fileLength") or 0)
        if size < 0 or size > MAX_RECEIVE:
            return dict(result, error="too_large")
        if result.get("download_only") and (not size or not mime):
            return dict(result, error="unavailable")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,200}", ref):
            return dict(result, error="unavailable")
        # History previews explicitly disable downloads. Ignore even a cached URL.
        if session is not None:
            stem, _, ext = urlsplit(media.get("url") or "").path.rpartition(".")
            if (stem != "/api/files/" + session + "/" + ref
                    or not re.fullmatch(r"[a-zA-Z0-9]{1,8}", ext)):
                return dict(result, error="unavailable")
            if result.get("download_only") and ext.lower() in ("exe", "bat", "cmd", "js", "msi"):
                return dict(result, error="unsupported")
            result["ext"] = ext
        digest = base64.b64decode(
            node.get("fileSHA256") or node.get("fileSha256") or "", validate=True
        )
        if len(digest) != 32:
            return dict(result, error="unavailable")
        filename = node.get("fileName") or media.get("filename") or ""
        return dict(
            result,
            size=size,
            digest=digest.hex(),
            name=filename[:180] if isinstance(filename, str) else "",
        )
    except (ValueError, TypeError, AttributeError, OverflowError):
        return dict(result, error="unavailable")


def _group_receipt(data, info, own, envelope_ms, remote, ref):
    # The serialized suffix identifies the author of the original, not the reader.
    if jid(data["id"].rsplit("_", 1)[1]) not in own:
        return None
    if info.get("MessageSender") and jid(info["MessageSender"]) not in own:
        return None
    reader = jid(info["Sender"])
    if jid(data["participant"]) != reader or (data.get("to") and jid(data["to"]) != reader):
        return None
    readers = {reader}
    alt = info.get("SenderAlt")
    if alt and not alt.startswith("0@"):
        readers.add(jid(alt))
    if own & readers or any(k.endswith(":0") for k in readers):
        return None
    if len({k.split(":")[0] for k in readers}) != len(readers):
        return None
    level = data.get("ack")
    if type(level) is not int or level not in (2, 3, 4):
        return None
    received = datetime.fromtimestamp(int(envelope_ms) / 1000, timezone.utc)
    # GOWS doesn't supply payload.timestamp for individual group receipts.
    when = datetime.fromisoformat(info["Timestamp"].replace("Z", "+00:00"))
    if not when.tzinfo or (when - received).total_seconds() > 300:
        return None
    return dict(
        action="message.ack.group",
        remote=remote,
        native_id=ref,
        direction="out",
        group_jid=info["Chat"],
        readers=sorted(readers),
        level=level,
        occurred_at=when.astimezone(timezone.utc).replace(tzinfo=None),
    )


def _ad_copy(value, limit):
    if not isinstance(value, str):
        return ""
    # Respect plain-text rendering. Avoid bidi overrides and invalid JSONB characters.
    value = re.sub(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", " ", value[:limit])
    return " ".join(value.split())


def _ad_origin(message):
    """Only the incoming message's own context, not quoted messages or link previews."""
    if not message:
        return
    contexts = [item["contextInfo"] for key, item in message.items()
                if key in ("extendedTextMessage", "imageMessage", "videoMessage", "documentMessage", "audioMessage")
                and isinstance(item, dict) and isinstance(item.get("contextInfo"), dict)]
    if len(contexts) != 1:
        return
    ctx = contexts[0]
    ad = ctx.get("externalAdReply") or {}
    if not isinstance(ad, dict) or ctx.get("isForwarded") or ctx.get("forwardingScore"):
        return
    explicit = ad.get("sourceType") == "ad"
    if not (explicit or ad.get("showAdAttribution") is True
            or ctx.get("entryPointConversionSource") in ("FB_Ads", "fb_ads", "fbads")):
        return
    ref = ad.get("sourceID")
    confirmed = explicit and isinstance(ref, str) and bool(re.fullmatch(r"[1-9][0-9]{0,31}", ref))
    # Keep only public publication links. Drop click identifiers, tracking parameters,
    # redirect paths and remote images. Opening a card requires no external request.
    raw = ad.get("sourceURL")
    url = raw.partition("?")[0].partition("#")[0] if isinstance(raw, str) and len(raw) <= 2048 else ""
    if re.fullmatch(r"https://(?:www\.)?instagram\.com/(?:p|reel)/[A-Za-z0-9_-]{1,80}/?", url):
        platform = "Instagram"
    elif re.fullmatch(r"https://(?:www\.)?facebook\.com/(?:reel|[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}/posts)"
                      r"/[A-Za-z0-9_-]{1,100}/?", url):
        platform = "Facebook"
    else:
        platform = url = ""
    app = ad.get("sourceApp")
    source = "Instagram" if app in ("instagram", "ig") else "Facebook" if app in ("facebook", "fb") else ""
    if platform and source and platform != source:
        return
    return dict(confirmed=confirmed, platform=platform or source, url=url,
                title=_ad_copy(ad.get("title"), 160), body=_ad_copy(ad.get("body"), 480))


def _normalize(event, owner):
    from .interactive import incoming_card, incoming_vote

    action = event["event"]
    if action in ("poll.vote", "poll.vote.failed"):
        return incoming_vote(event, owner)
    response = action in ("event.response", "event.response.failed")
    if not response and action not in EVENTS:
        return None
    me = event["me"]
    if jid(me["id"]) != jid(owner):
        raise PermissionError
    own = {jid(me[k]) for k in ("id", "lid") if me.get(k)}
    prefix = peer_prefix(owner)
    p = event["payload"]
    data = p["after"] if action == "message.revoked" else p
    receipt = action in ("message.ack", "message.ack.group")
    if receipt and data.get("fromMe") is False:
        return None
    info = data["_data"] if receipt else data["_data"]["Info"]
    if action == "message.ack.group" and "Info" in info:
        return None  # A mislabeled message echo is not an individual receipt.
    group = info["Chat"].endswith("@g.us")
    if (
        info["IsGroup"] is not group
        or data.get("isGroupStatus")
        or info["Chat"].endswith(("@broadcast", "@newsletter"))
        or is_bot_chat(info["Chat"])
    ):
        return None
    if receipt and group != (action == "message.ack.group"):
        return None
    if response or action in ("message.any", "message.edited", "message.reaction"):
        raw = data["_data"]
        message = raw.get("Message") or {}
        if (
            any(
                part.get("viewOnce") or (part.get("contextInfo") or {}).get("expiration")
                for part in message.values()
                if isinstance(part, dict)
            )
            or any(
                message.get(k)
                for k in (
                    "viewOnceMessage",
                    "viewOnceMessageV2",
                    "viewOnceMessageV2Extension",
                    "ephemeralMessage",
                )
            )
            or any(
                raw.get(k)
                for k in ("IsEphemeral", "IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension")
            )
        ):
            return None
    address = group_key if group else jid
    remote = address(info["Chat"])
    out = data["fromMe"]
    if not isinstance(out, bool):
        raise ValueError("Inconsistent direction")
    if address(data["from"]) != remote:
        raise ValueError("Inconsistent peer")
    if remote in own:
        raise ValueError("Own address")
    if receipt:
        peer, ref = sent_id(data["id"])
        # GOWS reverses the sender flag, and emits one webhook per item in the batch.
        if peer != remote:
            raise ValueError("Receipt peer mismatch")
        if info["IsFromMe"] is not False:
            raise ValueError("Receipt direction mismatch")
        if not isinstance(info["MessageIDs"], list) or ref not in info["MessageIDs"]:
            raise ValueError("Receipt ID mismatch")
        if group:
            return _group_receipt(data, info, own, event["timestamp"], prefix + remote, ref)
        return dict(
            action=action,
            remote=prefix + remote,
            native_id=ref,
            direction="out",
            state=ack_state(data.get("ack")),
        )
    if out is not info["IsFromMe"]:
        raise ValueError("Inconsistent direction")
    alt = None if group else info.get("RecipientAlt" if out else "SenderAlt")
    keys = {remote, jid(alt)} if alt else {remote}
    if not group and not out and jid(info["Sender"]) not in keys:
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
    if group:
        # Never treat the group as its speaker. A moderator may remove
        # another person's message; only the protocol key identifies the target.
        sender = jid(info["Sender"])
        if sender.endswith(":0") or (sender in own) != out:
            return None
        if data.get("participant") and jid(data["participant"]) != sender:
            return None
        actors = {sender}
        alt = info.get("SenderAlt")
        if alt and not out and not alt.startswith("0@"):
            actors.add(jid(alt))
        if len({k.split(":")[0] for k in actors}) != len(actors) or (not out and own & actors):
            return None
        message = data["_data"].get("Message") or {}
        if not target and data.get("id"):
            # The native ID can itself contain underscores.
            serialized = str(out).lower() + "_" + info["Chat"] + "_" + ref + "_"
            if not data["id"].startswith(serialized) or jid(data["id"][len(serialized) :]) not in (
                own if out else actors
            ):
                return None
        if target:
            key = (message.get("protocolMessage") or {}).get("key") or {}
            if (
                key.get("ID") != ref
                or key.get("remoteJID") != info["Chat"]
                or type(key.get("fromMe")) is not bool
            ):
                return None
            target_out = key["fromMe"]
            who = jid(key["participant"]) if key.get("participant") else None
            if (not target_out and (not who or who in own)) or (
                target_out and who and who not in own
            ):
                return None
            if action == "message.edited" and (
                target_out != out or (not out and who not in actors)
            ):
                return None
            actors = actors if who in actors else {who}
            values["direction"] = "out" if target_out else "in"
        values["group_jid"] = info["Chat"]
        values["speakers"] = sorted(actors) if values["direction"] == "in" else []
    if response:
        from .interactive import incoming_response

        return incoming_response(event, values, keys, own, actors if group else set())
    if action == "message.reaction":
        if out and jid(info["Sender"]) not in own:
            raise ValueError("Unverified reaction author")
        return _reaction(values, data, keys, own, actors if group else set(), stamp)
    if action == "message.revoked":
        return values
    if (data["_data"].get("Message") or {}).get("reactionMessage"):
        return None  # A reaction is never a new conversation message.
    if (data["_data"].get("Message") or {}).get("encEventResponseMessage"):
        return None
    body = data.get("body")
    if action == "message.any" and not out and not group:
        ad = _ad_origin(message)
        if ad:
            values["ad_origin"] = ad
            if ad["confirmed"] and not data.get("hasMedia") and (body is None or isinstance(body, str) and not body.strip()):
                body = "Contato pelo anúncio"
    if data.get("hasMedia"):
        if action != "message.any":
            return None
        media = _media(data, event["session"], ref)
        if not media:
            return None
        values["media"] = media
        body = body if isinstance(body, str) else ""
    elif action == "message.any" and (card := incoming_card(data)):
        values["interactive"] = card
        body = card["text"]
    elif not isinstance(body, str) or not body.strip():
        return None
    if len(body) > 65536 or "\x00" in body:
        raise ValueError("Invalid body")
    values["text"] = body
    if action == "message.edited":
        return values
    name = info.get("PushName") if not out else None
    fallback = "Participante " + sender.split(":")[-1][-4:] if group else "WhatsApp " + remote[-4:]
    values["name"] = name.strip()[:120] if isinstance(name, str) and name.strip() else fallback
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
        if group and values["state"] in ("read", "delivered", "played"):
            values["state"] = "sent"
    reply = data.get("replyTo")
    if isinstance(reply, dict) and reply.get("id"):
        # Never learn a new peer from a quoted participant or a forwarded status.
        try:
            target_id = native(reply["id"])
            who = jid(reply["participant"]) if reply.get("participant") else False
            author = "out" if who in own else prefix + who if who else False
            if group and author != "out":
                author = prefix + remote + "/" + who if who else "invalid"
            content = data["_data"].get("Message") or {}
            for item in content.values():
                ctx = item.get("contextInfo") if isinstance(item, dict) else None
                remote_jid = ctx and ctx.get("remoteJID")
                if remote_jid and address(remote_jid) not in keys:
                    author = "invalid"
            values["quote"] = (target_id, author)
        except (ValueError, AttributeError):
            values["quote"] = ("?", "invalid")
    return values


# Single emoji sequence, including flags, keycaps, modifiers, ZWJ and tag flags.
# Refuse text, bidi overrides and arbitrary combinations in the reaction chip.
_SYMBOL = (
    r"[\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u21ff\u2300-\u23ff"
    r"\u24c2\u25aa-\u27bf\u2934\u2935\u2b00-\u2bff\u3030\u303d\u3297\u3299"
    r"\U0001f000-\U0001faff]\ufe0f?[\U0001f3fb-\U0001f3ff]?"
)
_EMOJI = re.compile(
    rf"(?:{_SYMBOL})(?:\u200d{_SYMBOL})*"
    r"|[\U0001f1e6-\U0001f1ff]{2}|[0-9#*]\ufe0f?\u20e3"
    r"|\U0001f3f4[\U000e0020-\U000e007e]+\U000e007f"
)


def _reaction(values, data, peers, own, actors, stamp):
    """GOWS serializes the original protocol key from the reactor's perspective."""
    raw = data["_data"]["Message"]["reactionMessage"]
    key = raw["key"]
    reaction = data["reaction"]
    emoji = reaction["text"]
    if (
        not isinstance(emoji, str)
        or emoji != raw.get("text", "")
        or len(emoji) > 32
        or (emoji and not _EMOJI.fullmatch(emoji))
    ):
        raise ValueError("Invalid reaction")
    group = bool(values.get("group_jid"))
    out = values["direction"] == "out"
    ref = native(key["ID"])
    same = key["fromMe"]
    if type(same) is not bool:
        raise ValueError("Missing target perspective")
    address = group_key if group else jid
    peer = address(key["remoteJID"])
    if peer not in peers and not (not group and not out and peer in own):
        raise ValueError("Unrelated reaction target")
    # Check both serialized IDs without splitting underscores in native IDs.
    for serialized, mine, chats, expected, senders in (
        (data["id"], out, peers, values["native_id"], own if out else actors),
        (
            reaction["messageId"],
            same,
            {peer},
            ref,
            own if same else {jid(key["participant"])} if group else set(),
        ),
    ):
        flag, chat, rest = serialized.split("_", 2)
        if group:
            rest, actor = rest.rsplit("_", 1)
            if jid(actor) not in senders:
                raise ValueError("Inconsistent participant")
        if flag != str(mine).lower() or address(chat) not in chats or rest != expected:
            raise ValueError("Inconsistent reaction ID")

    target = ""
    if group:
        if same:
            target = "" if out else sorted(actors)[0]
        else:
            who = jid(key["participant"])
            if who in (own if out else actors) or who.endswith(":0"):
                raise ValueError("Inconsistent target author")
            target = "" if who in own else who
        target_out = not target
    else:
        target_out = out == same
        if key.get("participant") and jid(key["participant"]) not in (own if target_out else peers):
            raise ValueError("Inconsistent target author")
    ms = int(raw.get("senderTimestampMS") or stamp * 1000)
    if abs(ms - stamp * 1000) > 300000:
        ms = stamp * 1000
    name = data["_data"]["Info"].get("PushName")
    values.update(
        operation=values["native_id"],
        native_id=ref,
        reactor_out=out,
        reactor_name=name.strip()[:120] if isinstance(name, str) else "",
        direction="out" if target_out else "in",
        target=target,
        emoji=emoji,
        stamp_ms=ms,
    )
    return values


def history_text(data, me, owner):
    if not data.get("hasMedia"):
        return history_item(data, me, owner)


def history_item(data, me, owner, session=None, *, group=False):
    """Normalize an authenticated REST result, not a client-supplied webhook."""
    raw = data.get("_data") or {}
    info = raw.get("Info") or {}
    if raw.get("IsReal") is not True or data.get("isGroupStatus"):
        return None
    if any(
        raw.get(k)
        for k in ("IsViewOnce", "IsViewOnceV2", "IsViewOnceV2Extension", "IsEphemeral", "IsEdit")
    ):
        return None
    message = raw.get("Message") or {}
    extended = message.get("extendedTextMessage") or {}
    text = message.get("conversation") or extended.get("text")
    if data.get("hasMedia"):
        if data["hasMedia"] is not True or data.get("fromMe") is not False:
            return None
    elif not text or text != data.get("body") or (extended.get("contextInfo") or {}).get("expiration"):
        return None
    chat = info.get("Chat", "")
    if (info.get("IsGroup") is not group or chat.endswith("@g.us") != group
            or chat.endswith(("@broadcast", "@newsletter")) or is_bot_chat(chat)):
        return None
    if group:
        # Only an individual, previously admitted file. _normalize verifies its speaker.
        if not data.get("hasMedia") or not data.get("id"):
            return None
    else:
        if jid(chat) in {jid(me[k]) for k in ("id", "lid") if me.get(k)}:
            return None
        direction, peer, ref = data["id"].split("_", 2)
        if direction != str(data["fromMe"]).lower() or jid(peer) != jid(chat) or ref != info["ID"]:
            raise ValueError("History identity mismatch")
    item = _normalize(
        {"event": "message.any", "timestamp": data["timestamp"] * 1000,
         "me": me, "payload": data, "session": session},
        owner,
    )
    if item and "media" in item:
        media = item["media"]
        if media.get("error") or not media["size"]:
            return None
        if not group:
            kind, number = jid(peer).split(":")
            chat = number + ("@lid" if kind == "lid" else "@c.us")
        media["history"] = {"chat": chat, "timestamp": data["timestamp"]}
        if group:
            media["history"].update(identity=data["id"], speakers=item["speakers"])
    return item
