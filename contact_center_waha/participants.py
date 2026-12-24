# License AGPL-3.0-or-later
"""Explicit, read-only group detail; a roster must never provision contacts."""

import re
from datetime import timedelta
from urllib.parse import quote

from odoo import _, api, fields, models
from odoo.exceptions import AccessError

from .gows import group_key, jid, peer_prefix
from .transport import Unconfirmed


class Group(models.Model):
    _inherit = "cc.waha.group"

    # Cache the projection, not the provider's directory. No prefetch on webhooks.
    participant_cache = fields.Json(copy=False, prefetch=False, groups="base.group_no_one")

    def write(self, vals):
        if {"policy_id", "jid", "connection_id"} & vals.keys():
            vals = dict(vals, participant_cache=False)
        return super().write(vals)

    def _participant_claim(self):
        # A transaction lock lives through publication of the cache. Concurrent
        # readers return immediately; webhook workers never take this lock.
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s,%s)", [0x43435041, self.id])
        if not self.env.cr.fetchone()[0]:
            return False
        # Under REPEATABLE READ another worker may have just committed the
        # projection after our snapshot. Detect that *before* the external GET.
        # KEY SHARE permits webhook SHARE locks and non-key policy changes.
        self.env.cr.execute(
            "SELECT id FROM cc_waha_group WHERE id=%s FOR KEY SHARE SKIP LOCKED", [self.id]
        )
        return bool(self.env.cr.fetchone())

    def _participant_items(self):
        return [dict(name=r["name"], role=r["role"]) for r in self._participant_directory()]

    def _participant_directory(self):
        """Private fresh roster. Never return or cache the address-bearing rows."""
        conn = self.connection_id
        prefix = peer_prefix(conn.owner) + group_key(self.jid) + "/"
        client = conn._client()
        me = client.verify()
        own = {jid(me[k]) for k in ("id", "lid") if me.get(k)}
        rows = client.request(
            f"/api/{conn.session}/groups/{quote(self.jid, safe='')}/participants/v2",
            expected=list,
        )
        if not isinstance(rows, list) or len(rows) > 4096:
            raise Unconfirmed()
        speakers = self.env["cc.waha.speaker"].search([("group_id", "=", self.id)])
        names = {k: s for s in speakers for k in (s.pn, s.lid) if k}
        seen = set()
        items = []
        for row in rows:
            address = jid(row["id"])
            role = row["role"]
            if role not in ("participant", "admin", "superadmin") or address.endswith(":0"):
                raise Unconfirmed()
            keys = {address}
            if row.get("pn"):
                pn = jid(row["pn"])
                if not pn.startswith("pn:") or (address.startswith("pn:") and address != pn):
                    raise Unconfirmed()
                keys.add(pn)
            if keys & seen:
                raise Unconfirmed()
            seen.update(keys)
            matches = {names[prefix + k] for k in keys if prefix + k in names}
            name = ""
            if keys & own:
                name = _("Esta conta")
            elif len(matches) == 1:
                # Display a previously observed name only within this group.
                # A roster is not evidence to link aliases or change a guest.
                speaker = next(iter(matches))
                if all(
                    not speaker[k.split(":")[0]] or speaker[k.split(":")[0]] == prefix + k
                    for k in keys
                ):
                    name = speaker.guest_id.name or ""
            if not name or "@" in name or re.search(r"\d{7,}", name):
                digits = address.split(":")[1]
                name = _("Participante ••••%s") % (digits[-4:] if len(digits) > 4 else "")
            items.append(dict(
                name=name, role=role, address=address, own=bool(keys & own),
                phone=next((key[3:] for key in keys if key.startswith("pn:")), ""),
            ))
        return items


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _participant_group(self, channel_id):
        ch = self._checked(channel_id)
        conn = ch.cc_box_id._connections()
        if ch.cc_is_group and conn and conn.enabled and self.env.user in ch.cc_box_id._eligible():
            group = conn._group_for_channel(ch)
            if group:
                return group
        raise AccessError(_("Participantes indisponíveis para esta conversa."))

    @api.model
    def group_participants(self, channel_id):
        self = self.with_context({}, allowed_company_ids=self.env.companies.ids)
        if type(channel_id) is not int or channel_id <= 0:
            raise AccessError(_("Conversa indisponível."))
        group = self._participant_group(channel_id)
        conn = group.connection_id
        generation = conn.generation
        cache = group.participant_cache
        now = fields.Datetime.now()
        if cache and cache["generation"] == generation:
            ttl = timedelta(seconds=60 if cache["error"] else 900)
            if fields.Datetime.to_datetime(cache["as_of"]) + ttl > now:
                return {k: cache[k] for k in ("as_of", "items", "error")}
        if not group._participant_claim():
            return dict(
                as_of=fields.Datetime.to_string(now),
                items=[],
                error=_("Atualizando participantes. Consulte novamente em instantes."),
            )
        try:
            items = group._participant_items()
            error = False
        except (Unconfirmed, KeyError, ValueError, TypeError, AttributeError):
            items = []
            error = _("Participantes indisponíveis. Tente novamente em um minuto.")

        # No route, inbox or user write lock during I/O. Lock and recheck after
        # HTTP, including failures. Concurrent policy edits conflict on write.
        conn._check_lookup_access()
        if self._participant_group(channel_id) != group or conn.generation != generation:
            raise AccessError(_("A autorização mudou."))
        result = dict(
            items=items, error=error, as_of=fields.Datetime.to_string(fields.Datetime.now())
        )
        group.participant_cache = dict(result, generation=generation)
        return result
