import { _t } from "@web/core/l10n/translation";
import { patch } from "@web/core/utils/patch";
import { registry } from "@web/core/registry";
import { StateSelectionField } from "@web/views/fields/state_selection/state_selection_field";

// The field the server hands the flow over in, and what a stage of the flow's own is
// called in it. The server writes the same string.
const FLOW_FIELD = "approval_status_options";
const STAGE_KEY = "awf-stage-";

/**
 * The flow this control draws, or null where it draws none: the rows the server worked
 * out in `approval_status_options`, once it is this control's own field they belong to.
 * A form drawing a second status of its own keeps its own list on that one.
 */
function flowOf(control) {
    const flow = control.props.record.data[FLOW_FIELD];
    if (!flow || flow.field !== control.props.name || !flow.values?.length) {
        return null;
    }
    return flow;
}

function isFlowStage(value) {
    return typeof value === "string" && value.startsWith(STAGE_KEY);
}

// Each of these is built afresh for every prototype it is put on, because `patch` makes
// the object it is given the skeleton `super` resolves through. One object handed to two
// prototypes therefore ends up resolving `super` through whichever was patched last —
// which, for a control and the control it derives from, is the patched property itself,
// and the form dies of infinite recursion the moment it draws.

// What a control that writes its own list of statuses draws instead: the stages of the
// configured flow, the document's own statuses and the flow's own together, in flow
// order. Put on every such control, because each of them writes its own.
//
// Odoo's Task pill is why this exists. `ProjectTaskStateSelection.options` spells the
// six states out, drops Waiting from the list outright, offers nothing but Cancelled
// and Done once a task is Waiting, and can know nothing of a stage somebody configured.
const listing = () => ({
    get options() {
        const flow = flowOf(this);
        return flow ? flow.values.map((row) => [row.value, row.label]) : super.options;
    },

    get label() {
        const flow = flowOf(this);
        const row = flow?.values.find((item) => item.value === this.currentValue);
        return row ? row.label : super.label;
    },

    // A stage of the flow's own has no colour of the document type's to draw it in, so
    // it takes the one the approval is in.
    statusColor(value) {
        return isFlowStage(value) ? this.approvalColor("o_status_") : super.statusColor(value);
    },
});

// Drawn by a control that draws an icon rather than a dot — the Task pill — where a
// stage of the flow's own has no icon of the document type's.
const iconListing = () => ({
    stateIcon(value) {
        return isFlowStage(value) ? "o_status" : super.stateIcon(value);
    },
});

// And the shape of such a pill while it is closed on one of those stages.
const togglerListing = () => ({
    getTogglerClass(value) {
        if (!isFlowStage(value)) {
            return super.getTogglerClass(value);
        }
        return `o_state_button btn rounded-pill ${this.approvalColor("btn-outline-")}`;
    },
});

// What only the control every other one derives from needs: none of them write these,
// so putting them here puts them on all of them, once.
const engine = () => ({
    // A stage of the flow's own is where the document is, whatever its own status still
    // reads: that status is somewhere the document was left behind on the way here.
    get currentValue() {
        return flowOf(this)?.current || super.currentValue;
    },

    approvalColor(prefix) {
        const state = this.props.record.data.approva_state;
        if (state === "approved") {
            return prefix + (prefix === "o_status_" ? "green" : "success");
        }
        if (state === "pending") {
            return prefix + (prefix === "o_status_" ? "yellow" : "warning");
        }
        return prefix === "o_status_" ? "" : prefix + "secondary";
    },

    async updateRecord(value) {
        const flow = flowOf(this);
        const row = flow?.values.find((item) => item.value === value);
        if (row?.transition) {
            // A row the flow leads to is taken by the flow, so the same thing happens as
            // when the header button is pressed: the approval is recorded, and a step
            // that asks a decision opens its wizard. Before the refusal below, because a
            // step that clears an approval is how a status behind one is reached.
            return this.pressFlowStep(row.transition);
        }
        if (row?.blocked) {
            // The engine would refuse this on save. Said here instead, so the control
            // never shows a status as set that the document was never put into.
            this.env.services.notification.add(row.blocked, { type: "warning" });
            return;
        }
        if (isFlowStage(value)) {
            this.env.services.notification.add(
                _t("There is no step from here to %s.", row ? row.label : value),
                { type: "warning" },
            );
            return;
        }
        return super.updateRecord(value);
    },

    async pressFlowStep(transitionId) {
        const record = this.props.record;
        // The engine reads the document back from the database, so anything still being
        // edited has to land there first; and the call travels the same road as a button
        // written into the arch, because that is what completes the action it hands back.
        if (!(await record.save())) {
            return;
        }
        await this.env.services.action.doActionButton({
            type: "object",
            resModel: record.resModel,
            resId: record.resId,
            name: "action_approval_transition",
            context: { ...record.context, approval_transition_id: transitionId },
            onClose: () => record.load(),
        });
    },
});

const patched = new WeakSet();

function patchStatusControls() {
    for (const [, definition] of registry.category("fields").getEntries()) {
        const Control = definition?.component;
        if (!Control || patched.has(Control)) {
            continue;
        }
        if (Control !== StateSelectionField
            && !(Control.prototype instanceof StateSelectionField)) {
            continue;
        }
        patched.add(Control);
        patch(Control.prototype, listing());
        if ("stateIcon" in Control.prototype) {
            patch(Control.prototype, iconListing());
        }
        if ("getTogglerClass" in Control.prototype) {
            patch(Control.prototype, togglerListing());
        }
    }
}

patch(StateSelectionField.prototype, engine());
patchStatusControls();
// A control registered after this file runs — the order of the bundle is not ours to
// depend on — is patched as it arrives.
registry.category("fields").addEventListener("UPDATE", patchStatusControls);
