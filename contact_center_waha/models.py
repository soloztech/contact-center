# License AGPL-3.0-or-later
import json
import os
import re
import uuid
from urllib.parse import urlsplit

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .gows import decode, jid
from .transport import Client, Unconfirmed


class Server(models.Model):
    _name = "cc.waha.server"
    _description = "WAHA server"

    provider = fields.Selection(
        [("waha", "WAHA")], string="Provedor", required=True, default="waha"
    )
    name = fields.Char(required=True)
    url = fields.Char(required=True, help="Server origin only, without credentials.")
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company
    )

    @api.constrains("url")
    def _check_url(self):
        for record in self:
            url = urlsplit(record.url)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username is not None
                or url.query
                or url.fragment
                or url.path not in ("", "/")
            ):
                raise ValidationError(_("Use an HTTPS origin without credentials or parameters."))

    def write(self, vals):
        if "provider" in vals and any(s.provider != vals["provider"] for s in self):
            raise ValidationError(_("Cadastre outro servidor para trocar o provedor."))
        if "company_id" in vals and any(s.company_id.id != vals["company_id"] for s in self):
            raise ValidationError(_("Register a separate server for this company."))
        if "url" in vals and self.env["cc.waha.connection"].sudo().search_count(
            [("server_id", "in", self.ids), ("enabled", "=", True)]
        ):
            raise ValidationError(_("Disable connected sessions before changing the server URL."))
        return super().write(vals)


class Connection(models.Model):
    _name = "cc.waha.connection"
    _description = "WAHA text connection"
    _rec_name = "session"
    _check_company_auto = True

    def _default_server(self):
        servers = self.env["cc.waha.server"].search(
            [("company_id", "=", self.env.company.id)], limit=2
        )
        return servers.id if len(servers) == 1 else False

    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company
    )
    box_id = fields.Many2one("cc.inbox", required=True, check_company=True, ondelete="restrict")
    server_id = fields.Many2one(
        "cc.waha.server",
        required=True,
        check_company=True,
        ondelete="restrict",
        default=_default_server,
    )
    provider = fields.Selection(related="server_id.provider", string="Provedor", readonly=True)
    technical_author_id = fields.Many2one(
        "res.users",
        string="Autor técnico",
        check_company=True,
        copy=False,
        help="Atendente atribuído a novas saídas de outro dispositivo. Deixe vazio em números compartilhados sem autor definido.",
    )
    technical_author_since = fields.Datetime(
        compute="_compute_technical_author_since",
        store=True,
        copy=False,
    )
    eligible_author_ids = fields.Many2many("res.users", compute="_compute_eligible_authors")

    session = fields.Char(required=True, copy=False)
    owner = fields.Char(required=True, copy=False, help="Expected WhatsApp account JID (phone).")
    enabled = fields.Boolean(default=False, copy=False)
    sender_key = fields.Char(compute="_compute_sender", store=True, copy=False)
    allow_send = fields.Boolean(string="Allow WhatsApp delivery", copy=False, default=False)
    generation = fields.Char(
        default=lambda self: uuid.uuid4().hex, required=True, readonly=True, copy=False
    )
    route_id = fields.Char(
        default=lambda self: uuid.uuid4().hex, copy=False, required=True, readonly=True
    )
    webhook_path = fields.Char(compute="_paths")
    secret_ref = fields.Char(compute="_paths")

    api_ref = fields.Char(compute="_paths")
    origin_ref = fields.Char(compute="_paths")

    _sql_constraints = [
        (
            "single_sender",
            "unique(sender_key)",
            "This WhatsApp account already has an outbound route.",
        ),
        ("unique_session", "unique(server_id,session)", "Session already registered."),
        ("unique_route", "unique(route_id)", "Duplicate webhook route."),
        ("unique_box", "unique(box_id)", "Only one WAHA connection per inbox in this version."),
    ]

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
        for record in self:
            record.webhook_path = "/contact-center/waha/" + (record.route_id or "")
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

    def write(self, vals):
        if {"generation", "route_id", "box_id", "owner", "company_id"} & vals.keys():
            raise ValidationError(_("The account, company, route and inbox cannot be reassigned."))
        if {"server_id", "session"} & vals.keys() and any(c.enabled for c in self):
            raise ValidationError(_("Disable observation before changing the session."))
        if {"server_id", "session", "enabled", "allow_send"} & vals.keys():
            vals = dict(vals, generation=uuid.uuid4().hex)
            if "enabled" in vals and not vals["enabled"]:
                vals["allow_send"] = False
        result = super().write(vals)
        if "generation" in vals:
            self.env["mail.message"].sudo().search(
                [("cc_waha_id", "in", self.ids), ("cc_state", "=", "pending")]
            ).write({"cc_state": "failed"})
            self.sudo().box_id._notify_agents()
        return result

    @api.depends("owner", "enabled", "allow_send")
    def _compute_sender(self):
        for route in self:
            try:
                route.sender_key = jid(route.owner) if route.allow_send and route.enabled else False
            except ValueError:
                raise ValidationError(_("Invalid WhatsApp account.")) from None

    def _can_send(self):
        return self.enabled and self.allow_send and self._selected()

    def _selected(self):
        """Multi-ERP deployments share a routing map, never their credentials."""
        self.ensure_one()
        raw = os.getenv("CC_WAHA_SENDERS")
        if raw is None:
            return True
        try:
            routes = json.loads(raw)
            return (
                isinstance(routes, dict)
                and routes.get(jid(self.owner)) == f"{self.env.cr.dbname}:{self.route_id}"
            )
        except ValueError:
            return False

    @api.constrains("allow_send", "enabled")
    def _check_sending(self):
        if any(c.allow_send and not c.enabled for c in self):
            raise ValidationError(_("Enable event reception before sending."))
        for route in self.filtered("allow_send"):
            if not route._selected():
                raise ValidationError(
                    _("This installation is not the selected sender for this account.")
                )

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

    def _ingest(self, raw, headers):
        self.ensure_one()
        if not self.env.su or not self.enabled or not self.box_id.active:
            raise PermissionError
        secret = os.getenv(self.secret_ref, "").encode()
        values = decode(raw, headers, secret, self.session, self.owner)
        if values and not self._defer("event", params=values):
            return self._apply_event(values)
        return False
