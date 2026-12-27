import React from "react";
import * as ReactDOMClient from "react-dom/client";
import * as MantineCore from "@mantine/core";
import "@mantine/core/styles.css";

window.React = React;
window.MantineCore = MantineCore;
window.__apiCalls = [];

function ownerRequestDetail() {
    return {
        pk: 13,
        reference: "REQ-2026-0013",
        status: "responsible_approval",
        status_display: "Awaiting owner approval",
        requester: "E2E Requester",
        requester_id: null,
        requester_email: "e2e_requester@example.test",
        signature: "",
        public_token: "",
        track_url: "",
        request_url: "/web/plugin/loan/requests/13",
        receipt_url: "/plugin/loan/requests/13/receipt/",
        purpose: "E2E owner approval",
        needed_by: null,
        return_by: null,
        notes: "",
        decision_notes: "",
        custom_fields: [],
        is_external_maintenance: false,
        supplier: null,
        supplier_name: "",
        supplier_email: "",
        supplier_phone: "",
        maintenance_reference: "",
        recipient: "E2E Requester",
        recipient_email: "e2e_requester@example.test",
        facilities_approval_required: false,
        facilities_approval_pending: false,
        facilities_approved_at: null,
        facilities_approved_by: "",
        facilities_notes: "",
        can_approve_facilities: false,
        can_edit_maintenance: false,
        decided_by: "",
        decided_at: null,
        created: "2026-12-27T12:00:00Z",
        item_count: 1,
        total_quantity: 1,
        approved_quantity: 1,
        is_fully_approved: true,
        is_fully_allocated: true,
        responsible_approval_required: true,
        responsible_approval_complete: false,
        responsible_total_count: 1,
        responsible_pending_count: 1,
        part_approval_total_count: 1,
        part_approval_pending_count: 1,
        stock_approval_total_count: 0,
        stock_approval_pending_count: 0,
        loan_pk: null,
        loan_reference: "",
        loan_status: "",
        loan_status_display: "",
        loan_returned_at: null,
        pickup: null,
        can_approve: false,
        can_handout: false,
        can_mark_ready: false,
        can_cancel: false,
        can_checkout: false,
        url: "/plugin/loan/requests/13/",
        lines: [
            {
                pk: 101,
                part: 1,
                part_name: "E2E Part Tmp",
                ipn: "E2E-TMP-1",
                part_url: "/web/part/1/",
                stock_item: null,
                stock_item_label: "",
                stock_item_url: "",
                quantity: 1,
                approved_quantity: 1,
                notes: "",
                allocations: [
                    {
                        pk: 201,
                        stock_item: 1,
                        stock_item_label: "5 x E2E Part Tmp @ E2E Shelf",
                        stock_item_serial: "",
                        stock_item_url: "/web/stock/item/1/",
                        location: "E2E Shelf",
                        quantity: 1,
                        stock_owner: "",
                        stock_owner_name: "",
                        stock_owner_type: "",
                        stock_owner_required: false,
                        stock_owner_approved: false,
                        stock_owner_pending: false,
                        stock_owner_approved_by: "",
                        stock_owner_approved_at: null,
                        stock_owner_notes: "",
                        can_approve_stock_owner: false
                    }
                ],
                allocated_quantity: 1,
                unallocated_quantity: 0,
                is_fully_allocated: true,
                available_stock: 5,
                responsible_owner: "e2e_owner_tmp",
                responsible_owner_name: "e2e_owner_tmp",
                responsible_owner_type: "user",
                responsible_required: true,
                responsible_approved: false,
                responsible_pending: true,
                responsible_approved_by: "",
                responsible_approved_at: null,
                responsible_notes: "",
                can_approve_responsible: true
            }
        ]
    };
}

function facilitiesRequestDetail() {
    const base = ownerRequestDetail();
    return {
        ...base,
        pk: 14,
        reference: "REQ-2026-0014",
        status: "facilities_approval",
        status_display: "Awaiting facilities approval",
        requester: "E2E Maintenance Requester",
        requester_email: "e2e_maint@example.test",
        purpose: "E2E facilities approval",
        is_external_maintenance: true,
        supplier: 22,
        supplier_name: "E2E Supplier Tmp",
        supplier_email: "e2e_supplier@example.test",
        supplier_phone: "",
        maintenance_reference: "E2E-REF",
        facilities_approval_required: true,
        facilities_approval_pending: true,
        can_approve_facilities: true,
        can_edit_maintenance: true,
        responsible_approval_required: false,
        responsible_approval_complete: true,
        responsible_total_count: 0,
        responsible_pending_count: 0,
        part_approval_total_count: 0,
        part_approval_pending_count: 0,
        lines: [
            {
                ...base.lines[0],
                responsible_owner: "",
                responsible_owner_name: "",
                responsible_owner_type: "",
                responsible_required: false,
                responsible_pending: false,
                can_approve_responsible: false
            }
        ]
    };
}

function requestRow(pk, reference, status, statusDisplay, needsApproval) {
    return {
        pk,
        reference,
        status,
        status_display: statusDisplay,
        requester: needsApproval ? "E2E Requester" : "Other Requester",
        requester_id: null,
        requester_email: "requester@example.test",
        public_token: "",
        track_url: "",
        request_url: `/web/plugin/loan/requests/${pk}`,
        purpose: "E2E request",
        needed_by: null,
        return_by: null,
        created: "2026-12-27T12:00:00Z",
        decided_at: null,
        is_external_maintenance: false,
        supplier_name: "",
        recipient: "Requester",
        item_count: 1,
        total_quantity: 1,
        approved_quantity: 1,
        allocated_quantity: 1,
        is_fully_approved: true,
        is_fully_allocated: true,
        loan_pk: null,
        loan_reference: "",
        loan_status: "",
        loan_status_display: "",
        loan_returned_at: null,
        pickup: null,
        can_approve: false,
        can_handout: false,
        can_mark_ready: false,
        can_cancel: true,
        can_checkout: false,
        needsApproval
    };
}

const requests = [
    requestRow(13, "REQ-2026-0013", "responsible_approval", "Awaiting owner approval", true),
    requestRow(99, "REQ-2026-0099", "pending", "Pending approval", false)
];

const stats = {
    pending_requests: 1,
    responsible_approval_requests: 1,
    facilities_approval_requests: 0,
    approved_requests: 0,
    partially_approved_requests: 0,
    ready_for_pickup_requests: 0,
    active_loans: 0,
    overdue_loans: 0,
    due_soon_loans: 0,
    returned_this_month: 0,
    needs_my_approval_requests: 1,
    is_manager: false,
    can_approve: false,
    can_handout: false,
    can_manage_staff: false,
    can_request: true,
    role: "requester",
    public_request_url: "/plugin/loan/request/"
};

const api = {
    get(url) {
        window.__apiCalls.push({ method: "GET", url });
        if (url === "/plugin/loan/api/stats/") {
            return Promise.resolve({ data: stats });
        }
        if (url.startsWith("/plugin/loan/api/requests/")) {
            const match = url.match(/\/plugin\/loan\/api\/requests\/(\d+)\/$/);
            if (match) {
                const pk = Number(match[1]);
                return Promise.resolve({
                    data: pk === 14 ? facilitiesRequestDetail() : ownerRequestDetail()
                });
            }
            const parsed = new URL(url, window.location.origin);
            const approval = parsed.searchParams.get("approval");
            const rows =
                approval === "needs_me"
                    ? requests.filter((row) => row.needsApproval)
                    : requests;
            return Promise.resolve({
                data: { results: rows, total: rows.length, limit: 25, offset: 0 }
            });
        }
        if (url.startsWith("/plugin/loan/api/loans/")) {
            return Promise.resolve({ data: { results: [], total: 0 } });
        }
        if (url.startsWith("/plugin/loan/api/events/")) {
            return Promise.resolve({ data: { results: [], total: 0 } });
        }
        return Promise.resolve({ data: { results: [], total: 0 } });
    },
    post(url, data) {
        window.__apiCalls.push({ method: "POST", url, data });
        return Promise.resolve({ data: {} });
    }
};

const context = {
    api,
    navigate(url) {
        window.__navigated = url;
    },
    context: {
        request_url: "/plugin/loan/request/",
        requests_url: "/plugin/loan/requests",
        loans_url: "/plugin/loan/loans",
        management_url: "/web/plugin/loan/management"
    }
};

const module = await import("../../inventree_loan/static/admin.js");
const isRequestPage = /\/plugin\/loan\/requests\/\d+/.test(window.location.pathname);
const page = isRequestPage ? module.renderRequestPage(context) : module.renderLoanPage(context);
const root = ReactDOMClient.createRoot(document.getElementById("root"));
root.render(React.createElement(MantineCore.MantineProvider, null, page));
