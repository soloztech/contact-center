# License AGPL-3.0-or-later
"""WhatsApp group management for the exact connection chosen by the manager."""

from odoo import _, models
from odoo.exceptions import AccessError


class Connection(models.Model):
    _inherit = "cc.connection"

    def _wa_group_adapter(self):
        self.ensure_one()
        route = self.with_context({}, allowed_company_ids=[self.env.company.id])
        if (not route.env.user.has_group("contact_center.group_manager")
                or not route.read(["network"]) or route.network != "whatsapp"):
            raise AccessError(_("Conexão indisponível para a gestão de grupos."))
        # Resolve in the operator's environment. An inbox can have more than one route.
        adapter = route._adapters().get(route.id)
        if not getattr(adapter, "_cc_group_source", False) or not hasattr(adapter, "_wa_group_options"):
            raise AccessError(_("Esta conexão não oferece a gestão de grupos."))
        return adapter

    def group_options(self, offset=-1):
        adapter = self._wa_group_adapter()
        options = adapter._wa_group_options(offset)
        if not hasattr(adapter, "_wa_change_group"):
            options.pop("can_admin", None)
        return options

    def change_group(self, action, target, text, phone, key, confirmed):
        adapter = self._wa_group_adapter()
        if not hasattr(adapter, "_wa_change_group") or not adapter._can_send():
            raise AccessError(_("Esta conexão não permite alterar grupos."))
        return adapter._wa_change_group(action, target, text, phone, key, confirmed)


class WhatsApp(models.AbstractModel):
    _inherit = "cc.whatsapp.base"

    def _group_admin(self):
        self.ensure_one()
        if (
            not hasattr(self, "_wa_group_options")
            or not self.env.user.has_group("contact_center.group_manager")
            or self.company_id != self.env.company
            or not self.box_id.active
            or self.box_id not in self.env["cc.inbox"]._authorized()
            or self.env.user not in self.box_id._eligible()
        ):
            raise AccessError(_("Group configuration requires access to this inbox."))

    def action_groups(self):
        self._group_admin()
        return {
            "type": "ir.actions.client",
            "name": _("Grupos do WhatsApp"),
            "tag": "contact_center_whatsapp.groups",
            "params": {"connection_id": self.connection_id.id},
        }
