# License AGPL-3.0-or-later
import re

from odoo import _, api, fields, models
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import AccessError, UserError, ValidationError

from .wire import Invalid


class Inbox(models.Model):
    _inherit = "cc.inbox"

    # Prefetch the selected routes for the full document chooser in one query.
    whatsapp_outbound_ids = fields.One2many(
        "cc.connection", "box_id", domain=[("outbound", "=", True)], groups="base.group_system",
    )

    def _can_send_documents(self, ch):
        link = ch.cc_box_id.sudo().whatsapp_outbound_ids
        if link:
            model = link._provider_models().get(link.provider)
            if model and getattr(self.env[model], "_cc_whatsapp", False):
                return not ch.cc_is_group and link._selected() and "file" in self.env[model]._protocol.CAPS
        return super()._can_send_documents(ch)

    def _contact_phone(self, ch):
        adapter = ch.cc_box_id._live_adapter()
        if not getattr(adapter, "_cc_whatsapp", False):
            return super()._contact_phone(ch)
        return adapter._phone(ch)

    def _document_route(self, ch, partner):
        adapter = ch.cc_box_id._live_adapter()
        if not getattr(adapter, "_cc_whatsapp", False):
            return super()._document_route(ch, partner)
        destination = adapter._destination(ch)
        phone = adapter._phone(ch)
        if not phone or destination != "pn:" + phone[1:] or not self._can_manage_contact(ch):
            raise AccessError(_("Confirme o telefone, o titular e a participação no atendimento."))
        self._check_document_phone(partner, phone)
        return destination, phone, f"{adapter.connection_id.id}:{adapter.generation}"

    @api.model
    def _cron_retention(self):
        result = super()._cron_retention()
        # The regular Odoo autovacuum can be disabled on a dedicated development ERP.
        self.env["cc.whatsapp.receipt"]._transient_vacuum()
        return result

    def _compute_delivery_notice(self):
        super()._compute_delivery_notice()
        for bid, (adapter, live) in self._routes().items():
            if getattr(adapter, "_cc_whatsapp", False) and adapter.box_id.active:
                mode = _("Envio real habilitado") if live else _("Envio desabilitado")
                self.browse(bid).delivery_notice = f"{adapter._description} · {mode}"

    @api.model
    def get_panel(self, focus_id=False, filters=None, offset=0, draft_ids=None):
        data = super().get_panel(focus_id, filters, offset, draft_ids)
        registry = self.env["cc.connection"]._provider_models()
        boxes = {}
        for box in data["boxes"]:
            model = registry.get(box.get("provider"))
            if model and getattr(self.env[model], "_cc_whatsapp", False):
                box.update(service="WhatsApp", address_type="phone")
                if box["mode"] == "live":
                    boxes[box["id"]] = box
        if not boxes:
            return data
        rows = {r["id"]: r for r in [*data["conversations"], data["focus"]]
                if r and r["box_id"] in boxes}
        if not rows:
            return data
        routes = self.env["cc.connection"].sudo().search([
            ("box_id", "in", list(boxes)), ("outbound", "=", True),
        ])
        prefixes = {c.box_id.id: "whatsapp:" + c.account + ":" for c in routes}
        blocked = self.env["cc.address.review"]._blocked_keys(self.browse(list(boxes)))
        for alias in self.env["cc.alias"].sudo().search([
            ("channel_id", "in", list(rows)), ("box_id", "in", list(boxes)),
        ], order="id"):
            prefix = prefixes.get(alias.box_id.id)
            if not prefix or not alias.key.startswith(prefix):
                continue
            row = rows[alias.channel_id.id]
            addr = alias.key[len(prefix):]
            if addr.startswith("group:") and row["kind"] == "group":
                if row.get("group_mode") == "reply" and not row["read_only"]:
                    row.update(destination=addr, destination_label=row["name"],
                               mentions=self.env.uid in row["member_ids"])
            elif addr.startswith(("pn:", "lid:")) and row["kind"] != "group":
                if "destination" not in row or addr.startswith("pn:"):
                    row["destination"] = addr
                    row["destination_label"] = "+" + addr[3:] if addr.startswith("pn:") else addr
            if (alias.box_id.id, alias.key) in blocked:
                row["blocked"] = True
            elif "photo" in boxes[alias.box_id.id]["capabilities"] and row.get("group_mode") != "off":
                row["can_photo"] = True
        return data

    @api.model
    def get_messages(self, channel_id, before=False, limit=50):
        rows = super().get_messages(channel_id, before, limit)
        if rows:
            self._wa_action_rows(rows)
        return rows


class Adapter(models.AbstractModel):
    _inherit = "cc.whatsapp.adapter"

    def _phone(self, ch):
        addresses = self._addresses(ch)
        prefix = self._prefix() + "pn:"
        phones = {address[len(prefix):] for address in addresses if address.startswith(prefix)}
        if len(phones) == 1 and not self._blocked(addresses):
            return "+" + phones.pop()
        return ""

    def _cc_start(self, box, phone):
        if not isinstance(phone, str) or len(phone) > 40:
            raise ValidationError(_("Telefone inválido."))
        number = re.sub(r"[ ().-]", "", phone.strip()).removeprefix("+")
        if not re.fullmatch(r"[1-9][0-9]{7,14}", number) or number == self.owner:
            raise ValidationError(_("Confira o telefone com DDI."))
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
        if not self.env.cr.fetchone() or not self._can_send() or self.box_id != box:
            raise AccessError(_("Conexão indisponível."))
        keys = {self._prefix() + peer}
        if lid:
            keys.add(self._prefix() + lid)
        if self._blocked(keys):
            return {"blocked": True}
        try:
            ch, keys, _learned = box.sudo()._resolve(keys)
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
