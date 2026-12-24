/** @odoo-module **/

import { Component, useRef, useState } from "@odoo/owl";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

export class Communication extends Component {
    setup() {
        this.orm = useService("orm");
        this.dialog = useRef("dialog");
        this.s = useState({ busy: false });
        this.status = {
            online: _t("Online"), offline: _t("Offline"), typing: _t("Digitando…"),
            recording: _t("Gravando áudio…"), paused: _t("Atividade pausada"),
            unknown: _t("Sem informação de presença"),
        };
    }

    has(feature) {
        return this.props.conversation.box.communication.features.includes(feature);
    }

    get incoming() {
        return this.props.messages.filter(m => m.direction === "in" && m.quotable && !m.revoked).reverse();
    }

    describe(msg) {
        return [msg.stamp, msg.author, (msg.body || msg.media?.name || _t("Mídia")).slice(0, 80)]
            .filter(Boolean).join(" · ");
    }

    open() {
        Object.assign(this.s, { visible: true, message: "", labels: null, note: "", error: "", pending: null });
        this.dialog.el.showModal();
    }

    confirmRead() {
        const msg = this.incoming.find(m => m.id === Number(this.s.message));
        if (msg) this.s.pending = { action: "seen", value: msg.id, name: this.describe(msg) };
    }

    confirmLabel(item) {
        this.s.pending = {
            action: item.remote ? "import_label" : "labels_add",
            value: { id: item.id, stamp: this.s.labels.stamp },
            name: item.name,
        };
    }

    async run(action, value = null) {
        const s = this.s;
        if (s.busy || this.props.busy) return;
        const c = this.props.conversation;
        Object.assign(s, { busy: true, error: "", note: "", pending: null, labels: null });
        try {
            const result = await this.orm.call("cc.inbox", "whatsapp_communication",
                [c.id, c.destination, c.box.communication.token, action, value]);
            if (action === "presence") s.note = _t("Último estado conhecido") + " · " + this.status[result];
            else if (action === "labels") s.labels = result;
            else if (action === "import_label") s.note = _t("Marcador adicionado à conversa no Odoo.");
            else if (action === "labels_add") s.note = _t("Etiqueta confirmada no WhatsApp.");
            else if (action === "seen") {
                s.message = "";
                s.note = _t("Pedido de leitura aceito pela WAHA.");
            } else s.note = _t("Sinal aceito pela WAHA.") + " " + this.status[action];
        } catch (error) {
            s.error = error.data?.message || _t("Sem confirmação. Confira o WhatsApp antes de repetir.");
        } finally {
            s.busy = false;
        }
    }
}
Communication.template = "contact_center_ui.Communication";
Communication.props = { conversation: Object, messages: Array, busy: Boolean };
