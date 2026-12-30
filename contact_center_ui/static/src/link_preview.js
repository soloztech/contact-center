/** @odoo-module **/

import { onWillDestroy, useEffect, useState } from "@odoo/owl";

export function composerLink(c, d, hasMentions) {
    if (!d || d.note || d.replyTo || d.file || d.recording || !c?.member || c.resolved ||
        d.routeRevision !== c.box.route_revision || !c.destination || c.blocked || !c.box.capabilities.includes("text") || c.mode !== "live") return;
    const urls = d.body.match(/https?:\/\/[^\s]+/gi);
    const url = urls?.[0];
    if (!url || urls.length !== 1 || url.length > 2048 || d.noPreview === url ||
        !d.body.split(/\s+/).includes(url) || /[\\<>"']|[.,;!)]$/.test(url)) return;
    const match = /^https:\/\/((?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63})(?:[/?#]|$)/i.exec(url);
    if (!match || match[1].length > 253 || /\.(?:local|internal|lan|localhost|home\.arpa|onion)$/i.test(match[1]) ||
        hasMentions(d)) return;
    const caps = c.box.capabilities;
    return {
        url, host: match[1].toLowerCase(),
        native: caps.includes("native_preview"),
        card: caps.includes("link_card") && c.link_card_available !== false,
    };
}

// The URL is the only part of the draft sent to the preview RPC. Never attach
// a late result to a different conversation, route, episode or edited URL.
export function previewTarget(inbox) {
    const c = inbox.state.current;
    const link = inbox.linkPreview;
    if (!link || !c?.member || c.resolved) return null;
    const args = [c.id, c.destination, link.url, c.box.provider, c.box.route_revision];
    return { key: JSON.stringify([...args, c.episode_id, link.card, link.native]), args };
}

export function previewRequest(orm, target, update) {
    let promise, finish;
    const delay = setTimeout(load, 500);

    function load() {
        clearTimeout(delay);
        if (!promise) {
            let timeout;
            const fallback = new Promise(resolve => {
                finish = () => resolve(null);
                timeout = setTimeout(finish, 4500);
            });
            promise = Promise.race([
                (orm.silent || orm).call("cc.inbox", "preview_link", target.args).catch(() => null), fallback,
            ]).then(result => {
                clearTimeout(timeout);
                const card = result?.url === target.args[2] ? result : null;
                update(card);
                return card;
            });
        }
        return promise;
    }

    function cancel() {
        clearTimeout(delay);
        update = () => {};
        if (finish) finish();
    }

    return { key: target.key, load, cancel };
}

export function useLinkPreview(inbox) {
    const state = useState({ key: null, card: null, loading: false });
    const target = () => previewTarget(inbox);
    let request, destroyed = false;

    function select(next) {
        if (request?.key === next?.key) return request;
        request?.cancel();
        Object.assign(state, { key: next?.key, card: null, loading: !!next });
        request = next && previewRequest(inbox.orm, next, card => {
            Object.assign(state, { card, loading: false });
        });
        return request;
    }

    useEffect(() => { select(target()); }, () => [target()?.key]);
    onWillDestroy(() => {
        destroyed = true;
        request?.cancel();
    });

    return {
        get current() {
            return state.key === target()?.key ? state : null;
        },
        async prepare(attempt) {
            // A fast Enter bypasses the debounce. Keep the same snapshot and
            // operation key on a retry, even when the site has since changed.
            const next = target();
            if (destroyed || !next || next.args[2] !== attempt.link_url ||
                next.args[1] !== attempt.destination || next.args[3] !== attempt.provider ||
                next.args[4] !== attempt.route_revision) return false;
            const link = inbox.linkPreview;
            // A plain-text transport has nothing to wait for or upload.
            if (!link.native && !link.card) return true;
            if (!("link_card" in attempt)) {
                const card = await select(next).load();
                if (destroyed || target()?.key !== next.key || request?.key !== next.key) return false;
                // Providers generating their own preview never need the thumbnail.
                attempt.link_card = link.native && card ? { ...card, image: false } : card;
            }
            return true;
        },
    };
}
