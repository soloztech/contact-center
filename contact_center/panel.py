# License AGPL-3.0-or-later
"""Filter authorized channels before reading the inbox page, not the message history."""

import unicodedata
from collections import Counter
from datetime import date, datetime, time, timedelta

import pytz
from odoo import _, models
from odoo.exceptions import ValidationError

from .inbox import CHANNEL, MEMBER

PAGE_SIZE = 50


def _fold(text):
    if text.isascii():
        return text.lower()
    chars = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in chars if not unicodedata.combining(c))


def _ids(values):
    return isinstance(values, list) and all(type(v) is int and 0 < v <= 2147483647 for v in values)


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _panel_domain(self, boxes, f):
        domain = [("cc_box_id", "in", boxes.ids), ("active", "in", [True, False])]
        if f.get("kind"):
            domain.append(("cc_is_group", "=", f["kind"] == "group"))
        if f.get("due"):
            domain.append(("cc_due", "=", True))
        for key, op in (("start", ">="), ("end", "<")):
            if f.get(key, "") == "":
                continue
            try:
                day = date.fromisoformat(f[key])
                if key == "end":
                    day += timedelta(days=1)
                tz = pytz.timezone(self.env.context.get("tz") or self.env.user.tz or "UTC")
                local = tz.localize(datetime.combine(day, time.min))
                bound = local.astimezone(pytz.utc).replace(tzinfo=None)
            except (TypeError, ValueError, OverflowError, pytz.UnknownTimeZoneError):
                raise ValidationError(_("Período inválido.")) from None
            domain += [
                "|", ("cc_latest_at", op, bound), "&",
                ("cc_latest_at", "=", False), ("create_date", op, bound),
            ]
        return domain

    def _panel_matches(self, ids, text):
        # Filter only authorized channels. Reuse the full partner visibility check
        # (including the parent), and Mail's access rules for the latest messages.
        term = _fold(text)
        self.env.cr.execute(
            f"""SELECT id, name, cc_latest_id,
                       CASE WHEN NOT COALESCE(cc_is_group, FALSE) THEN cc_partner_id END
                  FROM {self.env[CHANNEL]._table} WHERE id IN %s""", [tuple(ids)]
        )
        rows = self.env.cr.fetchall()
        linked = {pid for _, _, _, pid in rows if pid}
        contacts = set()
        if linked:
            partners = self._contacts([("id", "in", list(linked))])
            contacts = {
                p.id for p in partners
                if any(term in _fold(name) for name in (
                    p.name, p.parent_id.name or "", p.commercial_partner_id.name or "",
                ))
            }
        matched = set()
        latest = {}
        for cid, name, mid, pid in rows:
            if pid in contacts or term in _fold(name):
                matched.add(cid)
            elif mid:
                latest[mid] = cid
        if latest:
            messages = self.env["mail.message"].with_context(prefetch_fields=False).browse(list(latest))
            matched.update(
                latest[m.id] for m in messages if term in _fold(m._cc_preview()[:130])
            )
        return matched

    def _panel_metadata(self, domain):
        """Narrow projection under the channel rules. No body, binary or history joins."""
        Channel = self.env[CHANNEL]
        member = self.env[MEMBER]
        tag = Channel._fields["cc_tag_ids"]
        Channel.flush_model()
        member.flush_model(["channel_id", "partner_id", "cc_active_episode_id"])
        self.env["cc.preference"].flush_model()
        scope = Channel._search(domain).subselect()
        # Query.subselect returns a pair in 16, an SQL fragment in 18.
        sql, args = (scope.code, scope.params) if hasattr(scope, "code") else scope
        self.env.cr.execute(
            f"""
            SELECT c.id, c.cc_box_id, c.cc_episode_id, p.archived,
                   c.cc_latest_id > COALESCE(p.read_through,0),
                   members.partners, tags.labels
              FROM {Channel._table} c
              LEFT JOIN (
                    SELECT channel_id, cc_active_episode_id, array_agg(partner_id) partners
                      FROM {member._table} WHERE cc_active_episode_id IS NOT NULL
                     GROUP BY channel_id, cc_active_episode_id
              ) members ON members.channel_id=c.id AND members.cc_active_episode_id=c.cc_episode_id
              LEFT JOIN (
                    SELECT {tag.column1} channel_id, array_agg({tag.column2}) labels
                      FROM {tag.relation} GROUP BY {tag.column1}
              ) tags ON tags.channel_id=c.id
              LEFT JOIN cc_preference p ON p.channel_id=c.id AND p.user_id=%s
             WHERE c.id IN ({sql})
             ORDER BY c.cc_latest_at DESC NULLS LAST, c.id DESC
            """,
            [self.env.uid, *args],
        )
        return self.env.cr.fetchall()

    def _panel_page(self, boxes, pool, labels, filters, offset, draft_ids):
        f = {} if filters is None else filters
        if (
            not isinstance(f, dict)
            or f.get("view", "all") not in ("all", "mine", "queue", "resolved", "archived")
            or f.get("kind", "") not in ("", "group", "direct")
            or not isinstance(f.get("query", ""), str)
            or len(f.get("query", "")) > 128
            or type(f.get("box", 0)) is not int
            or not 0 <= f.get("box", 0) <= 2147483647
            or not _ids(f.get("tags", []))
            or not _ids(draft_ids)
            or any(type(f.get(key, False)) is not bool for key in ("unread", "due"))
            or type(offset) is not int
            or offset < 0
            or offset % PAGE_SIZE
        ):
            raise ValidationError(_("Filtros de atendimento inválidos."))
        domain = self._panel_domain(boxes, f)
        Channel = self.env[CHANNEL]
        eligible = {bid: set(users.partner_id.ids) for bid, users in pool.items()}
        partner = self.env.user.partner_id.id
        metadata = self._panel_metadata(domain) if boxes else []
        query = f.get("query", "").strip()
        if query and metadata:
            matches = self._panel_matches([r[0] for r in metadata], query)
            metadata = (r for r in metadata if r[0] in matches)
        # Each facet ignores only its own selection. Multiple tags are alternatives.
        views, counts, tags = Counter(), Counter(), Counter()
        selected, allowed = set(f.get("tags", [])), set(labels.ids)
        visible = []
        unread_count = 0
        for cid, bid, episode, archived, unread, participants, linked in metadata:
            members = eligible[bid].intersection(participants or ())
            if archived:
                states = ("archived",)
            elif not episode:
                states = ("all", "resolved")
            elif partner in members:
                states = ("all", "mine")
            elif not members:
                states = ("all", "queue")
            else:
                states = ("all",)
            in_box = not f.get("box") or bid == f["box"]
            in_view = filters is None or f.get("view", "all") in states
            row_tags = allowed.intersection(linked or ())
            labeled = not selected or not selected.isdisjoint(row_tags)
            if in_box and in_view and labeled and unread:
                unread_count += 1
            if f.get("unread") and not unread:
                continue
            if in_box and labeled:
                views.update(states)
            if in_view and in_box:
                tags.update(row_tags)
            if in_view and labeled:
                counts[0] += 1
                counts[bid] += 1
                if in_box:
                    visible.append(cid)
        limit = 500 if filters is None else PAGE_SIZE
        offset = min(offset, max(len(visible) - 1, 0) // limit * limit)
        drafts = []
        if draft_ids:
            candidates = Channel.search(self._panel_domain(boxes, {}) + [("id", "in", draft_ids)])
            drafts = [
                ch.id for ch in candidates if self.env.user in ch._cc_active(pool[ch.cc_box_id.id])
            ]
        return Channel.browse(visible[offset : offset + limit]), dict(
            views=dict(views), counts=dict(counts), tags=dict(tags), unread=unread_count,
            total=len(visible), offset=offset, limit=limit, draft_ids=drafts,
        )
