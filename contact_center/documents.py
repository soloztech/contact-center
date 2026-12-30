# License AGPL-3.0-or-later
"""Only installed bridges can expose documents. Transport belongs to the inbox connector."""
import hashlib
import re
import uuid

from odoo import _, api, models, release
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import format_amount

from .inbox import CHANNEL


def _id(value):
    return type(value) is int and 0 < value <= 2147483647


class Inbox(models.Model):
    _inherit = "cc.inbox"

    @api.model
    def _document_types(self):
        """Map model to title, list view, extra domain and optional PDF report."""
        return {}

    def _commercial_models(self):
        access = self.env["ir.model.access"]
        return {
            model: definition for model, definition in self._document_types().items()
            if access.check(model, "read", raise_exception=False)
        }

    @api.model
    def contact_options(self, channel_id, query="", related_to=False, summary=False):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        result = super().contact_options(channel_id, query, related_to, summary)
        current = result["current"]
        if current and not related_to:
            # The core has already checked visibility of the exact partner and its parents.
            models = self._commercial_models()
            if models:
                partner = self.env["res.partner"].browse(current["id"])
                result["documents"] = {
                    "models": list(models),
                    "titles": {model: data[0] for model, data in models.items()},
                    "entity_id": partner.commercial_partner_id.id,
                }
        return result

    @api.model
    def commercial_documents(self, channel_id, partner_id, entity_id, model, record_id=False):
        """Recheck the original link both on opening a list and on selecting a row."""
        ids = (channel_id, partner_id, entity_id)
        if record_id is not False:
            ids += (record_id,)
        if not all(map(_id, ids)) or not isinstance(model, str):
            raise AccessError(_("Invalid document request."))

        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        partner, entity = self._commercial_context(channel_id)
        types = self._commercial_models()
        if (partner.id, entity.id) != (partner_id, entity_id) or model not in types:
            raise AccessError(_("Contact or documents unavailable."))

        # Only the exact person and the commercial entity, never siblings or other companies.
        company = self.env.company.id
        domain = [("company_id", "=", company), ("partner_id", "in", (partner | entity).ids)]
        domain += types[model][2]
        context = {"allowed_company_ids": [company], "create": False, "edit": False, "delete": False}
        if record_id:
            if not self.env[model].search(domain + [("id", "=", record_id)], limit=1):
                raise AccessError(_("Document unavailable."))
            return {"context": context, "resModel": model, "resId": record_id}

        view_ref = "tree_view_ref" if release.version_info[0] == 16 else "list_view_ref"
        context[view_ref] = types[model][1]
        return {"context": context, "resModel": model, "domain": domain}

    @api.model
    def recent_documents(self, channel_id, partner_id, entity_id, model):
        """Reuse the list scope. The native form independently rechecks each selection."""
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        options = self.commercial_documents(channel_id, partner_id, entity_id, model)
        records = self.env[model].search(options["domain"], order="id desc", limit=5)
        return [dict(id=r.id, name=r.display_name, date=r.create_date) for r in records]

    def _visible_documents(self, model, ids):
        definition = self._document_types().get(model)
        if not definition:
            raise AccessError(_("Documento indisponível."))
        domain = [("id", "in", ids), ("company_id", "=", self.env.company.id)]
        return self.env[model].search(domain + definition[2])

    def _document(self, model, rid):
        if not _id(rid) or not isinstance(model, str):
            raise AccessError(_("Documento inválido."))
        if model == "res.partner":
            doc = partner = self._contacts([("id", "=", rid)])
        else:
            doc = self._visible_documents(model, [rid])
            partner = doc and self._contacts([("id", "=", doc.partner_id.id)])
        if not partner:
            raise AccessError(_("Confira a empresa, o cliente e o acesso ao documento."))
        return doc, partner

    @api.model
    def document_conversations(self, model, rid):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        boxes = self._authorized()
        doc, partner = self._document(model, rid)
        partners = partner
        if partner.is_company and boxes:
            partners = self._contacts([("commercial_partner_id", "=", partner.id)])
        # Only query the protected relation for visible partners and assigned boxes.
        channels = self.env[CHANNEL].with_context(active_test=False)
        ids = channels.sudo().search([
            ("cc_box_id", "in", boxes.ids), ("cc_is_group", "=", False),
            ("cc_partner_id", "in", partners.ids),
        ], order="id").ids if boxes else []
        rows = channels.search([("id", "in", ids)], order="id desc")
        # Reuse the already authorized contacts instead of searching them again.
        contacts = {p.id: p for p in partners}
        linked = {c.id: contacts.get(c.cc_partner_id.id) for c in rows.sudo()}
        definition = self._document_types().get(model)
        pdf = bool(definition and definition[3])
        bank = pdf and hasattr(doc, "_cc_has_bank_pdf") and doc._cc_has_bank_pdf()
        choices = [
            dict(id=c.id, box=c.cc_box_id.name, partner=linked[c.id].id,
                 name=linked[c.id].name, label=c.name,
                 pdf=pdf and linked[c.id] == partner
                 and self._can_manage_contact(c) and self._can_send_documents(c))
            for c in rows if linked[c.id]
        ]
        return {
            "type": "ir.actions.client", "tag": "contact_center_ui.documents_dialog",
            "name": _("Conversas"),
            "params": dict(model=model, rid=rid, title=doc.display_name, choices=choices, pdf=pdf, bank=bank),
        }

    def _document_pair(self, model, rid, cid, pid):
        if not _id(cid) or not _id(pid):
            raise AccessError(_("Conversa inválida."))
        doc, partner = self._document(model, rid)
        ch = self._contact_channel(cid)
        linked = self._linked_contacts(ch).get(cid)
        if not linked or linked.id != pid or partner not in (linked | linked.commercial_partner_id):
            raise AccessError(_("O vínculo do cliente mudou ou está indisponível."))
        return doc, partner, ch

    @api.model
    def open_document_chat(self, model, rid, cid, pid):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        self._document_pair(model, rid, cid, pid)
        return {
            "type": "ir.actions.client", "tag": "contact_center_ui.inbox",
            "name": _("Atendimento"), "params": {"channel_id": cid},
        }

    def _can_send_documents(self, ch):
        return False

    def _document_route(self, ch, partner):
        raise UserError(_("Esta caixa não permite o envio de documentos."))

    def _check_document_phone(self, partner, phone):
        # Match the international number exactly. A second holder may be outside
        # the operator's portfolio. Check existence only, never disclose who.
        matching = {
            value for value in (partner.phone, partner.mobile)
            if value and re.fullmatch(r"\+?[0-9 .()-]+", value)
            and re.sub(r"\D", "", value) == phone[1:]
        }
        if not matching:
            raise UserError(_("Confira o telefone com DDI e o titular do documento."))
        values = list(matching | {phone, phone[1:]})
        numbers = ["|", ("mobile", "in", values), ("phone", "in", values)]
        if "phone_sanitized" in partner._fields:
            numbers = ["|", ("phone_sanitized", "=", phone)] + numbers
        if partner.sudo().search([
            ("id", "!=", partner.id), ("company_id", "in", [False, self.env.company.id]),
            ("type", "=", "contact"), ("partner_share", "=", True),
        ] + numbers, limit=1):
            raise UserError(_("Telefone ambíguo. Revise o cadastro antes de compartilhar."))

    def _document_attempt(self, key):
        return self.env["mail.message"].sudo().search([
            ("cc_sender_id", "=", self.env.uid), ("cc_send_key", "=", key),
        ], limit=1)

    def _send_document_file(self, ch, key, data, filename, raw):
        # The document route and snapshot are validated by _pdf_details.
        # Reuse the normal send path to avoid connector-specific PDF transports.
        if not self._can_send_documents(ch):
            raise UserError(_("Esta caixa não permite o envio de documentos."))
        self.sudo(False).perform(ch.id, "send", dict(
            key=key, destination=data["destination"], route_revision=data["route_revision"],
            text="", upload=dict(raw=raw, name=filename),
        ))
        self.env["mail.message"].flush_model(["cc_sender_id", "cc_send_key"])
        return self._document_attempt(key).ensure_one()

    def _pdf_report(self, doc):
        definition = self._document_types().get(doc._name)
        if not definition or not definition[3]:
            raise AccessError(_("O documento não permite envio de PDF."))
        report = self.env.ref(definition[3], raise_if_not_found=False)
        if (not report or report.model != doc._name or report.report_type != "qweb-pdf" or report.attachment_use
                or (report.groups_id and not (report.groups_id & self.env.user.groups_id))):
            raise AccessError(_("Relatório indisponível ou configurado para reutilizar um PDF."))
        return report

    def _pdf_details(self, model, rid, cid, pid, *, reserve=False, bank=False):
        doc, partner, ch = self._document_pair(model, rid, cid, pid)
        if partner.id != pid or not self._can_manage_contact(ch):
            raise AccessError(_("Entre no atendimento do titular exato do documento."))
        if release.version_info[0] == 16:
            doc.check_access_rights("write")
            doc.check_access_rule("write")
        else:
            doc.check_access("write")
        if type(bank) is not bool:
            raise UserError(_("Opção de envio inválida."))
        report = self._pdf_report(doc)
        destination, phone, adapter = self._document_route(ch, partner)
        route = f"{adapter.connection_id.id}:{adapter.generation}"
        amount, lines, content, bank_file = doc._cc_pdf_values(bank=bank, reserve=reserve)
        if not lines:
            raise UserError(_("Confira os itens do documento."))
        if reserve:
            # Under REPEATABLE READ a concurrent update invalidates this
            # snapshot. Release all locks when reserving, before provider I/O.
            for records in (doc, partner, lines):
                self.env.cr.execute(
                    "SELECT id FROM " + records._table + " WHERE id IN %s ORDER BY id FOR SHARE",
                    [tuple(records.ids)],
                )

        version = (
            content, model, rid, doc.name, doc.state, amount, doc.currency_id.id, doc.write_date,
            pid, partner.name, partner.write_date, report.id, report.write_date, self.env.uid,
            cid, ch.cc_episode_id.id, ch.cc_box_id.id, ch.cc_box_id.name, route, destination, phone,
        )
        stamp = hashlib.sha256(repr(version).encode()).hexdigest()
        return doc, bank_file, dict(
            stamp=stamp, bank=bank, phone=phone, destination=destination, route_revision=adapter.generation,
            box=ch.cc_box_id.name, customer=partner.name, name=doc.name,
            total=format_amount(self.env, amount, doc.currency_id),
        )

    @api.model
    def preview_document_pdf(self, model, rid, cid, pid, bank=False):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        _, _, data = self._pdf_details(model, rid, cid, pid, bank=bank)
        return dict(data, key=uuid.uuid4().hex)

    @api.model
    def send_document_pdf(self, model, rid, cid, pid, stamp, key, confirmed=False, bank=False):
        if confirmed is not True or not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            raise UserError(_("Confirme o envio do documento."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        doc, bank_file, data = self._pdf_details(model, rid, cid, pid, bank=bank)
        if stamp != data["stamp"]:
            raise UserError(_("Documento ou destino alterado. Confira novamente."))
        previous = self._document_attempt(key)
        if previous:
            if previous.cc_channel_id.id != cid or previous.cc_snapshot_id.stamp != stamp:
                raise UserError(_("Esta tentativa já foi usada."))
            return True
        if bank_file:
            raw = bank_file.raw
            if not raw or hashlib.sha1(raw).hexdigest() != bank_file.checksum:
                raise UserError(_("O arquivo do boleto mudou ou está indisponível."))
        else:
            raw, kind = self.env["ir.actions.report"].with_context(
                report_pdf_no_attachment=True,
            )._render_qweb_pdf(self._document_types()[model][3], res_ids=doc.ids)
            if kind != "pdf":
                raise UserError(_("Odoo não gerou um PDF."))
        filename = ("Boleto-" if bank else "") + doc.name.replace("/", "_") + ".pdf"
        ch = self.env[CHANNEL].browse(cid)
        msg = self._send_document_file(ch, key, data, filename, raw)
        # The send is still uncommitted. Its worker cannot see an unprotected file.
        file = msg._cc_file()
        file.ensure_one()
        snapshot = self.env["cc.document.snapshot"].sudo().create(dict(
            model=model, record_id=rid, partner=pid, stamp=stamp, checksum=file.checksum,
            source_file_id=bank_file.id if bank_file else False,
        ))
        file.write({"res_model": snapshot._name, "res_id": snapshot.id})
        msg.cc_snapshot_id = snapshot.id
        return True
