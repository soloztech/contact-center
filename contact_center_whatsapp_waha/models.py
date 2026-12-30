# License AGPL-3.0-or-later
"""Declare the optional schema in its owning addon so uninstall only removes its own records."""

from odoo import fields, models
from odoo.addons.contact_center_whatsapp.delivery import CHANNEL
from odoo.addons.contact_center_whatsapp.recovery import default_start
from odoo.addons.contact_center_whatsapp.waha import (
    actions, communication, connection, delivery, events, group_tools, groups,
    interactive, media, participants, processing, reactions, receipts, recovery,
)


class Route(models.Model):
    _inherit = "cc.connection"
    waha_ids = fields.One2many("cc.waha.connection", "connection_id")


class Connection(
    processing.Connection,
    interactive.Connection,
    communication.Connection,
    group_tools.Connection,
    receipts.Connection,
    reactions.Connection,
    media.Connection,
    groups.Connection,
    recovery.Connection,
    delivery.Connection,
    events.Event,
    connection.Connection,
    models.Model,
):
    _name = "cc.waha.connection"
    _description = "WAHA text connection"
    _rec_name = "session"
    _inherit = "cc.whatsapp.base"
    _provider = "waha"
    _cc_provider_label = "WAHA"
    _cc_config_group = "contact_center.group_manager"
    _cc_group_manager_role = "contact_center.group_manager"
    _mention_field = "cc_group_mentions"
    server_id = fields.Many2one(default=connection.Connection._default_server)
    technical_author_id = fields.Many2one(
        "res.users",
        string="Autor técnico",
        check_company=True,
        copy=False,
        help="Atendente atribuído a novas saídas de outro dispositivo. Deixe vazio em números compartilhados sem autor definido.",
    )
    technical_author_since = fields.Datetime(
        compute="_compute_technical_author_since",
        store=True,
        copy=False,
    )
    eligible_author_ids = fields.Many2many("res.users", compute="_compute_eligible_authors")
    secret_ref = fields.Char(compute="_paths")
    api_ref = fields.Char(compute="_paths")
    origin_ref = fields.Char(compute="_paths")
    _sql_constraints = [
        ("unique_session", "unique(server_id,session)", "Session already registered."),
        ("unique_route", "unique(route_id)", "Duplicate webhook route."),
        ("single_connection", "unique(connection_id)", "Connection already assigned."),
        ("unique_box", "unique(box_id)", "Only one WAHA connection per inbox in this version."),
    ]


class EarlyUpdate(models.Model):
    _name = "cc.waha.delta"
    _description = "Unmatched WAHA update"
    _rec_name = "ref"
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    peer = fields.Char(required=True, index=True)
    alternate = fields.Char(index="btree_not_null")
    direction = fields.Char(required=True)
    ref = fields.Char(required=True)
    state = fields.Char()
    revoked = fields.Boolean()
    edited_at = fields.Datetime()
    replacement = fields.Text()
    _sql_constraints = [
        ("delta_key", "unique(connection_id,ref,direction,peer)", "Duplicate update.")
    ]


class Message(
    interactive.Message,
    group_tools.Message,
    media.Message,
    delivery.Message,
    events.Receipt,
    models.Model,
):
    _inherit = "mail.message"
    cc_quote_author = fields.Char(copy=False, groups="base.group_system")
    cc_review_box_id = fields.Many2one(
        related="cc_channel_id.cc_box_id", string="Caixa", compute_sudo=False, groups="base.group_system"
    )
    cc_review_minutes = fields.Integer(
        string="Idade (min)", compute="_compute_cc_review", groups="base.group_system",
        help="Minutos desde o registro local, calculados ao abrir ou atualizar a lista.",
    )
    cc_review_hint = fields.Char(
        string="Próximo passo", compute="_compute_cc_review", groups="base.group_system"
    )
    cc_retry_capture = fields.Boolean(compute="_compute_cc_review", groups="base.group_system")
    cc_group_mentions = fields.Json(groups="base.group_system", copy=False, prefetch=False)
    cc_interactive = fields.Json(copy=False, groups="base.group_system", prefetch=False)


class Inbox(
    processing.Inbox,
    interactive.Inbox,
    communication.Inbox,
    group_tools.Inbox,
    participants.Inbox,
    actions.Inbox,
    delivery.Inbox,
    events.Inbox,
    models.Model,
):
    _inherit = "cc.inbox"
    _wa_pending_view = "contact_center_whatsapp_waha.view_tech_pending"
    _wa_pending_search = "contact_center_whatsapp_waha.search_tech_pending"
    waha_connection_ids = fields.One2many(
        "cc.waha.connection", "box_id", groups="contact_center.group_manager"
    )


class Recovery(recovery.Recovery, models.TransientModel):
    _name = "cc.waha.recovery"
    _description = "WAHA direct recovery"
    connection_id = fields.Many2one("cc.waha.connection", required=True, readonly=True)
    start = fields.Datetime(required=True, default=default_start)
    stop = fields.Datetime(required=True, default=fields.Datetime.now)
    summary = fields.Text(readonly=True)
    fingerprint = fields.Char(readonly=True)


class Access(groups.Access, models.Model):
    _inherit = "cc.group"


class Group(participants.Group, groups.Group, models.Model):
    _name = "cc.waha.group"
    _description = "WhatsApp group identity"
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    jid = fields.Char(required=True)
    policy_id = fields.Many2one("cc.group", required=True, ondelete="restrict")
    name = fields.Char(related="policy_id.name", readonly=False)
    mode = fields.Selection(related="policy_id.mode", readonly=False)
    since = fields.Datetime(related="policy_id.since", readonly=False)
    _sql_constraints = [
        ("scope", "unique(connection_id,jid)", "Group already configured."),
        ("policy", "unique(policy_id)", "Group already linked."),
    ]
    participant_cache = fields.Json(copy=False, prefetch=False, groups="base.group_no_one")


class Speaker(models.Model):
    _name = "cc.waha.speaker"
    _description = "Observed WhatsApp group author"
    _rec_name = "guest_id"
    group_id = fields.Many2one("cc.waha.group", required=True, ondelete="cascade")
    guest_id = fields.Many2one("mail.guest", required=True, ondelete="restrict", index=True)
    pn = fields.Char()
    lid = fields.Char()
    _sql_constraints = [
        ("address", "CHECK (pn IS NOT NULL OR lid IS NOT NULL)", "Missing participant."),
        ("phone", "unique(group_id,pn)", "Phone already linked."),
        ("lid", "unique(group_id,lid)", "LID already linked."),
    ]


class Reaction(reactions.Reaction, models.Model):
    _name = "cc.waha.reaction"
    _description = "WhatsApp reaction state"
    _rec_name = "ref"
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    peer = fields.Char(required=True, index=True)
    alternate = fields.Char(index="btree_not_null")
    ref = fields.Char(required=True, index=True)
    target = fields.Char(required=True)  # in/out or group-scoped speaker address
    actor = fields.Char(required=True)  # in/out or stable group speaker ID
    speaker_id = fields.Many2one("cc.waha.speaker", ondelete="cascade")
    operation = fields.Char(required=True)
    stamp_ms = fields.Float(required=True)
    emoji = fields.Char()
    _sql_constraints = [
        ("scope", "unique(connection_id,peer,ref,target,actor)", "Repeated reaction.")
    ]


class Action(interactive.Action, actions.Action, models.Model):
    _name = "cc.waha.action"
    _description = "WhatsApp message action"
    _rec_name = "kind"
    message_id = fields.Many2one("mail.message", required=True, index=True, ondelete="cascade")
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    episode_id = fields.Many2one("cc.episode", required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    destination = fields.Char(required=True)
    request_key = fields.Char(required=True)
    kind = fields.Char(required=True)
    digest = fields.Char(required=True)
    original = fields.Char(required=True)
    state = fields.Selection(
        [(s, s) for s in ("pending", "unknown", "accepted", "confirmed", "failed")],
        required=True,
        default="pending",
    )
    reserved_at = fields.Datetime()
    _sql_constraints = [("request", "unique(user_id,request_key)", "Duplicate action.")]


class Receipt(receipts.Receipt, models.Model):
    _name = "cc.waha.group.receipt"
    _description = "Individual WhatsApp group receipt"
    _rec_name = "ref"
    group_id = fields.Many2one("cc.waha.group", required=True, ondelete="cascade")
    ref = fields.Char(required=True)
    pn = fields.Char()
    lid = fields.Char()
    level = fields.Integer(required=True)
    _sql_constraints = [
        ("scope_pn", "unique(group_id,ref,pn)", "Repeated phone receipt."),
        ("scope_lid", "unique(group_id,ref,lid)", "Repeated LID receipt."),
        ("actor", "CHECK (pn IS NOT NULL OR lid IS NOT NULL)", "Missing participant."),
    ]


class Avatar(group_tools.Avatar, models.Model):
    _name = "cc.waha.avatar"
    _description = "Private WAHA conversation thumbnail"
    channel_id = fields.Many2one(CHANNEL, required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    image = fields.Binary(attachment=False, required=True)
    _sql_constraints = [("channel_unique", "unique(channel_id)", "One thumbnail per conversation.")]


class GroupChange(group_tools.GroupChange, models.Model):
    _name = "cc.waha.group.change"
    _description = "WhatsApp group action"
    _rec_name = "action"
    connection_id = fields.Many2one("cc.waha.connection", index=True, required=True, ondelete="cascade")
    user_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    action = fields.Char(required=True)
    generation = fields.Char(required=True)
    target = fields.Char()
    digest = fields.Char(required=True)
    key = fields.Char(required=True)
    state = fields.Selection([(v, v) for v in ("pending", "unknown", "accepted", "failed")],
                             required=True, default="pending")
    _sql_constraints = [("request", "unique(user_id,key)", "Duplicate group action.")]


class Work(processing.Work, models.Model):
    _name = "cc.waha.work"
    _description = "Private WAHA operation inputs"
    _rec_name = "operation"
    connection_id = fields.Many2one("cc.waha.connection", required=True, ondelete="cascade")
    generation = fields.Char(required=True)
    operation = fields.Char(required=True)
    target_id = fields.Integer(index=True)
    card_ref = fields.Char(index="btree_not_null")
    actor_id = fields.Many2one("res.users", required=True, ondelete="cascade")
    params = fields.Json(prefetch=False)
