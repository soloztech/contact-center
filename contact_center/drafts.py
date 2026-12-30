# License AGPL-3.0-or-later
"""One private text draft per operator and conversation, scoped to an open episode."""
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError


class Preference(models.Model):
    _inherit = "cc.preference"

    # Do not prefetch the text with read/archive flags, or expose it in ordinary RPC reads.
    draft_data = fields.Json(prefetch=False, groups="base.group_system")


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _draft_preference(self, ch, episode_id):
        if (type(episode_id) is not int or not episode_id or ch.cc_episode_id.id != episode_id
                or not self._can_manage_contact(ch)):
            raise AccessError(_("Você não participa mais deste atendimento."))
        return self._personal_pref(ch)

    @api.model
    def get_draft(self, channel_id, episode_id):
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        pref = self._draft_preference(ch, episode_id)
        data = pref.draft_data or {}
        return data if data.get("episode") == episode_id else {"revision": 0}

    def _draft_for_update(self, ch, episode_id, revision):
        pref = self._draft_preference(ch, episode_id)
        data = pref.draft_data or {}
        current = data["revision"] if data.get("episode") == episode_id else 0
        if type(revision) is not int or revision != current:
            raise UserError(_("O rascunho mudou em outra aba. Confira a versão salva."))
        return pref

    @api.model
    def save_draft(self, channel_id, episode_id, revision, body, note, mode, route_revision=False):
        if (not isinstance(body, str) or len(body) > 8000 or "\x00" in body
                or (route_revision is not False and (not isinstance(route_revision, str) or len(route_revision) > 64))
                or type(note) is not bool or mode not in ("live", "observe", "simulation")):
            raise ValidationError(_("Rascunho inválido."))
        self = self.sudo(False).with_context({}, allowed_company_ids=[self.env.company.id])
        ch = self._checked(channel_id)
        ch._cc_lock()
        pref = self._draft_for_update(ch, episode_id, revision)
        data = {"episode": episode_id, "revision": revision + 1}
        if body.strip():
            data.update(body=body, note=note, mode=mode)
            if mode == "live":
                data["route_revision"] = route_revision
        if not pref:
            # Serialize concurrent first writes to the same personal preference.
            ch._cc_lock(change=True)
        changed = bool((pref.draft_data or {}).get("body")) != ("body" in data)
        self._write_draft(ch, pref, data)
        if changed:
            ch.cc_box_id._notify_agents(self.env.user, list_only=True)
        return data["revision"]

    def _write_draft(self, ch, pref, data):
        if pref:
            pref.write({"draft_data": data})
        else:
            pref.create({"user_id": self.env.uid, "channel_id": ch.id, "draft_data": data})

    def _discard_drafts(self, ch, uid=None):
        domain = [("channel_id", "=", ch.id), ("draft_data", "!=", False)]
        if uid:
            domain.append(("user_id", "=", uid))
        self.env["cc.preference"].sudo().search(domain).write({"draft_data": False})
