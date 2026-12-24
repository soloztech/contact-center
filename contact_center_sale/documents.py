# License AGPL-3.0-or-later
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def _document_types(self):
        types = super()._document_types()
        types["sale.order"] = (
            _("Cotações e pedidos"), "sale.view_order_tree", [], "sale.action_report_saleorder",
        )
        return types


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _cc_pdf_values(self, bank=False, reserve=False):
        self.ensure_one()
        if bank:
            raise UserError(_("Boleto Pix indisponível para este documento."))
        if self.state not in ("draft", "sent", "sale", "done") or (
            self.state in ("draft", "sent") and self.validity_date
            and self.validity_date < fields.Date.context_today(self)
        ):
            raise UserError(_("Pedido cancelado ou cotação vencida."))
        lines = self.order_line
        version = (
            self.payment_term_id.id, self.date_order, self.validity_date, self.note,
            self.client_order_ref, self.user_id.id, self.partner_invoice_id.id, self.partner_shipping_id.id,
            [(line.id, line.write_date, line.sequence, line.display_type, line.name,
              line.product_id.id, line.product_uom.id, line.product_uom_qty,
              line.price_unit, line.discount, line.price_total, line.tax_id.ids) for line in lines],
        )
        return self.amount_total, lines, version, None
