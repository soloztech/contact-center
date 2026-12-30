# License AGPL-3.0-or-later
"""Stable route identities. Credentials and transport stay in the installed adapters."""
import json
import os

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import html2plaintext

from .media import MAX_SEND

PROGRESS = ("unknown", "accepted", "sent", "delivered", "read", "played")


def advance(old, new):
    if not new or old == new:
        return old
    if old == "failed" and new in ("unknown", "accepted"):
        return old
    if new == "failed":
        return old if old in ("delivered", "read", "played") else new
    if old not in PROGRESS or PROGRESS.index(new) > PROGRESS.index(old):
        return new
    return old


class Connection(models.Model):
    _name = "cc.connection"
    _description = "Contact Center connection"
    _rec_name = "provider"

    box_id = fields.Many2one("cc.inbox", required=True, index=True, ondelete="restrict")
    provider = fields.Char(required=True)
    network = fields.Char(required=True)
    account = fields.Char(required=True)
    outbound = fields.Boolean(default=False)

    def init(self):
        # Enforced by PostgreSQL even when two different adapters activate concurrently.
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS cc_one_box_sender
            ON cc_connection(box_id) WHERE outbound
        """)
        self.env.cr.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS cc_one_network_sender
            ON cc_connection(network, account) WHERE outbound
        """)

    @api.model
    def _provider_models(self):
        """Installed extensions add a fixed provider key and model, never user input."""
        return {}

    def _writable_fields(self):
        return {"outbound"}

    def write(self, vals):
        if vals.keys() - self._writable_fields():
            raise ValidationError(_("Create a new connection to change the provider, account or inbox."))
        result = super().write(vals)
        if "outbound" in vals and not vals["outbound"]:
            # Release the unique index entry before another provider inserts in this transaction.
            self.flush_recordset(["outbound"])
        return result

    def _selected(self):
        """Optional shared map for installations serving the same network across databases."""
        raw = os.getenv("CC_SENDERS")
        if raw is None:
            return True
        try:
            routes = json.loads(raw)
        except ValueError:
            return False
        key = f"{self.network}:{self.account}"
        return isinstance(routes, dict) and routes.get(key) == f"{self.env.cr.dbname}:{self.provider}:{self.id}"

    def _adapters(self):
        models_by_provider = self._provider_models()
        result = {}
        for provider in set(self.mapped("provider")):
            model = models_by_provider.get(provider)
            if model and model in self.env:
                ids = self.filtered(lambda r: r.provider == provider).ids
                for adapter in self.env[model].search([("connection_id", "in", ids)]):
                    result[adapter.connection_id.id] = adapter
        return result


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _routes(self):
        # Never fall back to a different adapter when the selected one is absent.
        selected = {}
        for route in self.env["cc.connection"].sudo().search(
            [("box_id", "in", self.ids)], order="id"
        ):
            previous = selected.get(route.box_id.id)
            if not previous or not previous.outbound:
                selected[route.box_id.id] = route
        routes = self.env["cc.connection"].sudo().browse([r.id for r in selected.values()])
        adapters = routes._adapters()
        result = {}
        for bid, route in selected.items():
            adapter = adapters.get(route.id)
            live = bool(route.outbound and adapter and route._selected() and adapter._can_send())
            result[bid] = (adapter, live)
        return result

    def _live_adapter(self):
        self.ensure_one()
        adapter, live = self._routes().get(self.id, (False, False))
        return adapter if live else False

    def _delivery_modes(self, routes=None):
        routes = self._routes() if routes is None else routes
        return {b.id: ("simulation" if b.id not in routes else
                       "live" if routes[b.id][1] else "observe") for b in self}

    def _delivery_options(self, routes):
        adapter, live = routes.get(self.id, (False, False))
        caps = adapter._cc_capabilities() if adapter else []
        limit = min(MAX_SEND, getattr(adapter, "_cc_max_send", MAX_SEND))
        return dict(provider=adapter.connection_id.provider if adapter else False,
                    route_revision=adapter.generation if live else False,
                    poll_limit=getattr(adapter, "_cc_poll_limit", 12) if "poll" in caps else 0,
                    capabilities=caps, can_start=live and "start" in caps, max_send=limit)

    @api.model
    def start_conversation(self, box_id, phone):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        box = self._authorized().filtered(lambda b: b.id == box_id)
        if not box or self.env.user not in box._eligible():
            raise AccessError(_("Caixa não autorizada."))
        adapter = box._live_adapter()
        if not adapter or "start" not in adapter._cc_capabilities():
            raise AccessError(_("O envio não está habilitado nesta caixa."))
        return adapter._cc_start(box, phone)

    def _send_text(self, ch, value):
        route = self._routes().get(self.id)
        if route is None:
            return self._simulate_text(ch, value)
        adapter, live = route
        if not live or not isinstance(value, dict):
            raise AccessError(_("Delivery mode changed or disabled. Refresh the inbox."))
        value = value.copy()
        self._check_route_revision(adapter, value.pop("route_revision", None))
        if value.pop("provider", adapter.connection_id.provider) != adapter.connection_id.provider:
            raise AccessError(_("A conexão mudou. Reabra a conversa."))
        caps = adapter._cc_capabilities()
        upload = value.get("upload")
        if upload is not None:
            media = {"image", "file", "gif", "sticker", "video", "ptv", "audio", "voice"}
            if media.isdisjoint(caps):
                raise AccessError(_("Esta conexão não permite anexos."))
            limit = min(MAX_SEND, getattr(adapter, "_cc_max_send", MAX_SEND))
            if (not isinstance(upload, dict) or not isinstance(upload.get("raw"), bytes)
                    or len(upload["raw"]) > limit):
                raise ValidationError(_("Arquivo inválido ou acima do limite da conexão."))
        elif "text" not in caps:
            raise AccessError(_("Esta conexão não permite mensagens de texto."))
        if value.get("reply_to") and "reply" not in caps:
            raise AccessError(_("Esta conexão não permite citações."))
        if "link_url" in value or "link_card" in value:
            return self._send_with_preview(adapter, ch, value, caps)
        return adapter._cc_send(self, ch, value)

    def _check_route_revision(self, adapter, revision):
        # Optimistic concurrency only. Membership, capabilities and the worker's
        # final reservation checks still apply independently.
        if not revision or revision != adapter.generation:
            raise UserError(_("A conexão mudou. Confira a conversa antes de enviar."))

    def _operation_adapter(self, channel_id, capability, provider=None, *, outbound=True):
        if type(channel_id) is not int or not 0 < channel_id <= 2147483647:
            raise AccessError(_("Conversa indisponível."))
        box = self._checked(channel_id).cc_box_id
        adapter, live = box._routes().get(box.id, (False, False))
        if (not adapter or (outbound and not live)
                or (provider is not None and provider != adapter.connection_id.provider)
                or capability not in adapter._cc_capabilities()):
            raise AccessError(_("Operação indisponível nesta conexão. Reabra a conversa."))
        return adapter

    @api.model
    def message_action(self, channel_id, message_id, action, value, key, expected=None, provider=None, route_revision=None):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        if action not in ("react", "edit", "delete"):
            raise ValidationError(_("Ação inválida."))
        adapter = self._operation_adapter(channel_id, action, provider)
        self._check_route_revision(adapter, route_revision)
        return adapter._cc_message_action(self, channel_id, message_id, action, value, key, expected)

    @api.model
    def send_interactive(self, channel_id, destination, key, data, provider=None, route_revision=None):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        if not isinstance(data, dict) or not isinstance(data.get("kind"), str):
            raise ValidationError(_("Pedido inválido."))
        adapter = self._operation_adapter(channel_id, data["kind"], provider)
        self._check_route_revision(adapter, route_revision)
        if not hasattr(adapter, "_cc_send_interactive"):
            raise AccessError(_("Ação indisponível nesta conexão."))
        return adapter._cc_send_interactive(self, channel_id, destination, key, data)

    @api.model
    def communication(self, channel_id, destination, token, action, value=None):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        adapter = self._operation_adapter(channel_id, "communication")
        return adapter._cc_communication(self, channel_id, destination, token, action, value)

    @api.model
    def group_participants(self, channel_id):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        adapter = self._operation_adapter(channel_id, "participants", outbound=False)
        return adapter._cc_group_participants(self, channel_id)

    @api.model
    def group_people(self, channel_id, photo=False):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        adapter = self._operation_adapter(channel_id, "photo" if photo else "mentions", outbound=not photo)
        return adapter._cc_group_people(self, channel_id, photo)

    @api.model
    def profile_photo(self, channel_id, member=False):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        adapter = self._operation_adapter(channel_id, "photo", outbound=False)
        return adapter._cc_profile_photo(self, channel_id, member)

    @api.model
    def forward_message(self, channel_id, message_id, text, file_id, target, key):
        """Copy one authorized message. Never accept a file, URL or author from the caller."""
        if (
            not isinstance(target, dict)
            or not isinstance(target.get("destination"), str)
            or any(type(i) is not int or i <= 0 for i in (channel_id, message_id, target.get("id")))
        ):
            raise ValidationError(_("Seleção inválida."))
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        source = self._checked(channel_id)
        dest = self._checked(target["id"])
        if dest == source or not target.get("destination") or dest.cc_box_id.id != target.get("box_id"):
            raise UserError(_("Confira a conversa de destino."))
        # Serialize with revocation/transfer, also for two opposite forwards.
        for ch in (source | dest).sorted("id"):
            ch._cc_lock()
        box = source.cc_box_id
        boxes = box | dest.cc_box_id
        routes = boxes._routes()
        for bid in boxes.ids:
            adapter, live = routes.get(bid, (False, False))
            if not live or "forward" not in adapter._cc_capabilities():
                raise AccessError(_("Encaminhamento indisponível para essas conversas."))
        conn = routes[box.id][0]
        self._check_route_revision(conn, target.get("source_revision"))
        self._check_route_revision(routes[dest.cc_box_id.id][0], target.get("route_revision"))
        if (
            conn.connection_id.provider != routes[dest.cc_box_id.id][0].connection_id.provider
            or self.env.user not in source._cc_active(box._eligible())
            or self.env.user not in dest._cc_active(dest.cc_box_id._eligible())
        ):
            raise AccessError(_("Você não pode encaminhar desta conversa."))
        msg = self.env["mail.message"].search(
            [("id", "=", message_id), ("cc_channel_id", "=", source.id)], limit=1
        )
        if (not msg or msg.sudo().cc_connection_id != conn.connection_id
                or msg.sudo().cc_snapshot_id or not conn._cc_forwardable(msg, source)):
            raise AccessError(_("Mensagem indisponível para encaminhamento."))
        content = html2plaintext(msg.body or "")
        file = msg._cc_file()
        if content != text or file.id != file_id or bool(msg.cc_media_kind) != bool(file):
            raise UserError(_("A mensagem mudou. Confira novamente antes de encaminhar."))
        partner = self._linked_contacts(dest).get(dest.id)
        if (
            target.get("group") != bool(dest.cc_is_group)
            or target.get("name") != (partner.name if partner else dest.name)
            or target.get("box") != dest.cc_box_id.name
        ):
            raise UserError(_("O destino mudou. Confira novamente."))
        value = dict(text=content, key=key, destination=target["destination"],
                     provider=conn.connection_id.provider, route_revision=target["route_revision"])
        if file:
            file.check("read")
            value["upload"] = dict(name=file.name, raw=file.raw, voice=msg.cc_media_kind == "voice",
                                   note=msg.cc_media_kind == "ptv")
        # Same participant check, address pinning, idempotency and postcommit as Send.
        return self.perform(dest.id, "send", value)

    @api.model
    def get_receipt_states(self, channel_id, message_ids):
        """Return status only, or ask the panel to reload its authorized history."""
        if (
            type(channel_id) is not int
            or not 0 < channel_id <= 2147483647
            or not isinstance(message_ids, list)
            or not 1 <= len(message_ids) <= 500
            or any(type(mid) is not int or not 0 < mid <= 2147483647 for mid in message_ids)
        ):
            raise ValidationError(_("Identificadores de mensagem inválidos."))
        ch = self._checked(channel_id)
        if ch.cc_is_group:
            return False
        messages = self.env["mail.message"].with_context(prefetch_fields=False)
        messages.flush_model(["cc_channel_id", "cc_direction", "cc_revoked", "cc_state"])
        rows = messages.search_read(
            [
                ("cc_channel_id", "=", ch.id),
                ("id", "in", message_ids),
                ("cc_direction", "=", "out"),
                ("cc_revoked", "=", False),
                ("cc_state", "in", PROGRESS[1:]),
            ],
            ["cc_state"],
            order="id",
        )
        if len(rows) != len(message_ids):
            return False
        return [[r["id"], r["cc_state"]] for r in rows]


class Message(models.Model):
    _inherit = "mail.message"

    cc_connection_id = fields.Many2one(
        "cc.connection", copy=False, groups="base.group_system", ondelete="restrict"
    )
    cc_sender_id = fields.Many2one("res.users", copy=False, groups="base.group_system")
    cc_send_key = fields.Char(copy=False, groups="base.group_system")
    cc_destination = fields.Char(copy=False, groups="base.group_system")
    cc_generation = fields.Char(copy=False, groups="base.group_system")

    def init(self):
        super().init()
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_send_once "
            "ON mail_message(cc_sender_id,cc_send_key) WHERE cc_send_key IS NOT NULL"
        )
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_connection_echo "
            "ON mail_message(cc_connection_id,cc_external_id) WHERE cc_sender_id IS NOT NULL"
        )

    def _cc_progress(self, state):
        self.ensure_one()
        if not self.env.su or self.cc_revoked or self.cc_direction != "out":
            return
        new = advance(self.cc_state, state)
        if new == self.cc_state:
            return
        changed = (self.cc_state in PROGRESS[1:]) != (new in PROGRESS[1:])
        self.cc_state = new
        if changed:
            self._cc_reassess()
        self.cc_channel_id.cc_box_id._notify_agents()

    def _cc_reassess(self):
        ch = self.cc_channel_id
        if not self.cc_episode_id:
            return
        if self.cc_episode_id == ch.cc_episode_id:
            ch._cc_refresh_due()
        if self.cc_sender_id:
            last = self.search(
                [
                    ("cc_channel_id", "=", ch.id),
                    ("cc_episode_id", "=", self.cc_episode_id.id),
                    ("cc_sender_id", "!=", False),
                    ("cc_revoked", "=", False),
                    ("cc_state", "in", PROGRESS[1:]),
                ],
                order="date desc,id desc",
                limit=1,
            )
            self.cc_episode_id.last_agent_id = last.cc_sender_id
