# License AGPL-3.0-or-later
"""Commercial context of a direct conversation, independent of its address and author."""

import re

from odoo import _, api, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.osv import expression


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _contact_phone(self, ch):
        """Connectors may suggest a verified remote number, never a device or a LID."""
        return ""

    def _contacts(self, domain, limit=None):
        """Filter both the partner and the companies whose names we show. No sudo."""
        company = self.env.company.id
        Partner = self.env["res.partner"].with_context({}, allowed_company_ids=[company])
        scope = [
            ("company_id", "in", [False, company]),
            ("type", "=", "contact"),
            ("partner_share", "=", True),
            ("active", "=", True),
            ("name", "!=", False),
        ]
        partners = Partner.search(scope + domain, order="name, id", limit=limit)
        relatives = (partners.parent_id | partners.commercial_partner_id) - partners
        if not relatives:
            return partners
        allowed = partners | Partner.search(scope + [("id", "in", relatives.ids)])
        return partners.filtered(
            lambda p: (
                (not p.parent_id or p.parent_id in allowed) and p.commercial_partner_id in allowed
            )
        )

    def _linked_contacts(self, channels):
        """Only accepts channels already authorized by _checked or get_panel."""
        ids = {
            ch.id: ch.cc_partner_id.id
            for ch in channels.sudo()
            if not ch.cc_is_group and ch.cc_partner_id
        }
        if not ids:
            return {}
        partners = {p.id: p for p in self._contacts([("id", "in", list(set(ids.values())))])}
        return {cid: partners[pid] for cid, pid in ids.items() if pid in partners}

    def _commercial_context(self, channel_id):
        """Resolve afresh as the caller. Does not confer access to any business record."""
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        partner = self._linked_contacts(ch).get(ch.id, self.env["res.partner"])
        return partner, partner.commercial_partner_id

    @staticmethod
    def _contact_label(partner):
        return dict(
            id=partner.id,
            name=partner.name,
            company=partner.is_company,
            parent=partner.parent_id.name or "",
            parent_id=partner.parent_id.id,
            commercial=partner.commercial_partner_id.name or "",
        )

    def _contact_search(self, query, phone, anchor):
        # Limit BEFORE pagination. Never offer a person from another company.
        scope = []
        if anchor:
            if anchor.is_company:
                scope = [("is_company", "=", False), ("parent_id", "in", [False, anchor.id])]
                if not query:
                    return self._contacts(
                        [("is_company", "=", False), ("parent_id", "=", anchor.id)], limit=20
                    )
            elif anchor.parent_id:
                return []
            else:
                scope = [("is_company", "=", True)]
        if not query and not phone:
            return []
        # Narrow with ORM domains, then confirm all digits before suggesting by phone.
        term = query or phone
        digits = re.sub(r"\D", "", term)
        if digits and re.fullmatch(r"[0-9+(). -]+", term):
            if not 3 <= len(digits) <= 15:
                return []
            fields = [
                f
                for f in ("phone", "mobile", "phone_sanitized")
                if f in self.env["res.partner"]._fields
            ]
            pattern = "%" + "%".join(digits) + "%"
            domain = expression.OR([[(f, "=like", pattern)] for f in fields])
            candidates = self._contacts(scope + domain, limit=60)
            return [
                p
                for p in candidates
                if any(
                    (digits in n if query else digits == n)
                    for n in (re.sub(r"\D", "", p[f] or "") for f in fields)
                )
            ][:20]
        if len(query) < 2:
            return []
        term = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return self._contacts(
            scope + ["|", ("name", "ilike", term), ("parent_id.name", "ilike", term)], limit=20
        )

    def _contact_channel(self, channel_id):
        if type(channel_id) is not int or channel_id <= 0:
            raise AccessError(_("Invalid conversation."))
        ch = self._checked(channel_id)
        if ch.cc_is_group:
            raise AccessError(_("Only direct conversations can be linked."))
        return ch

    def _can_manage_contact(self, ch):
        return bool(
            ch.cc_episode_id and self.env.uid in ch._cc_active(ch.cc_box_id._eligible()).ids
        )

    @api.model
    def contact_options(self, channel_id, query="", related_to=False, summary=False):
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._contact_channel(channel_id)
        if not isinstance(query, str) or len(query) > 80 or "\0" in query:
            raise ValidationError(_("Invalid search."))
        current = self._linked_contacts(ch).get(ch.id)
        locked = bool(ch.sudo().cc_partner_id and not current)
        if summary:
            return {"current": self._contact_label(current) if current else False, "locked": locked}
        manage = not locked and self._can_manage_contact(ch)
        phone = self._contact_phone(ch) if manage else ""
        anchor = False
        if related_to is not False:
            if not manage or type(related_to) is not int or related_to <= 0:
                raise AccessError(_("Contact unavailable."))
            anchor = self._contacts([("id", "=", related_to)])
            if not anchor:
                raise AccessError(_("Contact unavailable."))
        matches = self._contact_search(query.strip(), phone, anchor) if manage else []
        access = self.env["ir.model.access"]
        can_write = manage and access.check("res.partner", "write", raise_exception=False)
        return dict(
            anchor=self._contact_label(anchor) if anchor else False,
            current=self._contact_label(current) if current else False,
            locked=locked,
            phone=phone,
            can_manage=manage,
            # Native partner creation can also write synchronized fields.
            can_write=can_write,
            can_create=can_write and access.check("res.partner", "create", raise_exception=False),
            rows=[self._contact_label(p) for p in matches],
        )

    def _link_person_company(self, person, company):
        """Use the normal Contacts rules, without reassigning an existing relationship."""
        if person.is_company or not company.is_company:
            raise ValidationError(_("Selecione uma pessoa e uma empresa."))
        if person.parent_id == company:
            return
        if person.parent_id:
            raise UserError(_("A pessoa já está vinculada a outra empresa. Revise em Contatos."))
        self.env["ir.model.access"].check("res.partner", "write")
        # In 18, changing parent_id can rewrite previous journal entries. Only
        # check existence, including other companies. Never return accounting data.
        if "account.move" in self.env and self.env["account.move"].sudo().search(
            [("partner_id", "=", person.id)], limit=1
        ):
            raise UserError(
                _("Este cadastro requer revisão em Contatos. Você pode vincular só a conversa.")
            )
        person.write({"parent_id": company.id})

    @api.model
    def set_contact(
        self,
        channel_id,
        expected_id,
        partner_id,
        person_id=False,
        company_partner_id=False,
        expected_parent_id=None,
    ):
        """Compare with the previous selection; do not overwrite a teammate's decision."""
        self = self.with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._contact_channel(channel_id)
        if any(
            i is not False and (type(i) is not int or i <= 0)
            for i in (expected_id, partner_id, person_id, company_partner_id)
        ):
            raise ValidationError(_("Invalid contact."))
        ch._cc_lock(change=True)
        if not self._can_manage_contact(ch):
            raise AccessError(_("Join the open conversation first."))
        current = ch.sudo().cc_partner_id.id
        if current != expected_id:
            raise UserError(_("The contact changed. Reload the conversation."))
        pairing = bool(person_id or company_partner_id)
        if pairing and (
            not person_id
            or not company_partner_id
            or person_id == company_partner_id
            or partner_id not in (person_id, company_partner_id)
        ):
            raise ValidationError(_("Invalid contact."))
        check = {i for i in (expected_id, partner_id, person_id, company_partner_id) if i}
        partners = {p.id: p for p in self._contacts([("id", "in", list(check))])}
        if partners.keys() != check:
            raise AccessError(_("Contact unavailable."))
        if (
            partner_id
            and expected_parent_id is not None
            and partners[partner_id].parent_id.id != expected_parent_id
        ):
            raise UserError(_("A empresa do contato mudou. Revise o vínculo antes de confirmar."))
        if pairing:
            self._link_person_company(partners[person_id], partners[company_partner_id])
        if partner_id != expected_id:
            ch.sudo().write({"cc_partner_id": partner_id})
        if pairing or partner_id != expected_id:
            ch.cc_box_id._notify_agents()
        return True
