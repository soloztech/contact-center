# License AGPL-3.0-or-later
from odoo import http
from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import ValidationError
from odoo.http import request
from psycopg2.errors import UniqueViolation
from werkzeug.wrappers import Response


class Webhook(http.Controller):
    @http.route(
        "/contact-center/waha/<string:route_id>",
        auth="public",
        type="http",
        methods=["POST"],
        csrf=False,
        save_session=False,
    )
    def incoming(self, route_id, **kw):
        req = request.httprequest
        if req.mimetype != "application/json":
            return Response(status=415)
        if not req.content_length or req.content_length > 1024 * 1024:
            return Response(status=413)
        routes = request.env["cc.waha.connection"].sudo()
        # Fetch the usual ORM prefetch group, including any installed extensions.
        conn = routes.search_fetch(
            [("route_id", "=", route_id), ("enabled", "=", True)],
            [name for name, field in routes._fields.items() if field.prefetch is True],
            limit=1,
        )
        if not conn:
            return Response(status=403)
        try:
            with request.env.cr.savepoint():
                try:
                    conn.with_context({})._ingest(req.get_data(), req.headers)
                except AddressConflict:
                    # The rejected association was never written. Keep the safety hold.
                    return Response(status=409)
        except PermissionError:
            return Response(status=403)
        except (
            KeyError,
            TypeError,
            ValueError,
            AttributeError,
            OverflowError,
            OSError,
            RecursionError,
        ):
            return Response(status=400)
        except ValidationError:
            return Response(status=409)
        except UniqueViolation:
            # Concurrent first sighting on another cursor. Roll back before requesting redelivery.
            return Response(status=503)
        return Response(status=204)
