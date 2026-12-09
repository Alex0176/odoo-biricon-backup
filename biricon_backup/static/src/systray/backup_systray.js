/** @odoo-module **/
// SPDX-License-Identifier: AGPL-3.0-or-later
import { Component, onWillStart, onWillUnmount, useState } from "@odoo/owl";
import { Dropdown } from "@web/core/dropdown/dropdown";
import { DropdownItem } from "@web/core/dropdown/dropdown_item";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";

const ACTIVE = ["laeuft", "uebertragen", "test"];

export class BackupSystray extends Component {
    static template = "biricon_backup.BackupSystray";
    static components = { Dropdown, DropdownItem };
    static props = {};

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.state = useState({ info: false });
        onWillStart(() => this.load());
        this.timer = setInterval(() => this.load(), 60000);
        // a hidden tab asks nothing; coming back to it refreshes at once
        this.onVisible = () => {
            if (!document.hidden) {
                this.load();
            }
        };
        document.addEventListener("visibilitychange", this.onVisible);
        onWillUnmount(() => {
            clearInterval(this.timer);
            clearTimeout(this.fast);
            document.removeEventListener("visibilitychange", this.onVisible);
        });
    }

    async load() {
        if (document.hidden) {
            return;
        }
        try {
            this.state.info = await this.orm.silent.call("biricon.backup.plan", "backup_systray", []);
        } catch {
            this.state.info = false; // never disturb the web client
        }
        // while something is going on, look more often
        if (this.state.info && ACTIVE.includes(this.state.info.state) && !this.fast) {
            this.fast = setTimeout(() => {
                this.fast = null;
                this.load();
            }, 15000);
        }
    }

    get title() {
        return _t("Backup: %s", this.state.info.text);
    }

    isActive(state) {
        return ACTIVE.includes(state);
    }

    open(item) {
        this.action.doAction(item.action);
    }

    openDashboard() {
        this.action.doAction(this.state.info.dashboard);
    }
}

registry.category("systray").add("biricon_backup.systray", { Component: BackupSystray }, { sequence: 28 });
