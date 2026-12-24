/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { Dialog } from "@web/core/dialog/dialog";
import { _t } from "@web/core/l10n/translation";
import { useOwnedDialogs, useService } from "@web/core/utils/hooks";
import { FormViewDialog } from "@web/views/view_dialogs/form_view_dialog";
import { CommercialDocuments } from "./documents";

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

export class ContactDialog extends Component {
    setup() {
        this.title = _t("Gerenciar contato");
        this.orm = useService("orm");
        this.addDialog = useOwnedDialogs();
        this.s = useState({
            data: null, query: "", term: "", busy: false, error: "",
            // The first record stays in the dialog while we choose its counterpart.
            anchor: null, other: null, target: false, created: false, removing: false,
        });
        onWillStart(() => this.search());
    }

    get editable() {
        const d = this.s.data;
        return this.props.canManage && d && d.can_manage && !d.locked;
    }

    get person() {
        return this.s.anchor.company ? this.s.other : this.s.anchor;
    }

    get company() {
        return this.s.anchor.company ? this.s.anchor : this.s.other;
    }

    get pairing() {
        return this.s.other && !this.person.parent_id;
    }

    get choosing() {
        const s = this.s;
        return !s.removing && !s.other && (!s.anchor ||
            (s.data.can_write && (s.anchor.company || !s.anchor.parent_id)));
    }

    async search() {
        const s = this.s;
        if (s.busy) return;
        s.busy = true;
        s.error = "";
        s.term = s.query.trim();
        try {
            const data = await this.orm.call("cc.inbox", "contact_options", [
                this.props.channelId, s.term, s.anchor?.id || false,
            ]);
            if (s.data && s.data.current?.id !== data.current?.id) {
                this.reset();
                s.error = _t("O vínculo mudou. Confira o contato atual antes de continuar.");
            }
            if (s.anchor) s.anchor = data.anchor;
            s.data = data;
        } catch {
            this.reset();
            s.data = null;
            s.error = _t("Não foi possível consultar o vínculo. Verifique o acesso e tente novamente.");
        } finally {
            s.busy = false;
        }
    }

    reset() {
        Object.assign(this.s, { anchor: null, other: null, query: "", term: "",
            target: false, removing: false, created: false, error: "" });
    }

    choose(p, created = false) {
        const s = this.s;
        s.error = "";
        if (!s.anchor) {
            s.anchor = p;
            s.target = p.id;
            s.created = created;
            s.query = "";
            return this.search();
        }
        if (p.company === s.anchor.company ||
            (!p.company && p.parent_id && p.parent_id !== s.anchor.id)) {
            s.error = _t("Cadastro salvo, mas incompatível com a seleção. Confira a pessoa e a empresa.");
            return;
        }
        s.other = p;
        s.created = s.created || created;
    }

    back() {
        if (this.s.other) {
            this.s.other = null;
            this.s.target = this.s.anchor.id;
            this.s.error = "";
            return;
        }
        this.reset();
        return this.search();
    }

    create(company) {
        if (!this.editable || !this.s.data.can_create || this.s.busy) return;
        this.addDialog(FormViewDialog, {
            resModel: "res.partner",
            title: company ? _t("Criar empresa") : _t("Criar pessoa"),
            context: { default_is_company: company, default_company_type: company ? "company" : "person" },
            onRecordSaved: record => {
                const p = record.data;
                return this.choose({
                    id: record.resId, name: p.name || p.display_name,
                    company: Boolean(p.company_type === "company" || p.is_company),
                    parent: p.parent_id && p.parent_id[1], parent_id: p.parent_id && p.parent_id[0],
                }, true);
            },
        });
    }

    async save() {
        const s = this.s;
        if (s.busy || !this.editable || (!s.anchor && !s.removing)) return;
        s.busy = true;
        const id = this.props.channelId;
        try {
            const selected = s.target === s.anchor?.id ? s.anchor : s.other;
            await this.orm.call("cc.inbox", "set_contact", [
                id, s.data.current?.id || false, s.removing ? false : s.target,
                this.pairing ? this.person.id : false, this.pairing ? this.company.id : false,
                !s.removing && selected && !selected.company ? selected.parent_id || false : null,
            ]);
        } catch (error) {
            s.error = error.data?.message || _t("O vínculo não foi confirmado. Volte e confira os cadastros.");
            return;
        } finally {
            s.busy = false;
        }
        this.props.close();
        await this.props.onChanged(id);
    }
}
ContactDialog.template = "contact_center_ui.ContactDialog";
ContactDialog.components = { Dialog, CommercialDocuments };
ContactDialog.props = { ...ContactButton.props, close: Function };
