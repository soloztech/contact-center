# License AGPL-3.0-or-later
from markupsafe import escape
from odoo import _, api, fields, models, release
from odoo.exceptions import AccessError

from .inbox import ANSWERS, CHANNEL, MEMBER


class Guest(models.Model):
    _inherit = "mail.guest"

    # A CC visitor is not a channel member. Scope the name even outside the inbox.
    cc_box_id = fields.Many2one("cc.inbox", copy=False, index="btree_not_null", ondelete="restrict")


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
    pinned = fields.Boolean()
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
    cc_is_group = fields.Boolean(copy=False)
    # Internal routing does not depend on the commercial contact. The panel
    # exposes only partners visible in the requesting user's current company.
    cc_partner_id = fields.Many2one(
        "res.partner", copy=False, ondelete="set null", groups="base.group_system", index="btree_not_null"
    )
    cc_guest_id = fields.Many2one("mail.guest", copy=False, ondelete="restrict")
    cc_episode_id = fields.Many2one("cc.episode", copy=False, ondelete="set null")
    cc_latest_id = fields.Many2one("mail.message", copy=False, index=True, ondelete="set null")
    cc_latest_at = fields.Datetime(related="cc_latest_id.date", store=True, index="btree_not_null")
    cc_due = fields.Boolean(copy=False)
    cc_tag_ids = fields.Many2many("cc.label", copy=False)

    def _cc_bind(self, keys):
        self.env["cc.alias"].create(
            [{"channel_id": self.id, "key": k} for k in sorted(keys, reverse=True)]
        )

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

    def _cc_refresh_due(self):
        if not self.cc_episode_id:
            return
        last = self.env["mail.message"].search(
            [
                ("cc_channel_id", "=", self.id),
                ("cc_episode_id", "=", self.cc_episode_id.id),
                ("cc_revoked", "=", False),
                "|",
                ("cc_direction", "=", "in"),
                "&",
                ("cc_direction", "=", "out"),
                ("cc_state", "in", ANSWERS),
            ],
            order="date desc,id desc",
            limit=1,
        )
        self.cc_due = last.cc_direction == "in"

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

    def _cc_join(self, uid, action="join"):
        agent = self.env["res.users"].sudo().browse(uid)
        ch = self.sudo()
        members = ch.channel_member_ids.filtered(lambda m: m.partner_id == agent.partner_id)
        if not members:
            members = (
                self.env[MEMBER]
                .sudo()
                .create({"channel_id": ch.id, "partner_id": agent.partner_id.id})
            )
        if members.cc_active_episode_id != ch.cc_episode_id or action == "transfer":
            if action in ("invite", "transfer"):
                ch._cc_move(action, self.env.uid, uid)
            else:
                ch._cc_move(action, uid)
        members.write({"cc_active_episode_id": ch.cc_episode_id.id})
        ch.cc_episode_id.preferred_id = False

    def _cc_leave(self, uid):
        partner = self.env["res.users"].sudo().browse(uid).partner_id
        self.sudo().channel_member_ids.filtered(lambda m: m.partner_id == partner).write(
            {"cc_active_episode_id": False}
        )

    def _cc_add(
        self,
        text,
        direction,
        partner=False,
        native_id=False,
        occurred_at=False,
        history=False,
        external_source=False,
        participant=False,
        media_kind=False,
        ad_origin=False,
        connection=False,
        generation=False,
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
                "author_guest_id": (participant or self.cc_guest_id).id
                if direction == "in"
                else False,
                "cc_direction": direction,
                "cc_media_kind": media_kind,
                "cc_external_id": native_id,
                "cc_external_source": external_source,
                "cc_origin": ad_origin,
                "cc_connection_id": connection and connection.id,
                "cc_generation": generation,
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
            raise AccessError(_("Use o painel da Central de Atendimento."))

    def message_post(self, **kwargs):
        self._cc_reject()
        return super().message_post(**kwargs)

    def add_members(self, *args, **kwargs):
        self._cc_reject()
        return super().add_members(*args, **kwargs)

    @api.model_create_multi
    def create(self, vals_list):
        # Native channel visibility only. The inbox manages participation,
        # resolution and personal archives independently of Discuss.
        vals_list = [
            dict(vals, active=False) if vals.get("cc_box_id") else vals for vals in vals_list
        ]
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
            raise AccessError(_("Use o painel da Central de Atendimento."))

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

    cc_channel_id = fields.Many2one(CHANNEL, copy=False, ondelete="cascade")
    cc_episode_id = fields.Many2one("cc.episode", copy=False, ondelete="set null")
    cc_direction = fields.Selection(
        [("in", "Incoming"), ("out", "Outgoing"), ("note", "Note")], copy=False
    )
    cc_quote_ref = fields.Char(copy=False, index="btree_not_null", groups="base.group_system")
    cc_quote_id = fields.Many2one("mail.message", copy=False, ondelete="set null")
    # Bounded, display-only metadata. Fetched with the authorized message page.
    cc_origin = fields.Json(copy=False)
    cc_revoked = fields.Boolean(copy=False)
    cc_edited_at = fields.Datetime(copy=False)
    cc_external_source = fields.Selection(
        [
            ("external_device", "Outro dispositivo"),
            ("external_api", "API externa"),
            ("unknown", "Origem não identificada"),
        ],
        copy=False,
    )
    cc_external_id = fields.Char(copy=False, groups="base.group_system")
    cc_state = fields.Selection(
        [
            ("received", "Recebida"),
            ("simulated", "Simulada · sem envio"),
            ("pending", "Pendente"),
            ("accepted", "Aceita pelo provedor"),
            ("unknown", "Sem confirmação"),
            ("sent", "Enviada"),
            ("delivered", "Entregue"),
            ("read", "Lida"),
            ("played", "Reproduzida"),
            ("failed", "Falhou"),
            ("uncertain", "Envio incerto"),
        ],
        copy=False,
    )

    def _cc_controls(self):
        return dict(forwardable=False, quotable=False, can_check=False, can_resume=False)

    def init(self):
        super().init()
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_history_page "
            "ON mail_message(cc_channel_id,date DESC,id DESC) WHERE cc_channel_id IS NOT NULL"
        )
        # Sparse file pages must not walk the text history, even for an empty filter.
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_files_page "
            "ON mail_message(cc_channel_id,date DESC,id DESC) "
            "WHERE cc_channel_id IS NOT NULL AND cc_media_state='ready'"
        )
        # Ordinary Odoo chatter must not inflate our deduplication index.
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_transport_by_sender "
            "ON mail_message(cc_channel_id,cc_direction,cc_external_id,COALESCE(author_guest_id,0)) "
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
            lambda a: (
                a.res_model == CHANNEL
                and a.res_id
                and (not self.env.su or a.public or a.access_token)
            )
        )
        if shared and self.env[CHANNEL].sudo().browse(shared.mapped("res_id")).exists().mapped(
            "cc_box_id"
        ):
            raise AccessError(_("Channel files can only be managed by the inbox."))

    def _cc_check_file_owner(self):
        if self.env.su:
            return
        files = self.sudo().filtered(lambda a: a.res_model == CHANNEL and a.res_id)
        if files and self.env[CHANNEL].sudo().browse(files.mapped("res_id")).exists().mapped(
            "cc_box_id"
        ):
            raise AccessError(_("Channel files can only be managed by the inbox."))

    def write(self, vals):
        self._cc_check_file_owner()
        return super().write(vals)

    def unlink(self):
        self._cc_check_file_owner()
        return super().unlink()


class AddressReview(models.Model):
    """A disputed pair, not a copy of the rejected event or its message."""

    _name = "cc.address.review"
    _description = "Conflicting addresses"
    _rec_name = "box_id"
    _order = "id desc"

    box_id = fields.Many2one("cc.inbox", required=True, ondelete="restrict")
    first_key = fields.Char(required=True)
    second_key = fields.Char(required=True)
    known_addresses = fields.Text(compute="_known_addresses")
    reviewer_id = fields.Many2one("res.users")
    reviewed_at = fields.Datetime()

    def init(self):
        self.env.cr.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS cc_review_pending "
            "ON cc_address_review(box_id,first_key,second_key) WHERE reviewed_at IS NULL"
        )

    @api.model
    def _block(self, box, keys):
        # Normally one PN and one LID. If orphaned updates conflict too,
        # hold every affected address, not just the previously known one.
        first, *others = sorted(keys)
        # A single disputed identity has no proven counterpart to pair with it.
        for other in others or [first]:
            if not self.search_count(
                [
                    ("box_id", "=", box.id),
                    ("first_key", "=", first),
                    ("second_key", "=", other),
                    ("reviewed_at", "=", False),
                ]
            ):
                self.create({"box_id": box.id, "first_key": first, "second_key": other})
        box._notify_agents()

    @api.model
    def _blocked_keys(self, boxes):
        reviews = self.sudo().search([("box_id", "in", boxes.ids), ("reviewed_at", "=", False)])
        return {(r.box_id.id, key) for r in reviews for key in (r.first_key, r.second_key)}

    def _known_addresses(self):
        for review in self:
            aliases = self.env["cc.alias"].sudo()
            channels = aliases.search(
                [
                    ("box_id", "=", review.box_id.id),
                    ("key", "in", [review.first_key, review.second_key]),
                ]
            ).channel_id
            review.known_addresses = "\n".join(
                ", ".join(aliases.search([("channel_id", "=", ch.id)]).mapped("key"))
                for ch in channels
            )

    def action_keep_separate(self):
        """Reviewer confirms existing destinations. Never merge or dispatch."""
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center.group_manager")
            or self.box_id not in self.env["cc.inbox"]._authorized()
        ):
            raise AccessError(_("Only an authorized inbox manager may confirm destinations."))
        if not self.reviewed_at:
            self.sudo().write({"reviewer_id": self.env.uid, "reviewed_at": fields.Datetime.now()})
            self.box_id._notify_agents()
        return True
