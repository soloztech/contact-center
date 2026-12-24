# License AGPL-3.0-or-later
"""Optional development traces. No FK to uncommitted messages, no ir.attachment."""

import base64
import gzip
import json
import logging
from datetime import timedelta
from functools import partial

from odoo import SUPERUSER_ID, api, fields, models

_logger = logging.getLogger(__name__)
MAX_TABLE_BYTES = 10 * 1024**3


def _store(registry, values, level, rollback=False):
    """A failed monitor must never roll back the inbox, or trigger a webhook retry."""
    try:
        if rollback:
            values = dict(
                values,
                result="rollback",
                message_ref=False,
                channel_ref=False,
                http_status=False,
                state=False,
                reason="Transação revertida",
            )
        if level == "errors" and values["result"] not in ("error", "rollback"):
            return
        with registry.cursor() as cr:
            # One round trip. Both settings stay local to this diagnostic transaction.
            cr.execute("""
                SELECT set_config('lock_timeout', '300ms', true),
                       set_config('statement_timeout', '2s', true)
            """)
            if values.get("archive"):
                cr.execute("SELECT pg_total_relation_size('cc_debug_event')")
                if cr.fetchone()[0] >= MAX_TABLE_BYTES:
                    values = dict(
                        values, archive=False, detail="Limite de 10 GiB · somente metadados"
                    )
            api.Environment(cr, SUPERUSER_ID, {})["cc.debug.event"].create(values)
    except Exception:
        _logger.warning("Contact Center: debug event unavailable")


class DebugEvent(models.Model):
    _name = "cc.debug.event"
    _description = "Webhook do Contact Center"
    _order = "create_date desc, id desc"
    _rec_name = "event"

    box_id = fields.Many2one(
        "cc.inbox", string="Caixa", required=True, index=True, ondelete="cascade"
    )
    provider = fields.Char(string="Provedor", required=True)
    session = fields.Char(string="Sessão", required=True)
    event = fields.Char(string="Evento", required=True, index=True)
    result = fields.Selection(
        [
            ("created", "Mensagem criada"),
            ("matched", "Eco conciliado"),
            ("duplicate", "Repetida"),
            ("update", "Atualização"),
            ("held", "Sem mensagem correspondente"),
            ("ignored", "Ignorado"),
            ("error", "Erro"),
            ("rollback", "Revertido"),
        ],
        string="Resultado",
        required=True,
        index=True,
    )
    http_status = fields.Integer(string="HTTP")
    elapsed_ms = fields.Float(string="Tempo (ms)", digits=(12, 2))
    size = fields.Integer(string="Entrada (bytes)")
    reason = fields.Char(string="Motivo")
    detail = fields.Char(string="Captura")
    event_ref = fields.Char(string="ID do evento")
    external_ref = fields.Char(string="ID da mensagem no provedor", index=True)
    direction = fields.Selection([("in", "Entrada"), ("out", "Saída")], string="Direção")
    chat = fields.Char(string="Endereço da conversa")
    sender = fields.Char(string="Remetente")
    alternate = fields.Char(string="Endereço alternativo")
    push_name = fields.Char(string="Nome recebido (PushName)")
    channel_name = fields.Char(string="Nome do canal na recepção")
    channel_ref = fields.Integer(string="ID do canal no Odoo")
    message_ref = fields.Integer(string="ID da mensagem no Odoo")
    state = fields.Char(string="Estado após o evento")
    media = fields.Boolean(string="Mídia")
    archive = fields.Binary(string="JSON higienizado (.gz)", attachment=False, copy=False)
    filename = fields.Char(compute="_preview")
    payload = fields.Text(string="Webhook recebido", compute="_preview")
    normalized = fields.Text(string="Dados normalizados", compute="_preview")

    @api.depends("archive")
    def _preview(self):
        for row in self.with_context(bin_size=False, bin_size_archive=False):
            row.filename = "webhook-%s.json.gz" % row.id
            row.payload = row.normalized = False
            if row.archive:
                data = json.loads(gzip.decompress(base64.b64decode(row.archive)))
                for key in ("payload", "normalized"):
                    if data.get(key):
                        text = json.dumps(data[key], indent=2, ensure_ascii=False)
                        row[key] = text[:32000] + (
                            "\n… Veja o arquivo completo." if len(text) > 32000 else ""
                        )

    @api.model
    def _schedule(self, values, level):
        # Close over primitives only; the HTTP transaction may be gone by then.
        callback = partial(_store, self.env.registry, values, level)
        if level != "errors" or values["result"] == "error":
            self.env.cr.postcommit.add(callback)
        self.env.cr.postrollback.add(partial(callback, rollback=True))

    @api.model
    def _purge(self):
        """Delete expired diagnostics and temporary inputs. Never touch message history."""
        if not self.env.su:
            raise PermissionError()
        # Some DEVs run only this maintenance method, without Odoo cron.
        self.env["cc.waha.work"]._expire_inputs()
        self.flush_model()
        cutoff = fields.Datetime.now() - timedelta(days=30)
        self.env.cr.execute("DELETE FROM cc_debug_event WHERE create_date < %s", [cutoff])
        removed = self.env.cr.rowcount
        self.invalidate_model()
        return removed

    def init(self):
        self.env.cr.execute(
            "CREATE INDEX IF NOT EXISTS cc_debug_event_received ON cc_debug_event(create_date,id)"
        )
