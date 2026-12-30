# License AGPL-3.0-or-later
import os
import re

from odoo import _, api, fields
from odoo.exceptions import AccessError, UserError, ValidationError

from .gows import decode, jid
from .transport import Client, Unconfirmed


class Connection:
    __slots__ = ()

    @api.model
    def _check_origin_change(self, server):
        if self.sudo().search_count([("server_id", "=", server.id), ("enabled", "=", True)]):
            raise ValidationError(_("Disable connected sessions before changing the server URL."))

    def _account(self, vals):
        try:
            return jid(vals.get("owner"))
        except ValueError:
            raise ValidationError(_("Invalid WhatsApp account.")) from None

    def _route_id(self, vals):
        return vals["route_id"] if "route_id" in vals else super()._route_id(vals)

    def _cc_capabilities(self):
        caps = ["participants", "capture_retry", "recover_media", "recover_group_media"] if self.enabled else []
        if self.enabled and self._setting("PHOTOS") == "1":
            caps.append("photo")
        if not self._can_send():
            return caps
        caps.extend(("start", "text", "reply", "forward", "image", "file", "gif", "sticker",
                     "video", "ptv", "audio", "voice", "receipts"))
        for flag, features in (
            ("ACTIONS", ("react", "edit", "delete")),
            ("MENTIONS", ("mentions",)),
            ("INTERACTIVE", ("poll", "poll_multiple", "vote", "contact", "location", "link", "link_card", "event", "list")),
        ):
            if self._setting(flag) == "1":
                caps.extend(features)
        if self._communication_features():
            caps.append("communication")
        return caps

    def _cc_forwardable(self, msg, source):
        keys = self._addresses(source)
        return bool(keys and not self._blocked(keys)
                    and (not source.cc_is_group or self._group_for_channel(source).mode == "reply")
                    and msg.sudo()._waha_controls(self)["forwardable"])

    def _cc_message_action(self, panel, *args):
        return panel._waha_message_action(*args)

    def _cc_send_interactive(self, panel, *args):
        return panel._waha_send_interactive(*args)

    def _cc_communication(self, panel, channel_id, destination, token, action, value=None):
        return panel._waha_communication(self.id, channel_id, destination, token, action, value)

    def _cc_group_participants(self, panel, channel_id):
        return panel._waha_group_participants(channel_id)

    def _cc_group_people(self, panel, channel_id, photo=False):
        return panel._waha_group_people(channel_id, photo)

    def _cc_profile_photo(self, panel, channel_id, member=False):
        return panel._waha_profile_photo(channel_id, member)

    def _check_action_key(self, uid, key):
        if self.env["cc.waha.action"].sudo().search_count([
            ("user_id", "=", uid), ("request_key", "=", key),
        ]):
            raise ValidationError(_("Request identifier already used."))

    def _prepare_delivery(self, ch, value, parent, content):
        if ch.cc_is_group and self._group_for_channel(ch).mode != "reply":
            raise AccessError(_("Este grupo não está autorizado para respostas."))
        if parent:
            if (parent.cc_channel_id != ch or parent.cc_connection_id != self.connection_id
                    or not parent.cc_external_id or parent.cc_revoked or parent.cc_expired
                    or parent.cc_direction == "note" or parent.cc_state in ("pending", "uncertain", "failed")):
                raise AccessError(_("This message cannot be quoted."))
            if ch.cc_is_group and not parent._group_quote():
                raise UserError(_("Não é possível confirmar o autor da citação."))
        addresses = self._addresses(ch)
        if not addresses or self._blocked(addresses):
            raise UserError(_("Destination missing or under review. Only notes are available."))
        destination = addresses[0][len(self._prefix()):]
        if value.get("destination", destination) != destination:
            raise UserError(_("Destination changed. Refresh the inbox."))
        return addresses[0]

    def _schedule(self, msg):
        msg._after_commit()

    def _default_server(self):
        servers = self.env["cc.server"].search(
            [("company_id", "=", self.env.company.id), ("provider", "=", self._provider)], limit=2
        )
        return servers.id if len(servers) == 1 else False

    @api.depends(
        "box_id.user_ids",
        "box_id.user_ids.active",
        "box_id.user_ids.groups_id",
        "box_id.user_ids.company_ids",
    )
    def _compute_eligible_authors(self):
        for conn in self:
            conn.eligible_author_ids = conn.box_id._eligible() if conn.box_id else False

    @api.constrains("technical_author_id", "box_id")
    def _check_technical_author(self):
        for conn in self:
            if conn.technical_author_id and conn.technical_author_id not in conn.box_id._eligible():
                raise ValidationError(
                    _("O autor técnico deve ser um atendente ativo e autorizado nesta caixa.")
                )

    @api.depends("technical_author_id")
    def _compute_technical_author_since(self):
        # A later assignment must not claim messages from an earlier shift.
        for conn in self:
            conn.technical_author_since = (
                fields.Datetime.now() if conn.technical_author_id else False
            )

    @api.depends("route_id")
    def _paths(self):
        super()._paths()
        for record in self:
            record.api_ref = "CC_WAHA_API_KEY_" + (record.route_id or "").upper()
            record.origin_ref = "CC_WAHA_URL_" + (record.route_id or "").upper()
            record.secret_ref = "CC_WAHA_HMAC_" + (record.route_id or "").upper()

    @api.constrains("owner", "session", "route_id")
    def _check_settings(self):
        for conn in self:
            try:
                valid = jid(conn.owner).startswith("pn:") and re.fullmatch(
                    r"[a-f0-9]{32}", conn.route_id
                )
            except ValueError:
                valid = False
            if not valid or not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", conn.session):
                raise ValidationError(_("Invalid session or expected account."))

    def _check_changes(self, vals):
        if {"connection_id", "generation", "route_id", "box_id", "owner", "company_id"} & vals.keys():
            raise ValidationError(_("The account, company, route and inbox cannot be reassigned."))
        if {"server_id", "session"} & vals.keys() and any(c.enabled for c in self):
            raise ValidationError(_("Disable observation before changing the session."))

    def _check_lookup_access(self):
        """After HTTP, invalidate a stale snapshot if the route or membership changed."""
        self.ensure_one()
        # Odoo's REPEATABLE READ cannot see a concurrent removal with a second
        # search. Lock only after the GET; a conflict retries the normal ACL check.
        self.env.cr.execute(
            """
            SELECT c.id FROM cc_waha_connection c
            JOIN cc_inbox b ON b.id=c.box_id
            JOIN cc_inbox_res_users_rel team ON team.cc_inbox_id=b.id
            JOIN res_users u ON u.id=team.res_users_id
            WHERE c.id=%s AND u.id=%s AND u.active AND b.active AND c.enabled
            FOR UPDATE OF c FOR SHARE OF b,team,u
        """,
            [self.id, self.env.uid],
        )
        if not self.env.cr.fetchone():
            raise AccessError(_("Caixa não autorizada."))

    def _client(self):
        self.ensure_one()
        origin = self.server_id.url.rstrip("/")
        key = os.getenv(self.api_ref)
        if not key or os.getenv(self.origin_ref) != origin or not os.getenv(self.secret_ref):
            raise Unconfirmed()
        return Client(origin, self.session, self.owner, key)

    def _accept_source(self, address):
        # The session signs the exact request bytes. The relay may change the source IP.
        return True

    def _receive_webhook(self, raw, headers, *, trace=None):
        secret = os.getenv(self.secret_ref, "").encode()
        values = decode(raw, headers, secret, self.session, self.owner, trace=trace)
        if not values:
            return False
        if trace is not None:
            trace["event"] = values.copy()  # _apply_event consumes the normalized fields.
        if self._defer("event", params=values):
            if trace is not None:
                trace["queued"] = True
            return False
        return self._apply_event(values)
