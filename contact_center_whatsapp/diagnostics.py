# License AGPL-3.0-or-later
"""Only explicitly scoped, sanitized snapshots can leave the webhook transaction."""
import base64
import gzip
import json
import re
from datetime import timezone

from .waha.gows import EVENTS, is_bot_chat, jid

KEY_PUNCTUATION = re.compile("[^a-z0-9]")
URL = re.compile(r"(?i)https?://[^\s<>]+")
AUTH = re.compile(r"(?i)\b(bearer|basic)\s+[\w.+/=~-]+")
SENSITIVE = re.compile(
    "secret|webhook|password|passwd|token|apikey|authorization|credential|cookie|signature|hmac|"
    "header|privatekey|authkey|identitykey|mediakey|encryptionkey|keydata|"
    "senderkeydistribution|qr|pairingcode|url|directpath|metadata"
)
PRIVATE = {
    "isephemeral",
    "viewonce",
    "isviewonce",
    "isviewoncev2",
    "isviewoncev2extension",
    "viewoncemessage",
    "viewoncemessagev2",
    "viewoncemessagev2extension",
    "ephemeralmessage",
    "expiration",
    "ephemeralexpiration",
    "isgroupstatus",
}


def _clean(value):
    if isinstance(value, dict):
        clean = {}
        for k, v in value.items():
            key = KEY_PUNCTUATION.sub("", k.lower())
            if key in PRIVATE and v:
                raise ValueError("Temporary content")
            if (
                SENSITIVE.search(key)
                or key in ("auth", "config", "credentials", "pwd", "sessiondata", "keys")
                or (key == "key" and not isinstance(v, dict))
            ):
                continue
            clean[k] = _clean(v)
        return clean
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    if isinstance(value, str):
        value = URL.sub("[URL]", value)
        value = AUTH.sub("[AUTH]", value)
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    return value


def _text(value):
    return _clean(value[:250]) if isinstance(value, str) else False


def _archive(payload, normalized):
    obj = {"payload": _clean(payload), "normalized": _clean(normalized)}
    archive = gzip.compress(
        json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":")).encode(),
        compresslevel=2,
    )
    return base64.b64encode(archive)


def _details(conn, event, normalized):
    """Permit only a known account and a direct or opted-in, non-temporary chat."""
    if event["event"] not in EVENTS or jid(event["me"]["id"]) != jid(conn.owner):
        return {}
    if event["event"] == "message.ack.group":
        return {}  # No participant identifiers in the debug archive.
    p = event["payload"]
    data = p["after"] if event["event"] == "message.revoked" else p
    raw = data["_data"]
    info = raw if event["event"] == "message.ack" else raw["Info"]
    peer = info["Chat"]
    if is_bot_chat(peer):
        return dict(reason="Conversa de bot fora do escopo", detail="Somente metadados")
    if info["IsGroup"] is True:
        group = conn._group(peer)
        if (
            not group
            or int(data["timestamp"]) < int(group.since.replace(tzinfo=timezone.utc).timestamp())
        ):
            return {}
    elif info["IsGroup"] is not False or jid(peer) in {
        jid(x) for x in (event["me"].get("lid"), conn.owner) if x
    }:
        return {}
    if data["from"] != peer and (info["IsGroup"] or jid(data["from"]) != jid(peer)):
        return {}
    safe = {
        k: event[k]
        for k in ("event", "timestamp", "id", "engine", "session", "me", "payload")
        if k in event
    }
    return dict(
        archive=_archive(safe, normalized),
        detail="Completo · JSON higienizado",
        event_ref=_text(event.get("id")),
        chat=_text(peer),
        sender=_text(info.get("Sender")),
        alternate=_text(info.get("RecipientAlt" if data.get("fromMe") else "SenderAlt")),
        push_name=_text(info.get("PushName")),
        media=bool(data.get("hasMedia")),
        external_ref=_text(normalized.get("native_id") or info.get("ID")),
        direction=normalized.get("direction") or ("out" if data.get("fromMe") else "in"),
    )


ACTIONS = {
    "message": "message.any", "edit": "message.edited", "revoke": "message.revoked",
    "react": "message.reaction", "ack": "message.ack",
}
EVENTS_BY_PROVIDER = {
    "waha": (*EVENTS, "session.status", "poll.vote", "poll.vote.failed",
             "event.response", "event.response.failed"),
    "evolution": ("messages.upsert", "send.message", "messages.edited", "send.message.update",
                  "messages.update", "messages.delete"),
    "wuzapi": ("Message", "ReadReceipt"),
}


def _names(trace, event):
    """Name only known operations. Never echo arbitrary event strings from the wire."""
    conn = trace["connection"]
    provider = conn._provider
    source = event.get("type" if provider == "wuzapi" else "event")
    if source not in EVENTS_BY_PROVIDER.get(provider, ()):
        source = "outro"
    if provider == "waha":
        if event["session"] != conn.session or event["engine"] != "GOWS":
            return None
        return source, source
    if provider == "evolution" and isinstance(event.get("data"), list) and len(event["data"]) > 1:
        trace["batch"] = True
    action = trace.get("event", {}).get("action")
    return source, ACTIONS.get(action, source)


def _message_details(conn, event, item, msg):
    if conn._provider == "waha":
        return _details(conn, event, item)
    # Only the bridge can establish that the message passed address checks,
    # group admission (including the start date), and the connection boundary.
    if not msg or not item or item["action"] not in ACTIONS:
        return {}
    if item["action"] != "ack" and (msg.cc_revoked or msg.cc_snapshot_id):
        return {}
    if item.get("media") and item["direction"] == "out" and (
        msg.cc_sender_id or msg.cc_media_state == "unavailable"
    ):
        return {}
    if conn._provider == "wuzapi":
        fields = ("type", "instanceName", "state", "event", "base64")
        info = event["event"].get("Info", event["event"])
        chat, sender = info.get("Chat"), info.get("Sender")
        alternate = info.get("RecipientAlt" if info.get("IsFromMe") else "SenderAlt")
        event_ref = info.get("ID")
    elif conn._provider == "evolution":
        fields = ("event", "instance", "sender", "data")
        data = event["data"]
        if isinstance(data, list):
            data, = data
        key = data.get("key", data)
        chat, alternate = key.get("remoteJid"), key.get("remoteJidAlt")
        sender = key.get("participant") or data.get("participant") or (
            event.get("sender") if key.get("fromMe") else chat
        )
        event_ref = data.get("keyId") or key.get("id")
    else:
        return {}
    payload = {key: event[key] for key in fields if key in event}
    # Keep the inline file once, in the original envelope.
    if item.get("media"):
        item = dict(item, media={k: v for k, v in item["media"].items() if k != "base64"})
    return dict(
        archive=_archive(payload, item),
        detail="Completo · JSON higienizado",
        chat=_text(chat), sender=_text(sender), alternate=_text(alternate),
        event_ref=_text(event_ref), external_ref=_text(item["ref"]),
        push_name=_text(item.get("name")), media=bool(item.get("media")),
        direction=item["direction"],
    )


# Only fixed validation messages can be recorded. A Python conversion error,
# for example, can embed an entire private value.
VALUE_CAUSES = {
    "Invalid direct address", "Invalid group address", "Invalid message ID",
    "Not an outgoing message", "Inconsistent peer", "Own address",
    "Receipt peer mismatch", "Receipt direction mismatch", "Receipt ID mismatch",
    "Inconsistent direction", "Unrelated sender", "Unconfirmed addresses",
    "Invalid date", "Invalid body", "Invalid reaction", "Inconsistent reaction ID",
    "Unverified reaction author", "Missing target perspective", "Unrelated reaction target",
    "Inconsistent participant", "Inconsistent target author",
}


def describe(trace, status, values):
    if status == 400 and trace.get("cause") in VALUE_CAUSES:
        values["reason"] = trace["error"] + " · " + trace["cause"]
    event = trace["payload"] if "payload" in trace else json.loads(trace["raw"])
    names = _names(trace, event)
    if not names:
        return False
    values["source_event"], values["event"] = names
    if status == 204 and trace["level"] != "errors":
        _accepted(values, trace, event)


def _accepted(values, trace, event):
    conn = trace["connection"]
    msg = trace.get("message")
    item = trace.get("event", {})
    if trace.get("batch"):
        # One log per HTTP request. Never attribute a mixed batch to the
        # last message, or archive rows ignored by the bridge.
        values.update(result="batch", detail="Somente metadados · lote")
        return
    if trace.get("queued"):
        values.update(result="held", reason="Entrada agendada para processamento")
        return
    if msg:
        if values["event"] == "message.ack":
            metadata = ["cc_channel_id", "cc_state", "cc_expired", "cc_media_expired"]
            if not msg.env.su or not all(
                msg.env.cache.contains(msg, msg._fields[key]) for key in metadata
            ):
                msg.read(metadata, load=None)
        if trace.get("created"):
            result = "created"
        elif values["event"] != "message.any":
            result = "update"
        elif msg.cc_sender_id:
            result = "matched"
        else:
            result = "duplicate"
        values.update(
            result=result, message_ref=msg.id, channel_ref=msg.cc_channel_id.id, state=msg.cc_state
        )
    elif item.get("peer", "").startswith("group:"):
        values.update(reason="Grupo fora do escopo ou anterior à autorização")
    elif item:
        values.update(
            result="held", reason="Atualização antecipada, revogação ou política da conversa"
        )
    else:
        values["reason"] = "Evento ou conteúdo fora do fluxo atual"
    if conn.box_id.retention_enabled or (msg and (msg.cc_expired or msg.cc_media_expired)):
        values["detail"] = "Somente metadados · retenção da caixa"
    elif trace["level"] == "full":
        details = _message_details(conn, event, item, msg)
        if not details:
            if item.get("group_jid"):
                values.update(result="ignored", reason="Grupo fora do escopo ou anterior à autorização")
            values["detail"] = "Somente metadados · sessão, grupo ou origem fora do escopo"
            return
        values.update(details)
        if "archive" in details and msg:
            channel = msg.cc_channel_id
            values["channel_name"] = _text(channel.with_context(prefetch_fields=False).name)
        elif details.get("media"):
            values["reason"] = "Mídia recebida, sem importação pelo conector"
