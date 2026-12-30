/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { maxSend } from "./media";
import { Dialog } from "@web/core/dialog/dialog";
import { Pager } from "@web/core/pager/pager";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

export class ForwardDialog extends Component {
    setup() {
        this.orm = useService("orm");
        this.notify = useService("notification");
        this.title = _t("Encaminhar uma cópia");
        this.s = useState({ query: "", term: "", page: null, target: null, busy: false, error: "" });
        onWillStart(() => this.search());
    }

    async search(offset = 0) {
        const s = this.s;
        if (s.busy) return;
        s.busy = true;
        s.error = "";
        s.term = s.query.trim();
        try {
            const page = await this.orm.call("cc.inbox", "get_panel", [
                false, { view: "mine", query: s.term }, offset,
            ]);
            const media = this.props.message.media;
            const kind = media?.kind === "pdf" ? "file" : media?.kind || "text";
            const boxes = new Map(page.boxes.filter(b => b.mode === "live" && b.provider === this.props.provider
                && b.capabilities?.includes("forward")
                && b.capabilities.includes(kind) && (!media || media.size <= maxSend(b))).map(b => [b.id, b]));
            const choices = page.conversations
                .filter(r => r.id !== this.props.source && boxes.has(r.box_id)
                    && !r.read_only && !r.blocked && r.destination)
                .map(r => ({
                    id: r.id, name: r.contact?.name || r.name, box_id: r.box_id,
                    source_revision: this.props.sourceRevision, route_revision: boxes.get(r.box_id).route_revision,
                    box: boxes.get(r.box_id).name, group: r.kind === "group", destination: r.destination,
                    label: r.destination_label || r.destination,
                }));
            s.page = { choices, offset: page.offset, limit: page.limit, total: page.total };
        } catch {
            s.page = null;
            s.error = _t("Não foi possível consultar os destinos.");
        } finally {
            s.busy = false;
        }
    }

    async confirm() {
        const { source, message, requestKey, close } = this.props;
        const s = this.s;
        if (s.busy || !s.target) return;
        s.busy = true;
        try {
            await this.orm.call("cc.inbox", "forward_message", [
                source, message.id, message.body, message.media?.id || false, s.target, requestKey,
            ]);
            this.notify.add(_t("Encaminhamento registrado. Confira a entrega no destino."), { type: "success" });
        } catch (error) {
            this.notify.add(error.data?.message ||
                _t("Encaminhamento incerto. Confira o destino antes de repetir."), { type: "warning", sticky: true });
        } finally {
            close();
        }
    }
}
ForwardDialog.template = "contact_center_ui.ForwardDialog";
ForwardDialog.components = { Dialog, Pager };
ForwardDialog.props = { source: Number, provider: String, sourceRevision: String, message: Object, requestKey: String, close: Function };
