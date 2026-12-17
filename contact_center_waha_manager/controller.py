# License AGPL-3.0-or-later
from odoo import api, http
from odoo.exceptions import AccessError, UserError
from odoo.http import request
from werkzeug.wrappers import Response


class Pairing(http.Controller):
    @http.route(
        "/contact-center/pair/<int:connection_id>/qr",
        type="http",
        auth="user",
        methods=["GET"],
        save_session=False,
    )
    def qr(self, connection_id, **kw):
        headers = {
            "Cache-Control": "private, no-store, max-age=0",
            "X-Content-Type-Options": "nosniff",
            "Cross-Origin-Resource-Policy": "same-origin",
        }
        if request.httprequest.headers.get("X-Requested-With") != "XMLHttpRequest":
            return Response(status=403, headers=headers)
        try:
            route = request.env["cc.inbox"]._pair_route(connection_id)
            data = route._pair_qr()
            # The operator can lose delegation while the provider responds.
            with request.env.registry.cursor() as cr:
                fresh = api.Environment(cr, request.env.uid, dict(request.env.context))
                current = fresh["cc.inbox"]._pair_route(connection_id)
                if current.generation != route.generation:
                    raise AccessError("Authorization changed")
        except AccessError:
            return Response(status=403, headers=headers)
        except UserError:
            return Response(status=409, headers=headers)
        return Response(data, content_type="image/png", headers=headers)
