# License AGPL-3.0-or-later
"""WAHA adapter: observe the existing controller, never process a delivery twice."""

import base64
import gzip
import json
import logging
import re
from contextvars import ContextVar
from datetime import timezone
from time import perf_counter

from odoo import _, api, fields, http, models
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.addons.contact_center_waha.controllers import Webhook
from odoo.addons.contact_center_waha.gows import EVENTS, jid
from odoo.exceptions import AccessError
from odoo.http import request

_logger = logging.getLogger(__name__)
_TRACE = ContextVar("cc_webhook_trace", default=None)
SENSITIVE = re.compile(
    "secret|password|passwd|token|apikey|authorization|credential|cookie|signature|hmac|"
    "header|privatekey|authkey|identitykey|mediakey|encryptionkey|keydata|"
    "senderkeydistribution|qr|pairingcode|url|directpath|metadata"
)
PRIVATE = {
    "isephemeral",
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
            key = re.sub("[^a-z0-9]", "", k.lower())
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
        value = re.sub(r"(?i)https?://[^\s<>]+", "[URL]", value)
        value = re.sub(r"(?i)\b(bearer|basic)\s+[\w.+/=~-]+", "[AUTH]", value)
        return value.replace("\x00", "").encode("utf-8", "replace").decode()
    return value


def _text(value):
    return _clean(value[:250]) if isinstance(value, str) else False


def _details(conn, event, normalized):
    """Permit only a known account and a direct or opted-in, non-temporary chat."""
    if event["event"] not in EVENTS or jid(event["me"]["id"]) != jid(conn.owner):
        return {}
    p = event["payload"]
    data = p["after"] if event["event"] == "message.revoked" else p
    raw = data["_data"]
    info = raw if event["event"] == "message.ack" else raw["Info"]
    peer = info["Chat"]
    if info["IsGroup"] is True:
        group = conn._group(peer)
        if (
            not group
            or group.mode == "off"
            or int(data["timestamp"]) < int(group.since.replace(tzinfo=timezone.utc).timestamp())
        ):
            return {}
    elif info["IsGroup"] is not False or jid(peer) in {
        jid(x) for x in (event["me"].get("lid"), conn.owner) if x
    }:
        return {}
    if data["from"] != peer and (info["IsGroup"] or jid(data["from"]) != jid(peer)):
        return {}
    safe = _clean(
        {
            k: event[k]
            for k in ("event", "timestamp", "id", "engine", "session", "me", "payload")
            if k in event
        }
    )
    obj = {"payload": safe, "normalized": _clean(normalized)}
    archive = gzip.compress(
        json.dumps(obj, ensure_ascii=False, default=str, separators=(",", ":")).encode(),
        compresslevel=2,
    )
    return dict(
        archive=base64.b64encode(archive),
        detail="Completo · JSON higienizado",
        chat=_text(peer),
        sender=_text(info.get("Sender")),
        alternate=_text(info.get("RecipientAlt" if data.get("fromMe") else "SenderAlt")),
        push_name=_text(info.get("PushName")),
        media=bool(data.get("hasMedia")),
        external_ref=_text(normalized.get("native_id") or info.get("ID")),
        direction=normalized.get("direction") or ("out" if data.get("fromMe") else "in"),
    )


def _snapshot(trace, status, elapsed):
    level = trace["level"]
    conn = trace["connection"]
    values = dict(
        provider="WAHA",
        box_id=conn.box_id.id,
        session=conn.session,
        http_status=status,
        elapsed_ms=elapsed,
        size=len(trace["raw"]),
        event="indefinido",
        result="ignored",
        detail="Metadados",
    )
    if status >= 400:
        values.update(result="error", reason=trace.get("error", "HTTP %s" % status))
    elif trace.get("message"):
        msg = trace["message"]
        if trace.get("created"):
            result = "created"
        elif trace["event"].get("action") != "message.any":
            result = "update"
        elif msg.cc_sender_id:
            result = "matched"
        else:
            result = "duplicate"
        values.update(
            result=result, message_ref=msg.id, channel_ref=msg.cc_channel_id.id, state=msg.cc_state
        )
    elif trace.get("event"):
        values.update(
            result="held", reason="Atualização antecipada, revogação ou política da conversa"
        )
    else:
        values["reason"] = "Evento ou conteúdo fora do fluxo atual"
    try:
        event = json.loads(trace["raw"])
        if event["session"] != conn.session or event["engine"] != "GOWS":
            return
        action = event["event"]
        values["event"] = (
            action if action in (*EVENTS, "session.status", "message.ack.group") else "outro"
        )
        if level == "full":
            details = _details(conn, event, trace.get("event", {}))
            if details:
                values.update(details, event_ref=_text(event.get("id")))
                if trace.get("message"):
                    values["channel_name"] = _text(trace["message"].cc_channel_id.name)
                elif values.get("media") and status == 204:
                    values["reason"] = "Mídia recebida, sem importação pelo conector"
            else:
                if trace.get("event", {}).get("group_jid") and status == 204:
                    values.update(
                        result="ignored", reason="Grupo fora do escopo ou anterior à autorização"
                    )
                values["detail"] = "Somente metadados · sessão, grupo ou origem fora do escopo"
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        values["detail"] = "Somente metadados · conteúdo restrito ou formato inválido"
    conn.env["cc.debug.event"]._schedule(values, level)


class WebhookMonitor(Webhook):
    @http.route()
    def incoming(self, route_id, **kw):
        trace = {}
        token = _TRACE.set(trace)
        start = perf_counter()
        status = 500
        try:
            response = super().incoming(route_id, **kw)
            status = response.status_code
            return response
        finally:
            _TRACE.reset(token)
            if trace.get("level") and status != 403:
                try:
                    elapsed = (perf_counter() - start) * 1000
                    with request.env.cr.savepoint(flush=False):
                        _snapshot(trace, status, elapsed)
                except Exception:
                    # On a database failure the cursor may already be aborted.
                    _logger.warning("Contact Center: diagnostic capture unavailable")


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    debug_level = fields.Selection(
        [("off", "Desativado"), ("errors", "Erros"), ("basic", "Básico"), ("full", "Completo")],
        default="off",
        copy=False,
        required=True,
        string="Diagnóstico",
        groups="contact_center_debug.group_debug",
    )

    def _check_debug(self):
        if not self.env.su and (
            not self.env.user.has_group("base.group_system")
            or self.mapped("box_id") - self.env["cc.inbox"]._authorized()
        ):
            raise AccessError(_("Administração e acesso à caixa são necessários."))

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        enabled = records.sudo().filtered(lambda c: c.debug_level != "off")
        if enabled:
            enabled.with_env(self.env)._check_debug()
        return records

    def write(self, vals):
        if "debug_level" in vals:
            self._check_debug()
        return super().write(vals)

    def _ingest(self, raw, headers):
        trace = _TRACE.get()
        if trace is not None and self.env.su and self.debug_level != "off":
            trace.update(level=self.debug_level, connection=self, raw=raw)
        try:
            result = super()._ingest(raw, headers)
        except Exception as error:
            if trace is not None:
                trace["error"] = type(error).__name__
            raise
        if trace is not None:
            trace["message"] = result
        return result

    def _apply_event(self, values, *, origin="live"):
        trace = _TRACE.get()
        if trace and trace.get("level") and origin == "live":
            trace["event"] = values.copy()  # The adapter consumes keys via pop().
        return super()._apply_event(values, origin=origin)


class Channel(models.Model):
    _inherit = CHANNEL

    def _cc_add(self, *args, **kwargs):
        message = super()._cc_add(*args, **kwargs)
        trace = _TRACE.get()
        if trace and trace.get("level"):
            trace["created"] = True
        return message
