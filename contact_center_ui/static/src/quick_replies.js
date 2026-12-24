/** @odoo-module **/

import { onWillDestroy, useEffect, useExternalListener, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";

// Only a standalone slash at the cursor opens the list. URLs and dates stay literal.
function token(input) {
    const end = input.selectionStart;
    if (end !== input.selectionEnd) return null;
    const match = input.value.slice(0, end).match(/(?:^|\s)\/([\p{L}\p{N}_-]{0,40})$/u);
    return match && { query: match[1], start: end - match[1].length - 1, end };
}

export function useQuickReplies(inbox) {
    const menu = useRef("quickMenu");
    const filter = useRef("quickFilter");
    const state = useState({ open: false, rows: [], selected: 0, loading: false, inserting: false });
    const input = () => inbox.input.el;
    const current = () => inbox.state.current;
    const draft = () => inbox.state.drafts[current()?.id];
    let pending, timer;

    function close() {
        if (!pending) return;
        clearTimeout(timer);
        pending = null;
        Object.assign(state, { open: false, rows: [], loading: false, inserting: false });
    }

    function valid(request) {
        const c = current();
        const d = draft();
        return pending === request && input() && !inbox.state.busy && c?.member && !c.resolved
            && c.id === request.channel && d === request.draft && d.note === request.note
            && !d.voice && !d.recording && d.body === request.value && input().value === request.value
            && input().selectionStart === request.startCursor && input().selectionEnd === request.end;
    }

    function failed(request, error) {
        if (pending !== request) return;
        close();
        if (error.data?.name === "odoo.exceptions.AccessError") {
            // Discard stale UI and let the panel reconcile access to every draft.
            inbox.refreshSoon();
        }
        inbox.notification.add(_t("Resposta indisponível. Confira o acesso e tente novamente."),
            { type: "warning" });
    }

    function lookup(range, manual = false) {
        close();
        const el = input();
        if (!range || !el || !draft() || inbox.state.busy || inbox.imagePaste.state.pending) return;
        const request = pending = {
            ...range, channel: current().id, draft: draft(), note: draft().note,
            value: el.value, startCursor: el.selectionStart,
        };
        Object.assign(state, { open: true, manual, selected: 0 });
        if (!/^[\p{L}\p{N}_-]{0,40}$/u.test(range.query)) return;
        state.loading = true;
        timer = setTimeout(async () => {
            try {
                const rows = await inbox.orm.call("cc.inbox", "quick_replies", [request.channel, range.query]);
                if (valid(request)) Object.assign(state, { rows, loading: false });
            } catch (error) {
                failed(request, error);
            }
        }, 120);
    }

    function toggle() {
        if (pending) return close();
        const el = input();
        const range = token(el);
        if (range) {
            el.focus();
            lookup(range);
        } else {
            // Opening by touch never adds a slash or overwrites a selection.
            lookup({ start: el.selectionEnd, end: el.selectionEnd, query: "" }, true);
        }
    }

    function search(event) {
        const query = event.target.value.replace(/^\//, "");
        if (!pending) return;
        lookup({ start: pending.start, end: pending.end, query }, true);
    }

    async function insert(row) {
        const request = pending;
        if (!request || !row || state.loading || state.inserting || !valid(request)
            || !state.rows.includes(row)) return;
        state.inserting = true;
        try {
            // The preview grants no authority. Fetch current text under the operator's identity.
            const text = await inbox.orm.call("cc.inbox", "quick_reply_text", [request.channel, row.id]);
            if (!valid(request)) return;
            const el = input();
            const { value, start, end } = request;
            const next = value.slice(0, start) + text + value.slice(end);
            close();
            el.focus({ preventScroll: true });
            if (next.length > el.maxLength) {
                inbox.notification.add(_t("O texto excederia o limite. O rascunho foi mantido."),
                    { type: "warning" });
                return;
            }
            el.setRangeText(text, start, end, "end");
            request.draft.body = el.value;
        } catch (error) {
            failed(request, error);
        }
    }

    function keydown(event) {
        if (!pending || event.isComposing) return;
        const key = event.key;
        if (!["ArrowUp", "ArrowDown", "Enter", "Escape"].includes(key)) return;
        event.preventDefault();
        event.stopPropagation();
        if (key === "Escape") {
            close();
            input()?.focus();
        } else if (key === "Enter") {
            if (!event.repeat) insert(state.rows[state.selected]);
        } else if (state.rows.length && !state.inserting) {
            const count = state.rows.length;
            state.selected = (state.selected + (key === "ArrowDown" ? 1 : -1) + count) % count;
        }
    }

    function edited(event) {
        lookup(event.isComposing ? null : token(event.target));
    }

    function check() {
        if (pending && !valid(pending)) close();
    }

    function outside(event) {
        // Keep Send disabled through pointerdown, even when the text RPC is slow.
        if (state.inserting && event.target.closest?.(".cc_send")) return;
        if (pending && event.target !== input() && !menu.el?.contains(event.target)
            && !event.target.closest?.(".cc_quick_toggle")) close();
    }

    useExternalListener(document, "pointerdown", outside, { capture: true });
    useExternalListener(document, "focusin", outside);
    useExternalListener(document, "visibilitychange", () => {
        if (document.hidden) close();
    });
    useEffect(check, () => [current(), draft(), draft()?.note, draft()?.recording, draft()?.voice,
        inbox.state.busy, inbox.state.screen]);
    useEffect(() => {
        if (state.open && state.manual) filter.el?.focus({ preventScroll: true });
    }, () => [state.open, state.manual]);
    useEffect(() => {
        menu.el?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
    }, () => [state.selected, state.rows]);
    onWillDestroy(() => {
        pending = null;
        clearTimeout(timer);
    });
    return { state, toggle, edited, search, insert, keydown, check, close };
}
