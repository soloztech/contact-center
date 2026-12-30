# License AGPL-3.0-or-later
from psycopg2.errors import UniqueViolation
from werkzeug.wrappers import Response

from odoo import http
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import ValidationError
from odoo.http import request


class Webhook(http.Controller):
    @http.route("/contact-center/<string:provider>/<string:route_id>", auth="public",
                type="http", methods=["POST"], csrf=False, save_session=False)
    def incoming(self, route_id, provider, **kw):
        # Only registered WhatsApp adapters can bind this route. Never take a model from the URL.
        model = request.env["cc.connection"]._provider_models().get(provider)
        if not model or not getattr(request.env[model], "_cc_whatsapp", False):
            return Response(status=404)
        routes = request.env[model].with_context({}).sudo()
        req = request.httprequest
        if req.query_string:
            return Response(status=400)
        if req.mimetype != "application/json":
            return Response(status=415)
        if not req.content_length or req.content_length > routes._webhook_limit:
            return Response(status=413)
        domain = [("route_id", "=", route_id), ("enabled", "=", True)]
        conn = routes.search_fetch(domain, [name for name, field in routes._fields.items()
                                            if field.prefetch is True], limit=1)
        if not conn or not conn._accept_source(req.remote_addr):
            return Response(status=403)
        try:
            with request.env.cr.savepoint():
                try:
                    conn._ingest(req.get_data(), req.headers)
                except AddressConflict:
                    # Keep the address review, without associating conflicting identities.
                    return Response(status=409)
        except PermissionError:
            return Response(status=403)
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError, OSError, RecursionError):
            return Response(status=400)
        except ValidationError:
            return Response(status=409)
        except UniqueViolation:
            return Response(status=503)
        return Response(status=204)
