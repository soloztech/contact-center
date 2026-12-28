# License AGPL-3.0-or-later
from urllib.parse import quote

from odoo.addons.contact_center_whatsapp.groups import member
from odoo.addons.contact_center_whatsapp.wire import Invalid


def _allowed(row):
    return not (row.get("isCommunity") or row.get("isCommunityAnnounce"))


def directory(call, session):
    rows = call("GET", "/group/fetchAllGroups/" + quote(session, safe="") + "?getParticipants=false")
    return [(r["id"], r.get("subject")) for r in rows if _allowed(r)]


def info(call, session, address):
    url = "/group/findGroupInfos/" + quote(session, safe="") + "?groupJid=" + quote(address, safe="")
    row = call("GET", url)
    if row["id"] != address or not _allowed(row):
        raise Invalid()
    return row.get("subject"), [
        (member(r["id"], r.get("phoneNumber")), r.get("admin") or "participant")
        for r in row["participants"]
    ]


def avatar(call, session, address):
    url = "/chat/fetchProfilePictureUrl/" + quote(session, safe="")
    data = call("POST", url, {"number": address})
    if data["wuid"] != address:
        raise Invalid()
    return data.get("profilePictureUrl")
