# License AGPL-3.0-or-later
"""Inbox group access. Keys are the same opaque addresses used by cc.alias."""

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .inbox import CHANNEL


def group_mode(policy, configured):
    if policy == "none":
        return "off"
    if configured in ("receive", "reply"):
        return configured
    if policy == "all" or (policy == "except" and configured == "auto"):
        return "receive"
    return "off"


class Group(models.Model):
    _name = "cc.group"
    _description = "Contact Center group access"

    box_id = fields.Many2one("cc.inbox", required=True, ondelete="cascade")
    key = fields.Char(required=True)
    name = fields.Char(required=True)
    mode = fields.Selection(
        [("auto", "Automatic"), ("off", "Disabled"),
         ("receive", "Receive"), ("reply", "Receive and reply")],
        default="off", required=True,
    )
    since = fields.Datetime()
    _sql_constraints = [("address", "unique(box_id,key)", "Group already configured.")]

    def _participant_guests(self, keys):
        """Connectors contribute guests matching exact addresses in this group."""
        return self.env["mail.guest"]

    def _participant_guest(self, keys):
        self.ensure_one()
        guests = self._participant_guests(list(keys))
        if len(guests) > 1 or (guests and guests.cc_box_id != self.box_id):
            raise ValidationError(_("Conflicting participant addresses."))
        return guests


class Inbox(models.Model):
    _inherit = "cc.inbox"

    group_policy = fields.Selection(
        [("none", "Nenhum"), ("all", "Todos"), ("selected", "Apenas selecionados"),
         ("except", "Todos, exceto selecionados")],
        string="Recebimento de grupos", default="selected", required=True, copy=False,
    )
    group_auto_since = fields.Datetime(
        default=fields.Datetime.now, readonly=True, copy=False, groups="base.group_no_one",
    )

    def _group_sources(self, routes=None):
        """Use the same route as the panel, including a read-only directory."""
        routes = self._routes() if routes is None else routes
        return {bid: adapter for bid, (adapter, _live) in routes.items()
                if getattr(adapter, "_cc_group_source", False)}

    def _can_manage_group_source(self, source):
        """Check the role in the caller's environment, never the adapter's."""
        role = getattr(source, "_cc_group_manager_role", None)
        return self.env.user.has_group("contact_center.group_manage_groups") or (
            isinstance(role, str) and self.env.user.has_group(role)
        )

    def _require_group_manager(self, source):
        self.ensure_one()
        if (not self._can_manage_group_source(source)
                or self not in self.with_context(active_test=True)._authorized()
                or self.env.user not in self._eligible()):
            raise AccessError(_("A gestão de grupos exige permissão e participação na caixa ativa."))

    def write(self, vals):
        new = vals.get("group_policy")
        changed = self.filtered(lambda b: b.group_policy != new) if new else self.browse()
        previous = {b.id: b.group_policy for b in changed}
        sources = changed._group_sources() if changed else {}
        if not self.env.su:
            for box in changed:
                if box.id in sources:
                    box._require_group_manager(sources[box.id])
        result = super().write(vals)
        if changed:
            now = fields.Datetime.now()
            for box in changed:
                old = previous[box.id]
                if new in ("all", "except") and old not in ("all", "except"):
                    box.sudo().group_auto_since = now
                affected = [
                    mode for mode in ("auto", "off", "receive", "reply")
                    if group_mode(old, mode) != group_mode(new, mode)
                ]
                self.env["cc.group"].sudo().search([
                    ("box_id", "=", box.id), ("mode", "in", affected),
                ]).write({"since": now})
                if new == "none" and box.id in sources:
                    sources[box.id]._cc_cancel_groups()
            changed._notify_agents()
        return result

    def _group_record(self, key):
        self.ensure_one()
        return self.env["cc.group"].sudo().search([
            ("box_id", "=", self.id), ("key", "=", key),
        ], limit=1)

    def _admit_group(self, key, name, occurred_at, known=None):
        """Called only by a connector after authentication and normalization."""
        self.ensure_one()
        if not self.env.su or not self.active or self.group_policy == "none":
            return False
        group = known or self._group_record(key)
        if group and (group.key != key or group.box_id != self):
            return False
        if group_mode(self.group_policy, group.mode if group else "auto") == "off":
            return False
        since = group.since if group else self.group_auto_since
        if not since or occurred_at < since:
            return False
        # A changed snapshot retries before attributing authors or capturing content.
        if group:
            self.env.cr.execute(
                "SELECT 1 FROM cc_inbox b, cc_group g WHERE b.id=%s AND g.id=%s FOR SHARE",
                [self.id, group.id],
            )
            return group
        self.env.cr.execute("SELECT id FROM cc_inbox WHERE id=%s FOR SHARE", [self.id])
        return self.env["cc.group"].create(dict(
            box_id=self.id, key=key, name=name, mode="auto", since=since,
        ))

    def _group_panel(self, rows, modes):
        """Batch only visible, connected groups. Never enumerate a remote directory here."""
        visible = {r["id"]: r for r in rows
                   if r["kind"] == "group" and modes[r["box_id"]] != "simulation"}
        if not visible:
            return
        for row in visible.values():
            row.update(group_mode="off", read_only=True)
        aliases = self.env["cc.alias"].sudo().search([("channel_id", "in", list(visible))])
        by_key = {(a.box_id.id, a.key): visible[a.channel_id.id] for a in aliases}
        if not by_key:
            return
        groups = self.env["cc.group"].sudo().search([
            ("box_id", "in", aliases.box_id.ids), ("key", "in", aliases.mapped("key")),
        ])
        for group in groups:
            row = by_key.get((group.box_id.id, group.key))
            if row:
                mode = group_mode(group.box_id.group_policy, group.mode)
                row.update(group_mode=mode, read_only=mode != "reply" or modes[row["box_id"]] != "live")

    @api.model
    def _group_scope(self, box_id, offset, channel_id):
        if type(box_id) is not int or not 0 < box_id <= 2147483647:
            raise AccessError(_("Caixa indisponível."))
        if type(offset) is not int or not 0 <= offset <= 100000 or offset % 100:
            raise ValidationError(_("Página inválida."))
        box = self.with_context({}, allowed_company_ids=[self.env.company.id]).browse(box_id)
        source = box._group_sources().get(box_id)
        box._require_group_manager(source)
        if not source:
            raise AccessError(_("Esta caixa não disponibiliza grupos."))
        channel = box.env[CHANNEL]
        if channel_id is not False:
            if type(channel_id) is not int or not 0 < channel_id <= 2147483647:
                raise AccessError(_("Grupo indisponível."))
            channel = box._checked(channel_id)
            if channel.cc_box_id != box or not channel.cc_is_group:
                raise AccessError(_("Grupo indisponível."))
        return box, source, channel

    def _group_row(self, key, name, mode, channel_id):
        return dict(key=key, name=name, configured=mode, channel_id=channel_id,
                    mode=group_mode(self.group_policy, mode))

    @api.model
    def group_directory(self, box_id, offset=0, channel_id=False):
        box, source, channel = self._group_scope(box_id, offset, channel_id)
        Alias = box.env["cc.alias"].sudo()
        more = False
        if channel:
            aliases = Alias.search([("box_id", "=", box.id), ("channel_id", "=", channel.id)])
            if len(aliases) != 1:
                raise AccessError(_("Identificação do grupo indisponível."))
            page = {aliases.key: channel.name}
        elif box.group_policy == "none":
            page, aliases = {}, Alias
        else:
            page, more = source._cc_group_page(offset)
            aliases = Alias.search([("box_id", "=", box.id), ("key", "in", list(page))])
        channels = {a.key: a.channel_id.id for a in aliases if a.channel_id.cc_is_group}
        configured = {g.key: g.mode for g in box.env["cc.group"].sudo().search([
            ("box_id", "=", box.id), ("key", "in", list(page)),
        ])}
        if channel and aliases.key not in configured:
            raise AccessError(_("Grupo não vinculado a esta caixa."))
        return dict(
            box_id=box.id, box=box.name, policy=box.group_policy, more=more, offset=offset,
            can_reply=source._can_send(),
            rows=[box._group_row(key, name, configured.get(key, "auto"), channels.get(key, False))
                  for key, name in page.items()],
        )

    @api.model
    def set_group_access(self, box_id, key, mode, policy, configured, offset=0, channel_id=False):
        box, source, channel = self._group_scope(box_id, offset, channel_id)
        if not isinstance(key, str) or not key or len(key) > 512 or mode not in ("off", "receive", "reply"):
            raise ValidationError(_("Opção de grupo inválida."))
        if box.group_policy != policy:
            raise UserError(_("A política da caixa mudou. Atualize a lista de grupos."))
        if policy == "none" and mode != "off":
            raise AccessError(_("A recepção de grupos está desativada nesta caixa."))
        if policy == "all" and mode == "off":
            raise UserError(_("Para bloquear grupos, escolha Todos, exceto selecionados na caixa."))
        if mode == "reply" and not source._can_send():
            raise AccessError(_("Envio indisponível nesta caixa."))
        group = box._group_record(key)
        aliases = box.env["cc.alias"].sudo().search([("box_id", "=", box.id), ("key", "=", key)])
        ch = aliases.channel_id
        if (channel and (ch != channel or not group)) or (ch and not ch.cc_is_group):
            raise AccessError(_("O grupo não corresponde à conversa."))
        if configured != (group.mode if group else "auto"):
            raise UserError(_("A permissão mudou. Recarregue os grupos."))
        # Reading or blocking an existing group needs no remote call.
        if channel and mode != "off" and configured in ("off", "auto"):
            name = source._cc_group_name(key)
        elif not group or (mode != "off" and not channel):
            page, _more = source._cc_group_page(offset)
            if key not in page:
                raise UserError(_("Grupo ausente da página verificada. Atualize a lista."))
            name = page[key]
        else:
            name = group.name
        box._lock_team_access()
        vals = dict(name=name, mode=mode)
        if mode != "off" and (not group or group_mode(policy, configured) == "off"):
            vals["since"] = fields.Datetime.now()
        if group:
            group.write(vals)
        else:
            group = box.env["cc.group"].sudo().create(dict(vals, box_id=box.id, key=key))
            source._cc_bind_group(group)
        if ch:
            ch._cc_lock(change=True)
            if name != ch.name:
                ch.name = name
        if mode != "reply":
            source._cc_cancel_groups(group, ch)
        box._notify_agents()
        return box._group_row(key, name, mode, ch.id or False)
