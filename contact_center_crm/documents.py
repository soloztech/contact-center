# License AGPL-3.0-or-later
from odoo import _, api, fields, models, release
from odoo.exceptions import AccessError, ValidationError

from odoo.addons.contact_center.documents import _id
from odoo.addons.contact_center.inbox import CHANNEL, _relative


class LeadLink(models.Model):
    """An explicit association is independent of the customer's contact record."""

    _name = "cc.crm.link"
    _description = "Contact Center conversation linked to a CRM record"

    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade")
    lead_id = fields.Many2one("crm.lead", required=True, ondelete="cascade", index=True)
    pending_episode_id = fields.Many2one("cc.episode", ondelete="set null", copy=False)

    _sql_constraints = [
        ("channel_lead", "unique(channel_id, lead_id)", "Registro já vinculado à conversa."),
    ]


class Inbox(models.Model):
    _inherit = "cc.inbox"

    crm_reader_ids = fields.Many2many(
        "res.users", "cc_crm_reader_rel", "box_id", "user_id",
        string="Consulta de conversas pelo CRM", groups="base.group_system",
        check_company=True, copy=False, domain=[("share", "=", False)],
        help="Requer o grupo Consulta pelo CRM e leitura do lead. Não inclui a pessoa na equipe.",
    )

    @api.model
    def crm_history(self, lead_id, channel_id=False, before=False):
        """Read a page of direct conversations without delegating inbox access."""
        self = self._crm_scope()
        user = self.env.user
        if not user.active or user.share or not user.has_group("contact_center_crm.group_crm_reader"):
            raise AccessError(_("Consulta pelo CRM indisponível."))
        lead = self._crm_record(lead_id)
        # Links and history are private. Check the explicit grant on every page,
        # never infer a conversation from a CRM contact or a caller-supplied ID.
        channels = self.env["cc.crm.link"].sudo().with_context(active_test=False).search([
            ("lead_id", "=", lead.id),
            ("channel_id.cc_is_group", "=", False),
            ("channel_id.cc_box_id.active", "=", True),
            ("channel_id.cc_box_id.company_id", "=", lead.company_id.id),
            ("channel_id.cc_box_id.crm_reader_ids", "in", [user.id]),
        ]).channel_id
        if channel_id is False and before is False:
            channel_id = channels[:1].id
        elif not _id(channel_id) or channel_id not in channels.ids:
            raise AccessError(_("Conversa indisponível."))
        result = dict(
            channels=[dict(id=c.id, box=c.cc_box_id.name, name=c.name) for c in channels],
            channel_id=channel_id, messages=[], before=False,
        )
        if not channel_id:
            return result
        messages = self.env["mail.message"].sudo()
        domain = [
            ("cc_channel_id", "=", channel_id), ("model", "=", CHANNEL), ("res_id", "=", channel_id),
            ("cc_direction", "in", ("in", "out")),
            ("cc_state", "in", ("received", "accepted", "sent", "delivered", "read", "played")),
            ("is_internal", "=", False), ("cc_revoked", "=", False), ("cc_expired", "=", False),
            ("cc_media_expired", "=", False), ("cc_media_state", "!=", "expired"),
        ]
        if before is not False:
            anchor = _id(before) and messages.search(domain + [("id", "=", before)], limit=1)
            if not anchor:
                raise AccessError(_("Histórico indisponível."))
            domain += _relative(anchor, "<")
        page = messages.search(domain, order="date desc, id desc", limit=51)
        if len(page) > 50:
            page = page[:50]
            result["before"] = page[-1].id
        result["messages"] = [
            dict(id=m.id, date=fields.Datetime.to_string(m.date), direction=m.cc_direction,
                 body=m._cc_text() or (_("Anexo") if m.cc_media_kind else ""))
            for m in page
        ]
        return result


    @api.model
    def _document_types(self):
        types = super()._document_types()
        types["crm.lead"] = (
            _("Oportunidades"), "crm.crm_case_tree_view_oppor", [("type", "=", "opportunity")], None,
        )
        return types

    @api.model
    def contact_options(self, channel_id, query="", related_to=False, summary=False):
        result = super().contact_options(channel_id, query, related_to, summary)
        result["can_lead"] = self.sudo(False).env["ir.model.access"].check(
            "crm.lead", "read", raise_exception=False
        )
        return result

    def _crm_scope(self):
        self = self.sudo(False)
        return self.with_context({}, allowed_company_ids=[self.env.company.id])

    def _crm_record(self, lead_id, write=False):
        if not _id(lead_id):
            raise AccessError(_("Registro do CRM inválido."))
        lead = self.env["crm.lead"].search([
            ("company_id", "=", self.env.company.id), ("id", "=", lead_id)
        ])
        if not lead:
            raise AccessError(_("Registro do CRM indisponível."))
        if write:
            if release.version_info[0] == 16:
                lead.check_access_rights("write")
                lead.check_access_rule("write")
            else:
                lead.check_access("write")
        return lead

    def _crm_links(self, ch):
        # Only link IDs are private. Recheck the CRM records as the caller.
        return self.env["cc.crm.link"].sudo().search([("channel_id", "=", ch.id)])

    def _crm_edit(self, channel_id):
        ch = self._contact_channel(channel_id)
        ch.cc_box_id._lock_team_access()
        ch._cc_lock(change=True)
        if not self._can_manage_contact(ch):
            raise AccessError(_("Entre no atendimento para alterar os vínculos do CRM."))
        return ch

    @api.model
    def crm_links(self, channel_id, query=""):
        self = self._crm_scope()
        ch = self._contact_channel(channel_id)
        if not isinstance(query, str) or len(query) > 100 or "\0" in query:
            raise ValidationError(_("Busca inválida."))
        access = self.env["ir.model.access"]
        access.check("crm.lead", "read")
        edit = self._can_manage_contact(ch) and access.check("crm.lead", "write", raise_exception=False)
        ids = self._crm_links(ch).lead_id.ids
        scope = [("company_id", "=", self.env.company.id)]
        Lead = self.env["crm.lead"]
        linked = Lead.search(scope + [("id", "in", ids)], order="id desc") if ids else Lead
        options = Lead
        term = query.strip()
        if edit and len(term) >= 2:
            if term.startswith("#") and term[1:].isdecimal() and _id(int(term[1:])):
                domain = [("id", "=", int(term[1:]))]
            else:
                token = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                domain = ["|", ("name", "ilike", token), ("phone", "ilike", token)]
            options = Lead.search(scope + domain + [("id", "not in", ids)], order="id desc", limit=10)

        def rows(records):
            return [dict(id=r.id, name=r.name, kind=r.type, stage=r.stage_id.name) for r in records]

        return dict(company=self.env.company.id, linked=rows(linked), options=rows(options),
                    edit=edit, create=edit and access.check("crm.lead", "create", raise_exception=False))

    @api.model
    def set_crm_link(self, channel_id, lead_id, linked):
        self = self._crm_scope()
        if type(linked) is not bool:
            raise ValidationError(_("Vínculo inválido."))
        ch = self._crm_edit(channel_id)
        lead = self._crm_record(lead_id, write=True)
        links = self._crm_links(ch)
        current = links.filtered(lambda link: link.lead_id.id == lead.id)
        if linked and not current:
            links.create({"channel_id": ch.id, "lead_id": lead.id})
        elif not linked and current:
            current.unlink()
        return True

    @api.model
    def create_crm_lead(self, channel_id, title):
        self = self._crm_scope()
        ch = self._crm_edit(channel_id)
        if not isinstance(title, str) or not title.strip() or len(title) > 120 or "\0" in title:
            raise ValidationError(_("Informe um título de até 120 caracteres."))
        title = title.strip()
        links = self._crm_links(ch)
        Lead = self.env["crm.lead"]
        company = self.env.company.id
        if links and Lead.search_count([
            ("id", "in", links.lead_id.ids), ("company_id", "=", company), ("name", "=", title),
        ]):
            raise ValidationError(_("Já há um registro vinculado com esse título. Confira o CRM."))
        lead = Lead.with_context(mail_notify_force_send=False).create({
            "name": title, "type": "lead", "company_id": company, "user_id": self.env.uid,
            "partner_id": False,
        })
        self._crm_record(lead.id, write=True)
        links.create({"channel_id": ch.id, "lead_id": lead.id})
        return lead.id

    @api.model
    def document_conversations(self, model, rid):
        if model != "crm.lead":
            return super().document_conversations(model, rid)
        self = self._crm_scope()
        boxes = self._authorized()
        lead = self._crm_record(rid)
        if (lead.type == "opportunity" and lead.partner_id
                and self._contacts([("id", "=", lead.partner_id.id)])):
            result = super().document_conversations(model, rid)
        else:
            result = {
                "type": "ir.actions.client", "tag": "contact_center_ui.documents_dialog",
                "name": _("Conversas"),
                "params": dict(model=model, rid=rid, title=lead.name, choices=[], pdf=False, bank=False),
            }
        rows = result["params"]["choices"]
        ids = self.env["cc.crm.link"].sudo().search([("lead_id", "=", rid)]).channel_id.ids
        channels = self.env[CHANNEL].with_context(active_test=False).search([
            ("id", "in", ids), ("id", "not in", [r["id"] for r in rows]),
            ("cc_box_id", "in", boxes.ids), ("cc_is_group", "=", False),
        ])
        rows.extend(dict(id=c.id, box=c.cc_box_id.name, partner=False, name=_("Vínculo direto"),
                         label=c.name, pdf=False) for c in channels)
        return result

    @api.model
    def open_document_chat(self, model, rid, cid, pid):
        if model == "crm.lead" and pid is False:
            self = self._crm_scope()
            ch = self._contact_channel(cid)
            lead = self._crm_record(rid)
            if lead.id not in self._crm_links(ch).lead_id.ids:
                raise AccessError(_("O vínculo do CRM mudou. Atualize a lista."))
            return {
                "type": "ir.actions.client", "tag": "contact_center_ui.inbox",
                "name": _("Atendimento"), "params": {"channel_id": cid},
            }
        return super().open_document_chat(model, rid, cid, pid)
