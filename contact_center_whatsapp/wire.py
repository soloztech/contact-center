# License AGPL-3.0-or-later
"""WhatsApp direct addresses and the shared protobuf JSON message shapes."""
import json
import re

import requests


class Invalid(ValueError):
    """Malformed event or unconfirmed provider result. Never include payloads in this error."""


def peer(jid):
    if not isinstance(jid, str):
        raise Invalid()
    match = re.fullmatch(r"([1-9][0-9]{4,19})(?::[0-9]{1,5})?@(s\.whatsapp\.net|c\.us|lid)", jid or "")
    if not match:
        raise Invalid()
    return ("lid:" if match[2] == "lid" else "pn:") + match[1]


def phone(jid):
    if not isinstance(jid, str):
        raise Invalid()
    value = peer(jid if "@" in jid else jid + "@s.whatsapp.net")
    if not value.startswith("pn:") or len(value) > 18:
        raise Invalid()
    return value[3:]


def ref(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,190}", value):
        raise Invalid()
    return value


def content(message):
    if not isinstance(message, dict):
        raise Invalid()
    if "ephemeralMessage" in message:
        return None
    body = message.get("extendedTextMessage", {})
    text = message.get("conversation") or body.get("text") or ""
    media = False
    for key, kind in (("image", "image"), ("document", "file"), ("audio", "audio"),
                      ("video", "video"), ("sticker", "sticker")):
        if key + "Message" not in message:
            continue
        body = message[key + "Message"]
        if body.get("viewOnce"):
            return None
        mime = (body.get("mimetype") or "application/octet-stream").split(";")[0].strip().lower()
        if mime == "application/pdf":
            kind = "pdf"
        if key == "audio" and (body.get("ptt") or body.get("PTT")):
            kind = "voice"
        media = dict(kind=kind, name=body.get("fileName") or key, mime=mime)
        text = body.get("caption") or ""
        break
    if not text and not media:
        return None
    if not isinstance(text, str) or len(text) > 65536 or "\x00" in text:
        raise Invalid()
    context = body.get("contextInfo") or {}
    quote = context.get("stanzaId") or context.get("stanzaID")
    return dict(text=text, quote=ref(quote) if quote else False, media=media)


def client(origin, header, token):
    """Pinned origin. No redirects, ambient credentials, automatic retry or raw response logs."""
    if not token:
        raise Invalid()

    def call(method, path, body=None):
        if not path.startswith("/") or path.startswith("//"):
            raise Invalid()
        with requests.Session() as session:
            session.trust_env = False
            with session.request(method, origin + path, headers={header: token}, json=body,
                                 allow_redirects=False, timeout=(4, 18), stream=True) as response:
                if not 200 <= response.status_code < 300:
                    raise Invalid()
                # Some media requests echo their base64 in the response.
                limit = 54 * 1024 * 1024 if "/sendMedia/" in path or "/sendWhatsAppAudio/" in path else 1024 * 1024
                raw = bytearray()
                if path.startswith("/chat/getBase64FromMediaMessage/"):
                    limit = 8 * 1024 * 1024
                if path.startswith("/chat/download") and body:
                    size = body.get("FileLength")
                    if type(size) is not int or not 0 < size <= 100_000_000:
                        raise Invalid()
                    limit = 4 * ((size + 2) // 3) + 65536
                for chunk in response.iter_content(65536):
                    if len(raw) + len(chunk) > limit:
                        raise Invalid()
                    raw.extend(chunk)
                return json.loads(raw)
    return call
