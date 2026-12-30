# License AGPL-3.0-or-later
import re

from odoo import _, api, fields, models
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import AccessError, UserError, ValidationError

from .wire import Invalid


class Inbox(models.Model):
    _inherit = "cc.inbox"

    # Prefetch the links for the full document chooser, including changes of route.
    whatsapp_connection_ids = fields.One2many("cc.connection", "box_id", groups="base.group_system")

    def _can_send_documents(self, ch):
        link = ch.cc_box_id.sudo().whatsapp_connection_ids.filtered("outbound")
        if link:
            model = link._provider_models().get(link.provider)
            adapter = self.env[model] if model and model in self.env else None
            if getattr(adapter, "_cc_whatsapp", False):
                return (not ch.cc_is_group and ch.cc_box_id.active and link._selected()
                        and adapter._supports_documents())
        return super()._can_send_documents(ch)

    def _contact_phone(self, ch):
        adapter, live = ch.cc_box_id._routes().get(ch.cc_box_id.id, (False, False))
        if (not getattr(adapter, "_cc_whatsapp", False) or not adapter.enabled
                or (not live and adapter._cc_direct)):
            return super()._contact_phone(ch)
        return adapter._phone(adapter._addresses(ch))

    def _document_route(self, ch, partner):
        adapter = ch.cc_box_id._live_adapter()
        if not getattr(adapter, "_cc_whatsapp", False):
            return super()._document_route(ch, partner)
        if ch.cc_is_group or not self._can_manage_contact(ch) or "file" not in adapter._cc_capabilities():
            raise AccessError(_("Confira a permissão de envio desta conversa."))
        addresses = adapter._addresses(ch)
        phone = adapter._phone(addresses)
        if not phone or (adapter._prefer_phone and addresses[0] != adapter._prefix() + "pn:" + phone[1:]):
            raise UserError(_("Confirme o telefone e o titular da conversa."))
        self._check_document_phone(partner, phone)
        # Keep the same first destination used by the panel and the reservation.
        return addresses[0][len(adapter._prefix()):], phone, adapter

    @api.model
    def _cron_retention(self):
        result = super()._cron_retention()
        # The regular Odoo autovacuum can be disabled on a dedicated development ERP.
        self.env["cc.whatsapp.receipt"]._transient_vacuum()
        return result

    @api.depends("active", "whatsapp_connection_ids.outbound")
    @api.depends_context("uid", "lang")
    def _compute_delivery_notice(self):
        super()._compute_delivery_notice()
        for bid, (adapter, live) in self._routes().items():
            if not getattr(adapter, "_cc_whatsapp", False) or not adapter.box_id.active:
                continue
            label = adapter._cc_provider_label
            if not adapter._cc_direct and self.env.user.has_group(adapter._cc_config_group):
                label += " · " + adapter.session
            if not adapter.enabled:
                mode = _("Conexão desativada. Recepção e envio bloqueados.")
            elif live:
                mode = _("Recepção e envio real habilitados. As respostas vão para o WhatsApp.")
            else:
                mode = _("Recepção habilitada. Envio bloqueado. Apenas notas internas.")
            self.browse(bid).delivery_notice = f"{label} — {mode}"

    def _panel_routes(self, rows, routes):
        options = super()._panel_routes(rows, routes)
        prefixes, tools = {}, {}
        for bid, (adapter, live) in routes.items():
            if not getattr(adapter, "_cc_whatsapp", False):
                continue
            box = options[bid]
            box.update(service="WhatsApp", address_type="phone")
            if live:
                prefixes[bid] = adapter._prefix()
                if "communication" in box["capabilities"]:
                    box["communication"] = adapter._communication_options()
            if "photo" in box["capabilities"] and hasattr(adapter, "_panel_thumbnails"):
                tools.setdefault(adapter._name, {})[bid] = adapter
        visible = {r["id"]: r for r in rows if r["box_id"] in prefixes}
        if visible:
            blocked = self.env["cc.address.review"]._blocked_keys(self.browse(list(prefixes)))
            by_channel = {}
            for alias in self.env["cc.alias"].sudo().search([
                ("channel_id", "in", list(visible)), ("box_id", "in", list(prefixes)),
            ], order="id"):
                if alias.key.startswith(prefixes[alias.box_id.id]):
                    by_channel.setdefault(alias.channel_id.id, []).append(alias.key)
            for cid, keys in by_channel.items():
                row = visible[cid]
                bid = row["box_id"]
                adapter = routes[bid][0]
                if adapter._blocked(keys, blocked):
                    row["blocked"] = True
                    continue
                prefix = prefixes[bid]
                address = adapter._order_keys(keys, prefix)[0][len(prefix):]
                caps = options[bid]["capabilities"]
                if "link_card" in caps:
                    # A custom preview needs a previous message as its receipt anchor.
                    row["link_card_available"] = bool(row["latest_id"])
                if address.startswith("group:") and row["kind"] == "group":
                    if row.get("group_mode") == "reply" and not row["read_only"]:
                        row.update(destination=address, destination_label=row["name"])
                        if "mentions" in caps:
                            row["mentions"] = self.env.uid in row["member_ids"]
                elif address.startswith(("pn:", "lid:")) and row["kind"] != "group":
                    row["destination"] = address
                    row["destination_label"] = "+" + address[3:] if address.startswith("pn:") else address
                if "photo" in caps and row.get("group_mode") != "off":
                    row["can_photo"] = True
        if tools and rows:
            for model, boxes in tools.items():
                self.env[model]._panel_thumbnails(
                    {r["id"]: r for r in rows if r["box_id"] in boxes}, boxes,
                )
        return options

    @api.model
    def get_messages(self, channel_id, before=False, limit=50):
        rows = super().get_messages(channel_id, before, limit)
        if not rows:
            return rows
        # The sender may have changed. Resolve the original routes once for this page.
        Msg = self.env["mail.message"].sudo()
        messages = Msg.browse([row["id"] for row in rows])
        links = messages.cc_connection_id.filtered(lambda link: link.network == "whatsapp")
        if not links:
            return rows
        pages = {}
        for msg, row in zip(messages, rows):
            if msg.cc_connection_id:
                pages.setdefault(msg.cc_connection_id.id, []).append(row)
        for lid, adapter in links._adapters().items():
            if not getattr(adapter, "_cc_whatsapp", False):
                continue
            page = pages[lid]
            owned = Msg.browse([row["id"] for row in page])
            if owned.cc_channel_id.cc_box_id == adapter.box_id:
                adapter._message_rows(self, page, owned)
        return rows


class WhatsApp(models.AbstractModel):
    _inherit = "cc.whatsapp.base"

    def _phone(self, addresses):
        prefix = self._prefix() + "pn:"
        phones = {address[len(prefix):] for address in addresses if address.startswith(prefix)}
        if len(phones) == 1 and not self._blocked(addresses):
            number = phones.pop()
            if re.fullmatch(r"[1-9][0-9]{7,14}", number):
                return "+" + number
        return ""

    def _cc_start(self, box, phone):
        """Open a verified direct conversation without sending a message."""
        if not isinstance(phone, str) or len(phone) > 40:
            raise ValidationError(_("Telefone inválido."))
        number = re.sub(r"[ ().-]", "", phone.strip()).removeprefix("+")
        if not re.fullmatch(r"[1-9][0-9]{7,14}", number) or "pn:" + number == self.connection_id.account:
            raise ValidationError(_("Confira o telefone com DDI."))
        keys = {self._prefix() + peer for peer in self._lookup_addresses(box, number)}
        if not self._can_send() or self.box_id != box:
            raise AccessError(_("Conexão indisponível."))
        if self._blocked(keys):
            return {"blocked": True}
        try:
            ch, keys, _learned = self._resolve_peers(keys)
        except AddressConflict:
            return {"blocked": True}
        if self._blocked(keys):
            return {"blocked": True}
        if not ch:
            ch = box.sudo()._new_channel("+" + number, keys)
        if not ch.cc_episode_id:
            ch.cc_episode_id = self.env["cc.episode"].sudo().create({"channel_id": ch.id})
        ch._cc_join(box.env.uid)
        self.env["cc.preference"].sudo().search([
            ("user_id", "=", box.env.uid), ("channel_id", "=", ch.id), ("archived", "=", True),
        ]).write({"archived": False})
        box._notify_agents()
        return {"id": ch.id}


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _supports_documents(self):
        return "file" in self._protocol.CAPS

    def _lookup_addresses(self, box, number):
        try:
            call = self._client()
            self._verify(call)
            peer, lid = self._protocol.lookup(call, self.session, number)
            if peer != "pn:" + number or (lid is not None and not re.fullmatch(r"lid:[1-9][0-9]{4,19}", lid)):
                raise Invalid()
        except (ValueError, KeyError, TypeError, OSError):
            raise UserError(_("Não foi possível confirmar o número e a conta.")) from None
        box._lock_team_access()
        self.env.cr.execute("SELECT id FROM " + self._table + " WHERE id=%s FOR SHARE", [self.id])
        if not self.env.cr.fetchone():
            raise AccessError(_("Conexão indisponível."))
        return (peer, lid) if lid else (peer,)
