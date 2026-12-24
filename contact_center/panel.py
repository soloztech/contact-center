# License AGPL-3.0-or-later
"""Filter authorized channels before reading the inbox page, not the message history."""

import unicodedata
from collections import defaultdict
from datetime import date, datetime, time, timedelta

import pytz
from odoo import _, models
from odoo.exceptions import ValidationError

from .inbox import CHANNEL, MEMBER, PREVIEW_FIELDS

PAGE_SIZE = 50


def _fold(text):
    if text.isascii():
        return text.lower()
    chars = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in chars if not unicodedata.combining(c))


def _ids(values):
    return isinstance(values, list) and all(type(v) is int and 0 < v <= 2147483647 for v in values)


def _valid_criteria(f):
    return (
        isinstance(f, dict)
        and f.get("view", "all") in ("all", "mine", "queue", "resolved", "archived", "agent", "snoozed")
        and (f.get("view") == "agent") == ("agent" in f)
        and ("agent" not in f or _ids([f["agent"]]))
        and f.get("kind", "") in ("", "group", "direct")
        and type(f.get("box", 0)) is int
        and 0 <= f.get("box", 0) <= 2147483647
        and _ids(f.get("tags", []))
        and all(type(f.get(key, False)) is bool for key in ("unread", "due", "drafts", "reminders"))
    )


class Inbox(models.Model):
    _inherit = "cc.inbox"

    def _day_bound(self, value, following=False):
        """Midnight in the operator's zone. Advance local dates, not UTC hours."""
        try:
            day = date.fromisoformat(value)
            if following:
                day += timedelta(days=1)
            tz = pytz.timezone(self.env.context.get("tz") or self.env.user.tz or "UTC")
            local = tz.localize(datetime.combine(day, time.min))
            return local.astimezone(pytz.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError, pytz.UnknownTimeZoneError):
            raise ValidationError(_("Período inválido.")) from None

    def _panel_domain(self, boxes, f):
        domain = [("cc_box_id", "in", boxes.ids), ("active", "in", [True, False])]
        if f.get("kind"):
            domain.append(("cc_is_group", "=", f["kind"] == "group"))
        if f.get("due"):
            domain.append(("cc_due", "=", True))
        for key, op in (("start", ">="), ("end", "<")):
            if f.get(key, "") == "":
                continue
            bound = self._day_bound(f[key], key == "end")
            domain += [
                "|", ("cc_latest_at", op, bound), "&",
                ("cc_latest_at", "=", False), ("create_date", op, bound),
            ]
        return domain

    def _panel_matches(self, rows, text):
        # Filter only authorized channels. Reuse the full partner visibility check
        # (including the parent), and Mail's access rules for the latest messages.
        term = _fold(text)
        # Only unmatched names need a contact lookup. Page details still use the ORM.
        matched = {cid for cid, name, _, _ in rows if term in _fold(name)}
        linked = {pid for cid, _, _, pid in rows if pid and cid not in matched}
        contacts = set()
        if linked:
            partners = self._contacts([("id", "in", list(linked))])
            contacts = {
                p.id for p in partners
                if any(term in _fold(name) for name in (
                    p.name, p.parent_id.name or "", p.commercial_partner_id.name or "",
                ))
            }
        latest = {}
        for cid, _, mid, pid in rows:
            if cid in matched:
                continue
            if pid in contacts:
                matched.add(cid)
            elif mid:
                latest[mid] = cid
        if latest:
            Message = self.env["mail.message"].with_context(prefetch_fields=False)
            # For large searches, discard only obvious misses in plain ASCII text.
            # Keep markup, accents, whitespace conversion and media labels for
            # the regular preview logic. No body leaves SQL in this prefilter.
            if len(latest) > self.env.cr.IN_MAX and "\x00" not in term:
                Message.flush_model(PREVIEW_FIELDS)
                self.env.cr.execute(
                    """
                    SELECT id FROM mail_message
                     WHERE id IN %s AND (
                       cc_expired OR cc_media_expired OR cc_media_kind IS NOT NULL
                       OR strpos(lower(body COLLATE "C"), %s) > 0
                       OR octet_length(body) <> length(body) OR strpos(body, '  ') > 0
                       OR body COLLATE "C" !~ '^(<p>[^<>&[:cntrl:]]+</p>|[^<>&[:cntrl:]]+)$'
                     )
                    """,
                    [tuple(latest), term],
                )
                latest = {mid: latest[mid] for mid, in self.env.cr.fetchall()}
                if not latest:
                    return matched

            # Mail applies message rules to the candidate IDs. Fetch just the
            # preview fields in the same batch even if some messages were cached.
            messages = Message.search_fetch(
                [("id", "in", list(latest))], PREVIEW_FIELDS, order="id"
            )
            matched.update(
                latest[m.id] for m in messages if term in _fold(m._cc_preview()[:130])
            )
        return matched

    def _panel_metadata(self, domain, query, unread_only=False, drafts=False, reminders=False):
        """Narrow projection under the channel rules. No body, binary or history joins."""
        Channel = self.env[CHANNEL]
        member = self.env[MEMBER]
        tag = Channel._fields["cc_tag_ids"]
        Channel.flush_model()
        member.flush_model(["channel_id", "partner_id", "cc_active_episode_id"])
        self.env["cc.preference"].flush_model()
        # Discuss checks the active flag of every membership while expanding
        # the native is_member rule. Batch just that flag for the caller's own
        # memberships. Keep the channel search and its rules in user context.
        joined = self.env.user.partner_id.sudo().with_context(active_test=False).channel_ids
        if len(joined) > self.env.cr.IN_MAX:
            joined.fetch(["active"])
        scope = Channel.with_context(prefetch_fields=False)._search(domain).subselect(
            f"{Channel._table}.*"
        )
        # Query.subselect returns a pair in 16, an SQL fragment in 18.
        sql, args = (scope.code, scope.params) if hasattr(scope, "code") else scope
        # Unread constrains every facet. Filter before ordering or looking up previews.
        unread = "c.cc_latest_id > COALESCE(p.read_through,0)"
        conditions = [unread] if unread_only else []
        params = [*args, self.env.uid]
        if drafts:
            conditions.append(
                "p.draft_data->>'body' IS NOT NULL AND p.draft_data->>'episode' = c.cc_episode_id::text"
            )
        if reminders:
            conditions.append("p.remind_at IS NOT NULL AND p.remind_episode_id = c.cc_episode_id")
        preferences = "LEFT JOIN cc_preference p ON p.channel_id=c.id AND p.user_id=%s"
        where = "WHERE " + " AND ".join(conditions) if conditions else ""
        search_where = where
        if drafts or reminders:
            # Both stages require current membership. Reuse the final roster
            # instead of scanning members twice for private filters.
            params.append(self.env.user.partner_id.id)
            where += " AND %s = ANY(members.partners)"
            search_where += (
                f" AND EXISTS (SELECT 1 FROM {member._table} m WHERE m.channel_id=c.id "
                "AND m.cc_active_episode_id=c.cc_episode_id AND m.partner_id=%s)"
            )
        if query:
            # Check names and previews under their own rules before collecting
            # members, labels and chronological order for the matching IDs.
            self.env.cr.execute(
                f"""
                SELECT c.id, c.name, c.cc_latest_id,
                       CASE WHEN NOT COALESCE(c.cc_is_group, FALSE) THEN c.cc_partner_id END
                  FROM ({sql}) c
                  {preferences if conditions else ""}
                  {search_where}
                """,
                params if conditions else args,
            )
            candidates = self.env.cr.fetchall()
            matches = self._panel_matches(candidates, query)
            if not matches:
                return []
            # Keep the original scope and avoid listing every ID on broad searches.
            if len(matches) < len(candidates):
                where += (" AND " if where else "WHERE ") + "c.id IN %s"
                params.append(tuple(matches))
            del candidates, matches
        self.env.cr.execute(
            f"""
            WITH members AS (
                    SELECT channel_id, cc_active_episode_id, array_agg(partner_id) partners
                      FROM {member._table} WHERE cc_active_episode_id IS NOT NULL
                     GROUP BY channel_id, cc_active_episode_id
            ), tags AS (
                    SELECT {tag.column1} channel_id, array_agg({tag.column2}) labels
                      FROM {tag.relation} GROUP BY {tag.column1}
            )
            SELECT c.id, c.cc_box_id, c.cc_episode_id, p.archived,
                   {unread},
                   members.partners, tags.labels, p.pinned, c.cc_priority, p.snoozed_until
              FROM ({sql}) c
              LEFT JOIN members ON members.channel_id=c.id AND members.cc_active_episode_id=c.cc_episode_id
              LEFT JOIN tags ON tags.channel_id=c.id
              {preferences}
             {where}
             ORDER BY c.cc_latest_at DESC NULLS LAST, c.id DESC
            """,
            params,
        )
        return self.env.cr.fetchall()

    def _panel_page(self, boxes, pool, labels, filters, offset, draft_ids, now):
        f = {} if filters is None else filters
        if (
            not _valid_criteria(f)
            or not isinstance(f.get("query", ""), str)
            or len(f.get("query", "")) > 128
            or not _ids(draft_ids)
            or type(offset) is not int
            or offset < 0
            or offset % PAGE_SIZE
        ):
            raise ValidationError(_("Filtros de atendimento inválidos."))
        domain = self._panel_domain(boxes, f)
        Channel = self.env[CHANNEL]
        eligible = {bid: set(users.partner_id.ids) for bid, users in pool.items()}
        partner = self.env.user.partner_id.id
        query = f.get("query", "").strip()
        metadata = self._panel_metadata(
            domain, query, f.get("unread"), f.get("drafts"), f.get("reminders")
        ) if boxes else []
        # Each facet ignores only its own selection. Multiple tags are alternatives.
        views, counts, tags = defaultdict(int), defaultdict(int), defaultdict(int)
        box = f.get("box")
        view = f.get("view", "all")
        # An agent is an alternative to Mine. Keep the other view counters
        # independent and only use the current roster of each visible inbox.
        targets = {}
        if view == "agent":
            targets = {
                bid: user.partner_id.id for bid, users in pool.items()
                for user in users if user.id == f["agent"]
            }
        selected, allowed = set(f.get("tags", [])), set(labels.ids)
        pins, urgent, high, visible = [], [], [], []
        wake = None
        unread_count = 0
        for row in metadata:
            _cid, bid, episode, archived, unread, participants, linked, pinned, priority, until = row
            members = eligible[bid].intersection(participants) if participants else ()
            if archived:
                states = ("archived",)
            elif not episode:
                states = ("all", "resolved")
            elif until and until > now and partner in members:
                states = ("snoozed",)
                if not wake or until < wake:
                    wake = until
            elif partner in members:
                states = ("all", "mine")
            elif not members:
                states = ("all", "queue")
            else:
                states = ("all",)
            if targets and states[0] == "all" and targets.get(bid) in members:
                states += ("agent",)
            in_box = not box or bid == box
            in_view = filters is None or view in states
            row_tags = allowed.intersection(linked) if linked else ()
            labeled = not selected or not selected.isdisjoint(row_tags)
            if in_box and in_view and labeled and unread:
                unread_count += 1
            if in_box and labeled:
                for state in states:
                    views[state] += 1
            if in_view and in_box:
                for label in row_tags:
                    tags[label] += 1
            if in_view and labeled:
                counts[0] += 1
                counts[bid] += 1
                if in_box:
                    bucket = (pins if pinned else urgent if priority == "urgent"
                              else high if priority == "high" else visible)
                    bucket.append(row)
        # Preserve SQL chronology in each group without sorting the full result by a boolean.
        if pins or urgent or high:
            visible[:0] = pins + urgent + high
        limit = 500 if filters is None else PAGE_SIZE
        offset = min(offset, max(len(visible) - 1, 0) // limit * limit)
        drafts = []
        if draft_ids:
            candidates = Channel.search(self._panel_domain(boxes, {}) + [("id", "in", draft_ids)])
            drafts = [
                ch.id for ch in candidates if self.env.user in ch._cc_active(pool[ch.cc_box_id.id])
            ]
        # Project the very same personal flags used for the counters.
        # Only pass the selected page to the ORM.
        flags = {
            cid: (bool(archived), bool(unread))
            for cid, _, _, archived, unread, _, _, _, _, _ in visible[offset:offset + limit]
        }
        return Channel.browse(list(flags)), flags, dict(
            views=dict(views), counts=dict(counts), tags=dict(tags), unread=unread_count,
            total=len(visible), offset=offset, limit=limit, draft_ids=drafts,
            next_wake=int((wake - now).total_seconds()) if wake else 0,
        )
