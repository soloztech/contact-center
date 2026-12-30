# License AGPL-3.0-or-later
"""Observe the shared webhook once, without changing its response or transaction."""
import logging
from contextvars import ContextVar
from hashlib import sha256
from time import perf_counter

from odoo import _, api, fields, models
from odoo.addons.contact_center.inbox import CHANNEL
from odoo.exceptions import AccessError
from odoo.tools.misc import hmac

_logger = logging.getLogger(__name__)
_TRACE = ContextVar("cc_webhook_trace", default=None)


def _snapshot(trace, status, elapsed):
    level = trace["level"]
    conn = trace["connection"]
    values = dict(
        provider=conn._cc_provider_label,
        box_id=conn.box_id.id,
        session=conn.session,
        http_status=status,
        elapsed_ms=elapsed,
        size=len(trace["raw"]),
        event="webhook",
        result="ignored",
        detail="Metadados",
    )
    if status >= 400:
        values.update(result="error", reason=trace.get("error", "HTTP %s" % status))
        if status == 400 and trace.get("error"):
            # The HTTP token can be static. Bind the retry reference to this
            # connection and the exact body without storing any credentials.
            digest = sha256(trace["raw"]).hexdigest()
            tag = hmac(conn.env, "cc.debug.retry", (conn._provider, conn.id, digest))
            values["event_ref"] = "retry-" + tag[:32]
        values["detail"] = "Somente metadados · rejeitado"
    try:
        describe = getattr(conn, "_webhook_snapshot", None)
        if describe:
            if describe(trace, status, values) is False:
                return
        elif status == 204:
            # No protocol formatter: never inspect an arbitrary provider's payload.
            values["result"] = "accepted"
    except (KeyError, ValueError, TypeError, AttributeError, RecursionError, OverflowError):
        values["detail"] = "Somente metadados · conteúdo restrito ou formato inválido"
    conn.env["cc.debug.event"]._schedule(values, level)


LEVELS = [("off", "Desativado"), ("errors", "Erros"), ("basic", "Básico"), ("full", "Completo")]


class Connection(models.Model):
    _inherit = "cc.connection"

    debug_level = fields.Selection(
        LEVELS, default="off", copy=False, required=True, readonly=True,
        string="Diagnóstico", groups="contact_center_debug.group_debug",
    )

    def _writable_fields(self):
        allowed = super()._writable_fields()
        return allowed | {"debug_level"} if self.env.su else allowed


class Adapter(models.AbstractModel):
    _inherit = "cc.adapter"

    # Optional providers can be loaded after this module. Keep the only stored
    # field on the stable connection, never on an optional provider's table.
    debug_level = fields.Selection(
        LEVELS, compute="_compute_debug_level", inverse="_set_debug_level",
        string="Diagnóstico", groups="contact_center_debug.group_debug",
    )

    @api.depends("connection_id.debug_level")
    def _compute_debug_level(self):
        for adapter in self:
            adapter.debug_level = adapter.sudo().connection_id.debug_level or "off"

    def _set_debug_level(self):
        if not self.env.su and (
            not self.env.user.has_group("base.group_system")
            or not self.env.user.has_group("contact_center_debug.group_debug")
            or self.mapped("box_id") - self.env["cc.inbox"].with_context(active_test=True)._authorized()
        ):
            raise AccessError(_("Administração e acesso à caixa são necessários."))

        for adapter in self:
            adapter.sudo().connection_id.debug_level = adapter.debug_level or "off"

    def _check_changes(self, vals):
        if "debug_level" in vals:
            vals = vals.copy()
            del vals["debug_level"]
        return super()._check_changes(vals)

    def _handle_webhook(self, req):
        if not self.env.su:
            return super()._handle_webhook(req)
        try:
            level = self.debug_level
        except Exception:
            _logger.warning("Contact Center: diagnostic level unavailable")
            return super()._handle_webhook(req)
        if level == "off":
            return super()._handle_webhook(req)
        trace = {}
        token = _TRACE.set(trace)
        start = perf_counter()
        status = 500
        try:
            status = super()._handle_webhook(req)
            return status
        finally:
            _TRACE.reset(token)
            if trace.get("level") and status != 403:
                try:
                    elapsed = (perf_counter() - start) * 1000
                    with self.env.cr.savepoint(flush=False):
                        _snapshot(trace, status, elapsed)
                except Exception:
                    _logger.warning("Contact Center: diagnostic capture unavailable")

    def _ingest(self, raw, headers, *, trace=None):
        current = _TRACE.get()
        if current is None or not self.env.su or self.debug_level == "off":
            return super()._ingest(raw, headers, trace=trace)
        current.update(level=self.debug_level, connection=self, raw=raw)
        try:
            result = super()._ingest(raw, headers, trace=current)
        except Exception as error:
            if not isinstance(error, PermissionError):
                current["error"] = type(error).__name__
                # Only a connector's allowlist can authorize a validation reason.
                if type(error) is ValueError and len(error.args) == 1 and isinstance(error.args[0], str):
                    current["cause"] = error.args[0]
            raise
        if result:
            current["message"] = result
        return result


class Channel(models.Model):
    _inherit = CHANNEL

    def _cc_add(self, *args, **kwargs):
        message = super()._cc_add(*args, **kwargs)
        trace = _TRACE.get()
        if trace and trace.get("level"):
            trace["created"] = True
        return message
