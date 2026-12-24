/** @odoo-module **/

import { Component, onMounted, onWillDestroy, useEffect, useExternalListener, useRef, useState } from "@odoo/owl";
import { _t } from "@web/core/l10n/translation";
import { session } from "@web/session";
import { deserializeDateTime, serializeDateTime } from "@web/core/l10n/dates";
import { useService } from "@web/core/utils/hooks";

const { DateTime } = luxon;

export function notePayload(draft, text) {
    return draft.noteUsers?.length ? { text, users: [...draft.noteUsers] } : text;
}

// A literal email address never adds a recipient. The operator always chooses a colleague.
export function mentionToken(text) {
    return text.match(/(?:^|\s)(@[\p{L}\p{N}._-]{0,40})$/u)?.[1] || "";
}

export function nextAlert(rows) {
    const pending = rows.filter(row => row.when && row.delay > 0);
    return pending.length ? Math.min(...pending.map(row => row.delay)) : 0;
}

// Preferences apply to the current account in this browser. Never persist alert content.
const settingKey = "cc.followup:" + session.db + ":" + session.uid;

export function alertPreferences(value) {
    let prefs;
    try {
        prefs = JSON.parse(value);
    } catch {
        // Treat unavailable or old local data as no sound consent.
    }
    return { visual: prefs?.visual !== false, sound: prefs?.sound === true };
}

function readPreferences() {
    try {
        return alertPreferences(localStorage.getItem(settingKey));
    } catch {
        return alertPreferences(null);
    }
}

export function alertChanges(previous, rows) {
    const seen = new Map(previous.map(row => [row.id, row]));
    const notices = new Set();
    let remindersChanged = false;
    for (const row of rows) {
        const old = seen.get(row.id);
        if (row.assignment && row.assignment.token !== old?.assignment?.token) notices.add(row.assignment.kind);
        if (row.mention && row.mention !== old?.mention) notices.add("mention");
        if (row.when && row.delay <= 0 && (row.when !== old?.when || old.delay > 0)) notices.add("due");
        if (!!row.when !== !!old?.when) remindersChanged = true;
        seen.delete(row.id);
    }
    return { notices: [...notices], remindersChanged: remindersChanged || [...seen.values()].some(r => r.when) };
}

export class Movements extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        this.s = useState({ rows: [], more: false, busy: false, error: false });
        this.actions = {
            join: _t("Entrou no atendimento"), leave: _t("Saiu do atendimento"),
            invite: _t("Convidou"), transfer: _t("Transferiu para"),
            resolve: _t("Resolveu o atendimento"), reopen: _t("Reabriu o atendimento"),
            priority: _t("Alterou a prioridade"), return: _t("Retorno do cliente"),
        };
        onMounted(() => {
            this.dialog.el.showModal();
            this.load();
        });
    }

    async load() {
        const s = this.s;
        if (s.busy) return;
        s.busy = true;
        s.error = false;
        try {
            const page = await this.orm.call("cc.inbox", "get_movements",
                [this.props.channelId, s.rows.at(-1)?.id || false]);
            for (const row of page.rows) {
                s.rows.push({ ...row, stamp: deserializeDateTime(row.date).toFormat("dd/MM/yyyy · HH:mm") });
            }
            s.more = page.more;
        } catch {
            // A lost permission must also hide the rows from previous pages.
            Object.assign(s, { rows: [], more: false, error: true });
        } finally {
            s.busy = false;
        }
    }
}
Movements.template = "contact_center_ui.Movements";
Movements.props = { channelId: Number, name: String, priorities: Object, close: Function };

export function useFollowup(inbox) {
    const bus = useService("bus_service");
    const list = useRef("alertList");
    const form = useRef("reminderForm");
    const s = useState({ rows: [], focusId: 0, open: false, error: false, busy: false, date: "", target: null });
    const prefs = useState(readPreferences());
    const noticeText = {
        invite: _t("Você recebeu um convite para atender."),
        transfer: _t("Um atendimento foi transferido para você."),
        return: _t("Um cliente que você atendeu voltou à fila."),
        mention: _t("Você foi mencionado em uma nota interna."),
        due: _t("Há um retorno para você nos seus alertas."),
    };
    const panel = inbox.state;
    const call = (method, ...args) => inbox.orm.call("cc.inbox", method, args);
    const people = c => panel.agents.filter(u => u.id !== panel.me && c.box.user_ids.includes(u.id));
    let timer, player, ready = false, version = 0;

    function play() {
        player ||= new Audio("/mail/static/src/audio/ting.mp3");
        player.play().catch(() => {
            s.audioBlocked = true;
        });
    }

    function setPreference(key, value) {
        prefs[key] = value;
        if (key === "sound") {
            s.audioBlocked = false;
            if (value) play();
        }
        try {
            localStorage.setItem(settingKey, JSON.stringify(prefs));
        } catch {
            inbox.notification.add(_t("Preferência aplicada apenas nesta aba."), { type: "warning" });
        }
    }
    useExternalListener(window, "storage", ev => {
        if (ev.key === settingKey || ev.key === null) Object.assign(prefs, alertPreferences(ev.newValue));
    });

    async function reload(announce = false) {
        const ticket = ++version;
        clearTimeout(timer);
        if (panel.error || !panel.boxes.length) {
            s.rows = [];
            return;
        }
        try {
            const rows = await call("my_followups");
            if (ticket !== version) return;
            if (ready) {
                const { notices, remindersChanged } = alertChanges(s.rows, rows);
                if (remindersChanged) inbox.refreshListSoon();
                // All tabs update their badge, only the focused tab announces.
                if (announce && notices.length && !document.hidden && document.hasFocus()) {
                    if (prefs.visual) {
                        inbox.notification.add(notices.map(key => noticeText[key]).join(" "),
                            { type: notices.includes("due") ? "warning" : "info" });
                    }
                    if (prefs.sound) play();
                }
            }
            ready = true;
            const priority = row => row.assignment || row.mention ? 0 : 1;
            s.rows = rows.sort((a, b) => priority(a) - priority(b) || a.delay - b.delay);
            s.error = false;
            const wait = nextAlert(rows);
            if (wait) timer = setTimeout(() => reload(true), Math.min(wait * 1000 + 250, 2e9));
        } catch {
            if (ticket === version) {
                s.rows = [];
                ready = false;
                s.error = true;
            }
        }
    }

    // One local timer for the nearest deadline. Revalidate offline events on return.
    const update = () => reload(true);
    const onBus = ({ detail }) => {
        if (detail.some(event => event.type === "cc.followup")) update();
    };
    if (bus.subscribe) bus.subscribe("cc.followup", update);
    else bus.addEventListener("notification", onBus);
    useExternalListener(bus, "reconnect", update);
    useExternalListener(document, "visibilitychange", () => {
        if (!document.hidden) update();
    });
    useEffect(() => {
        s.rows = [];
        ready = false;
        reload();
    }, () => [panel.error, panel.boxes.map(b => b.id).join(",")]);
    useEffect(() => {
        if (s.open) reload();
    }, () => [panel.boxes, s.open]);
    useEffect(() => {
        const c = panel.current;
        if (s.target && (s.target.id !== c?.id || s.target.episode !== c.episode_id || !c.member ||
            (s.target.snooze && (c.archived || s.target.old !== c.snoozed_until || s.target.latest !== c.latest_id)))) {
            form.el?.close();
            s.target = null;
        }
    }, () => [panel.current]);
    onWillDestroy(() => {
        version++;
        clearTimeout(timer);
        player?.pause();
        if (bus.unsubscribe) bus.unsubscribe("cc.followup", update);
        else bus.removeEventListener("notification", onBus);
    });

    async function change(method, ...args) {
        if (s.busy || panel.busy) return;
        s.busy = true;
        try {
            await call(method, ...args);
            form.el?.close();
        } catch (error) {
            inbox.notification.add(error.data?.message || _t("Confira seus alertas."), { type: "warning" });
            inbox.refreshSoon();
        } finally {
            s.busy = false;
            await reload();
        }
    }

    function select(draft, user) {
        const users = draft.noteUsers || [];
        if (users.includes(user)) {
            draft.noteUsers = users.filter(id => id !== user);
        } else if (users.length < 8 && people(panel.current).some(u => u.id === user)) {
            draft.noteUsers = [...users, user];
            const token = mentionToken(draft.body);
            if (token) draft.body = draft.body.slice(0, -token.length);
        }
        inbox.input.el?.focus();
    }

    function remind(c, snooze = false) {
        const old = snooze ? c.snoozed_until : s.rows.find(row => row.id === c.id)?.when || false;
        s.target = { id: c.id, episode: c.episode_id, latest: c.latest_id, old, snooze };
        const now = DateTime.local();
        const date = old && deserializeDateTime(old);
        s.date = (date > now ? date : now.plus({ hours: 1 })).toFormat("yyyy-MM-dd'T'HH:mm");
        form.el.showModal();
    }

    function save(cancel = false) {
        if (panel.busy || s.busy || !s.target) return;
        const { id, episode, latest, old, snooze } = s.target;
        const date = DateTime.fromISO(s.date);
        if (!cancel && (!date.isValid || date <= DateTime.local())) {
            inbox.notification.add(_t("Escolha uma data e hora futuras."), { type: "warning" });
            return;
        }
        if (snooze) {
            form.el.close();
            return inbox.refresh(id, "set_snooze", [episode, latest, cancel ? false : serializeDateTime(date), old]);
        }
        return change("set_reminder", id, episode, latest, serializeDateTime(date), old);
    }

    return {
        s, prefs, setPreference, note: notePayload, select, remind, save,
        priorities: { normal: _t("Normal"), high: _t("Alta"), urgent: _t("Urgente") },
        pick(draft, el) {
            if (el.value) select(draft, Number(el.value));
            el.value = "";
        },
        count: () => s.rows.filter(r => r.assignment || r.mention || (r.when && r.delay <= 0)).length,
        dismissAssignment: row => change("dismiss_assignment", row.id, row.assignment.token),
        open() {
            s.open = true;
            list.el.showModal();
        },
        clearFocus: () => { s.focusId = 0; },
        async visit(row, mention = false) {
            list.el.close();
            s.focusId = 0;
            await inbox.refresh(row.id);
            if (mention && panel.current?.id === row.id) s.focusId = row.mention;
        },
        cancel: row => change("set_reminder", row.id, row.episode, 0, false, row.when),
        dismiss: row => change("acknowledge_mention", row.id, row.mention),
        local: when => deserializeDateTime(when).toLocaleString(DateTime.DATETIME_SHORT),
        colleague: (c, id) => people(c).find(u => u.id === id)?.name || _t("Sem acesso"),
        available: (c, draft) => people(c).filter(u => !draft.noteUsers?.includes(u.id)),
        suggestions(c, draft) {
            const token = mentionToken(draft.body);
            if (!token) return [];
            const part = token.slice(1).toLowerCase();
            return people(c).filter(u => !draft.noteUsers?.includes(u.id) &&
                u.name.toLowerCase().includes(part)).slice(0, 6);
        },
    };
}
