# License AGPL-3.0-or-later
"""Assisted, bounded recovery. No cron, intermediate message table or POST."""

import hashlib
import json
from datetime import timedelta, timezone

from odoo import _, fields
from odoo.addons.contact_center.inbox import BATCH_REFRESH, AddressConflict
from odoo.exceptions import AccessError, UserError

from .gows import history_item
from .transport import Unconfirmed

LIMIT = 100


class Connection:
    __slots__ = ()

    def _require_recovery(self):
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center.group_manager")
            or self.company_id != self.env.company
            or self.box_id not in self.env["cc.inbox"]._authorized()
            or self.env.user not in self.box_id._eligible()
        ):
            raise AccessError(
                _("Recovery requires configuration and operator access to this inbox.")
            )
        if not self.enabled or not self.box_id.active:
            raise UserError(_("The connection and inbox must be active."))

    def _history_media_allowed(self, date, *, group=False):
        box = self.sudo().box_id
        if not box.retention_enabled:
            return True
        limits = ((box.retention_group_days, box.retention_group_media_days) if group
                  else (box.retention_direct_days, box.retention_direct_media_days))
        days = min(filter(bool, limits), default=0)
        return not days or date >= fields.Datetime.now() - timedelta(days=days)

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


class Recovery:
    __slots__ = ()

    def _read_window(self):
        self.ensure_one()
        conn = self.connection_id
        conn._require_recovery()
        generation = conn.generation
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
                if start == end:
                    raise UserError(
                        _("Janela cheia em um único segundo. A consulta não permite "
                          "confirmar todos os registros desse segundo. Nada aplicado.")
                    )
                raise UserError(
                    _("Janela cheia. Divida o intervalo para evitar uma leitura incompleta.")
                )
            if client.verify().get("lid") != me.get("lid"):
                raise Unconfirmed()
            items = []
            for row in rows:
                if type(row["timestamp"]) is not int or not start <= row["timestamp"] <= end:
                    raise Unconfirmed()
                item = history_item(row, me, conn.owner)
                if item and ("media" not in item or conn._history_media_allowed(item["occurred_at"])):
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
        # Only lock after the GET. Recheck on both preview and apply so an
        # operator removed during the lookup cannot import or inspect a gap.
        conn._check_lookup_access()
        conn._require_recovery()
        if generation != conn.generation:
            raise UserError(_("A conexão mudou. Confira o intervalo novamente."))
        # Process later answers before missing questions. The history itself is
        # ordered by event time. With no sequence, ties leave a question visible.
        items.sort(
            key=lambda x: (x["occurred_at"], x["direction"] == "out", x["remote"], x["native_id"]),
            reverse=True,
        )
        keys = {k for item in items for k in (item["remote"], *item["aliases"])}
        aliases = self.env["cc.alias"].sudo().search([
            ("box_id", "=", conn.box_id.id), ("key", "in", list(keys)),
        ])
        channels = {alias.key: alias.channel_id.id for alias in aliases}
        items = self._unique_items(items, channels)
        comparison = self._existing(channels, items)
        # A live delivery or another recovery can change the gaps since preview.
        signature = json.dumps(
            [conn.id, conn.generation, start, end, len(rows), items, channels, comparison[0]],
            sort_keys=True, default=str,
        )
        return conn, items, len(rows) - len(items), hashlib.sha256(signature.encode()).hexdigest(), comparison

    @staticmethod
    def _unique_items(items, channels):
        # A pair in the middle of a window can explain both earlier and later
        # single addresses. Never choose among contradictory associations.
        pairs = {}
        for item in items:
            for alt in item["aliases"]:
                key = item["remote"]
                pairs.setdefault(key, set()).add(alt)
                pairs.setdefault(alt, set()).add(key)
        seen = {}
        unique = []
        for item in items:
            key = item["remote"]
            if not item["aliases"] and len(pairs.get(key, ())) == 1:
                alt = next(iter(pairs[key]))
                if len(pairs[alt]) == 1:
                    item["aliases"] = [alt]
            # A native ID is scoped to a peer and direction. Never choose the
            # first payload when the same identity has conflicting versions.
            duplicate = False
            # Two single addresses can already belong to the same conversation,
            # even when the current window contains no pair proving that link.
            for peer in {channels.get(k, k) for k in (key, *item["aliases"])}:
                identity = (peer, item["direction"], item["native_id"])
                if identity not in seen:
                    seen[identity] = item
                elif seen[identity] == item:
                    duplicate = True
                else:
                    raise UserError(
                        _("Há versões diferentes da mesma mensagem. Reduza o intervalo e confira novamente.")
                    )
            if not duplicate:
                unique.append(item)
        return unique

    def _existing(self, channels, items):
        msgs = (
            self.env["mail.message"]
            .sudo()
            .search(
                [
                    ("cc_channel_id", "in", list(set(channels.values()))),
                    ("cc_external_id", "in", [item["native_id"] for item in items]),
                ]
            )
        )
        # Avoid prefetching bodies or attachment metadata just to compare IDs.
        msgs.read(["cc_channel_id", "cc_direction", "cc_external_id"], load=None)
        known = {(m.cc_channel_id.id, m.cc_direction, m.cc_external_id): m.id for m in msgs}
        matches = {}
        missing_media = set()
        for i, item in enumerate(items):
            hits = {
                known.get((channels.get(k), item["direction"], item["native_id"]))
                for k in [item["remote"], *item["aliases"]]
            } - {None}
            if hits:
                matches[i] = sorted(hits)
            elif "media" in item:
                missing_media.add(i)
        return matches, set(msgs.ids), missing_media

    def action_preview(self):
        conn, items, skipped, fingerprint, comparison = self._read_window()
        matches, _existing, missing_media = comparison
        # Matching IDs do not prove file capture. Count each provider item once,
        # even when its phone and LID resolve to separate local messages.
        matched_media = [ids for i, ids in matches.items() if "media" in items[i]]
        unavailable = 0
        if matched_media:
            absent = set(self.env["mail.message"].sudo().search([
                ("id", "in", [mid for ids in matched_media for mid in ids]),
                ("cc_revoked", "=", False), ("cc_expired", "=", False),
                ("cc_media_expired", "=", False), ("cc_media_state", "!=", "pending"),
                ("attachment_ids", "=", False),
            ]).ids)
            unavailable = sum(absent.issuperset(ids) for ids in matched_media)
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
                    ("cc_media_kind", "=", False),  # Local-only count covers text.
                    ("date", ">=", self.start),
                    ("date", "<=", self.stop),
                    ("id", "not in", [mid for ids in matches.values() for mid in ids]),
                ]
            )
        )
        self.write(
            {
                "fingerprint": fingerprint if items else False,
                "summary": _(
                    "Diretas: %(total)s · Em comum: %(matched)s · Só na WAHA: %(missing)s "
                    "(inclui %(media)s mídias, uma por aplicação) · Só no Odoo: %(local)s textos "
                    "· Ignoradas ou repetidas: %(skipped)s "
                    "· Em comum sem arquivo: %(unavailable)s (sem nova captura)",
                    unavailable=unavailable,
                    total=len(items),
                    media=len(missing_media),
                    matched=len(matches),
                    local=local_only,
                    missing=len(items) - len(matches),
                    skipped=skipped,
                ),
            }
        )
        return dict(conn.action_recovery(), res_id=self.id)

    def action_apply(self):
        self.ensure_one()
        if not self.fingerprint:
            raise UserError(_("Confira o intervalo antes de aplicar."))
        conn, items, skipped, fingerprint, comparison = self._read_window()
        if self.fingerprint != fingerprint:
            raise UserError(_("Intervalo, rota ou resultado alterado. Confira novamente."))
        _matches, existing, missing_media = comparison
        route = conn.sudo().with_context({}, cc_refresh=BATCH_REFRESH)
        created = set()
        conflicts = held = scheduled = remaining = 0
        for i, values in enumerate(items):
            media = values.get("media")
            if media:
                if i not in missing_media:
                    continue  # Never re-fetch a revoked, expired or already admitted ID.
                if scheduled:
                    remaining += 1
                    continue
                media["history_actor"] = self.env.uid
            try:
                msg = route._apply_event(values, origin="recovery")
            except AddressConflict:
                conflicts += 1
                continue
            if not msg:
                held += 1
            elif msg.id not in existing:
                created.add(msg.id)
                if media and msg.cc_media_state == "pending":
                    scheduled = 1
        conn.box_id._notify_agents()
        self.write(
            {
                "fingerprint": False,
                "summary": _(
                    "Novas mensagens: %(new)s · Em revisão: %(conflicts)s · Retidas: %(held)s "
                    "· Ignoradas ou repetidas: %(skipped)s · Capturas solicitadas: %(scheduled)s "
                    "· Mídias para nova conferência: %(remaining)s. Confira o arquivo na conversa.",
                    new=len(created),
                    scheduled=scheduled,
                    remaining=remaining,
                    conflicts=conflicts,
                    held=held,
                    skipped=skipped,
                ),
            }
        )
        return dict(conn.action_recovery(), res_id=self.id)
