# License AGPL-3.0-or-later
"""One attempt per reserved native ID. The transport never retries a POST."""

import re
import time
from dataclasses import dataclass, field
from io import BytesIO
from urllib.parse import quote, urlencode

import requests

from .gows import ack_state, group_key, history_item, jid, native, sent_id


class Unconfirmed(Exception):
    """A transport result that is unsafe to treat as success."""


class TemporaryLookup(Unconfirmed):
    """A failed GET. Only the manual media retry may use this distinction."""


class MediaError(Exception):
    """Only an enumerated state leaves the HTTP boundary."""


class TemporaryMediaError(MediaError):
    """An interrupted GET. It may be retried once by an authorized operator."""


class Missing(Unconfirmed):
    """The exact session lookup returned HTTP 404."""


@dataclass(frozen=True)
class Client:
    origin: str
    session: str
    owner: str
    api_key: str = field(repr=False)

    def request(self, path, body=None, *, expected=dict, method=None):
        # No redirect (credentials must never leave the configured origin).
        try:
            response = requests.request(
                method or ("GET" if body is None else "POST"),
                self.origin + path,
                headers={"X-Api-Key": self.api_key, "Accept": "application/json"},
                json=body,
                timeout=(3, 105 if body and "file" in body else 32),
                allow_redirects=False,
            )
            if (
                response.status_code == 404
                and body is None
                and path == "/api/sessions/" + self.session
            ):
                raise Missing()
            if (body is None and method in (None, "GET")
                    and response.status_code in (408, 500, 502, 503, 504)
                    and not response.headers.get("Retry-After")):
                raise TemporaryLookup()
            if 200 <= response.status_code < 300:
                if expected is None:
                    return True
                data = response.json()
                if isinstance(data, expected):
                    return data
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            if body is None and method in (None, "GET") and not isinstance(exc, requests.exceptions.SSLError):
                raise TemporaryLookup() from None
        except (requests.RequestException, ValueError):
            pass
        raise Unconfirmed()

    def verify(self):
        session = self.request("/api/sessions/" + quote(self.session, safe=""))
        me = session.get("me")
        if (
            session.get("name") != self.session
            or session.get("status") != "WORKING"
            or not isinstance(me, dict)
            or jid(me.get("id")) != jid(self.owner)
        ):
            raise Unconfirmed()

        return me

    def lookup(self, number):
        """Verify one explicit international number, never guess a local variant."""
        me = self.verify()
        expected = "pn:" + number
        if jid(self.owner) == expected:
            raise ValueError("Own number")
        result = self.request(
            "/api/contacts/check-exists?" + urlencode({"phone": number, "session": self.session})
        )
        if result.get("numberExists") is not True:
            raise ValueError("Number not registered")
        chat = jid(result["chatId"])
        # Some engines reply with a LID. Require positive evidence of the PN
        # before associating it with a conversation.
        pn = jid(result["pn"]) if result.get("pn") else chat
        if pn != expected or (chat.startswith("pn:") and chat != expected):
            raise ValueError("Unconfirmed phone")
        keys = {chat, pn}
        if chat == pn:
            pair = self.request("/api/" + quote(self.session, safe="") + "/lids/pn/" + number)
            if pair.get("lid"):
                lid = jid(pair["lid"])
                if jid(pair["pn"]) != pn or not lid.startswith("lid:"):
                    raise ValueError("Inconsistent pair")
                keys.add(lid)
        if keys.intersection(jid(me[k]) for k in ("id", "lid") if me.get(k)):
            raise ValueError("Own address")
        return keys

    def history(self, start, end, limit):
        params = urlencode(
            {
                "filter.timestamp.gte": start,
                "filter.timestamp.lte": end,
                "sortOrder": "asc",
                "limit": limit,
                "downloadMedia": "false",
                "merge": "true",
            }
        )
        return self.request(
            "/api/" + quote(self.session, safe="") + "/chats/all/messages?" + params, expected=list
        )

    def missing_media(self, ref, scope):
        # Restrict the metadata query to the original second. Never guess an alias.
        stamp = scope["timestamp"]
        me = self.verify()
        rows = self.history(stamp, stamp, 100)
        if len(rows) >= 100 or self.verify().get("lid") != me.get("lid"):
            raise MediaError("unavailable")
        matches = [r for r in rows if r.get("timestamp") == stamp
                   and r.get("_data", {}).get("Info", {}).get("ID") == ref]
        if len(matches) != 1:
            raise MediaError("unavailable")
        item = history_item(matches[0], me, self.owner, group=bool(scope["speakers"]))
        if (not item or item.get("media", {}).get("kind") != scope["kind"]
                or item["native_id"] != ref or item["direction"] != "in"
                or not {item["remote"], *item["aliases"]}.issubset(scope["keys"])
                or not set(item.get("speakers", ())).issubset(scope["speakers"])):
            raise MediaError("unavailable")
        return item["media"]

    def history_extension(self, ref, media):
        # GOWS can look up just the ID, even when the path contains the chat.
        # Compare the returned envelope with the admitted item before reading bytes.
        chat = media["history"]["chat"]
        identity = media["history"].get("identity") or "false_" + chat + "_" + ref
        path = "/api/{}/chats/{}/messages/{}?downloadMedia=true".format(
            *(quote(v, safe="") for v in (self.session, chat, identity))
        )
        try:
            me = self.verify()
            row = self.request(path)
            if self.verify().get("lid") != me.get("lid") or row["id"] != identity:
                raise Unconfirmed()
            item = history_item(row, me, self.owner, self.session, group=chat.endswith("@g.us"))
            actual = item and item.get("media")
            if not actual or any(actual[k] != media[k] for k in (
                "history", "kind", "mime", "size", "digest",
            )):
                raise Unconfirmed()
            return actual["ext"]
        except TemporaryLookup:
            raise TemporaryMediaError("failed") from None
        except (Unconfirmed, ValueError, KeyError, TypeError, AttributeError,
                PermissionError, OverflowError):
            raise MediaError("unavailable") from None

    def download(self, ref, ext, limit):
        if not re.fullmatch("[A-Za-z0-9_-]{1,200}", ref) or not re.fullmatch(
            "[a-zA-Z0-9]{1,8}", ext
        ):
            raise MediaError("failed")
        path = "/api/files/" + quote(self.session, safe="") + "/" + ref + "." + ext
        deadline = time.monotonic() + 100
        try:
            with requests.get(
                self.origin + path,
                headers={"X-Api-Key": self.api_key, "Accept-Encoding": "identity"},
                timeout=(3, 40),
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code in (404, 410):
                    raise MediaError("expired")
                if response.status_code == 413:
                    raise MediaError("too_large")
                if response.status_code in (408, 500, 502, 503, 504) and not response.headers.get("Retry-After"):
                    raise TemporaryMediaError("failed")
                if (
                    response.status_code != 200
                    or response.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise MediaError("failed")
                if int(response.headers.get("Content-Length", 0)) > limit:
                    raise MediaError("too_large")
                data = BytesIO()
                for chunk in response.iter_content(65536):
                    if data.tell() + len(chunk) > limit:
                        raise MediaError("too_large")
                    if time.monotonic() > deadline:
                        raise MediaError("failed")
                    data.write(chunk)
                return data.getvalue()
        except requests.exceptions.SSLError:
            raise MediaError("failed") from None
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError):
            raise TemporaryMediaError("failed") from None
        except (requests.RequestException, ValueError):
            raise MediaError("failed") from None

    def new_id(self):
        data = self.request("/api/" + quote(self.session, safe="") + "/new-message-id")
        return native(data.get("id"))

    def deliver(self, payload, peers, check):
        ref = payload["id"]
        if check:
            path = "/api/{}/chats/{}/messages/{}?downloadMedia=false".format(
                *(quote(v, safe="") for v in (self.session, payload["chatId"], ref))
            )
            reply = self.request(path)
        else:
            method = payload.pop("_cc_interactive", "sendText")
            if method not in ("sendText", "sendPoll", "sendLocation", "sendContactVcard"):
                raise Unconfirmed()
            if "file" in payload:
                mime = payload["file"]["mimetype"]
                if mime in ("image/gif", "video/mp4"):
                    method = "sendVideo"
                elif mime == "image/webp":
                    method = "sendSticker"
                elif "convert" in payload:
                    method = "sendVoice"
                elif payload["file"]["mimetype"].startswith("image/"):
                    method = "sendImage"
                else:
                    method = "sendFile"
            reply = self.request("/api/" + method, payload)
        peer, returned = sent_id(reply.get("id", ""))
        if peer not in peers or returned != ref:
            raise Unconfirmed()
        group = peer.startswith("group:")
        address = group_key if group else jid
        if check and (reply.get("fromMe") is not True or address(reply.get("from")) not in peers):
            raise Unconfirmed()
        state = ack_state(reply["ack"]) if type(reply.get("ack")) is int else "accepted"
        return "sent" if group and state in ("delivered", "read", "played") else state

    def message_action(self, action, chat, target, value):
        """A mutation response identifies an operation, not proof of the final state."""
        if action in ("vote", "list", "event", "link"):
            from .interactive import send_action

            return send_action(self, action, chat, value)
        if action == "react":
            data = dict(session=self.session, messageId=target, reaction=value)
            result = self.request("/api/reaction", data, method="PUT")
        else:
            path = "/api/{}/chats/{}/messages/{}".format(
                *(quote(part, safe="") for part in (self.session, chat, target))
            )
            if action == "edit":
                result = self.request(path, dict(text=value, linkPreview=False), method="PUT")
            elif action == "delete":
                result = self.request(path, method="DELETE")
            else:
                raise ValueError("Unsupported action")
        peer, _operation = sent_id(result["id"])
        if peer != (group_key(chat) if chat.endswith("@g.us") else jid(chat)):
            raise Unconfirmed()
