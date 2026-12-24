# License AGPL-3.0-or-later
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def _document_types(self):
        types = super()._document_types()
        types["account.move"] = (
            _("Faturas"), "account.view_out_invoice_tree",
            [("move_type", "=", "out_invoice")], "account.account_invoices",
        )
        return types


class AccountMove(models.Model):
    _inherit = "account.move"

    def _cc_pdf_values(self, bank=False, reserve=False):
        self.ensure_one()
        if (self.move_type != "out_invoice" or self.state != "posted"
                or self.payment_state != "not_paid" or self.amount_residual <= 0):
            raise UserError(_("Só é possível enviar fatura publicada e totalmente em aberto."))
        lines = self.invoice_line_ids
        file, bill = self._issued_bill(reserve) if bank else (None, None)
        version = (
            bill, self.invoice_payment_term_id.id, self.invoice_date, self.invoice_date_due,
            self.narration, self.ref, self.invoice_user_id.id,
            [(line.id, line.write_date, line.sequence, line.display_type, line.name,
              line.product_id.id, line.product_uom_id.id, line.quantity,
              line.price_unit, line.discount, line.price_total, line.tax_ids.ids) for line in lines],
        )
        return self.amount_residual, lines, version, file

    def _cc_has_bank_pdf(self):
        # Optional financial fields. Never issue a new charge from the inbox.
        required = {"pdf_boleto_id", "codigo_solicitacao", "pix_txid", "pix_copiaecola", "bank_inter_state"}
        return required.issubset(self.env["account.move.line"]._fields)

    def _issued_bill(self, reserve):
        if not self._cc_has_bank_pdf():
            raise UserError(_("Boleto Pix indisponível para este documento."))
        line = self.line_ids.filtered(lambda item: item.account_id.account_type == "asset_receivable")
        if (len(line) != 1 or line.partner_id != self.partner_id or line.company_id != self.company_id
                or not line.date_maturity or line.date_maturity < fields.Date.context_today(self)
                or line.currency_id != self.currency_id or line.reconciled
                or self.currency_id.compare_amounts(line.amount_residual_currency, self.amount_total)
                or self.currency_id.compare_amounts(self.amount_residual, self.amount_total)
                or line.bank_inter_state != "a_receber" or not line.codigo_solicitacao
                or not line.pix_txid or not line.pix_copiaecola):
            raise UserError(_("Confira o titular, o valor, o vencimento e a situação do boleto no financeiro."))
        file = line.pdf_boleto_id
        if file:
            file.check("read")
        if (not file or file.res_model != self._name or file.res_id != self.id
                or file.type != "binary" or file.mimetype != "application/pdf"
                or file.public or file.access_token or not file.checksum):
            raise UserError(_("O boleto precisa de um PDF privado desta fatura."))
        if reserve:
            self.env.cr.execute("SELECT id FROM account_move_line WHERE id=%s FOR SHARE", [line.id])
            self.env.cr.execute("SELECT id FROM ir_attachment WHERE id=%s FOR SHARE", [file.id])
        return file, (line.id, line.date_maturity, line.pix_txid, line.codigo_solicitacao,
                      line.pix_copiaecola, file.id, file.checksum)
