/** @odoo-module **/

import { onWillDestroy, useEffect, useExternalListener } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";

// A file, a recording, the quoted target and transport credentials stay in memory.
// Do not restore a caption or a partial reply as an independent message.
function plain(d) {
    return d.file || d.recording || d.replyTo || d.mentions?.length || !d.body.trim() ? "" : d.body;
}

export function changed(d) {
    const text = plain(d);
    return text !== d.saved || (!!text && (d.note !== d.savedNote || d.routeRevision !== d.savedRoute));
}

export function draftRoute(row, data, body) {
    // Never rebind restored text (including older drafts) on a passive refresh.
    return body && row.mode === "live" ? data.route_revision || false : row.box.route_revision;
}

export function useTextDraft(inbox) {
    const state = inbox.state;
    const current = () => state.drafts[state.current?.id];
    let timer;
    const pending = new Map();

    async function load(row) {
        const data = await inbox.orm.call("cc.inbox", "get_draft", [row.id, row.episode_id]);
        const body = data.mode === row.mode && (!row.blocked || data.note) ? data.body || "" : "";
        const routeRevision = draftRoute(row, data, body);
        return {
            routeRevision, savedRoute: routeRevision,
            mode: row.mode, episode: row.episode_id, revision: data.revision, body,
            saved: body, savedNote: !!data.note, note: !!(data.note || row.mode === "observe" || row.blocked),
            replyTo: false, saveState: body ? "restored" : "",
        };
    }

    async function save(id, d) {
        if (!d || pending.has(id) || state.drafts[id] !== d || d.saveState === "conflict") return;
        if (!changed(d)) return;
        const text = plain(d);
        const note = d.note;
        const route = d.routeRevision;
        d.saveState = "saving";
        const promise = inbox.orm.call("cc.inbox", "save_draft", [
            id, d.episode, d.revision, text, note, d.mode, route,
        ]);
        pending.set(id, promise);
        try {
            d.revision = await promise;
            d.saved = text;
            d.savedNote = note;
            d.savedRoute = route;
            d.saveState = text ? "saved" : "";
        } catch (error) {
            if (error.data?.name === "odoo.exceptions.AccessError") {
                if (state.drafts[id] === d) delete state.drafts[id];
                inbox.refreshSoon();
            } else {
                d.saveState = error.data?.name === "odoo.exceptions.UserError" ? "conflict" : "error";
            }
        } finally {
            pending.delete(id);
            if (d.saveState !== "error" && changed(d) && (state.busy || id !== state.current?.id)) save(id, d);
        }
    }

    function flush() {
        clearTimeout(timer);
        const id = state.current?.id;
        if (id && !state.busy) return save(id, current());
    }

    useEffect(() => {
        clearTimeout(timer);
        const d = current();
        if (d && !state.busy && !pending.has(state.current.id) && changed(d) && d.saveState !== "conflict") {
            if (d.saveState !== "error") d.saveState = "waiting";
            timer = setTimeout(flush, 900);
        } else if (d?.saveState === "waiting" && !changed(d)) {
            d.saveState = d.saved ? "saved" : "";
        }
    }, () => {
        const d = current();
        return [d, d?.body, d?.note, d?.replyTo, d?.file, d?.recording, d?.mentions?.length,
            d?.saved, d?.savedNote, d?.routeRevision, d?.savedRoute, state.busy];
    });
    useExternalListener(document, "visibilitychange", () => { if (document.hidden) flush(); });
    onWillDestroy(() => { clearTimeout(timer); });

    async function prepare(id, action) {
        clearTimeout(timer);
        const d = state.drafts[id];
        if (!d) return {};
        while (pending.has(id)) await pending.get(id).catch(() => {});
        if (state.drafts[id] !== d) return false;
        if (action === "send" || action === "note") {
            if (d.saveState === "conflict") return false;
            if (d.file && d.saved) {
                await save(id, d);
                if (d.saved) return false;
            }
            return { episode_id: d.episode, draft_revision: d.revision };
        }
        return { episode_id: d.episode };
    }

    async function checkRevision(id) {
        const row = state.current;
        const d = state.drafts[id];
        if (row?.id !== id || !d) return;
        try {
            const saved = await load(row);
            if (saved.revision !== d.revision) d.saveState = "conflict";
        } catch {
            inbox.refreshSoon();
        }
    }

    async function restore() {
        const row = state.current;
        const original = current();
        if (!row || state.busy || !window.confirm(_t("Substituir o texto desta aba pela versão salva?"))) return;
        try {
            const d = await load(row);
            const active = state.current;
            if (original === current() && active?.id === row.id && active.member &&
                active.episode_id === d.episode && active.mode === d.mode) state.drafts[row.id] = d;
        } catch {
            inbox.refreshSoon();
        }
    }
    return { load, flush, prepare, restore, checkRevision };
}
