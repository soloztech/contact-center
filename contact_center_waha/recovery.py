# License AGPL-3.0-or-later
"""Assisted, bounded text recovery. No cron, intermediate message table or POST."""

import hashlib
import json
from datetime import timedelta, timezone

from odoo import _, fields, models
from odoo.addons.contact_center.inbox import BATCH_REFRESH, AddressConflict
from odoo.exceptions import AccessError, UserError

from .gows import history_text
from .transport import Unconfirmed

LIMIT = 100


class Connection(models.Model):
    _inherit = "cc.waha.connection"

    def _require_recovery(self):
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center_waha.group_waha")
            or self.company_id != self.env.company
            or self.box_id not in self.env["cc.inbox"]._authorized()
            or self.env.user not in self.box_id._eligible()
        ):
            raise AccessError(
                _("Recovery requires configuration and operator access to this inbox.")
            )
        if not self.enabled or not self.box_id.active:
            raise UserError(_("The connection and inbox must be active."))

    def action_recovery(self):
        self._require_recovery()
        return {
            "type": "ir.actions.act_window",
            "name": _("Conferir intervalo"),
            "res_model": "cc.waha.recovery",
            "view_mode": "form",
            "target": "new",
            "context": {"default_connection_id": self.id},
        }


class Recovery(models.TransientModel):
    _name = "cc.waha.recovery"
    _description = "WAHA direct text recovery"

    connection_id = fields.Many2one("cc.waha.connection", required=True, readonly=True)
    start = fields.Datetime(
        required=True, default=lambda self: fields.Datetime.now() - timedelta(minutes=30)
    )
    stop = fields.Datetime(required=True, default=fields.Datetime.now)
    summary = fields.Text(readonly=True)
    fingerprint = fields.Char(readonly=True)

    def _read_window(self):
        self.ensure_one()
        conn = self.connection_id
        conn._require_recovery()
        if (
            not self.start <= self.stop <= fields.Datetime.now()
            or self.stop - self.start > timedelta(hours=1)
        ):
            raise UserError(_("Informe um intervalo passado de até uma hora."))
        start, end = (
            int(dt.replace(tzinfo=timezone.utc).timestamp()) for dt in (self.start, self.stop)
        )
        try:
            client = conn.sudo()._client()
            me = client.verify()
            rows = client.history(start, end, LIMIT)
            if len(rows) >= LIMIT:
                raise UserError(
                    _("Janela cheia. Divida o intervalo para evitar uma leitura incompleta.")
                )
            if client.verify().get("lid") != me.get("lid"):
                raise Unconfirmed()
            items = []
            for row in rows:
                if type(row["timestamp"]) is not int or not start <= row["timestamp"] <= end:
                    raise Unconfirmed()
                item = history_text(row, me, conn.owner)
                if item:
                    items.append(item)
        except (
            Unconfirmed,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            PermissionError,
            OverflowError,
        ):
            raise UserError(
                _("Não foi possível validar o histórico, a sessão e o titular. Nada aplicado.")
            ) from None
        # Process later answers before missing questions. The history itself is
        # ordered by event time. With no sequence, ties leave a question visible.
        items.sort(
            key=lambda x: (x["occurred_at"], x["direction"] == "out", x["remote"], x["native_id"]),
            reverse=True,
        )
        self._share_evidence(items)
        signature = json.dumps(
            [conn.id, conn.generation, start, end, len(rows), items], sort_keys=True, default=str
        )
        return conn, items, len(rows) - len(items), hashlib.sha256(signature.encode()).hexdigest()

    @staticmethod
    def _share_evidence(items):
        # A pair in the middle of a window can explain both earlier and later
        # single addresses. Never choose among contradictory associations.
        pairs = {}
        for item in items:
            for alt in item["aliases"]:
                key = item["remote"]
                pairs.setdefault(key, set()).add(alt)
                pairs.setdefault(alt, set()).add(key)
        for item in items:
            key = item["remote"]
            if not item["aliases"] and len(pairs.get(key, ())) == 1:
                alt = next(iter(pairs[key]))
                if len(pairs[alt]) == 1:
                    item["aliases"] = [alt]

    def _existing(self, conn, items):
        keys = {k for item in items for k in [item["remote"], *item["aliases"]]}
        aliases = (
            self.env["cc.alias"]
            .sudo()
            .search([("box_id", "=", conn.box_id.id), ("key", "in", list(keys))])
        )
        channels = {alias.key: alias.channel_id.id for alias in aliases}
        msgs = (
            self.env["mail.message"]
            .sudo()
            .search(
                [
                    ("cc_channel_id", "in", aliases.channel_id.ids),
                    ("cc_external_id", "in", [item["native_id"] for item in items]),
                ]
            )
        )
        known = {(m.cc_channel_id.id, m.cc_direction, m.cc_external_id): m.id for m in msgs}
        matches = set()
        matched = 0
        for item in items:
            hits = {
                known.get((channels.get(k), item["direction"], item["native_id"]))
                for k in [item["remote"], *item["aliases"]]
            } - {None}
            if hits:
                matches.update(hits)
                matched += 1
        return matched, matches, set(msgs.ids)

    def action_preview(self):
        conn, items, skipped, fingerprint = self._read_window()
        matched, ids, _existing = self._existing(conn, items)
        # Local-only is a discrepancy, not permission to erase a message.
        # A missing provider row can also mean expiry or a different clock.
        local_only = (
            self.env["mail.message"]
            .sudo()
            .search_count(
                [
                    ("cc_channel_id.cc_box_id", "=", conn.box_id.id),
                    ("cc_channel_id.cc_is_group", "=", False),
                    ("cc_direction", "in", ["in", "out"]),
                    ("cc_external_id", "!=", False),
                    ("cc_revoked", "=", False),
                    ("cc_media_kind", "=", False),  # This comparison covers text only.
                    ("date", ">=", self.start),
                    ("date", "<=", self.stop),
                    ("id", "not in", list(ids)),
                ]
            )
        )
        self.write(
            {
                "fingerprint": fingerprint if items else False,
                "summary": _(
                    "Textos diretos: %(total)s · Em comum: %(matched)s · Só na WAHA: %(missing)s · Só no Odoo: %(local)s · Fora do escopo: %(skipped)s",
                    total=len(items),
                    matched=matched,
                    local=local_only,
                    missing=len(items) - matched,
                    skipped=skipped,
                ),
            }
        )
        return dict(conn.action_recovery(), res_id=self.id)

    def action_apply(self):
        self.ensure_one()
        if not self.fingerprint:
            raise UserError(_("Confira o intervalo antes de aplicar."))
        conn, items, skipped, fingerprint = self._read_window()
        if self.fingerprint != fingerprint:
            raise UserError(_("Intervalo, rota ou resultado alterado. Confira novamente."))
        # Take the lock only after HTTP. Reconfiguration during the fetch
        # invalidates the snapshot; Odoo must then re-check the generation.
        self.env.cr.execute("SELECT id FROM cc_waha_connection WHERE id=%s FOR UPDATE", [conn.id])
        _matched, _ids, existing = self._existing(conn, items)
        route = conn.sudo().with_context({}, cc_refresh=BATCH_REFRESH)
        created = set()
        conflicts = held = 0
        for values in items:
            try:
                msg = route._apply_event(values, origin="recovery")
            except AddressConflict:
                conflicts += 1
                continue
            if not msg:
                held += 1
            elif msg.id not in existing:
                created.add(msg.id)
        conn.box_id._notify_agents()
        self.write(
            {
                "fingerprint": False,
                "summary": _(
                    "Novas mensagens: %(new)s · Em revisão: %(conflicts)s · Retidas: %(held)s · Fora do escopo: %(skipped)s",
                    new=len(created),
                    conflicts=conflicts,
                    held=held,
                    skipped=skipped,
                ),
            }
        )
        return dict(conn.action_recovery(), res_id=self.id)
