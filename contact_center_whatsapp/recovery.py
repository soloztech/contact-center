# License AGPL-3.0-or-later
"""Operator-assisted reconciliation of an existing direct conversation."""
import base64
import hashlib
import json
import re
from datetime import timedelta, timezone

from odoo import _, fields, models
from odoo.addons.contact_center.inbox import BATCH_REFRESH, CHANNEL
from odoo.addons.contact_center.media import prepare_received
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import hmac

from .wire import Invalid

LIMIT = 100
# The new webhook and download clients cap JSON (including base64) at 8 MiB.
MAX_BYTES = 6 * 1024 * 1024 - 4096


def _timestamp(dt):
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def media_info(item, message, *, limit=MAX_BYTES):
    """Keep the hash of the original, even when a provider resolves files by ID alone."""
    media = item["media"]
    media.pop("base64", None)
    kind = {"voice": "audio", "pdf": "document", "file": "document"}.get(media["kind"], media["kind"])
    part = message[kind + "Message"]
    size = part.get("fileLength")
    if isinstance(size, dict) and size.get("high") == 0:
        size = size.get("low")
    if type(size) is not int or not 0 < size <= limit:
        return
    value = part.get("fileSha256") or part.get("fileSHA256")
    if isinstance(value, str):
        digest = base64.b64decode(value, validate=True)
    elif isinstance(value, dict) and len(value) == 32:
        digest = bytes(value[str(i)] for i in range(32))
    else:
        return
    if len(digest) == 32:
        media.update(size=size, sha256=digest.hex())
        return kind, part


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    _cc_recovery_window = timedelta(days=1)

    def _cc_recover_media(self, msg, ticket):
        # Share the history checks without creating a wizard or importing other events.
        lookup = self.env["cc.whatsapp.recovery"].with_user(self.env.uid).new({
            "connection_id": self.connection_id.id, "channel_id": msg.cc_channel_id.id,
            "start": msg.date, "stop": msg.date,
        })
        lookup._run(True, target=msg)

    def _check_recovery(self):
        self.ensure_one()
        if (not self.env.user.has_group("base.group_system") or self.company_id != self.env.company
                or self.box_id not in self.env["cc.inbox"]._authorized()
                or self.env.user not in self.box_id._eligible() or not self.enabled):
            raise AccessError(_("É necessário administrar a conexão e atender a caixa ativa."))

    def action_recovery(self):
        self._check_recovery()
        return dict(type="ir.actions.act_window", name=_("Conferir histórico"),
                    res_model="cc.whatsapp.recovery", view_mode="form", target="new",
                    context={"default_connection_id": self.connection_id.id})


def default_start(record):
    return fields.Datetime.now() - timedelta(minutes=30)


class Recovery(models.TransientModel):
    _name = "cc.whatsapp.recovery"
    _description = "WhatsApp direct recovery"

    connection_id = fields.Many2one("cc.connection", readonly=True, required=True)
    box_id = fields.Many2one(related="connection_id.box_id")
    channel_id = fields.Many2one(CHANNEL, required=True)
    start = fields.Datetime(required=True, default=default_start)
    stop = fields.Datetime(required=True, default=fields.Datetime.now)
    fingerprint = fields.Char(readonly=True)
    summary = fields.Text(readonly=True)

    def _scope(self):
        self.ensure_one()
        conn = self.connection_id._adapters().get(self.connection_id.id)
        if not getattr(conn, "_cc_direct", False):
            raise AccessError(_("Conexão indisponível."))
        conn = conn.with_user(self.env.uid)
        conn._check_recovery()
        ch = self.env["cc.inbox"]._checked(self.channel_id.id)
        if ch.cc_box_id != conn.box_id or ch.cc_is_group:
            raise AccessError(_("Escolha uma conversa individual da caixa."))
        keys = conn._addresses(ch)
        if not keys or len(keys) > 2 or conn._blocked(keys):
            raise AccessError(_("Endereço indisponível ou em revisão."))
        peers = [k[len(conn._prefix()):] for k in keys]
        if (any(not re.fullmatch(r"(pn|lid):[1-9][0-9]{4,19}", p) or p == "pn:" + conn.owner for p in peers)
                or len({p.split(":")[0] for p in peers}) != len(peers)):
            raise AccessError(_("Endereços conflitantes."))
        return conn, ch, peers

    def _gaps(self, conn, ch, peers, items, target=None):
        refs = [i["ref"] for i in items]
        deleted = self.env["cc.whatsapp.receipt"].sudo().search([
            ("connection_id", "=", self.connection_id.id), ("ref", "in", refs), ("state", "=", "revoked"),
            ("peer", "in", [conn._prefix() + p for p in peers]),
        ])
        revoked = {(r.direction, r.ref) for r in deleted}
        messages = self.env["mail.message"].sudo().search([
            ("cc_channel_id", "=", ch.id), ("cc_external_id", "in", refs),
        ])
        known = {(m.cc_direction, m.cc_external_id): m for m in messages}
        missing = []
        for item in items:
            identity = item["direction"], item["ref"]
            if identity in revoked:
                continue
            msg = known.get(identity)
            if target and (msg != target or not item.get("media")):
                continue
            media = item.get("media")
            if media and (item["direction"] != "in" or not media.get("sha256")):
                continue
            if msg and not (media and msg.cc_connection_id == self.connection_id and not msg.cc_sender_id
                            and not msg.cc_revoked and not msg.cc_expired and not msg.cc_media_expired
                            and msg.cc_media_kind == media["kind"] and not msg.attachment_ids
                            and (msg._cc_missing_media() if target else msg.cc_media_state == "unavailable")):
                continue
            missing.append(item)
        return missing

    def _run(self, apply, *, target=None):
        conn, ch, peers = self._scope()
        now = fields.Datetime.now()
        # The shortest nonzero box retention is one day. Stay inside the early deletion window too.
        if (not now - conn._cc_recovery_window <= self.start <= self.stop <= now
                or self.stop - self.start > timedelta(hours=1)):
            raise UserError(_("Escolha até uma hora dentro das últimas 24 horas."))
        start, stop = _timestamp(self.start), _timestamp(self.stop)
        generation = conn.generation
        try:
            call = conn._client()
            conn._verify(call)
            items = {}
            for peer in peers:
                for item in conn._history(call, peer, start, stop):
                    if (item["peer"] != peer or not set(item.get("aliases", ())).issubset(peers)
                            or item["action"] != "message" or not start <= item["timestamp"] <= stop):
                        raise Invalid()
                    identity = item["direction"], item["ref"]
                    if target:
                        if identity != ("in", target.cc_external_id):
                            continue
                        if identity in items:
                            raise Invalid()
                    if items.setdefault(identity, item) != item:
                        raise Invalid()
            if len(items) > LIMIT:
                raise UserError(_("Reduza o intervalo. Há mais de 100 mensagens."))
            ordered = sorted(items.values(), key=lambda i: (i["timestamp"], i["direction"], i["ref"]), reverse=True)
            missing = self._gaps(conn, ch, peers, ordered, target)
            media = [i for i in missing if i.get("media")]
            if target:
                if len(media) != 1:
                    raise Invalid()
            else:
                signature = [self.connection_id.id, generation, ch.id, peers, start, stop, missing]
                fingerprint = hmac(self.env, "cc.whatsapp.recovery",
                                   (self.id, self.env.uid, json.dumps(signature, sort_keys=True)))
            if apply:
                if not target and (not self.fingerprint or self.fingerprint != fingerprint or not missing):
                    raise UserError(_("A prévia mudou. Confira novamente antes de aplicar."))
                if media:
                    item = media[0]
                    encoded = conn._recover_media(call, item)
                    raw = base64.b64decode(encoded, validate=True)
                    if (len(raw) != item["media"]["size"]
                            or hashlib.sha256(raw).hexdigest() != item["media"]["sha256"]):
                        raise Invalid()
                    item["media"]["base64"] = encoded
            conn._verify(call)
        except (TypeError, ValueError, KeyError, OSError, AttributeError, OverflowError, RecursionError):
            raise UserError(_("Não foi possível confirmar o histórico, a conta ou o arquivo. Nada aplicado.")) from None

        # Lock only after the network calls. Under REPEATABLE READ the database rejects a stale snapshot.
        conn.box_id._lock_team_access()
        self.env.cr.execute("SELECT id FROM " + conn._table + " WHERE id=%s AND enabled FOR SHARE", [conn.id])
        if not self.env.cr.fetchone() or conn.generation != generation or self._scope() != (conn, ch, peers):
            raise AccessError(_("A caixa ou a conexão mudou. Confira novamente."))
        if apply:
            ch._cc_lock(change=True)
            if target:
                if target.with_user(self.env.uid)._cc_capture_options().get(target.id) != (conn, None):
                    raise AccessError(_("Recuperação indisponível."))
                part = media[0]["media"]
                target._cc_attach(prepare_received(raw, part["name"], part["mime"], part["kind"]))
                conn.box_id._notify_agents()
                return
            route = conn.sudo().with_context({}, cc_refresh=BATCH_REFRESH)
            for item in missing:
                if item.get("media") and item is not media[0]:
                    continue
                msg = route._event(item)
                if (not msg or msg.cc_channel_id != ch or msg.cc_revoked or msg.cc_expired
                        or (item.get("media") and msg.cc_media_state != "ready")):
                    raise UserError(_("Mensagem indisponível ou formato não aceito. Nada aplicado."))
            conn.box_id._notify_agents()
        texts = len(missing) - len(media)
        summary = (_("Textos recuperados: %s · Arquivos recuperados: %s · Mídias restantes: %s",
                     texts, int(bool(media)), max(0, len(media) - 1)) if apply else
                   _("Textos a recuperar: %s · Arquivos a recuperar: %s", texts, len(media)))
        self.write(dict(fingerprint=fingerprint if missing and not apply else False, summary=summary))
        return dict(conn.action_recovery(), res_id=self.id)

    def action_preview(self):
        return self._run(False)

    def action_apply(self):
        return self._run(True)
