/** @odoo-module **/

import { onMounted, onWillUnmount, useEffect, useRef, useState } from "@odoo/owl";
import { session } from "@web/session";

// A zero-width grid track gives each handle a hit area without taking space from the chat.
const LIMITS = { filters: [176, 300, 194], list: [284, 560, 332], details: [286, 510, 324] };
const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n));

export function columns(width, saved, open) {
    const mobile = width <= 960;
    const dock = open && width >= 1060;
    const filters = !mobile && (!dock || width >= 1350);
    const sides = [...(filters ? ["filters"] : []), "list", ...(dock ? ["details"] : [])];
    const size = {};
    let extra = width - 420 - sides.reduce((n, key) => n + LIMITS[key][0], 0);
    for (const key of sides) {
        const [min, max, initial] = LIMITS[key];
        const wanted = Number.isFinite(saved[key]) ? saved[key] : initial;
        size[key] = clamp(wanted, min, Math.min(max, min + Math.max(extra, 0)));
        extra -= size[key] - min;
    }
    const handles = {};
    for (const key of sides) {
        const [min, max] = LIMITS[key];
        handles[key] = { key, min, max: Math.min(max, size[key] + Math.max(0, extra)), value: size[key] };
    }
    const tracks = mobile ? "1fr" : (filters ? size.filters + "px 0px " : "") +
        size.list + "px 0px minmax(0,1fr)" + (dock ? " 0px " + size.details + "px" : "");
    return { handles, filters, mobile, dock, tracks };
}

export function useColumns(inbox) {
    const grid = useRef("columns");
    const storage = () => ["cc.columns", session.db, inbox.state.me].join(".");
    const state = useState({ width: window.innerWidth, saved: {}, overlay: false, menu: false });
    let observer;
    function save(next) {
        state.saved = next;
        try { localStorage.setItem(storage(), JSON.stringify(next)); } catch { /* session only */ }
    }
    onMounted(() => {
        try {
            const saved = JSON.parse(localStorage.getItem(storage()));
            if (saved && typeof saved === "object") state.saved = saved;
        } catch { /* defaults */ }
        observer = new ResizeObserver(() => { state.width = grid.el.clientWidth; });
        observer.observe(grid.el);
    });
    onWillUnmount(() => observer?.disconnect());

    function current() {
        const open = Boolean(inbox.state.current && (state.width >= 1060 ?
            state.saved.open !== false : state.overlay && inbox.state.screen === "chat"));
        return { ...columns(state.width, state.saved, open), open, menu: state.menu };
    }
    // While a drawer covers the conversation, keep keyboard navigation inside it.
    useEffect(() => {
        const { open, dock, filters, menu, mobile } = current();
        const target = open && !dock ? ".cc_context" : menu && !filters && !mobile ? "aside" : null;
        if (!target) return;
        const drawer = grid.el.querySelector(target);
        const siblings = [...grid.el.children].filter(el => el !== drawer && !el.matches(".cc_scrim"));
        const previous = document.activeElement;
        siblings.forEach(el => el.inert = true);
        drawer.querySelector("button")?.focus();
        return () => {
            siblings.forEach(el => el.inert = false);
            previous?.focus({ preventScroll: true });
        };
    }, () => [current().open, current().dock, current().filters, state.menu]);
    function toggle() {
        state.menu = false;
        if (state.width < 1060) state.overlay = !state.overlay;
        else save({ ...state.saved, open: !current().open });
    }
    function change(handle, value) {
        const { key, min, max } = handle;
        const width = clamp(Math.round(value), min, max);
        save({ ...state.saved, [key]: width });
    }
    function keydown(ev, h) {
        if (ev.key === "Enter") {
            ev.preventDefault();
            return reset(h);
        }
        const step = (h.key === "details" ? -1 : 1) * (ev.shiftKey ? 40 : 10);
        const next = { ArrowLeft: h.value - step, ArrowRight: h.value + step, Home: h.min, End: h.max };
        if (typeof next[ev.key] !== "number") return;
        ev.preventDefault();
        change(h, next[ev.key]);
    }
    function drag(ev, h) {
        if (ev.button !== 0 || !ev.isPrimary) return;
        const el = ev.currentTarget;
        const root = grid.el;
        const layout = current();
        const sizes = Object.fromEntries(Object.values(layout.handles).map(item => [item.key, item.value]));
        const thread = inbox.thread.el;
        const bottom = thread && thread.scrollHeight - thread.scrollTop - thread.clientHeight < 20;
        el.setPointerCapture(ev.pointerId);
        el.onpointermove = move => {
            const delta = (move.clientX - ev.clientX) * (h.key === "details" ? -1 : 1);
            sizes[h.key] = clamp(Math.round(h.value + delta), h.min, h.max);
            root.style.gridTemplateColumns = columns(state.width, sizes, layout.open).tracks;
        };
        el.onlostpointercapture = () => {
            el.onpointermove = el.onlostpointercapture = null;
            if (root.isConnected) {
                if (sizes[h.key] !== h.value) change(h, sizes[h.key]);
                root.style.gridTemplateColumns = current().tracks;
                if (bottom && thread.isConnected) thread.scrollTop = thread.scrollHeight;
            }
        };
    }
    function reset(h) {
        const next = { ...state.saved };
        delete next[h.key];
        save(next);
    }
    return { state, current, toggle, drag, keydown, reset };
}
