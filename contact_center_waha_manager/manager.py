# License AGPL-3.0-or-later
"""Explicit management actions. Installing this addon has no remote side effects."""

import base64
import logging
import os
from urllib.parse import urlsplit

from odoo import _, api, fields, models
from odoo.addons.contact_center_waha.gows import BASE_EVENTS, EVENTS, REACTION_EVENTS, jid
from odoo.addons.contact_center_waha.transport import Client, Missing, Unconfirmed
from odoo.exceptions import AccessError, UserError

VOTE_EVENTS = EVENTS + ("poll.vote", "poll.vote.failed")
INTERACTIVE_EVENTS = VOTE_EVENTS + ("event.response", "event.response.failed")
ADMIN = "contact_center_waha_manager.group_provision"
_logger = logging.getLogger(__name__)


class Manager(models.Model):
    _inherit = "cc.waha.connection"

    managed = fields.Boolean(copy=False, readonly=True)
    pair_user_ids = fields.Many2many(
        "res.users", string="Delegated operators", copy=False, groups=ADMIN
    )
    admin_ref = fields.Char(compute="_management_refs", groups=ADMIN)
    control_ref = fields.Char(compute="_management_refs", groups=ADMIN)
    admin_status = fields.Char(readonly=True, copy=False)
    checked_by = fields.Many2one("res.users", readonly=True, copy=False)
    checked_at = fields.Datetime(readonly=True, copy=False)

    @api.depends("route_id")
    def _management_refs(self):
        for conn in self:
            suffix = (conn.route_id or "").upper()
            conn.admin_ref = "CC_WAHA_ADMIN_KEY_" + suffix
            conn.control_ref = "CC_WAHA_CONTROL_KEY_" + suffix

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        if any(c.managed or c.checked_at or c.checked_by or c.admin_status for c in result):
            raise AccessError(_("Use the provisioning actions."))
        return result

    def write(self, vals):
        if {"managed", "admin_status", "checked_at", "checked_by"} & vals.keys():
            raise AccessError(_("Use the provisioning actions."))
        if any(self.mapped("managed")) and (
            vals.get("enabled") or {"server_id", "session"} & vals.keys()
        ):
            raise UserError(
                _("Use account verification to enable a managed session. Do not reassign it.")
            )
        old = self.sudo().pair_user_ids if "pair_user_ids" in vals else None
        result = super().write(vals)
        if old is not None:
            self.sudo().box_id._notify_agents(old | self.sudo().pair_user_ids)
        return result

    def _admin_route(self):
        self.ensure_one()
        if (
            not self.env.user.has_group(ADMIN)
            or self.company_id != self.env.company
            or not self.box_id.active
        ):
            raise AccessError(_("Provisioning access required."))
        if self.enabled:
            raise UserError(_("Disable reception before managing the session."))
        return self.sudo()

    def _audit(self, code, **changes):
        changes.update(admin_status=code, checked_by=self.env.uid, checked_at=fields.Datetime.now())
        super(Manager, self).write(changes)
        _logger.info("WAHA: actor=%s connection=%s result=%s", self.env.uid, self.id, code)
        return {"type": "ir.actions.client", "tag": "reload"}

    def _management_client(self, admin=False):
        origin = self.server_id.url.rstrip("/")
        key = os.getenv(self.admin_ref if admin else self.control_ref)
        if not key or os.getenv(self.origin_ref) != origin:
            raise UserError(_("Configure the pinned server and management credential."))
        return Client(origin, self.session, self.owner, key)

    def _webhook_url(self):
        origin = os.getenv("CC_WAHA_CALLBACK_ORIGIN", "").rstrip("/")
        url = urlsplit(origin)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.path
            or url.query
            or url.fragment
        ):
            raise UserError(_("Configure the HTTPS callback origin."))
        return origin + self.webhook_path

    def _owned(self, client):
        # A matching name, or even the same phone, does not grant ownership.
        data = client.request("/api/sessions/" + self.session)
        config = data.get("config")
        if not isinstance(config, dict) or not isinstance(config.get("metadata"), dict):
            raise UserError(_("Unrecognized session. No change made."))
        marker = config["metadata"].get("cc.route")
        if data.get("name") != self.session or marker != self.route_id:
            raise UserError(_("This session does not belong to this connection. No change made."))
        hooks = config.get("webhooks")
        if (
            not isinstance(hooks, list)
            or len(hooks) != 1
            or not isinstance(hooks[0], dict)
            or hooks[0].get("url") != self._webhook_url()
            or not isinstance(hooks[0].get("hmac"), dict)
            or not hooks[0]["hmac"].get("key")
            or not isinstance(hooks[0].get("events"), list)
            or not all(isinstance(e, str) for e in hooks[0]["events"])
            or set(hooks[0]["events"])
            not in (set(BASE_EVENTS), set(REACTION_EVENTS), set(EVENTS), set(VOTE_EVENTS), set(INTERACTIVE_EVENTS))
        ):
            raise UserError(
                _("Webhook differs. Review manually; other consumers were not modified.")
            )
        status = data.get("status")
        if status == "WORKING":
            me = client.request("/api/sessions/" + self.session + "/me")
            try:
                if jid(me.get("id")) != jid(self.owner):
                    return "MISMATCH"
            except ValueError:
                return "MISMATCH"
        return (
            status
            if status in ("WORKING", "STOPPED", "STARTING", "SCAN_QR_CODE", "FAILED")
            else "FAILED"
        )

    def action_provision(self):
        conn = self._admin_route()
        client = conn._management_client(admin=True)
        secret = os.getenv(conn.secret_ref)
        if not secret:
            raise UserError(_("Configure the webhook secret before creating a session."))
        try:
            try:
                status = conn._owned(client)
            except Missing:
                if conn.managed:
                    raise UserError(_("Remote session missing. Review before recreating it."))
                # Only new sessions opt in. Existing subscriptions are never rewritten.
                interactive = os.getenv("CC_WAHA_INTERACTIVE_" + conn.route_id.upper()) == "1"
                config = {
                    "metadata": {"cc.route": conn.route_id},
                    "webhooks": [
                        {
                            "url": conn._webhook_url(),
                            "events": list(INTERACTIVE_EVENTS if interactive else EVENTS),
                            "hmac": {"key": secret},
                        }
                    ],
                }
                try:
                    client.request(
                        "/api/sessions", {"name": conn.session, "start": False, "config": config}
                    )
                except Unconfirmed:
                    pass  # Timeout or duplicate: only a GET may confirm ownership.
                status = conn._owned(client)
        except Unconfirmed:
            return conn._audit("UNCONFIRMED")
        return conn._audit(status, managed=True)

    def action_start_pairing(self):
        conn = self._admin_route()
        if not conn.managed:
            raise UserError(_("Provision the session first."))
        client = conn._management_client()
        try:
            status = conn._owned(client)
            if status == "STOPPED":
                try:
                    client.request("/api/sessions/" + conn.session + "/start", {})
                except Unconfirmed:
                    pass
                status = conn._owned(client)
        except Unconfirmed:
            status = "UNCONFIRMED"
        return conn._audit(status)

    def action_verify_account(self):
        conn = self._admin_route()
        if not conn.managed:
            raise UserError(_("Provision the session first."))
        try:
            status = conn._owned(conn._management_client())
        except Unconfirmed:
            status = "UNCONFIRMED"
        if status == "WORKING" and not os.getenv(conn.secret_ref):
            raise UserError(_("Missing webhook secret."))
        return conn._audit(status, enabled=status == "WORKING", allow_send=False)

    def _pair_qr(self):
        client = self._management_client()
        try:
            if self._owned(client) != "SCAN_QR_CODE":
                raise UserError(_("This session is not waiting for a QR code."))
            result = client.request("/api/" + self.session + "/auth/qr?format=image")
            content = result.get("data", "")
            if result.get("mimetype") != "image/png" or len(content) > 524288:
                raise Unconfirmed()
            data = base64.b64decode(content, validate=True)
            if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                raise Unconfirmed()
        except (Unconfirmed, TypeError, ValueError):
            raise UserError(_("QR unavailable. Check the session status.")) from None
        _logger.info("WAHA: actor=%s connection=%s result=QR_VIEW", self.env.uid, self.id)
        return data


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _pair_routes(self):
        domain = [
            ("company_id", "=", self.env.company.id),
            ("managed", "=", True),
            ("enabled", "=", False),
            ("box_id.active", "=", True),
        ]
        if not self.env.user.active or self.env.user.share:
            raise AccessError(_("Pairing is not authorized."))
        if not self.env.user.has_group(ADMIN):
            if not self.env.user.has_group("contact_center.group_agent"):
                raise AccessError(_("Pairing is not authorized."))
            domain.extend(
                [("pair_user_ids", "in", [self.env.uid]), ("box_id.user_ids", "in", [self.env.uid])]
            )
        return self.env["cc.waha.connection"].sudo().search(domain)

    def _pair_route(self, connection_id):
        route = self._pair_routes().filtered(lambda c: c.id == connection_id)
        if not route:
            raise AccessError(_("Pairing is not authorized."))
        return route

    @api.model
    def pair_options(self):
        return [{"id": c.id, "name": c.box_id.name} for c in self._pair_routes()]

    @api.model
    def pair_status(self, connection_id):
        conn = self._pair_route(connection_id)
        try:
            return conn._owned(conn._management_client())
        except Unconfirmed:
            return "FAILED"
