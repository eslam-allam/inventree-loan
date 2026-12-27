"""Notification helpers for in-app messages and optional email."""

from __future__ import annotations

import contextlib
import contextvars
from decimal import Decimal

from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.urls import reverse

from ..config import get_native_management_url, get_setting

_CURRENT_BASE_URL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "loan_notification_base_url", default=""
)


def set_request_base_url(base_url: str):
    """Remember the current request origin for email links."""
    return _CURRENT_BASE_URL.set((base_url or "").rstrip("/"))


def reset_request_base_url(token) -> None:
    """Restore the previous request origin."""
    try:
        _CURRENT_BASE_URL.reset(token)
    except (LookupError, ValueError):  # pragma: no cover - defensive
        pass


@contextlib.contextmanager
def request_base_url(base_url: str):
    """Temporarily use a request origin while notification emails are built."""
    token = set_request_base_url(base_url)
    try:
        yield
    finally:
        reset_request_base_url(token)


def _base_url() -> str:
    base = (
        get_setting("EMAIL_LINK_BASE", "")
        or _CURRENT_BASE_URL.get()
        or getattr(django_settings, "SITE_URL", "")
        or ""
    )
    return str(base).strip().rstrip("/")


def _absolute_url(path: str) -> str:
    if not path:
        return ""
    if path.startswith(("http://", "https://")):
        return path
    base = _base_url()
    return f"{base}{path}" if base else path


def _quantity(value) -> str:
    try:
        text = f"{Decimal(value):f}".rstrip("0").rstrip(".")
        return text or "0"
    except Exception:  # pragma: no cover - defensive
        return str(value)


def _request_item_lines(request) -> list[str]:
    if request is None:
        return []
    lines = (
        request.lines.select_related("part", "stock_item")
        .prefetch_related("allocations__stock_item")
        .order_by("pk")
    )
    output = []
    for line in lines:
        label = f"- {line.part.name}"
        if line.part.IPN:
            label += f" ({line.part.IPN})"
        label += f" — requested {_quantity(line.quantity)}"
        if line.approved_quantity and line.approved_quantity != line.quantity:
            label += f", approved {_quantity(line.approved_quantity)}"
        output.append(label)
        for allocation in line.allocations.all():
            output.append(
                f"  - {allocation.stock_item} × {_quantity(allocation.quantity)}"
            )
    return output


def _loan_item_lines(loan) -> list[str]:
    if loan is None:
        return []
    output = []
    for item in loan.items.select_related("part", "stock_item").order_by("pk"):
        label = f"- {item.part.name}"
        if item.part.IPN:
            label += f" ({item.part.IPN})"
        label += f" — quantity {_quantity(item.quantity)}"
        if item.remaining_quantity != item.quantity:
            label += f", remaining {_quantity(item.remaining_quantity)}"
        output.append(label)
    return output


def _request_email_body(request, message: str, link: str | None = None) -> str:
    parts = [message.strip()] if message else []
    parts.extend(
        [
            "",
            f"Request: {request.reference}",
            f"Status: {request.get_status_display()}",
            f"Requester: {request.requester_display}",
        ]
    )
    if request.is_external_maintenance and request.supplier_id:
        parts.append(f"Supplier: {request.supplier.name}")
        if request.maintenance_reference:
            parts.append(f"Maintenance reference: {request.maintenance_reference}")
    if request.needed_by:
        parts.append(f"Pickup: {request.needed_by:%Y-%m-%d}")
    if request.return_by:
        parts.append(f"Return by: {request.return_by:%Y-%m-%d}")
    if request.purpose:
        parts.append(f"Purpose: {request.purpose}")
    items = _request_item_lines(request)
    if items:
        parts.extend(["", "Items:", *items])
    if request.decision_notes:
        parts.extend(["", f"Notes: {request.decision_notes}"])
    if link is None:
        link = requester_request_link(request)
    if link:
        parts.extend(["", "View request:", link])
    return "\n".join(parts).strip()


def _loan_email_body(loan, message: str, link: str | None = None) -> str:
    parts = [message.strip()] if message else []
    parts.extend(
        [
            "",
            f"Loan: {loan.reference}",
            f"Status: {loan.get_status_display()}",
            f"Borrower: {loan.borrower_display}",
        ]
    )
    if loan.due_at:
        parts.append(f"Due: {loan.due_at:%Y-%m-%d}")
    items = _loan_item_lines(loan)
    if items:
        parts.extend(["", "Items:", *items])
    if link is None:
        link = loan_link(loan)
    if link:
        parts.extend(["", "View loan:", link])
    return "\n".join(parts).strip()


def _truncate(value: str, length: int = 250) -> str:
    return (value or "")[:length]


def notify_user(user, name: str, message: str, target=None, link: str = ""):
    """Create an in-app notification for a single user."""
    if user is None or target is None:
        return
    from common.models import NotificationMessage

    try:
        NotificationMessage.objects.create(
            target_content_type=ContentType.objects.get_for_model(target),
            target_object_id=str(target.pk),
            user=user,
            category="loan",
            name=_truncate(name),
            message=_truncate(message),
            link=link or None,
        )
    except Exception:  # pragma: no cover - notifications must never break a loan action
        pass


def notify_users(users, name: str, message: str, target=None, link: str = ""):
    """Create in-app notifications for a collection of users."""
    seen = set()
    for user in users:
        if user is None or user.pk in seen:
            continue
        seen.add(user.pk)
        notify_user(user, name, message, target=target, link=link)


def _unique_users(users, exclude_ids=None):
    """Return distinct active user objects for email loops."""
    excluded = set(exclude_ids or ())
    seen = set()
    result = []
    for user in users:
        if user is None or getattr(user, "pk", None) is None:
            continue
        if user.pk in seen or user.pk in excluded:
            continue
        seen.add(user.pk)
        result.append(user)
    return result


def manager_users():
    """Return active loan staff, with superusers as a fallback.

    Query ``LoanStaff`` directly instead of relying on the reverse accessor on
    the user model: InvenTree reloads plugin apps at runtime, which can drop
    reverse relations from the already-loaded User model.
    """
    from ..models import LoanStaff

    users = [
        staff.user
        for staff in LoanStaff.objects.filter(
            active=True, user__is_active=True
        ).select_related("user")
    ]
    if users:
        return users

    User = get_user_model()
    return list(User.objects.filter(is_superuser=True, is_active=True))


def _deliver_email(subject: str, body: str, from_email: str, email: str) -> None:
    """Queue one email after the surrounding database transaction commits."""

    def dispatch():
        from InvenTree.tasks import offload_task

        offload_task(
            "inventree_loan.tasks.send_email_task",
            subject,
            body,
            from_email,
            email,
            group="loan-email",
            check_duplicates=False,
        )

    if transaction.get_connection().in_atomic_block:
        transaction.on_commit(dispatch)
    else:
        dispatch()


def send_email_address(
    email: str,
    subject: str,
    message: str,
    *,
    request=None,
    loan=None,
    link: str | None = None,
):
    """Queue an email to an address, even when there is no user account."""
    email = (email or "").strip()
    if not email or not get_setting("ENABLE_EMAIL", False):
        return
    from_email = get_setting("EMAIL_FROM", "") or django_settings.DEFAULT_FROM_EMAIL
    if request is not None:
        body = _request_email_body(request, message, link=link)
    elif loan is not None:
        body = _loan_email_body(loan, message, link=link)
    else:
        body = message
    _deliver_email(subject, body, from_email, email)


def send_email(
    user,
    subject: str,
    message: str,
    *,
    request=None,
    loan=None,
    link: str | None = None,
):
    """Queue an email if the plugin and Django are configured for it."""
    if not user:
        return
    send_email_address(
        user.email,
        subject,
        message,
        request=request,
        loan=loan,
        link=link,
    )


def _public_request_link(request) -> str:
    """Public tracking URL for an anonymous requester."""
    try:
        path = reverse(
            "plugin:loan:public_request_detail", args=[request.public_token]
        )
    except Exception:  # pragma: no cover
        return ""
    return _absolute_url(path)


def staff_request_link(
    request, *, approve: bool = False, action: str = ""
) -> str:
    """Link to the native request page for loan staff, owners and approvers.

    Always uses the authenticated/native request detail page, even when the
    request was submitted anonymously.  The redirect view preserves the query
    string so ``approve=1`` opens the approval dialog and ``action=owner`` or
    ``action=facilities`` focuses and highlights the relevant approval panel.
    """
    try:
        path = reverse("plugin:loan:request_detail", args=[request.pk])
    except Exception:  # pragma: no cover
        return ""
    params = []
    if approve:
        params.append("approve=1")
    if action in {"owner", "facilities"}:
        params.append(f"action={action}")
    if params:
        path = f"{path}?{'&'.join(params)}"
    return _absolute_url(path)


def requester_request_link(request) -> str:
    """Link for the requester/borrower.

    Anonymous requesters can only use the secret public tracking page; signed
    in requesters get the native request detail page.
    """
    if request.requester_id is None:
        return _public_request_link(request)
    return staff_request_link(request)


def request_link(request) -> str:
    """Absolute URL for a request detail page.

    Kept as a requester-facing helper for backwards compatibility.  Approval
    recipients must use :func:`staff_request_link` instead so that anonymous
    requests do not send staff to the requester-only tracking page.
    """
    return requester_request_link(request)


def loan_link(loan) -> str:
    """Borrower-facing URL for a loan."""
    if loan.borrower_id is None and loan.request_id:
        return _public_request_link(loan.request)
    if loan.request_id:
        return staff_request_link(loan.request)
    try:
        path = reverse("plugin:loan:loan_detail", args=[loan.pk])
    except Exception:  # pragma: no cover
        return ""
    return _absolute_url(path)


def staff_loan_link(loan) -> str:
    """Staff-facing URL for a loan."""
    if loan.request_id:
        return staff_request_link(loan.request)
    try:
        path = get_native_management_url()
    except Exception:  # pragma: no cover
        path = reverse("plugin:loan:dashboard")
    return _absolute_url(path)


def notify_request_submitted(request):
    """Notify approvers that a new request needs attention."""
    name = f"New loan request {request.reference}"
    message = f"{request.requester_display} requested {request.item_count} item(s)."
    link = staff_request_link(request, approve=True)
    managers = _unique_users(manager_users())
    notify_users(managers, name, message, target=request, link=link)
    for user in managers:
        send_email(user, name, message, request=request, link=link)


def notify_request_decided(request):
    """Notify the requester about an approval, partial approval or rejection."""
    from ..models import LoanRequestStatus

    name = f"Loan request {request.reference} {request.get_status_display().lower()}"
    parts = [
        request.decision_notes
        or f"Your request is now {request.get_status_display()}."
    ]
    if request.status in {
        LoanRequestStatus.APPROVED,
        LoanRequestStatus.PARTIALLY_APPROVED,
    }:
        lines = list(request.lines.select_related("part"))
        approved = [
            f"{line.part.name} x {line.approved_quantity}"
            for line in lines
            if line.approved_quantity > 0
        ]
        remaining = [
            f"{line.part.name} x {line.quantity - line.approved_quantity}"
            for line in lines
            if line.approved_quantity < line.quantity
        ]
        if approved:
            parts.append("Approved: " + ", ".join(approved) + ".")
        if remaining:
            parts.append("Still awaiting approval: " + ", ".join(remaining) + ".")
    message = " ".join(parts)
    link = requester_request_link(request)
    notify_user(request.requester, name, message, target=request, link=link)
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=link,
    )


def notify_request_awaiting_responsible(request):
    """Tell the requester that owners still need to approve."""
    from .responsible import pending_owner_approvals

    name = f"Loan request {request.reference} awaiting owner approval"
    pending_parts, pending_stock = pending_owner_approvals(request)
    owners = {
        line.responsible_owner.name()
        for line in pending_parts
        if line.responsible_owner is not None
    }
    owners.update(
        allocation.stock_owner.name()
        for allocation in pending_stock
        if allocation.stock_owner is not None
    )
    owners = sorted(owners)
    parts = ["Your request has been approved for the quantities shown."]
    if owners:
        parts.append("Waiting for owner approval from: " + ", ".join(owners) + ".")
    message = " ".join(parts)
    link = requester_request_link(request)
    notify_user(request.requester, name, message, target=request, link=link)
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=link,
    )


def notify_responsible_requested(request, lines):
    """Notify responsible owners about approved lines waiting for them."""
    from .responsible import owner_users, part_approval_required

    link = staff_request_link(request, action="owner")
    grouped: dict[int, dict] = {}
    missing_owners = set()

    for line in lines:
        if not part_approval_required(line) or line.responsible_approved:
            continue
        users = owner_users(line.responsible_owner)
        if not users:
            missing_owners.add(
                line.responsible_owner.name()
                if line.responsible_owner is not None
                else str(line.part)
            )
            continue
        for user in users:
            entry = grouped.setdefault(
                user.pk, {"user": user, "parts": []}
            )
            entry["parts"].append(
                f"{line.part.name} x {line.approved_quantity}"
            )

    for entry in grouped.values():
        user = entry["user"]
        parts = ", ".join(entry["parts"])
        name = f"Approval needed for {request.reference}"
        message = f"You are responsible for: {parts}."
        notify_user(user, name, message, target=request, link=link)
        send_email(user, name, message, request=request, link=link)

    if missing_owners:
        managers = _unique_users(manager_users())
        name = f"Responsible owner missing for {request.reference}"
        message = (
            "These responsible owners have no active users and cannot approve: "
            + ", ".join(sorted(missing_owners))
            + "."
        )
        notify_users(managers, name, message, target=request, link=link)
        for user in managers:
            send_email(user, name, message, request=request, link=link)


def notify_stock_owners_requested(request, allocations):
    """Notify stock owners about allocated items waiting for approval."""
    from .responsible import owner_users, stock_approval_required

    link = staff_request_link(request, action="owner")
    grouped: dict[int, dict] = {}
    missing_owners = set()

    for allocation in allocations:
        if not stock_approval_required(allocation):
            continue
        if allocation.stock_owner_approved:
            continue
        users = owner_users(allocation.stock_owner)
        if not users:
            missing_owners.add(
                allocation.stock_owner.name()
                if allocation.stock_owner is not None
                else str(allocation.stock_item)
            )
            continue
        for user in users:
            entry = grouped.setdefault(
                user.pk, {"user": user, "items": []}
            )
            entry["items"].append(
                f"{allocation.stock_item} x {allocation.quantity}"
            )

    for entry in grouped.values():
        user = entry["user"]
        items = ", ".join(entry["items"])
        name = f"Stock approval needed for {request.reference}"
        message = f"You own allocated stock waiting for approval: {items}."
        notify_user(user, name, message, target=request, link=link)
        send_email(user, name, message, request=request, link=link)

    if missing_owners:
        managers = _unique_users(manager_users())
        name = f"Stock owner missing for {request.reference}"
        message = (
            "These stock owners have no active users and cannot approve: "
            + ", ".join(sorted(missing_owners))
            + "."
        )
        notify_users(managers, name, message, target=request, link=link)
        for user in managers:
            send_email(user, name, message, request=request, link=link)


def notify_responsible_complete(request):
    """Notify the initial approver that all responsible owners have approved."""
    name = f"Owner approval complete for {request.reference}"
    message = "All required owners have approved. The request can be prepared for pickup."
    link = staff_request_link(request)
    recipients = _unique_users(
        ([request.decided_by] if request.decided_by_id else []) + manager_users()
    )
    notify_users(recipients, name, message, target=request, link=link)
    for user in recipients:
        send_email(user, name, message, request=request, link=link)


def notify_facilities_requested(request):
    """Notify facilities approvers about a maintenance dispatch."""
    from .maintenance import facilities_group_users

    name = f"Facilities approval needed for {request.reference}"
    supplier = request.supplier.name if request.supplier_id else "the supplier"
    message = (
        f"External maintenance dispatch to {supplier} is ready for facilities approval."
    )
    link = staff_request_link(request, action="facilities")
    users = _unique_users(facilities_group_users())
    if users:
        notify_users(users, name, message, target=request, link=link)
        for user in users:
            send_email(user, name, message, request=request, link=link)
        return

    managers = _unique_users(manager_users())
    name = f"Facilities group missing for {request.reference}"
    message = (
        "No active users are available in the configured facilities approval group."
    )
    notify_users(managers, name, message, target=request, link=link)
    for user in managers:
        send_email(user, name, message, request=request, link=link)


def notify_request_awaiting_facilities(request):
    """Tell the requester that facilities approval is still needed."""
    name = f"Loan request {request.reference} awaiting facilities approval"
    supplier = request.supplier.name if request.supplier_id else "the supplier"
    message = (
        f"Your maintenance dispatch to {supplier} is approved for the listed "
        "quantities and is waiting for facilities approval."
    )
    link = requester_request_link(request)
    notify_user(request.requester, name, message, target=request, link=link)
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=link,
    )


def notify_facilities_complete(request):
    """Notify the requester and loan desk after facilities approval."""
    name = f"Facilities approved {request.reference}"
    supplier = request.supplier.name if request.supplier_id else "the supplier"
    message = (
        f"Facilities approved the maintenance dispatch to {supplier}. "
        "The request can now be prepared for pickup."
    )

    requester_link = requester_request_link(request)
    notify_user(
        request.requester,
        name,
        message,
        target=request,
        link=requester_link,
    )
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=requester_link,
    )

    staff_link = staff_request_link(request)
    staff = _unique_users(
        ([request.decided_by] if request.decided_by_id else []) + manager_users(),
        exclude_ids={request.requester_id} if request.requester_id else set(),
    )
    notify_users(staff, name, message, target=request, link=staff_link)
    for user in staff:
        send_email(user, name, message, request=request, link=staff_link)


def notify_request_cancelled(request):
    """Notify the requester that a request was cancelled."""
    name = f"Loan request {request.reference} cancelled"
    message = request.decision_notes or "Your loan request was cancelled."
    link = requester_request_link(request)
    notify_user(request.requester, name, message, target=request, link=link)
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=link,
    )


def notify_request_ready(request, pickup=None):
    """Notify the requester that the packed items are ready to collect."""
    name = f"Loan request {request.reference} is ready for pickup"
    parts = ["Your items are packed and ready to collect."]
    if pickup is not None:
        parts.append(
            f"Pickup box: {pickup.display_name} ({pickup.reference})."
        )
    if request.needed_by:
        parts.append(f"Pickup date: {request.needed_by:%Y-%m-%d}.")
    message = " ".join(parts)
    link = requester_request_link(request)
    notify_user(request.requester, name, message, target=request, link=link)
    send_email_address(
        request.requester_email_display,
        name,
        message,
        request=request,
        link=link,
    )


def notify_loan_issued(loan):
    """Notify the borrower that items have been handed out."""
    from ..models import LoanRequestStatus

    name = f"Loan {loan.reference} issued"
    message = f"{loan.item_count} item(s) due {loan.due_at:%Y-%m-%d}."
    if loan.request_id and loan.request.status == LoanRequestStatus.PARTIALLY_FULFILLED:
        message += " Some requested items were not approved or issued."
    link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=link)
    send_email_address(
        loan.notification_email, name, message, loan=loan, link=link
    )


def notify_loan_returned(loan):
    """Notify the borrower that the loan is closed."""
    name = f"Loan {loan.reference} returned"
    message = "All items have been returned. Thank you."
    link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=link)
    send_email_address(
        loan.notification_email, name, message, loan=loan, link=link
    )


def notify_loan_partially_returned(loan):
    """Notify the borrower that part of a loan has been returned."""
    name = f"Loan {loan.reference} partially returned"
    message = (
        f"Your return was recorded. {loan.remaining_quantity} unit(s) remain "
        f"on loan until {loan.due_at:%Y-%m-%d}."
    )
    link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=link)
    send_email_address(
        loan.notification_email, name, message, loan=loan, link=link
    )


def notify_loan_renewed(loan):
    """Notify the borrower about a new due date."""
    name = f"Loan {loan.reference} renewed"
    message = f"The due date is now {loan.due_at:%Y-%m-%d}."
    link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=link)
    send_email_address(
        loan.notification_email, name, message, loan=loan, link=link
    )


def notify_loan_reminder(loan, overdue: bool = False):
    """Notify the borrower about an upcoming or missed due date."""
    if overdue:
        name = f"Loan {loan.reference} is overdue"
        message = f"Please return the items as soon as possible. Due {loan.due_at:%Y-%m-%d}."
    else:
        name = f"Loan {loan.reference} is due soon"
        message = f"Please return the items by {loan.due_at:%Y-%m-%d}."
    link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=link)
    send_email_address(
        loan.notification_email, name, message, loan=loan, link=link
    )


def notify_item_lost(loan_item):
    """Notify managers and the borrower when an item is marked lost."""
    loan = loan_item.loan
    name = f"Item marked lost on {loan.reference}"
    message = f"{loan_item.part} was marked lost."

    borrower_link = loan_link(loan)
    notify_user(loan.borrower, name, message, target=loan, link=borrower_link)
    send_email_address(
        loan.notification_email,
        name,
        message,
        loan=loan,
        link=borrower_link,
    )

    staff_link = staff_loan_link(loan)
    managers = _unique_users(
        manager_users(),
        exclude_ids={loan.borrower_id} if loan.borrower_id else set(),
    )
    notify_users(managers, name, message, target=loan, link=staff_link)
    for user in managers:
        send_email(user, name, message, loan=loan, link=staff_link)
