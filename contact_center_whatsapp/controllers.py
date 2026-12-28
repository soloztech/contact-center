# License AGPL-3.0-or-later
from psycopg2.errors import UniqueViolation
from werkzeug.wrappers import Response

from odoo.addons.contact_center.inbox import AddressConflict
from odoo.exceptions import ValidationError
from odoo.http import request


def webhook(model, route_id):
    req = request.httprequest
    if req.query_string:
        return Response(status=400)
    if req.mimetype != "application/json":
        return Response(status=415)
    if not req.content_length or req.content_length > 8 * 1024 * 1024:
        return Response(status=413)
    conn = request.env[model].with_context({}).sudo().search([
        ("route_id", "=", route_id), ("enabled", "=", True),
    ], limit=1)
    if not conn or not req.remote_addr or conn._setting("SOURCE") != req.remote_addr:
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
