/** @odoo-module **/

import { Component, onWillStart, onWillDestroy, onWillUnmount, useExternalListener, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

class Pairing extends Component {
    setup() {
        this.orm = useService("orm");
        this.state = useState({
            options: [], id: 0, status: "", url: "", busy: false, warning: "",
        });
        this.labels = {
            STOPPED: _t("Sessão parada. Peça ao administrador para iniciá-la."),
            STARTING: _t("Sessão iniciando. Verifique novamente em instantes."),
            SCAN_QR_CODE: _t("Aguardando leitura do QR Code."),
            WORKING: _t("Aparelho conectado."),
            MISMATCH: _t("A conta conectada não é a esperada. Avise o administrador."),
            FAILED: _t("Falha na sessão. Consulte o administrador."),
        };
        this.generation = 0;
        onWillStart(async () => {
            try {
                const options = await this.orm.call("cc.inbox", "pair_options", []);
                this.state.options = options;
                if (options.length === 1) {
                    this.state.id = options[0].id;
                }
            } catch {
                this.state.warning = _t("Não foi possível consultar as conexões autorizadas.");
            }
        });
        useExternalListener(document, "visibilitychange", () => {
            if (document.hidden) {
                this.clear();
            }
        });
        useExternalListener(window, "pagehide", () => this.clear());
        onWillUnmount(() => this.clear());
        onWillDestroy(() => this.clear());
    }

    // Ignore late responses, including a status check still running when the code expires.
    clear(status = "", warning = "") {
        this.generation++;
        clearTimeout(this.expiry);
        clearInterval(this.poll);
        if (this.request) {
            this.request.abort();
            this.request = null;
        }
        if (this.state.url) {
            URL.revokeObjectURL(this.state.url);
        }
        Object.assign(this.state, { status, warning, url: "", busy: false });
    }

    select(event) {
        this.clear();
        this.state.id = Number(event.target.value);
    }

    async verify() {
        const s = this.state;
        if (!s.id || s.busy || document.hidden) {
            return;
        }
        const generation = this.generation;
        s.busy = true;
        try {
            const status = await this.orm.call("cc.inbox", "pair_status", [s.id]);
            if (generation !== this.generation) {
                return;
            }
            if (!Object.prototype.hasOwnProperty.call(this.labels, status)) {
                this.unavailable();
            } else if (status !== "SCAN_QR_CODE") {
                this.clear(status);
            } else {
                s.status = status;
                s.warning = "";
            }
        } catch {
            if (generation === this.generation) {
                this.unavailable();
            }
        } finally {
            if (generation === this.generation) {
                s.busy = false;
            }
        }
    }

    unavailable() {
        this.clear("", _t("Conexão indisponível ou acesso revogado. Verifique novamente."));
    }

    async showCode() {
        const s = this.state;
        if (s.status !== "SCAN_QR_CODE" || !s.id || s.busy || document.hidden) {
            return;
        }
        this.clear("SCAN_QR_CODE");
        const generation = this.generation;
        this.request = new AbortController();
        s.busy = true;
        try {
            const response = await fetch("/contact-center/pair/" + s.id + "/qr", {
                method: "GET", headers: { "X-Requested-With": "XMLHttpRequest", Accept: "image/png" },
                mode: "same-origin", credentials: "same-origin", cache: "no-store",
                redirect: "error", signal: this.request.signal,
            });
            if (!response.ok || response.headers.get("Content-Type")?.split(";")[0] !== "image/png") {
                throw new Error("Invalid QR response");
            }
            const png = await response.blob();
            if (generation !== this.generation || document.hidden) {
                return;
            }
            s.url = URL.createObjectURL(png);
            this.expiry = setTimeout(() => {
                this.clear("", _t("QR Code ocultado por segurança. Verifique a conexão."));
            }, 20000);
            this.poll = setInterval(() => this.verify(), 5000);
        } catch {
            if (generation === this.generation) {
                this.unavailable();
            }
        } finally {
            if (generation === this.generation) {
                this.request = null;
                s.busy = false;
            }
        }
    }
}

Pairing.template = "contact_center_waha_manager.Pairing";
registry.category("actions").add("contact_center_waha_manager.pairing", Pairing);
