import { Component, onWillStart, onWillDestroy, proxy, useProps } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";
import { _t } from "@web/core/l10n/translation";

export class CatchWeightDashboard extends Component {
    static template = "gt_catch_weight_inventory.Dashboard";
    props = useProps(standardActionServiceProps);

    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.state = proxy({ loading: true, error: "", data: null, filters: {}, options: {}, offset: 0,
            exportReport: "stock", page: null });
        this.registerKind = this.props.action?.params?.identity_kind || "all";
        this.state.filters.identity_kind = this.registerKind;
        this.generation = 0;
        this.pageGeneration = 0;
        this.alive = true;
        onWillDestroy(() => { this.alive = false; this.generation++; });
        onWillStart(() => this.load());
    }

    async load() {
        const generation = ++this.generation;
        this.state.loading = true;
        this.state.error = "";
        this.state.data = null;
        this.state.page = null;
        this.state.offset = 0;
        try {
            const filters = { ...this.state.filters };
            const data = await this.orm.call("gt.cw.dashboard", "get_dashboard", [filters]);
            const options = await this.orm.call("gt.cw.dashboard", "get_filter_options", [data.filters.company_id]);
            if (this.alive && generation === this.generation) {
                this.state.data = data;
                this.state.filters = { ...data.filters };
                this.state.options = options;
            }
        } catch (error) {
            if (this.alive && generation === this.generation) {
                this.state.error = error.data?.message || error.message || _t("Report could not be loaded.");
            }
        } finally {
            if (this.alive && generation === this.generation) { this.state.loading = false; }
        }
    }

    changeFilter(event) {
        const key = event.target.name;
        const value = event.target.value;
        this.state.filters[key] = key.endsWith("_id") ? (Number(value) || false) : value;
        if (key === "company_id") {
            this.state.filters = { company_id: Number(value), identity_kind: this.registerKind };
            this.load();
        }
    }

    reset() { this.state.filters = { identity_kind: this.registerKind }; this.load(); }
    selectStock(dimension, id) {
        if (!id) { return; }
        this.state.filters[dimension + "_id"] = id;
        return this.load();
    }
    showDiscrepancies() { this.state.filters.discrepancies_only = true; return this.load(); }
    changeExport(event) { this.state.exportReport = event.target.value; }
    number(value) { return value === null || value === undefined ? _t("Unknown") : value.toLocaleString(undefined, {maximumFractionDigits: 2}); }
    weight(value) { return value === null || value === undefined ? _t("Unknown") : this.number(value * this.state.data.factor); }
    open(key) { return this.action.doAction(this.state.data.actions[key]); }
    openLedger(id) { return this.action.doAction({ type: "ir.actions.act_window", res_model: "gt.cw.ledger", res_id: id, views: [[false, "form"]] }); }
    async page(delta) {
        const generation = this.generation;
        const pageGeneration = ++this.pageGeneration;
        const offset = Math.max(0, this.state.offset + delta);
        try {
            const page = await this.orm.call("gt.cw.dashboard", "get_stock_register", [this.state.data.filters, offset, 100]);
            if (this.alive && generation === this.generation && pageGeneration === this.pageGeneration) {
                this.state.page = page;
                this.state.offset = offset;
            }
        } catch (error) {
            if (this.alive && generation === this.generation && pageGeneration === this.pageGeneration) {
                this.notification.add(error.data?.message || error.message, { type: "danger" });
            }
        }
    }
    async exportCsv() {
        try {
            const result = await this.orm.call("gt.cw.dashboard", "export_csv", [this.state.exportReport, this.state.data.filters]);
            const url = URL.createObjectURL(new Blob([result.content], { type: "text/csv;charset=utf-8" }));
            const link = document.createElement("a");
            link.href = url;
            link.download = result.filename;
            link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (error) { this.notification.add(error.data?.message || error.message, { type: "danger" }); }
    }
}
registry.category("actions").add("gt_cw_dashboard", CatchWeightDashboard);
