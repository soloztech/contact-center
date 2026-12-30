# License AGPL-3.0-or-later
"""Operator-initiated GOWS signals and label additions. No background tracking."""

import hashlib
import json
import os
import re
from urllib.parse import quote

from odoo import _, api
from odoo.exceptions import AccessError, UserError, ValidationError

from .gows import group_key, jid, native, peer_prefix
from .transport import Unconfirmed

FEATURES = {"presence", "signal", "seen", "labels", "labels_add"}
SIGNALS = ("typing", "recording", "paused")


def _stamp(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


class Connection:
    __slots__ = ()

    def _communication_features(self):
        raw = os.getenv("CC_WAHA_COMMUNICATION_" + self.route_id.upper())
        if not raw:
            return ()
        flags = FEATURES.intersection(item.strip() for item in raw.split(","))
        if "labels" not in flags:
            flags.discard("labels_add")
        return flags

    def _communication_options(self):
        enabled = sorted(self._communication_features())
        if not enabled:
            return False
        return dict(features=enabled, token=_stamp([self.generation, enabled]))


def _presence(data, peers):
    # GOWS may return no information when the subscription has just started.
    if jid(data["id"]) not in peers:
        raise Unconfirmed()
    rows = data.get("presences")
    if not rows:
        return "unknown"
    if not isinstance(rows, list) or len(rows) != 1 or jid(rows[0]["participant"]) not in peers:
        raise Unconfirmed()
    status = rows[0].get("lastKnownPresence")
    return status if status in ("online", "offline", *SIGNALS) else "unknown"


def _labels(rows):
    # Built-in lists are read-only. Retain every ID for the full-set PUT.
    if not isinstance(rows, list) or len(rows) > 256:
        raise Unconfirmed()
    result = {}
    for row in rows:
        key, name = row["id"], row["name"]
        if (not isinstance(key, str) or not re.fullmatch("[0-9]{1,32}", key) or key in result
                or not isinstance(name, str) or not name or len(name) > 256):
            raise Unconfirmed()
        editable = row.get("type") in (None, 0, 4, 5, 16) and row.get("isActive", True) is True
        result[key] = (name, editable)
    return result


class Inbox:
    __slots__ = ()

    def _waha_communication_seen(self, conn, ch, chat, message_id):
        # Missing IDs turn sendSeen into a bulk read. Never accept a native ID from the UI.
        if type(message_id) is not int or message_id <= 0:
            raise ValidationError(_("Escolha uma mensagem recebida."))
        msg = ch.env["mail.message"].search([
            ("id", "=", message_id), ("cc_channel_id", "=", ch.id),
            ("cc_connection_id", "=", conn.connection_id.id),
            ("cc_direction", "=", "in"), ("cc_state", "=", "received"),
            ("cc_revoked", "=", False), ("cc_external_id", "!=", False),
        ], limit=1)
        if not msg:
            raise AccessError(_("Mensagem indisponível."))
        key = f"false_{chat}_{native(msg.cc_external_id)}"
        body = dict(chatId=chat, type="read")
        if ch.cc_is_group:
            author = msg._group_quote()
            if not author:
                raise AccessError(_("Autor da mensagem indisponível."))
            body["participant"] = author
            key += "_" + author
        return dict(body, messageIds=[key])

    def _waha_communication_scope(self, adapter_id, channel_id, destination, token, action, value):
        ch = self._checked(channel_id).sudo()
        box = ch.cc_box_id
        conn = box._connections()
        opts = conn and conn.id == adapter_id and conn._communication_options()
        flag = "signal" if action in SIGNALS else "labels" if action == "import_label" else action
        if not (
            opts and token == opts["token"] and flag in opts["features"]
            and conn._can_send() and self.env.user.active and ch.cc_episode_id
            and self.env.uid in ch._cc_active(box._eligible()).ids
            and (not ch.cc_is_group or (
                action != "presence" and conn._group_for_channel(ch).mode == "reply"
            ))
        ):
            raise AccessError(_("Confira a conversa, sua participação e a permissão da caixa."))
        addresses = conn._addresses(ch)
        prefix = peer_prefix(conn.owner)
        if not addresses or addresses[0] != prefix + destination or conn._blocked(addresses):
            raise AccessError(_("Destino indisponível. Reabra a conversa."))
        kind, number = destination.split(":")
        chat = number + {"pn": "@c.us", "lid": "@lid", "group": "@g.us"}[kind]
        if (group_key if ch.cc_is_group else jid)(chat) != destination:
            raise AccessError(_("Destino inválido."))
        receipt = self._waha_communication_seen(conn, ch, chat, value) if action == "seen" else None
        return ch, conn, chat, [a[len(prefix):] for a in addresses], receipt

    def _waha_communication(self, adapter_id, channel_id, destination, token, action, value):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        if (type(channel_id) is not int or channel_id <= 0 or not isinstance(destination, str)
                or action not in ("presence", *SIGNALS, "seen", "labels", "import_label", "labels_add")):
            raise ValidationError(_("Ação inválida."))
        args = adapter_id, channel_id, destination, token, action, value
        try:
            ch, conn, chat, peers, receipt = self._waha_communication_scope(*args)
            episode = ch.cc_episode_id.id
            client = conn._client()
            client.verify()
            root = "/api/" + quote(conn.session, safe="")

            def check(item=None):
                # A separate snapshot catches membership changes during network I/O.
                # Never hold a write lock on the session or chat during a provider request.
                with self.env.registry.cursor() as cr:
                    env = api.Environment(cr, self.env.uid, dict(self.env.context))
                    current, route, _chat, keys, target = env["cc.inbox"]._waha_communication_scope(*args)
                    if (current.cc_episode_id.id != episode or route._client() != client
                            or keys != peers or target != receipt):
                        raise AccessError(_("A conversa mudou. Abra novamente."))
                    if item:
                        tag = env["cc.label"].search([
                            ("id", "=", item["tag"]), ("company_id", "=", env.company.id),
                            ("name", "=", item["name"]),
                        ])
                        if not tag or (tag.id in current.cc_tag_ids.ids) != item["local"]:
                            raise UserError(_("Os marcadores mudaram. Consulte novamente."))

            if action == "presence":
                response = client.request(root + "/presence/" + quote(chat, safe=""))
                check()
                return _presence(response, peers)
            if action in SIGNALS:
                check()
                client.request(root + "/presence", dict(chatId=chat, presence=action), expected=None)
                return True
            if action == "seen":
                check()
                client.request("/api/sendSeen", dict(receipt, session=conn.session), expected=None)
                return True
            return self._waha_communication_labels(ch, conn, client, root, chat, action, value, check)
        except (Unconfirmed, ValueError, KeyError, TypeError, AttributeError):
            raise UserError(_("Operação sem confirmação. Confira no WhatsApp antes de repetir.")) from None

    def _waha_communication_labels(self, ch, conn, client, root, chat, action, value, check):
        path = root + "/labels/chats/" + quote(chat, safe="")
        catalog = _labels(client.request(root + "/labels", expected=list))
        linked = _labels(client.request(path, expected=list))
        if not linked.items() <= catalog.items():
            raise UserError(_("Etiquetas em atualização. Consulte novamente."))
        tags = self.env["cc.label"].search([
            ("company_id", "=", self.env.company.id),
            ("name", "in", [name for name, editable in catalog.values() if editable]),
        ])
        by_name = {tag.name: tag.id for tag in tags}
        local = set(ch.cc_tag_ids.ids)
        items = []
        for key, (name, editable) in catalog.items():
            tag = by_name.get(name)
            if editable and (key in linked or tag in local):
                items.append(dict(id=key, name=name, remote=key in linked, local=tag in local, tag=tag))
        stamp = _stamp([catalog, linked, items])
        if action == "labels":
            check()
            return dict(items=items, stamp=stamp)
        if not isinstance(value, dict) or stamp != value.get("stamp"):
            raise UserError(_("As etiquetas mudaram. Consulte novamente antes de confirmar."))
        item = next((i for i in items if i["id"] == value.get("id")), None)
        if not item or not item["tag"] or item["local"] == item["remote"]:
            raise ValidationError(_("Confira a etiqueta e o marcador de mesmo nome."))
        if action == "import_label" and item["remote"]:
            check(item)
            conn._check_lookup_access()
            ch._cc_lock(change=True)
            ch.write({"cc_tag_ids": [(4, item["tag"])]})
            ch.cc_box_id._notify_agents()
            return True
        if action != "labels_add" or not item["local"]:
            raise ValidationError(_("Direção de sincronização inválida."))

        # PUT replaces the set. Serialize our writers and abort on a changed remote snapshot.
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [0x43434C42, ch.id])
        if not self.env.cr.fetchone()[0] or _labels(client.request(path, expected=list)) != linked:
            raise UserError(_("As etiquetas mudaram. Consulte novamente antes de confirmar."))
        check(item)
        target = set(linked) | {item["id"]}
        client.request(path, dict(labels=[{"id": k} for k in sorted(target)]), method="PUT", expected=None)
        after = _labels(client.request(path, expected=list))
        if not target.issubset(after) or after[item["id"]] != catalog[item["id"]]:
            raise Unconfirmed()
        return True
