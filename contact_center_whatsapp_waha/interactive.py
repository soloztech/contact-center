# License AGPL-3.0-or-later
"""Typed WhatsApp content. Only send routes that preserve IDs use message delivery."""

import base64
import io
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from PIL import Image, ImageDraw

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .actions import WAIT, _digest
from .gows import _normalize, group_key, jid, native, peer_prefix, sent_id

SEND = {"poll": "sendPoll", "location": "sendLocation", "contact": "sendContactVcard"}
ACTIONS = {"vote": "sendPollVote", "list": "sendList", "link": "send/link-custom-preview",
           "event": None}


def _line(value, limit=255):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit or re.search(
        r"[\x00-\x1f\x7f]", value
    ):
        raise ValidationError("Confira o texto e o limite de caracteres.")
    return value.strip()


def _options(items, is_list=False):
    count, size = (10, 24) if is_list else (12, 100)
    if not isinstance(items, list) or not (1 if is_list else 2) <= len(items) <= count:
        raise ValidationError("Confira a quantidade de opções.")
    options = [_line(v, size) for v in items]
    if len(set(options)) != len(options):
        raise ValidationError("Use opções diferentes.")
    return options


def _poll(title, items, multiple):
    if type(multiple) is not bool:
        raise ValidationError("Informe se a enquete admite mais de uma resposta.")
    poll = dict(name=_line(title), options=_options(items), multipleAnswers=multiple)
    return dict(kind="poll", text="Enquete · " + poll["name"], payload=dict(poll=poll))


def _location(title, lat, lon):
    if any(type(v) not in (int, float) or not -limit <= v <= limit
           for v, limit in ((lat, 90), (lon, 180))):
        raise ValidationError("Latitude ou longitude inválida.")
    name = _line(title or "Localização")
    return dict(kind="location", text=f"{name} · {lat}, {lon}",
                payload=dict(title=name, latitude=lat, longitude=lon))


def _thumbnail(data):
    # Accept local bytes only. Strip metadata and never let WAHA fetch user-supplied images.
    if not isinstance(data, str) or len(data) > 350000:
        raise ValidationError("Escolha uma miniatura JPEG ou PNG de até 256 KiB.")
    try:
        raw = base64.b64decode(data, validate=True)
        if len(raw) > 256 * 1024:
            raise ValueError
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG"]) as im:
            if max(im.size) > 2048 or getattr(im, "is_animated", False):
                raise ValueError
            im.thumbnail((480, 480))
            image = io.BytesIO()
            im.convert("RGB").save(image, "JPEG", quality=82)
    except (ValueError, OSError, Image.DecompressionBombError):
        raise ValidationError("Miniatura inválida. Use JPEG ou PNG de até 2048 × 2048.")
    return dict(filename="preview.jpg", mimetype="image/jpeg",
                data=base64.b64encode(image.getvalue()).decode("ascii"))


def _link_preview(text, url):
    """A local domain card. Never visit a pasted page or its redirects."""
    try:
        parsed = urlsplit(_line(url, 2048))
        host = parsed.hostname or ""
        valid = (parsed.scheme == "https" and re.fullmatch(
            r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}", host)
            and parsed.netloc.lower() == host and len(host) <= 253
            and not host.endswith((".local", ".localhost", ".internal", ".lan"))
            and not re.search(r"[\\\s]", url)
            and isinstance(text, str) and url in text.split()
            and len(re.findall("https?://", text, re.I)) == 1)
    except ValueError:
        valid = False
    if not valid:
        raise ValidationError(_("Confira o endereço ou envie sem a prévia."))
    image = Image.new("RGB", (128, 128), "#146b54")
    pen = ImageDraw.Draw(image)
    for x in (20, 56):
        pen.rounded_rectangle((x, 44, x + 52, 84), radius=20, outline="white", width=7)
    pen.line((44, 64, 84, 64), fill="white", width=7)
    stream = io.BytesIO()
    image.rotate(45, fillcolor="#146b54").save(stream, "JPEG", quality=85)
    thumbnail = dict(filename="preview.jpg", mimetype="image/jpeg",
                     data=base64.b64encode(stream.getvalue()).decode("ascii"))
    return dict(text=text, preview=dict(url=url, title=host, description="", image=thumbnail))


def _build(kind, data):
    title = _line(data.get("title"), {"event": 100, "list": 60}.get(kind, 255))
    if kind == "poll":
        return _poll(title, data.get("options"), data.get("multiple", False))
    if kind == "location":
        return _location(title, data.get("latitude"), data.get("longitude"))
    if kind == "contact":
        phone = _line(data.get("phone"), 16)
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone) or re.search(r"[\\;,]", title):
            raise ValidationError("Confira o nome e o telefone com + e código do país.")
        item = dict(fullName=title, phoneNumber=phone, whatsappId=phone[1:])
        return dict(kind=kind, text=f"Contato · {title} · {phone}", payload=dict(contacts=[item]))
    description = _line(data["description"], 1024) if data.get("description") else ""
    if kind == "list":
        rows = [dict(title=v, rowId=str(i))
                for i, v in enumerate(_options(data.get("options"), True), 1)]
        return dict(message=dict(title=title, description=description or title, button="Escolher",
                                 sections=[dict(title=title, rows=rows)]))
    if kind == "event":
        start, end = data.get("start"), data.get("end")
        if (type(start) is not int or not datetime.now(timezone.utc).timestamp() < start < 253402300800
                or (end is not None and (type(end) is not int or not start < end < 253402300800))):
            raise ValidationError("Use uma data futura e um término posterior ao início.")
        event = dict(name=title, startTime=start, description=description)
        if end:
            event["endTime"] = end
        if data.get("location"):
            event["location"] = dict(name=_line(data["location"]))
        return dict(event=event)
    if kind == "link":
        url = _line(data.get("url"), 2048)
        try:
            parsed = urlsplit(url)
            if (parsed.scheme != "https" or not parsed.hostname or "." not in parsed.hostname
                    or parsed.username is not None or re.search(r"[\\\s]", url)):
                raise ValueError
        except ValueError:
            raise ValidationError("Informe um link HTTPS válido.")
        return dict(text=url, preview=dict(url=url, title=title, description=description,
                                           image=_thumbnail(data.get("image"))))
    raise ValidationError("Formato indisponível.")


def _card(kind, *parts):
    text = " · ".join(" ".join(p.split()) for p in parts if isinstance(p, str) and p.strip())
    return dict(kind=kind, text=_line(text, 8000))


def _list_card(item):
    choices = [r["title"] for s in item["sections"] for r in s["rows"]][:10]
    title, description = item["title"], item.get("description")
    return _card("list", "Lista", title, description if description != title else None, *choices)


def _event_card(item):
    date = datetime.fromtimestamp(int(item["startTime"]), timezone.utc)
    canceled = item.get("isCanceled")
    return _card("event_canceled" if canceled else "event",
                 "Evento cancelado" if canceled else "Evento",
                 item["name"], date.strftime("%d/%m/%Y %H:%M UTC"),
                 (item.get("location") or {}).get("name"), item.get("description"))


def incoming_card(data):
    """Keep a readable summary, never raw vCards, external thumbnails or provider metadata."""
    raw = data["_data"].get("Message") or {}
    try:
        for key in ("pollCreationMessage", "pollCreationMessageV2", "pollCreationMessageV3",
                    "pollCreationMessageV4", "pollCreationMessageV5"):
            if key in raw:
                p = raw[key]
                return _poll(p["name"], [o["optionName"] for o in p["options"]],
                             p.get("selectableOptionsCount") != 1)
        if "locationMessage" in raw:
            loc = raw["locationMessage"]
            return _location(loc.get("name"), loc["degreesLatitude"], loc["degreesLongitude"])
        if "eventMessage" in raw:
            return _event_card(raw["eventMessage"])
        if "listMessage" in raw:
            return _list_card(raw["listMessage"])
        if "listResponseMessage" in raw:
            item = raw["listResponseMessage"]
            row = (item.get("singleSelectReply") or {}).get("selectedRowID")
            return _card("list_reply", "Opção escolhida", item.get("title") or row)
        cards = (raw.get("contactsArrayMessage") or {}).get("contacts") or []
        if raw.get("contactMessage"):
            cards = [raw["contactMessage"]]
        if data.get("vCards") and not cards:
            cards = [dict(vcard=v) for v in data["vCards"][:20]]
        if cards:
            contacts = []
            for item in cards[:20]:
                lines = item.get("vcard", "").splitlines()
                name = item.get("displayName") or next(
                    (s[3:] for s in lines if s.upper().startswith("FN:")), "Contato"
                )
                numbers = [s.split(":", 1)[1] for s in lines
                           if re.fullmatch(r"TEL(?:;[^:]*)?:[+()\d .-]{2,40}", s, re.I)]
                contacts.append(" ".join([name, *numbers[:3]]))
            return _card("contact", "Contato", *contacts)
        link = raw.get("extendedTextMessage") or {}
        if link.get("title") and (link.get("matchedText") or link.get("canonicalURL")):
            body = data.get("body") or link["text"]
            # The API echo can precede the POST result. Keep the operator's
            # original text regardless of the order in which the two arrive.
            if data.get("fromMe") is True and data.get("source") == "api" and isinstance(body, str) and body.strip():
                return dict(kind="link", text=body)
            return dict(kind="link", text=_line(link["title"]) + "\n" + body)
    except (AttributeError, KeyError, TypeError, ValueError, ValidationError, OSError, OverflowError):
        if not data.get("body"):
            return _card("unknown", "Conteúdo interativo indisponível")


def _choices(items):
    return (isinstance(items, list) and len(items) <= 12
            and all(isinstance(v, str) and 0 < len(v) <= 100 for v in items)
            and len(set(items)) == len(items))


RSVP = {"GOING": "Vai", "MAYBE": "Talvez", "NOT_GOING": "Não vai"}


def incoming_response(event, values, peers, own, actors):
    """GOWS eventCreationKey is relative to the responder, like a reaction key."""
    p = event["payload"]
    raw = p["_data"]
    key = raw["Message"]["encEventResponseMessage"]["eventCreationMessageKey"]
    creation = p["eventCreationKey"]
    same = key["fromMe"]
    out = p["fromMe"]
    group = bool(values.get("group_jid"))
    address = group_key if group else jid
    peer = address(key["remoteJID"])
    flag, chat, ref = creation["id"].split("_", 2)
    if (type(same) is not bool or creation["fromMe"] is not same
            or flag != str(same).lower() or address(chat) != peer
            or (peer not in peers and (group or out or peer not in own))
            or (out and jid(raw["Info"]["Sender"]) not in own)):
        return None
    author = jid(key["participant"]) if key.get("participant") else None
    target_out = out == same
    if group:
        if "@" in ref:
            ref, participant = ref.rsplit("_", 1)
            if jid(participant) != author:
                return None
        if same:
            if author and author not in (own if out else actors):
                return None
            if not out:
                author = author or sorted(actors)[0]
        else:
            if not author or author in (own if out else actors) or author.endswith(":0"):
                return None
            target_out = author in own
    elif author and author not in (own if target_out else peers):
        return None
    if native(ref) != key["ID"]:
        return None
    failed = event["event"] == "event.response.failed"
    answer = p["eventResponse"]
    stamp = int(p["timestamp"]) * 1000
    choice, guests = None, 0
    if failed:
        if answer is not None:
            return None
    else:
        choice = answer["response"]
        guests = answer.get("extraGuestCount", 0)
        ms = int(answer["timestampMs"])
        if (choice not in RSVP or type(guests) is not int or not 0 <= guests <= 4294967295
                or ms <= 0 or abs(ms - stamp) > 300000):
            return None
        stamp = ms
    name = raw["Info"].get("PushName")
    values.update(native_id=ref, direction="out" if target_out else "in",
                  poll_author=author, voter_out=out, stamp_ms=stamp, failed=failed,
                  name=(name.strip()[:120] if isinstance(name, str) else "") or "WhatsApp",
                  response=choice, guests=guests)
    return values


def _attendance(ballots):
    totals = dict.fromkeys(RSVP, 0)
    guests = 0
    for ballot in ballots.values():
        choice = ballot.get("response")
        if choice:
            totals[choice] += 1
            if choice == "GOING":
                guests += ballot["guests"]
    parts = [f"{RSVP[k]} ({n})" for k, n in totals.items() if n]
    if guests:
        parts.append(f"Acompanhantes ({guests})")
    if ballots.get("out", {}).get("response"):
        parts.append("Caixa · " + RSVP[ballots["out"]["response"]])
    if any(b["failed"] for b in ballots.values()):
        parts.append("Há respostas sem confirmação")
    return " · ".join(parts)


def incoming_vote(event, owner):
    """Reuse normal peer, sender, timestamp, group and privacy validation."""
    p = event["payload"]
    vote, poll, raw = p["vote"], p["poll"], p["_data"]
    stamp = int(vote["timestamp"])
    values = _normalize(dict(event, event="message.any", payload=dict(
        vote, _data=raw, body="Voto", timestamp=stamp // 1000)), owner)
    if not values:
        return None
    target = poll["fromMe"]
    flag, peer, ref = poll["id"].split("_", 2)
    group = values.get("group_jid")
    who = None
    if group and "@" in ref:
        ref, participant = ref.rsplit("_", 1)
        who = jid(participant)
    native(ref)
    key = raw["Message"]["pollUpdateMessage"]["pollCreationMessageKey"]
    address = group_key if group else jid
    known = {values["remote"], *values["aliases"]}
    own = {jid(event["me"][k]) for k in ("id", "lid") if event["me"].get(k)}
    # GOWS may serialize our PN as the poll author while the signed
    # creation key still carries our LID. Only the session proves that pair.
    author = jid(key["participant"]) if group and key.get("participant") else None
    if (type(target) is not bool or str(target).lower() != flag
            or key["ID"] != ref or peer_prefix(owner) + address(peer) not in known
            or (group and key.get("remoteJID") and key["remoteJID"] != group)
            or (author and author != who and not (target and author in own and who in own))
            or (who and (who in own) != target)
            or (vote["fromMe"] and jid(raw["Info"]["Sender"]) not in own)):
        return None
    failed = event["event"] == "poll.vote.failed"
    selected = [] if failed else vote.get("selectedOptions")
    if not _choices(selected):
        return None
    values.update(action=event["event"], native_id=ref, direction="out" if target else "in",
                  poll_author=who, voter_out=vote["fromMe"], selected=selected, failed=failed,
                  stamp_ms=stamp)
    return values


def _flag(conn):
    return conn and os.getenv("CC_WAHA_INTERACTIVE_" + conn.route_id.upper()) == "1"


def _enabled(conn, ch, peers, uid):
    box = ch.cc_box_id
    return bool(_flag(conn) and box.active and conn.box_id == box and ch.cc_episode_id
                and peers and conn._can_send() and not conn._disputed(peers)
                and uid in ch._cc_active(box._eligible()).ids
                and (not ch.cc_is_group or conn._group_for_channel(ch).mode == "reply"))


def _can_vote(msg):
    return bool(msg and msg.cc_interactive and msg.cc_interactive.get("kind") == "poll"
                and msg.cc_external_id and not msg.cc_revoked and not msg.cc_edited_at
                and msg.cc_state in ("received", "accepted", "sent", "delivered", "read", "played"))


def _valid(poll, votes):
    return (_choices(votes) and (poll["multipleAnswers"] or len(votes) <= 1)
            and set(votes).issubset(poll["options"]))


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _apply_event(self, values, *, origin="live"):
        card = values.pop("interactive", None)
        group_jid = values.get("group_jid")
        msg = super()._apply_event(values, origin=origin)
        if (msg and card and not msg.cc_interactive and not msg.cc_revoked
                and not msg.cc_edited_at and not msg.cc_sender_id and msg._plain() == card["text"]):
            msg.cc_interactive = card if card["kind"] == "poll" else {"kind": card["kind"]}
            if card["kind"] in ("poll", "event"):
                self._early_ballots(msg, group_jid)
        return msg

    def _update_message(self, msg, revoked, edited, replacement, state):
        super()._update_message(msg, revoked, edited, replacement, state)
        if (msg.cc_revoked or msg.cc_edited_at) and msg.cc_interactive:
            msg.cc_interactive = False

    def _hold_ballot(self, values, speakers):
        # Store only the normalized answer. Never create a conversation for a vote.
        keys = ("remote", "direction", "native_id", "poll_author", "voter_out", "stamp_ms",
                "failed", "response", "guests", "selected", "name")
        data = {key: values[key] for key in keys if key in values}
        data.update(speakers=speakers, occurred_at=values["occurred_at"].isoformat())
        self.env["cc.waha.work"].sudo().create(dict(
            connection_id=self.id, generation=self.generation, operation="ballot",
            card_ref=values["native_id"], actor_id=SUPERUSER_ID, params=data,
        ))
        return False

    def _early_ballots(self, msg, group_jid):
        from .processing import LIFETIME

        pending = self.env["cc.waha.work"].sudo().search([
            ("card_ref", "=", msg.cc_external_id), ("connection_id", "=", self.id),
            ("generation", "=", self.generation), ("operation", "=", "ballot"),
            ("create_date", ">=", fields.Datetime.now() - LIFETIME),
        ])
        if not pending:
            return
        group = self._group(group_jid) if group_jid else None
        ch = msg.cc_channel_id
        peers = self._addresses(ch)
        for item in pending:
            data = item.params.copy()
            if data["direction"] != msg.cc_direction or data["remote"] not in peers:
                continue
            if ("response" in data) != (msg.cc_interactive["kind"] == "event"):
                continue
            if group and msg.cc_direction == "in":
                # Two authors in one group can reuse the same native ID.
                author, _ = group._speaker({data["remote"] + "/" + data["poll_author"]})
                if not author or author.guest_id != msg.author_guest_id:
                    continue
            data["occurred_at"] = datetime.fromisoformat(data["occurred_at"])
            if not group_jid or (group and data["occurred_at"] >= group.since):
                try:
                    with self.env.cr.savepoint():
                        self._apply_ballot(msg, data, group, data.pop("speakers"))
                except ValidationError:
                    # Conflicting participant proof must not reject the original card.
                    pass
            item.unlink()

    def _receive_vote(self, values, group, ch, speakers):
        if group and values["direction"] == "in" and not values["poll_author"]:
            return False
        if not ch:
            return self._hold_ballot(values, speakers)
        # The signed event resolver already locked this channel.
        domain = [("cc_channel_id", "=", ch.id), ("cc_connection_id", "=", self.connection_id.id),
                  ("cc_direction", "=", values["direction"]),
                  ("cc_external_id", "=", values["native_id"])]
        if group and values["direction"] == "in":
            author, _ = group._speaker({values["remote"] + "/" + values["poll_author"]})
            if not author:
                return self._hold_ballot(values, speakers)
            domain.append(("author_guest_id", "=", author.guest_id.id))
        msg = self.env["mail.message"].search(domain, limit=2)
        if not msg:
            return self._hold_ballot(values, speakers)
        return self._apply_ballot(msg, values, group, speakers)

    def _apply_ballot(self, msg, values, group, speakers):
        if len(msg) != 1 or msg.cc_revoked or msg.cc_edited_at or not msg.cc_interactive:
            return False
        card = msg.cc_interactive
        response = "response" in values
        if response:
            if card["kind"] != "event":
                return False
        else:
            if not _can_vote(msg):
                return False
            poll = card["payload"]["poll"]
            if not _valid(poll, values["selected"]):
                return False
            selected = [name for name in poll["options"] if name in values["selected"]]
        actor = "out" if values["voter_out"] else "in"
        if group and actor == "in":
            person, _ = group._speaker({values["remote"] + "/" + k for k in speakers},
                                        values["name"])
            actor = str(person.id)
        votes = dict(card.get("ballots") or {})
        previous = votes.get(actor, {})
        stamp = values["stamp_ms"]
        failed = values["failed"]
        last = previous.get("stamp", 0)
        if stamp < last or (stamp == last and (failed or not previous.get("failed"))):
            return False
        ballot = dict(previous, stamp=stamp, failed=failed)
        if response:
            if not failed:
                ballot.update(response=values["response"], guests=values["guests"])
        else:
            ballot["selected"] = previous.get("selected", []) if failed else selected
        votes[actor] = ballot
        msg.cc_interactive = dict(card, ballots=votes)
        if not response and actor == "out" and not failed:
            payload = _encode(dict(pollMessageId=msg.cc_external_id, votes=selected))
            self.env["cc.waha.action"]._confirm(msg, "vote", payload, values["occurred_at"])
        self.box_id._notify_agents()
        return msg


class Message(models.Model):
    _inherit = "mail.message"

    cc_interactive = fields.Json(copy=False, groups="base.group_system", prefetch=False)

    def _allowed(self, check, *, refresh=False):
        return super()._allowed(check, refresh=refresh) and (
            check or not self.cc_interactive or _flag(self._waha_connection())
        )

    def _reserve(self, client, ref, check):
        reserved = super()._reserve(client, ref, check)
        if reserved and not check and self.cc_interactive:
            packet, _peers = reserved
            packet.pop("text")
            packet.pop("linkPreview")
            card = self.cc_interactive
            packet.update(_cc_interactive=SEND[card["kind"]], **card["payload"])
        return reserved


def send_action(client, action, chat, value):
    # GOWS ignores caller IDs for these sends. Never inject a fabricated ID in the timeline.
    payload = json.loads(value)
    payload["chatId"] = chat
    if action == "event":
        path = "/api/{}/events".format(quote(client.session, safe=""))
    else:
        path = "/api/" + ACTIONS[action]
        payload["session"] = client.session
    result = client.request(path, payload)
    peer, _operation = sent_id(result["id"])
    expected = group_key(chat) if chat.endswith("@g.us") else jid(chat)
    # A direct response may use the other namespace. Only the final local
    # transaction can check that both aliases already name the same channel.
    alternate = action != "vote" and {peer.split(":")[0], expected.split(":")[0]} == {"pn", "lid"}
    if result.get("ack") == -1 or (peer != expected and not alternate):
        raise ValueError("Unconfirmed destination")
    return result["id"]


class Action(models.Model):
    _inherit = "cc.waha.action"

    def _record_outgoing(self, serialized_id, value=None):
        """Record the provider's actual ID, never the temporary webhook body."""
        self.ensure_one()
        historical = value is None
        if (not self.env.su or not self.reserved_at or self.kind not in ("list", "event", "link")
                or self.state != ("confirmed" if historical else "unknown")
                or (historical and self.kind != "list") or (not historical and self.digest != _digest(value))):
            return False
        peer, ref = sent_id(serialized_id)
        if ref in ("null", "undefined"):
            return False
        ch, conn = self.message_id.cc_channel_id, self.connection_id
        remote = peer_prefix(conn.owner) + peer
        peers = conn._addresses(ch)
        if (conn.generation != self.generation or ch.cc_episode_id != self.episode_id
                or remote not in peers or self.destination not in peers
                or not _enabled(conn, ch, peers, self.user_id.id)):
            return False
        conn.with_user(self.user_id)._check_lookup_access()
        group = None
        if ch.cc_is_group:
            if self.kind == "list" or jid(serialized_id.rsplit("_", 1)[1]) != jid(conn.owner):
                return False
            group = conn._group_jid(remote)
        # A confirmed historic list can be linked to a separately verified ID
        # without downloading or restoring the original provider content.
        if historical:
            card = _card("list", "Lista enviada")
        else:
            payload = json.loads(value)
            if self.kind == "list":
                card = _list_card(payload["message"])
            elif self.kind == "event":
                card = _event_card(payload["event"])
            else:
                card = dict(kind="link", text=payload["text"])
        # These actions use the old message only as an anchor. Bind the
        # receipt once to the full ID returned by the provider. An anchor
        # may still have lacked a native ID when we created the action.
        binding = _digest(serialized_id)
        prior = self.env["mail.message"].search([
            ("cc_channel_id", "=", ch.id), ("cc_external_id", "=", ref),
        ], limit=2)
        if self.original == binding:
            if (len(prior) == 1 and prior.cc_direction == "out"
                    and prior.cc_sender_id == self.user_id and prior.cc_connection_id == conn.connection_id
                    and prior.cc_generation == self.generation):
                return prior
            return False
        if self.original not in (_digest(self.message_id.cc_external_id or ""), _digest("")):
            return False
        # Only a matching, unclaimed API echo may precede the POST result.
        # Reject collisions before the event resolver can advance a receipt.
        if prior and (
            len(prior) != 1 or prior.cc_connection_id != conn.connection_id or prior.cc_direction != "out" or prior.cc_sender_id or prior.author_id
            or prior.cc_revoked or prior.cc_edited_at or prior.cc_media_kind
            or prior.cc_external_source != "external_api" or not prior.cc_interactive
            or prior.cc_interactive.get("kind") != self.kind or prior._plain() != card["text"]
        ):
            return False
        msg = conn._apply_event(dict(
            action="message.any", native_id=ref, remote=remote, direction="out",
            name=ch.name, occurred_at=self.reserved_at, state="accepted", group_jid=group,
            text=card["text"], interactive=card,
        ), origin="import" if historical else "live")
        if not msg or msg.cc_revoked or msg.cc_edited_at:
            return False
        msg.write(dict(author_id=self.user_id.partner_id.id, cc_sender_id=self.user_id.id,
                       cc_external_source=False, cc_destination=self.destination,
                       cc_connection_id=conn.connection_id.id, cc_generation=self.generation))
        self.original = binding
        msg._cc_reassess()
        return msg

    def _reserve(self, client, value):
        if self.kind not in ACTIONS:
            return super()._reserve(client, value)
        ch, conn = self.message_id.cc_channel_id, self.connection_id
        ch._cc_lock(change=True)
        peers = conn._addresses(ch)
        if not (self.state == "pending" and fields.Datetime.now() - self.create_date <= WAIT
                and conn.generation == self.generation and ch.cc_episode_id == self.episode_id
                and _enabled(conn, ch, peers, self.user_id.id) and self.destination == peers[0]
                and self.digest == _digest(value) and conn._client() == client):
            return
        if self.kind == "vote" and (
            not _can_vote(self.message_id)
            or self.original != _digest(self.message_id.cc_external_id)
            or (ch.cc_is_group and not self.message_id._group_quote())
        ):
            return
        kind, num = self.destination[len(peer_prefix(conn.owner)):].split(":")
        chat = num + {"pn": "@c.us", "lid": "@lid", "group": "@g.us"}[kind]
        self.write({"state": "unknown", "reserved_at": fields.Datetime.now()})
        return self.kind, chat, None, value


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _action_controls(self, rows, messages, conn, peers):
        # Keep ballot JSON out of ordinary mail prefetches and batch the authorized page.
        messages.read(["cc_interactive"])
        super()._action_controls(rows, messages, conn, peers)
        enabled = None
        for row, msg in zip(rows, messages):
            card = msg.cc_interactive
            if not card or msg.cc_revoked:
                continue
            row["can_edit"] = False
            if row.get("can_resume") and not _flag(conn):
                row["can_resume"] = False
            if card["kind"] == "event" and card.get("ballots"):
                row["rsvp"] = _attendance(card["ballots"])
            if card["kind"] != "poll":
                continue
            if enabled is None:
                enabled = _enabled(conn, messages.cc_channel_id, peers, self.env.uid)
            poll, ballots = card["payload"]["poll"], card.get("ballots", {})
            counts = dict.fromkeys(poll["options"], 0)
            for vote in ballots.values():
                for name in vote["selected"]:
                    counts[name] += 1
            row["poll"] = dict(
                options=[dict(name=name, votes=count) for name, count in counts.items()],
                multiple=poll["multipleAnswers"],
                selected=ballots.get("out", {}).get("selected", []),
                failed=any(b["failed"] for b in ballots.values()),
                can_vote=enabled and _can_vote(msg),
            )

    def _waha_send_interactive(self, channel_id, destination, key, data):
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        if (not isinstance(data, dict) or not isinstance(data.get("kind"), str)
                or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key)):
            raise ValidationError(_("Pedido inválido."))
        ch = self._checked(channel_id).sudo()
        ch._cc_lock(change=True)
        conn = ch.cc_box_id._connections()
        peers = conn and conn._addresses(ch)
        uid, kind = self.env.uid, data["kind"]
        if (not _enabled(conn, ch, peers, uid)
                or destination != peers[0][len(peer_prefix(conn.owner)):]
                or (kind == "list" and ch.cc_is_group)):
            raise AccessError(_("Confira a conversa e a permissão de envio."))
        Msg = self.env["mail.message"].sudo()
        previous = Msg.search([("cc_sender_id", "=", uid), ("cc_send_key", "=", key)], limit=1)
        Action = self.env["cc.waha.action"].sudo()
        existing = Action.search([("user_id", "=", uid), ("request_key", "=", key)], limit=1)
        conflict = _("Identificador de envio já utilizado.")
        if kind in SEND:
            card = _build(kind, data)
            if existing or (previous and (
                previous.cc_connection_id != conn.connection_id or previous.cc_channel_id != ch or previous.cc_destination != peers[0]
                or not previous.cc_interactive or previous.cc_interactive.get("payload") != card["payload"]
            )):
                raise ValidationError(conflict)
            if previous:
                return previous.cc_state
            self.perform(ch.id, "send", dict(key=key, text=card["text"], destination=destination))
            ch.cc_latest_id.cc_interactive = card
            return "pending"
        # A vote targets one authorized poll. Other sends use the latest message only
        # as a local receipt anchor. No quoting or remote reference is implied.
        msg = ch.cc_latest_id
        if kind == "vote":
            target = data.get("message_id")
            msg = type(target) is int and Msg.search(
                [("cc_channel_id", "=", ch.id), ("id", "=", target)], limit=1)
            if not _can_vote(msg) or msg.cc_connection_id != conn.connection_id or (ch.cc_is_group and not msg._group_quote()):
                raise AccessError(_("Enquete indisponível."))
            votes = data.get("votes")
            poll = msg.cc_interactive["payload"]["poll"]
            if not _valid(poll, votes):
                raise ValidationError(_("Confira as opções da enquete."))
            votes = [name for name in poll["options"] if name in votes]
            packet = dict(pollMessageId=native(msg.cc_external_id), votes=votes)
        elif kind == "link" and "text" in data:
            if not isinstance(data["text"], str):
                raise ValidationError(_("Mensagem inválida."))
            self._validate_text(data["text"])
            packet = _link_preview(data["text"], data.get("url"))
        else:
            packet = _build(kind, data)
        value = _encode(packet)
        digest, now = _digest(value), fields.Datetime.now()
        if previous or (existing and (
            existing.message_id.cc_channel_id != ch or existing.destination != peers[0]
            or existing.kind != kind or existing.digest != digest
        )):
            raise ValidationError(conflict)
        if existing:
            return existing._status(now) or "confirmed"
        if not msg:
            raise ValidationError(_("Envie a primeira mensagem antes de usar este recurso."))
        if kind == "vote" and Action.search_count([
            ("message_id", "=", msg.id), ("kind", "=", kind),
            ("state", "in", ["pending", "unknown", "accepted"]),
            ("create_date", ">=", now - WAIT)
        ]):
            raise ValidationError(_("Aguarde a confirmação do voto anterior."))
        item = Action.create(dict(message_id=msg.id, user_id=uid, connection_id=conn.id,
                                  episode_id=ch.cc_episode_id.id, generation=conn.generation,
                                  destination=peers[0], request_key=key, kind=kind, digest=digest,
                                  original=_digest(msg.cc_external_id or "")))
        item._schedule(value)
        return "pending"
