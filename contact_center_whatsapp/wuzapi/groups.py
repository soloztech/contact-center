# License AGPL-3.0-or-later
from urllib.parse import quote

from odoo.addons.contact_center_whatsapp.groups import member
from odoo.addons.contact_center_whatsapp.wire import Invalid


def _data(response):
    if response.get("success") is not True:
        raise Invalid()
    return response["data"]


def _allowed(row):
    return not any(row.get(k) for k in ("IsParent", "IsEphemeral", "Suspended", "IsIncognito"))


def directory(call, session):
    rows = _data(call("GET", "/group/list"))["Groups"] or []
    return [(r["JID"], r.get("Name")) for r in rows if _allowed(r)]


def info(call, session, address):
    row = _data(call("GET", "/group/info?groupJID=" + quote(address, safe="")))
    if row["JID"] != address or not _allowed(row):
        raise Invalid()
    return row.get("Name"), [
        (member(r["JID"], r.get("PhoneNumber")),
         "superadmin" if r.get("IsSuperAdmin") else "admin" if r.get("IsAdmin") else "participant")
        for r in row["Participants"]
    ]


def avatar(call, session, address):
    return _data(call("POST", "/user/avatar", {"Phone": address, "Preview": True})).get("URL")
