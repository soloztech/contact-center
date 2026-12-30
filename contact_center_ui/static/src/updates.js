/** @odoo-module **/

// Unlike a receipt, a list hint never changes an existing bubble. A mixed
// batch, a visibility change, or an unknown event must take the full path.
export function mergeRefresh(pending, incoming) {
    if (!incoming) return pending;
    return !pending || incoming === pending ? incoming : "full";
}

export function unchangedThread(before, after, messages) {
    return Boolean(before && after && before.latest_id && messages.at(-1)?.id === before.latest_id &&
        before.box?.provider === after.box?.provider && before.box?.route_revision === after.box?.route_revision &&
        ["id", "box_id", "episode_id", "member", "latest_id", "preview", "mode", "blocked",
            "destination", "group_mode"].every(key => before[key] === after[key]));
}

export function shortcut(event) {
    if (!event.altKey || event.shiftKey || event.metaKey || event.ctrlKey ||
        event.isComposing || event.defaultPrevented || event.repeat) return;
    return { b: "list", h: "history", m: "composer", l: "alerts" }[event.key.toLowerCase()];
}
