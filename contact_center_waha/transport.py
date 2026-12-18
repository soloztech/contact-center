# License AGPL-3.0-or-later
"""One attempt per reserved native ID. The transport never retries a POST."""

import re
import time
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

import requests

from .gows import ack_state, group_key, jid, native, sent_id


class Unconfirmed(Exception):
    """A transport result that is unsafe to treat as success."""


class MediaError(Exception):
    """Only an enumerated state leaves the HTTP boundary."""


class Missing(Unconfirmed):
    """The exact session lookup returned HTTP 404."""


@dataclass(frozen=True)
class Client:
    origin: str
    session: str
    owner: str
    api_key: str = field(repr=False)

    def request(self, path, body=None, *, expected=dict):
        # No redirect (credentials must never leave the configured origin).
        try:
            response = requests.request(
                "GET" if body is None else "POST",
                self.origin + path,
                headers={"X-Api-Key": self.api_key, "Accept": "application/json"},
                json=body,
                timeout=(3, 26 if body and "file" in body else 8),
                allow_redirects=False,
            )
            if (
                response.status_code == 404
                and body is None
                and path == "/api/sessions/" + self.session
            ):
                raise Missing()
            if 200 <= response.status_code < 300:
                data = response.json()
                if isinstance(data, expected):
                    return data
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

    def download(self, ref, ext, limit):
        if not re.fullmatch("[A-Za-z0-9_-]{1,200}", ref) or not re.fullmatch(
            "[a-zA-Z0-9]{1,8}", ext
        ):
            raise MediaError("failed")
        path = "/api/files/" + quote(self.session, safe="") + "/" + ref + "." + ext
        deadline = time.monotonic() + 15
        try:
            with requests.get(
                self.origin + path,
                headers={"X-Api-Key": self.api_key, "Accept-Encoding": "identity"},
                timeout=(3, 16),
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code in (404, 410):
                    raise MediaError("expired")
                if response.status_code == 413:
                    raise MediaError("too_large")
                if (
                    response.status_code != 200
                    or response.headers.get("Content-Encoding", "identity") != "identity"
                ):
                    raise MediaError("failed")
                if int(response.headers.get("Content-Length", 0)) > limit:
                    raise MediaError("too_large")
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if len(data) + len(chunk) > limit:
                        raise MediaError("too_large")
                    if time.monotonic() > deadline:
                        raise MediaError("failed")
                    data.extend(chunk)
                return bytes(data)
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
            method = "sendText"
            if "file" in payload:
                if "convert" in payload:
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
