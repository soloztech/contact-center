# License AGPL-3.0-or-later
"""Personal alerts in the existing conversation preference. No mail or outbound jobs."""
from uuid import uuid4

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .inbox import CHANNEL


def _identity(value):
    return type(value) is int and 0 < value <= 2147483647


def _signal(users):
    # Re-read as the recipient. Even the notice text stays off the bus.
    bus = users.env["bus.bus"].sudo()
    for partner in users.sudo().partner_id:
        bus._sendone(partner, "cc.followup", {})


class Preference(models.Model):
    _inherit = "cc.preference"

    # Keep just the current handoff. A fresh token protects a later assignment
    # in the same episode from a dismissal in a stale tab.
    assignment_alert = fields.Json(groups="base.group_system", index="btree_not_null")
    note_alert_id = fields.Many2one("mail.message", groups="base.group_system", ondelete="set null")
    remind_at = fields.Datetime(groups="base.group_system", index="btree_not_null")
    remind_episode_id = fields.Many2one("cc.episode", groups="base.group_system", ondelete="set null")

    def write(self, vals):
        notify = None
        if self.env.su and vals.get("assignment_alert") is False:
            notify = self.user_id
        elif self.env.su and vals.get("remind_at") is False:
            # An incoming question may simply unarchive an old conversation.
            notify = self.filtered("remind_at").user_id
        result = super().write(vals)
        if notify:
            _signal(notify)
        return result


class Channel(models.Model):
    _inherit = CHANNEL

    def _cc_join(self, uid, action="join"):
        preferred = self.cc_episode_id.preferred_id
        result = super()._cc_join(uid, action)
        if preferred:
            self._cancel_reminders(preferred.id)
        return result

    def _cancel_reminders(self, uid=False):
        # Leaving or closing also retires the invitation or transfer notice.
        domain = [("channel_id", "=", self.id), "|", "|", ("snoozed_until", "!=", False),
                  ("remind_at", "!=", False), ("assignment_alert", "!=", False)]
        if uid:
            domain.append(("user_id", "=", uid))
        self.env["cc.preference"].sudo().search(domain).write({
            "remind_at": False, "remind_episode_id": False, "assignment_alert": False, "snoozed_until": False,
        })


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _clear_team_alerts(self):
        allowed = self._eligible().ids if self.active else []
        old = self.env["cc.preference"].sudo().search([
            ("channel_id.cc_box_id", "=", self.id), ("user_id", "not in", allowed),
            "|", "|", "|", "|", ("snoozed_until", "!=", False), ("assignment_alert", "!=", False), ("note_alert_id", "!=", False),
            ("remind_at", "!=", False), ("draft_data", "!=", False),
        ])
        old.write({
            "assignment_alert": False, "note_alert_id": False, "remind_at": False,
            "remind_episode_id": False, "draft_data": False, "snoozed_until": False,
        })

    def _notify_assignment(self, ch, target, action):
        # The caller holds the channel lock and has already checked eligibility.
        prefs = self.env["cc.preference"].sudo()
        pref = prefs.search([("user_id", "=", target), ("channel_id", "=", ch.id)], limit=1)
        alert = {"kind": action, "episode": ch.cc_episode_id.id, "token": uuid4().hex}
        if pref:
            pref.write({"assignment_alert": alert, "snoozed_until": False})
        else:
            pref = prefs.create({"user_id": target, "channel_id": ch.id, "assignment_alert": alert})
        _signal(pref.user_id)

    @api.model
    def dismiss_assignment(self, channel_id, token):
        if not _identity(channel_id) or not isinstance(token, str) or len(token) != 32:
            raise ValidationError(_("Aviso inválido."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        pref = self._personal_pref(ch)
        if pref and pref.assignment_alert and pref.assignment_alert["token"] == token:
            pref.assignment_alert = False
        return True

    def _add_internal_note(self, ch, value, allowed):
        self.ensure_one()
        recipients = []
        text = value
        if isinstance(value, dict):
            text = value.get("text")
            recipients = value.get("users")
            if (set(value) != {"users", "text"} or not isinstance(recipients, list)
                    or len(recipients) > 8 or not all(map(_identity, recipients))
                    or len(set(recipients)) != len(recipients)):
                raise ValidationError(_("Selecione até oito colegas da caixa."))
            if self.env.uid in recipients or not set(recipients).issubset(allowed.ids):
                raise AccessError(_("Confira os colegas autorizados na caixa."))
        self._validate_text(text)
        users = allowed.browse(recipients)
        if users:
            text = " ".join("@" + u.name for u in users) + " " + text
            self._validate_text(text)
        note = ch.sudo()._cc_add(text, "note", self.env.user.partner_id.id)
        ch.sudo().cc_latest_id = note.id
        if not users:
            return
        for user in users:
            reader = self.with_user(user).sudo(False).with_context({}, allowed_company_ids=[self.company_id.id])
            reader._checked(ch.id)
            if not reader.env["mail.message"].search([("id", "=", note.id)], limit=1):
                raise AccessError(_("Um colega não pode ler esta nota."))
        prefs = self.env["cc.preference"].sudo()
        existing = prefs.search([("user_id", "in", users.ids), ("channel_id", "=", ch.id)])
        existing.write({"note_alert_id": note.id})
        missing = users - existing.user_id
        if missing:
            prefs.create([
                {"user_id": u.id, "channel_id": ch.id, "note_alert_id": note.id} for u in missing
            ])
        _signal(users)

    @api.model
    def my_followups(self):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        boxes = self._authorized()
        rows = self.env["cc.preference"].sudo().search([
            ("user_id", "=", self.env.uid), ("channel_id.cc_box_id", "in", boxes.ids),
            "|", "|", ("note_alert_id", "!=", False), ("remind_at", "!=", False),
            ("assignment_alert", "!=", False),
        ])
        if not rows:
            return []
        channels = self.env[CHANNEL].with_context(active_test=False).search([
            ("id", "in", rows.channel_id.ids), ("cc_box_id", "in", boxes.ids),
        ])
        visible = {c.id: c for c in channels}
        notes = rows.note_alert_id
        readable = set(self.env["mail.message"].search([
            ("id", "in", notes.ids), ("cc_direction", "=", "note"), ("cc_revoked", "=", False),
        ]).ids) if notes else set()
        now = fields.Datetime.now()
        result = []
        for row in rows:
            ch = visible.get(row.channel_id.id)
            if not ch:
                continue
            note = row.note_alert_id
            mention = note.id if note.id in readable and note.cc_channel_id == ch else False
            when = row.remind_at if ch.cc_episode_id and ch.cc_episode_id == row.remind_episode_id else False
            assignment = row.assignment_alert
            if assignment and assignment["episode"] != ch.cc_episode_id.id:
                assignment = False
            if mention or when or assignment:
                result.append(dict(
                    id=ch.id, box=ch.cc_box_id.id, name=ch.name, mention=mention, assignment=assignment,
                    episode=ch.cc_episode_id.id, when=fields.Datetime.to_string(when) if when else False,
                    delay=int((when - now).total_seconds()) if when else False,
                ))
        return result

    @api.model
    def set_reminder(self, channel_id, episode_id, latest_id, when, previous=False):
        if not all(map(_identity, (channel_id, episode_id))) or not (type(latest_id) is int and latest_id >= 0):
            raise ValidationError(_("Conversa inválida."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        ch._cc_lock(change=True)
        if ch.cc_episode_id.id != episode_id or self.env.uid not in ch._cc_active(ch.cc_box_id._eligible()).ids:
            raise AccessError(_("Entre no atendimento atual para criar um lembrete."))
        if when is not False:
            if latest_id != (ch.cc_latest_id.id or 0):
                raise UserError(_("A conversa mudou. Atualize antes de agendar."))
            try:
                date = fields.Datetime.to_datetime(when) if isinstance(when, str) and len(when) == 19 else None
            except ValueError:
                date = None
            if not date or date <= fields.Datetime.now():
                raise ValidationError(_("Escolha uma data e hora futuras."))
        prefs = self.env["cc.preference"].sudo()
        pref = prefs.search([("user_id", "=", self.env.uid), ("channel_id", "=", ch.id)], limit=1)
        old = fields.Datetime.to_string(pref.remind_at) if pref.remind_at else False
        if previous != old:
            raise UserError(_("Seu lembrete mudou. Confira antes de alterar."))
        if not when:
            if old:
                pref.write({"remind_at": False, "remind_episode_id": False})
        else:
            values = {"remind_at": date, "remind_episode_id": episode_id}
            if pref:
                pref.write(values)
            else:
                prefs.create(dict(values, user_id=self.env.uid, channel_id=ch.id))
            _signal(self.env.user)
        return True

    @api.model
    def acknowledge_mention(self, channel_id, note_id):
        if not all(map(_identity, (channel_id, note_id))):
            raise ValidationError(_("Nota inválida."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        if not self.env["mail.message"].search([
            ("id", "=", note_id), ("cc_channel_id", "=", ch.id),
            ("cc_direction", "=", "note"), ("cc_revoked", "=", False),
        ], limit=1):
            raise AccessError(_("Nota indisponível."))
        pref = self.env["cc.preference"].sudo().search([
            ("user_id", "=", self.env.uid), ("channel_id", "=", ch.id), ("note_alert_id", "=", note_id),
        ])
        if pref:
            pref.write({"note_alert_id": False})
            _signal(self.env.user)
        return True
