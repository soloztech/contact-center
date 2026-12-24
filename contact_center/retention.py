# License AGPL-3.0-or-later
"""Inbox policies. Preview and bounded cleanup share one eligibility rule."""
import logging
import time
from datetime import timedelta

from odoo import SUPERUSER_ID, _, api, fields, models, tools
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import human_size

from . import retention_log
from .inbox import CHANNEL

_logger = logging.getLogger(__name__)
DAYS = ("group_days", "direct_days", "group_media_days", "direct_media_days")
POLICY = tuple("retention_" + key for key in (*DAYS, "keep_label_id"))


def _cutoffs(days):
    now = fields.Datetime.now()
    if any(n < 0 or n > 36500 for n in days):
        raise ValidationError(_("Informe prazos de 0 a 36.500 dias."))
    return [now - timedelta(days=n) if n else None for n in days]


class Inbox(models.Model):
    _inherit = "cc.inbox"

    retention_enabled = fields.Boolean(string="Expiração automática", default=False, copy=False)
    retention_group_days = fields.Integer(string="Mensagens de grupos")
    retention_direct_days = fields.Integer(string="Mensagens diretas")
    retention_group_media_days = fields.Integer(string="Mídias de grupos")
    retention_direct_media_days = fields.Integer(string="Mídias diretas")
    retention_keep_label_id = fields.Many2one(
        "cc.label", string="Preservar conversas com marcador", check_company=True,
        ondelete="restrict", domain="[('company_id','=',company_id)]",
    )

    @api.constrains("retention_enabled", *POLICY)
    def _check_retention_policy(self):
        for box in self:
            deadlines = _cutoffs([box["retention_" + key] for key in DAYS])
            if box.retention_enabled:
                if not any(deadlines):
                    raise ValidationError(_("Defina pelo menos um prazo antes de ativar."))
                if not box.env.su:
                    box._check_retention_access()

    def write(self, vals):
        # Changes made by a manager require a fresh confirmation.
        if not self.env.su and any(key in vals for key in POLICY):
            vals = dict(vals, retention_enabled=False)
        return super().write(vals)

    def _check_retention_access(self):
        self.ensure_one()
        if (
            not self.env.user.has_group("contact_center.group_manager")
            or self not in self.with_context(active_test=True)._authorized()
        ):
            raise AccessError(
                _("A prévia exige acesso de configuração e participação na equipe da caixa ativa.")
            )

    def action_retention_preview(self):
        self._check_retention_access()
        return {
            "name": _("Simular retenção"),
            "type": "ir.actions.act_window",
            "res_model": "cc.retention.preview",
            "views": [(False, "form")],
            "target": "new",
            "context": dict(
                default_box_id=self.id, default_keep_label_id=self.retention_keep_label_id.id,
                **{"default_retention_" + key: self["retention_" + key] for key in DAYS},
            ),
        }

    def action_pause_retention(self):
        self.ensure_one()
        self.write({"retention_enabled": False})
        return True

    def _retention_exceptions(self):
        return []

    def _retention_pending_sql(self):
        return "m.cc_state IN ('pending','uncertain','failed','unknown') OR m.cc_media_state='pending'"

    def _retention_scope(self, group_before, direct_before, keep_label,
                         group_media_before=None, direct_media_before=None):
        self.ensure_one()
        channel = self.env[CHANNEL]
        label = channel._fields["cc_tag_ids"]
        for model in (channel, self.env["mail.message"], self.env["cc.episode"], self.env["ir.attachment"]):
            model.flush_model()
        # Only metadata and trusted connector clauses are interpolated. Bind every value.
        scope = f"""
            FROM {channel._table} c
            JOIN mail_message m ON m.cc_channel_id=c.id
            LEFT JOIN cc_episode e ON e.id=m.cc_episode_id AND e.channel_id=c.id
            CROSS JOIN LATERAL (
                SELECT CASE
                    WHEN m.cc_revoked OR m.cc_direction IS NULL OR m.cc_direction='note' THEN 'excluded'
                    WHEN EXISTS (SELECT 1 FROM {label.relation} t
                                 WHERE t.{label.column1}=c.id AND t.{label.column2}=%(label)s)
                        THEN 'protected'
                    WHEN {self._retention_pending_sql()} THEN 'pending'
                    WHEN m.date IS NULL OR m.date > %(now)s THEN 'undated'
                    WHEN c.cc_is_group AND m.date < %(groups)s THEN 'candidate'
                    WHEN NOT COALESCE(c.cc_is_group,FALSE) AND e.closed_at >= m.date
                         AND e.closed_at >= e.opened_at AND e.closed_at < %(direct)s THEN 'candidate'
                    WHEN m.cc_media_state='ready' AND m.date < CASE WHEN c.cc_is_group
                         THEN %(group_media)s::timestamp ELSE %(direct_media)s::timestamp END THEN 'media'
                    WHEN NOT COALESCE(c.cc_is_group,FALSE) AND (e.closed_at IS NULL OR e.closed_at < m.date
                         OR e.closed_at < e.opened_at OR e.closed_at > %(now)s) THEN 'undated'
                    ELSE 'recent'
                END AS reason
            ) policy
            WHERE c.cc_box_id=%(box)s
        """
        return scope, dict(box=self.id, label=keep_label.id or None, now=fields.Datetime.now(),
                           groups=group_before, direct=direct_before, group_media=group_media_before,
                           direct_media=direct_media_before, model=CHANNEL)

    def _retention_counts(self, group_before, direct_before, keep_label,
                          group_media_before=None, direct_media_before=None):
        self._check_retention_access()
        scope, params = self._retention_scope(
            group_before, direct_before, keep_label, group_media_before, direct_media_before,
        )
        link = self.env["mail.message"]._fields["attachment_ids"]
        self.env.cr.execute(
            f"""
            WITH scope AS (
                SELECT m.id, c.id AS channel_id, COALESCE(c.cc_is_group,FALSE) AS grp,
                       m.cc_snapshot_id, policy.reason {scope}
            ), files AS (
                SELECT s.grp, a.id, a.store_fname, a.file_size
                FROM scope s
                JOIN {link.relation} r ON r.{link.column1}=s.id
                JOIN ir_attachment a ON a.id=r.{link.column2}
                WHERE s.reason IN ('candidate','media') AND (
                    (a.res_model=%(model)s AND a.res_id=s.channel_id AND s.cc_snapshot_id IS NULL)
                    OR (a.res_model='cc.document.snapshot' AND a.res_id=s.cc_snapshot_id))
                    AND a.type='binary' AND NOT COALESCE(a.public,FALSE)
                    AND a.access_token IS NULL AND a.res_field IS NULL
                    AND NOT EXISTS (SELECT 1 FROM {link.relation} other
                                    WHERE other.{link.column2}=a.id AND other.{link.column1}<>s.id)
            ), blobs AS (
                SELECT store_fname, MIN(file_size) AS bytes, COUNT(*) AS refs
                FROM files WHERE store_fname IS NOT NULL GROUP BY store_fname
            ), exclusive_files AS (
                SELECT b.store_fname,b.bytes FROM blobs b
                JOIN ir_attachment all_refs ON all_refs.store_fname=b.store_fname
                GROUP BY b.store_fname,b.bytes,b.refs HAVING COUNT(*)=b.refs
            )
            SELECT grp, reason, COUNT(*), 0 FROM scope GROUP BY grp,reason
            UNION ALL SELECT grp,'files',COUNT(*),SUM(file_size) FROM files GROUP BY grp
            UNION ALL SELECT NULL,'exclusive',COUNT(*),SUM(bytes) FROM exclusive_files
        """, params)
        result = {True: {}, False: {}, None: {}}
        for group, reason, count, size in self.env.cr.fetchall():
            result[group][reason] = count
            if size:
                result[group]["bytes"] = int(size)
        return result

    def _run_retention_batch(self, limit=100, after=0):
        self.ensure_one()
        if not self.env.su:
            raise AccessError(_("A limpeza é exclusiva da rotina de manutenção."))
        if not 1 <= limit <= 100:
            raise ValidationError(_("Lote inválido."))
        self.flush_recordset()
        self.env.cr.execute(
            "SELECT id FROM cc_inbox WHERE id=%s AND active AND retention_enabled FOR UPDATE SKIP LOCKED",
            (self.id,),
        )
        if not self.env.cr.fetchone():
            return 0, []
        self.invalidate_recordset(list(POLICY))
        group, direct, gm, dm = _cutoffs([self["retention_" + key] for key in DAYS])
        scope, params = self._retention_scope(group, direct, self.retention_keep_label_id, gm, dm)
        params.update(after=after, limit=limit, cutoff=max(t for t in (group, direct, gm, dm) if t))
        self.env.cr.execute(f"""
            SELECT m.id, policy.reason {scope}
              AND m.id > %(after)s AND m.date < %(cutoff)s AND m.cc_revoked IS NOT TRUE
              AND policy.reason IN ('candidate','media')
            ORDER BY m.id LIMIT %(limit)s FOR UPDATE OF c,m SKIP LOCKED
        """, params)
        rows = self.env.cr.fetchall()
        entries = []
        for reason in ("candidate", "media"):
            targets = self.env["mail.message"].browse([mid for mid, why in rows if why == reason])
            if targets:
                media = reason == "media"
                expired = targets._cc_expire_content(media_only=media)
                entries.extend((m.id, retention_log.identity(m), media) for m in expired)
        if entries:
            self._notify_agents()
        return (rows[-1][0] if len(rows) == limit else 0), entries

    @api.model
    def _cron_retention(self):
        """Isolate failures and commit at most 100 messages per short transaction."""
        if not self.env.su:
            raise AccessError(_("Acesso administrativo necessário."))
        deadline = time.monotonic() + 300
        pending = {box.id: 0 for box in self.search([("retention_enabled", "=", True)])}
        while pending and time.monotonic() < deadline:
            for bid, cursor in list(pending.items()):
                if time.monotonic() >= deadline:
                    break
                del pending[bid]
                try:
                    with self.env.registry.cursor() as cr:
                        box = api.Environment(cr, SUPERUSER_ID, {})["cc.inbox"].browse(bid)
                        after, entries = box._run_retention_batch(after=cursor)
                        if entries:
                            # Fail the DB transaction on any storage error. A crash between
                            # preparation and publication leaves an explicit restore blocker.
                            pending_file = retention_log.prepare(retention_log.directory(box.env), entries)
                    if entries:
                        retention_log.publish(pending_file)
                    if after:
                        pending[bid] = after
                except Exception:
                    _logger.exception("Contact Center retention deferred for inbox %s", bid)

    @api.model
    def _reapply_retention(self, source_db=None):
        """Offline restore only. Reapply committed decisions, never a new age cutoff."""
        if not self.env.su or self.env.uid != SUPERUSER_ID:
            raise AccessError(_("Acesso administrativo necessário."))
        if tools.config["http_enable"] or tools.config["max_cron_threads"]:
            raise ValidationError(_("Restaure em isolamento, sem HTTP ou agendamentos."))
        Message = self.env["mail.message"]
        applied = missing = 0
        with self.env.cr.savepoint():
            for batch in retention_log.batches(retention_log.directory(self.env, source_db)):
                keys = {mid: (key, media) for mid, key, media in batch}
                if len(keys) != len(batch) or any(
                    type(mid) is not int or mid <= 0 or type(media) is not bool
                    for mid, key, media in batch
                ):
                    raise ValidationError(_("Lote de retenção inválido."))
                messages = Message.browse(list(keys)).exists()
                missing += len(batch) - len(messages)
                ids = {True: [], False: []}
                for msg in messages:
                    key, media = keys[msg.id]
                    if msg.cc_direction not in ("in", "out") or retention_log.identity(msg) != key:
                        raise ValidationError(_("Identidade divergente ao restaurar mensagem."))
                    if not msg.cc_expired and not (media and msg.cc_media_expired):
                        ids[media].append(msg.id)
                targets = ids[True] + ids[False]
                if not targets:
                    continue
                self.env.cr.execute(
                    f"SELECT 1 FROM mail_message m WHERE m.id IN %s AND ({self._retention_pending_sql()}) LIMIT 1",
                    (tuple(targets),),
                )
                if self.env.cr.fetchone():
                    raise ValidationError(_("Resolva as operações pendentes antes da restauração."))
                for media, group in ids.items():
                    if group and len(Message.browse(group)._cc_expire_content(media_only=media)) != len(group):
                        raise ValidationError(_("Anexo inconsistente na restauração."))
                applied += len(targets)
        return {"applied": applied, "missing": missing}


class Message(models.Model):
    _inherit = "mail.message"

    cc_expired = fields.Boolean(copy=False)
    cc_media_expired = fields.Boolean(copy=False)

    def _cc_expire_content(self, media_only=False):
        """Keep routing, chronology and deduplication keys. Never touch a business original."""
        if not self.env.su:
            raise AccessError(_("Acesso administrativo necessário."))
        # Defer malformed links. Only a validated private copy may be detached.
        attachments = self.filtered("attachment_ids")
        if attachments:
            self.env.cr.execute(
                "SELECT id FROM ir_attachment WHERE id IN %s ORDER BY id FOR UPDATE NOWAIT",
                (tuple(attachments.attachment_ids.ids),),
            )
        snapshots = attachments._cc_snapshot_files()
        safe = attachments.filtered(
            lambda m: (snapshots.get(m.id) if m.cc_snapshot_id else m._cc_file())
            and not m.attachment_ids.res_field
        )
        if attachments != safe:
            _logger.warning("Contact Center retained %d messages with inconsistent files",
                            len(attachments - safe))
        targets = self - (attachments - safe)
        if not targets:
            return targets
        files = safe.attachment_ids
        versions = targets.cc_snapshot_id
        values = dict(attachment_ids=[(5, 0, 0)], cc_snapshot_id=False)
        if media_only:
            values.update(cc_media_state="expired", cc_media_expired=True)
        else:
            values.update(body="", cc_origin=False, cc_revoked=True, cc_expired=True, cc_quote_id=False,
                          cc_quote_ref=False, cc_edited_at=False, cc_media_kind=False, cc_media_state=False)
            prefs = self.env["cc.preference"].search([("favorite_message_ids", "in", targets.ids)])
            if prefs:
                prefs.write({"favorite_message_ids": [(3, mid) for mid in targets.ids]})
        targets.write(values)
        if files:
            linked = self.search([("attachment_ids", "in", files.ids)]).attachment_ids
            (files - linked).unlink()
        if versions:
            referenced = self.search([("cc_snapshot_id", "in", versions.ids)]).cc_snapshot_id
            (versions - referenced).unlink()
        return targets


class RetentionPreview(models.TransientModel):
    _name = "cc.retention.preview"
    _description = "Contact Center retention simulation"

    box_id = fields.Many2one("cc.inbox", required=True, readonly=True)
    company_id = fields.Many2one(related="box_id.company_id")
    retention_group_days = fields.Integer()
    retention_direct_days = fields.Integer()
    retention_group_media_days = fields.Integer()
    retention_direct_media_days = fields.Integer()
    keep_label_id = fields.Many2one("cc.label", domain="[('company_id','=',company_id)]")
    summary = fields.Html(compute="_compute_summary", compute_sudo=False)

    @api.depends_context("uid", "company")
    @api.depends("box_id", *POLICY[:-1], "keep_label_id")
    def _compute_summary(self):
        for wizard in self:
            wizard.summary = False
            if not wizard.box_id:
                continue
            if wizard.keep_label_id and wizard.keep_label_id.company_id != self.env.company:
                raise AccessError(_("Escolha um marcador da empresa atual."))
            group, direct, gm, dm = _cutoffs([wizard[key] for key in POLICY[:-1]])
            counts = wizard.box_id._retention_counts(group, direct, wizard.keep_label_id, gm, dm)
            wizard.summary = self.env["ir.qweb"]._render(
                "contact_center.retention_report",
                {
                    "direct": counts[False], "groups": counts[True], "disk": counts[None],
                    "size": human_size, "exceptions": wizard.box_id._retention_exceptions(),
                },
            )

    def action_enable(self):
        self.ensure_one()
        box = self.box_id
        box._check_retention_access()
        if (self.keep_label_id != box.retention_keep_label_id
                or any(self[key] != box[key] for key in POLICY[:-1])):
            raise ValidationError(_("Salve os prazos e o marcador na caixa e simule novamente."))
        box.write({"retention_enabled": True})
        return {"type": "ir.actions.act_window_close"}
