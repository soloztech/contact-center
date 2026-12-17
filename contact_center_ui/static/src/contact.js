/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";

export class ContactButton extends Component {
    setup() {
        this.addDialog = useOwnedDialogs();
    }

    open() {
        this.addDialog(ContactDialog, { ...this.props });
    }
}
ContactButton.template = "contact_center_ui.ContactButton";
ContactButton.props = { channelId: Number, canManage: Boolean, busy: Boolean, onChanged: Function };

class ContactDialog extends Component {
    setup() {
        this.title = _t("Gerenciar contato");
        this.orm = useService("orm");
        this.addDialog = useOwnedDialogs();
        this.s = useState({ data: null, query: "", term: "", busy: false, error: "", next: null });
        onWillStart(() => this.search());
    }

    get editable() {
        const d = this.s.data;
        return this.props.canManage && d && d.can_manage && !d.locked;
    }

    async search() {
        const s = this.s;
        if (s.busy) return;
        s.busy = true;
        s.error = "";
        s.term = s.query.trim();
        try {
            s.data = await this.orm.call("cc.inbox", "contact_options", [this.props.channelId, s.term]);
        } catch {
            s.data = null;
            s.error = _t("Não foi possível consultar o vínculo. Verifique o acesso e tente novamente.");
        } finally {
            s.busy = false;
        }
    }

    create(company) {
        if (!this.editable || !this.s.data.can_create || this.s.busy) return;
        this.addDialog(FormViewDialog, {
            resModel: "res.partner",
            title: company ? _t("Criar empresa") : _t("Criar pessoa"),
            context: { default_is_company: company, default_company_type: company ? "company" : "person" },
            onRecordSaved: record => {
                const p = record.data;
                this.s.next = {
                    id: record.resId, name: p.name || p.display_name,
                    company: p.company_type === "company" || p.is_company,
                    parent: p.parent_id && p.parent_id[1], created: true,
                };
            },
        });
    }

    async save() {
        const s = this.s;
        // null: browsing, false: unlink, record: link or replace.
        if (s.busy || !this.editable || s.next === null) return;
        const id = this.props.channelId;
        s.busy = true;
        try {
            await this.orm.call("cc.inbox", "set_contact", [
                id, s.data.current ? s.data.current.id : false, s.next ? s.next.id : false,
            ]);
        } catch {
            s.data = null;
            s.next = null;
            s.error = _t("O vínculo não foi confirmado. Consulte novamente antes de repetir.");
            return;
        } finally {
            s.busy = false;
        }
        this.props.close();
        await this.props.onChanged(id);
    }
}
ContactDialog.template = "contact_center_ui.ContactDialog";
ContactDialog.components = { Dialog };
ContactDialog.props = { ...ContactButton.props, close: Function };
