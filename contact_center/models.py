# License AGPL-3.0-or-later
from markupsafe import escape
from odoo import _, api, fields, models, release
from odoo.exceptions import AccessError

from .inbox import CHANNEL, MEMBER


class Episode(models.Model):
    _name = "cc.episode"
    _description = "Contact Center interaction"

    channel_id = fields.Many2one(CHANNEL, required=True, index=True, ondelete="cascade")
    opened_at = fields.Datetime(default=fields.Datetime.now, required=True)
    closed_at = fields.Datetime()
    last_agent_id = fields.Many2one("res.users")
    preferred_id = fields.Many2one("res.users")

    def init(self):
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_open_episode "
            "ON cc_episode (channel_id) WHERE closed_at IS NULL"
        )


class Label(models.Model):
    _name = "cc.label"
    _description = "Conversation label"

    name = fields.Char(required=True)
    color = fields.Integer()
    company_id = fields.Many2one(
        "res.company", default=lambda self: self.env.company, required=True
    )
    _sql_constraints = [("cc_label_unique", "unique(company_id,name)", "Label already exists.")]


class Preference(models.Model):
    _name = "cc.preference"
    _description = "Personal conversation state"
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade")
    read_through = fields.Integer()
    archived = fields.Boolean()
    _sql_constraints = [("cc_pref_unique", "unique(user_id,channel_id)", "State already exists.")]


class Address(models.Model):
    _name = "cc.alias"
    _description = "Scoped address of a direct conversation"
    _rec_name = "key"

    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade", index=True)
    box_id = fields.Many2one(
        related="channel_id.cc_box_id", store=True, precompute=True, required=True
    )
    key = fields.Char(required=True)
    _sql_constraints = [("cc_address", "unique(box_id,key)", "Address already assigned.")]


class Channel(models.Model):
    _inherit = CHANNEL

    cc_box_id = fields.Many2one("cc.inbox", ondelete="restrict", index=True, copy=False)
    cc_guest_id = fields.Many2one("mail.guest", copy=False, ondelete="restrict")
    cc_episode_id = fields.Many2one("cc.episode", copy=False, ondelete="set null")
    cc_latest_id = fields.Many2one("mail.message", copy=False, index=True, ondelete="set null")
    cc_latest_at = fields.Datetime(related="cc_latest_id.date", store=True, index="btree_not_null")
    cc_due = fields.Boolean(copy=False)
    cc_tag_ids = fields.Many2many("cc.label", copy=False)

    def _cc_lock(self, change=False):
        self.ensure_one()
        # Serialize changes and let Odoo retry a competing write in a fresh transaction.
        # Membership changes may only update child records. Touch the parent too
        # so PostgreSQL rejects stale snapshots under REPEATABLE READ.
        if change:
            self.env.cr.execute(
                "UPDATE " + self._table + " SET cc_due=cc_due WHERE id=%s", [self.id]
            )
        else:
            self.env.cr.execute(
                "SELECT id FROM " + self._table + " WHERE id=%s FOR UPDATE", [self.id]
            )

    def _cc_active(self, users):
        if not self.cc_episode_id:
            return users.browse()
        participants = (
            self.sudo()
            .channel_member_ids.filtered(
                lambda m: m.cc_active_episode_id.id == self.cc_episode_id.id
            )
            .partner_id
        )
        return users.filtered(lambda user: user.partner_id in participants)

    def _cc_join(self, uid):
        agent = self.env["res.users"].sudo().browse(uid)
        ch = self.sudo()
        members = ch.channel_member_ids.filtered(lambda m: m.partner_id == agent.partner_id)
        if not members:
            members = (
                self.env[MEMBER]
                .sudo()
                .create({"channel_id": ch.id, "partner_id": agent.partner_id.id})
            )
        members.write({"cc_active_episode_id": ch.cc_episode_id.id})
        ch.cc_episode_id.preferred_id = False

    def _cc_leave(self, uid):
        partner = self.env["res.users"].sudo().browse(uid).partner_id
        self.sudo().channel_member_ids.filtered(lambda m: m.partner_id == partner).write(
            {"cc_active_episode_id": False}
        )

    def _cc_add(
        self, text, direction, partner=False, native_id=False, occurred_at=False, history=False
    ):
        self.ensure_one()
        if not self.env.su:
            raise AccessError(_("Managed messages require the inbox."))
        internal = direction == "note"
        return self.env["mail.message"].create(
            {
                "model": CHANNEL,
                "res_id": self.id,
                "cc_channel_id": self.id,
                "cc_episode_id": False if history else self.cc_episode_id.id,
                "date": occurred_at or fields.Datetime.now(),
                "message_type": "comment",
                "is_internal": internal,
                "subtype_id": self.env.ref("mail.mt_note" if internal else "mail.mt_comment").id,
                "body": escape(str(text)),
                "email_from": False,
                "author_id": partner,
                "author_guest_id": self.cc_guest_id.id if direction == "in" else False,
                "cc_direction": direction,
                "cc_external_id": native_id,
                "cc_state": False
                if internal
                else "received"
                if direction == "in"
                else "accepted"
                if native_id
                else "simulated",
            }
        )

    def _cc_reject(self):
        if not self.env.su and self.sudo().mapped("cc_box_id"):
            raise AccessError(_("Use the Contact Center panel."))

    def message_post(self, **kwargs):
        self._cc_reject()
        return super().message_post(**kwargs)

    def add_members(self, *args, **kwargs):
        self._cc_reject()
        return super().add_members(*args, **kwargs)

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        result._cc_reject()
        return result

    def write(self, vals):
        if not self.env.su:
            self._cc_reject()
            if any(k.startswith("cc_") for k in vals):
                raise AccessError(_("Managed fields are protected."))
        return super().write(vals)

    def unlink(self):
        self._cc_reject()
        return super().unlink()


class Membership(models.Model):
    _inherit = MEMBER

    cc_active_episode_id = fields.Many2one("cc.episode", copy=False, ondelete="set null")

    def _cc_reject(self):
        if not self.env.su and self.sudo().channel_id.mapped("cc_box_id"):
            raise AccessError(_("Use the Contact Center panel."))

    @api.model_create_multi
    def create(self, vals_list):
        result = super().create(vals_list)
        result._cc_reject()
        return result

    def write(self, vals):
        if not self.env.su:
            if "cc_active_episode_id" in vals:
                raise AccessError(_("Membership cannot be reassigned."))
            if {"channel_id", "partner_id", "guest_id"} & vals.keys():
                self._cc_reject()
                if vals.get("channel_id"):
                    self.env[CHANNEL].browse(vals["channel_id"])._cc_reject()
        return super().write(vals)

    def unlink(self):
        self._cc_reject()
        return super().unlink()


class Message(models.Model):
    _inherit = "mail.message"

    cc_channel_id = fields.Many2one(CHANNEL, index="btree_not_null", copy=False, ondelete="cascade")
    cc_episode_id = fields.Many2one("cc.episode", copy=False, ondelete="set null")
    cc_direction = fields.Selection(
        [("in", "Incoming"), ("out", "Outgoing"), ("note", "Note")], copy=False
    )
    cc_quote_id = fields.Many2one("mail.message", copy=False, ondelete="set null")
    cc_revoked = fields.Boolean(copy=False)
    cc_edited_at = fields.Datetime(copy=False)
    cc_external_id = fields.Char(copy=False, groups="base.group_system")
    cc_state = fields.Selection(
        [
            (s, s)
            for s in (
                "received",
                "simulated",
                "pending",
                "accepted",
                "unknown",
                "sent",
                "delivered",
                "read",
                "played",
                "failed",
                "uncertain",
            )
        ],
        copy=False,
    )

    def _cc_controls(self):
        return {}

    def init(self):
        super().init()
        # Ordinary Odoo chatter must not inflate our deduplication index.
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_transport_message "
            "ON mail_message(cc_channel_id,cc_direction,cc_external_id) "
            "WHERE cc_external_id IS NOT NULL"
        )

    def _cc_reject(self):
        if not self.env.su and self.sudo().mapped("cc_channel_id"):
            raise AccessError(_("Managed messages are protected."))

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su:
            for vals in vals_list:
                if any(k.startswith("cc_") for k in vals):
                    raise AccessError(_("Managed fields are protected."))
                model = vals.get("model", self.env.context.get("default_model"))
                rid = vals.get("res_id", self.env.context.get("default_res_id"))
                if model == CHANNEL and rid:
                    self.env[CHANNEL].browse(int(rid))._cc_reject()
        result = super().create(vals_list)
        result._cc_reject()
        return result

    def write(self, vals):
        if not self.env.su:
            self._cc_reject()
            if any(k.startswith("cc_") for k in vals):
                raise AccessError(_("Managed fields are protected."))
            if "model" in vals or "res_id" in vals:
                for m in self.sudo():
                    if vals.get("model", m.model) == CHANNEL and vals.get("res_id", m.res_id):
                        self.env[CHANNEL].browse(int(vals.get("res_id", m.res_id)))._cc_reject()
        return super().write(vals)

    def unlink(self):
        self._cc_reject()
        return super().unlink()

    if release.version_info[0] == 16:

        def check_access_rule(self, operation):
            if not self.env.su and self:
                managed = self.sudo().filtered("cc_channel_id")
                if managed and self.browse(managed.ids) - self.browse(
                    managed.ids
                )._filter_access_rules(operation):
                    raise AccessError(_("Inbox access revoked."))
            return super().check_access_rule(operation)


class Attachment(models.Model):
    _inherit = "ir.attachment"

    @api.constrains("public", "access_token", "res_model", "res_id")
    def _cc_private_media(self):
        # A native bearer URL outlives team membership. Keep these files authenticated.
        shared = self.sudo().filtered(
            lambda a: a.res_model == CHANNEL and a.res_id and (a.public or a.access_token)
        )
        if shared and self.env[CHANNEL].sudo().browse(shared.mapped("res_id")).exists().mapped(
            "cc_box_id"
        ):
            raise AccessError(_("Public links are not available for inbox attachments."))
