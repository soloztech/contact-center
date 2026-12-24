# License AGPL-3.0-or-later
"""Named personal criteria. No stored search text, domain or conversation data."""

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .panel import _valid_criteria

CRITERIA = {"view", "box", "tags", "kind", "start", "end", "unread", "due"}


class SavedFilter(models.Model):
    _name = "cc.saved.filter"
    _description = "Personal inbox filter"
    _sql_constraints = [
        ("unique_name", "unique(user_id, company_id, name_key)", "Esse nome de filtro já está em uso."),
    ]

    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    company_id = fields.Many2one("res.company", required=True, ondelete="cascade")
    name = fields.Char(required=True, size=60)
    name_key = fields.Char(required=True)
    criteria = fields.Json(required=True)


def _available(criteria, boxes, labels):
    box = criteria["box"]
    return (
        box in boxes and labels.issuperset(criteria["tags"])
        and ("agent" not in criteria or criteria["agent"] in boxes[box])
    )


def _rows(saved, boxes, labels):
    rows = []
    for item in sorted(saved, key=lambda f: f.name_key):
        # A stale reference must never widen a saved filter.
        available = _available(item.criteria, boxes, labels)
        rows.append(dict(
            id=item.id, name=item.name, criteria=item.criteria if available else {}, available=available,
        ))
    return rows


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _personal_filters(self):
        company = self.env.company.id
        panel = self.with_context({}, allowed_company_ids=[company])
        boxes = panel._authorized()
        labels = panel.env["cc.label"].search([("company_id", "=", company)])
        # No generic CRUD. Elevate only for this caller's rows, without RPC defaults.
        saved = panel.env["cc.saved.filter"].sudo().search([
            ("user_id", "=", self.env.uid), ("company_id", "=", company),
        ])
        teams = {b.id: set(b._eligible().ids) for b in boxes}
        teams[0] = set().union(*teams.values())
        return saved, teams, set(labels.ids)

    @api.model
    def list_filters(self):
        return _rows(*self._personal_filters())

    @api.model
    def save_filter(self, name, criteria):
        name = name.strip() if isinstance(name, str) else ""
        if not name or len(name) > 60 or not name.isprintable():
            raise ValidationError(_("Dê um nome de até 60 caracteres ao filtro."))
        if (
            not _valid_criteria(criteria) or not CRITERIA <= criteria.keys() <= CRITERIA | {"drafts", "reminders", "agent"}
            or len(criteria["tags"]) != len(set(criteria["tags"]))
        ):
            raise ValidationError(_("Filtros de atendimento inválidos."))
        start, end = criteria["start"], criteria["end"]
        for value in (start, end):
            if not isinstance(value, str) or (value and len(value) != 10):
                raise ValidationError(_("Período inválido."))
        if start:
            self._day_bound(start)
        if end:
            self._day_bound(end, following=True)
        if start and end and start > end:
            raise ValidationError(_("Período inválido."))
        saved, boxes, labels = self._personal_filters()
        if not _available(criteria, boxes, labels):
            raise AccessError(_("Confira a caixa, o atendente e os marcadores."))
        key = name.casefold()
        if key in saved.mapped("name_key"):
            raise ValidationError(_("Esse nome de filtro já está em uso."))
        saved |= saved.create(dict(
            user_id=self.env.uid, company_id=self.env.company.id, name=name, name_key=key, criteria=criteria,
        ))
        return _rows(saved, boxes, labels)

    @api.model
    def delete_filter(self, filter_id):
        saved, boxes, labels = self._personal_filters()
        if type(filter_id) is not int or filter_id not in saved.ids:
            raise AccessError(_("Filtro indisponível."))
        item = saved.browse(filter_id)
        item.unlink()
        return _rows(saved - item, boxes, labels)
