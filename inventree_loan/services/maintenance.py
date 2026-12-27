"""External maintenance and facilities approval helpers."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..config import (
    get_facilities_group,
    require_facilities_approval,
)
from ..models import LoanEvent, LoanEventType, LoanRequest, LoanRequestStatus


def facilities_group_users() -> list:
    """Return active users in the configured facilities group."""
    group = get_facilities_group()
    if group is None:
        return []
    return list(group.user_set.filter(is_active=True))


def user_can_approve_facilities(user) -> bool:
    """Return True when the user belongs to the facilities group."""
    if not user or not user.is_authenticated:
        return False
    group = get_facilities_group()
    if group is None:
        return False
    return group.user_set.filter(pk=user.pk, is_active=True).exists()


def facilities_approval_required(request: LoanRequest) -> bool:
    """Return True when this maintenance request needs facilities approval."""
    return bool(
        require_facilities_approval()
        and request.is_external_maintenance
        and request.supplier_id
    )


def facilities_approval_pending(request: LoanRequest) -> bool:
    """Return True when facilities approval is still outstanding."""
    return facilities_approval_required(request) and not request.facilities_approved_at


def reset_facilities_approval(request: LoanRequest) -> None:
    """Clear a previous facilities decision."""
    if not request.facilities_approved_at:
        return
    request.facilities_approved_at = None
    request.facilities_approved_by = None
    request.facilities_notes = ""
    request.save(
        update_fields=[
            "facilities_approved_at",
            "facilities_approved_by",
            "facilities_notes",
            "updated",
        ]
    )


def _validate_maintenance(request: LoanRequest, *, enabling: bool) -> None:
    if not enabling:
        return
    if require_facilities_approval() and get_facilities_group() is None:
        raise ValidationError(
            _(
                "Configure the facilities approval group before enabling external maintenance"
            )
        )
    if request.supplier_id is None:
        raise ValidationError(
            _("Select a supplier for the external maintenance dispatch")
        )
    if request.supplier and not request.supplier.is_supplier:
        raise ValidationError(
            _("The selected company is not marked as a supplier")
        )

    from .setup import is_maintenance_configured

    if not is_maintenance_configured():
        raise ValidationError(
            _(
                "Configure the maintenance location and status in plugin setup before enabling external maintenance"
            )
        )


@transaction.atomic
def update_maintenance_dispatch(
    request: LoanRequest,
    actor,
    *,
    enabled: bool,
    supplier_id=None,
    reference: str = "",
) -> LoanRequest:
    """Set or clear external-maintenance details on a request."""
    from ..permissions import can_approve, can_handout

    if not (can_approve(actor) or can_handout(actor)):
        raise PermissionDenied(
            "You do not have permission to edit maintenance dispatches"
        )

    request = LoanRequest.objects.select_for_update().get(pk=request.pk)
    if request.status in {
        LoanRequestStatus.FULFILLED,
        LoanRequestStatus.PARTIALLY_FULFILLED,
        LoanRequestStatus.REJECTED,
        LoanRequestStatus.CANCELLED,
    }:
        raise ValidationError(_("This request can no longer be edited"))
    if hasattr(request, "loan"):
        raise ValidationError(_("This request has already been handed out"))

    if enabled and not request.requester_email_display:
        raise ValidationError(
            _("The requester needs an email address for maintenance notifications")
        )

    from company.models import Company

    supplier = None
    if supplier_id:
        try:
            supplier = Company.objects.get(pk=supplier_id)
        except (Company.DoesNotExist, TypeError, ValueError):
            raise ValidationError(_("The selected supplier does not exist")) from None

    changed = (
        request.is_external_maintenance != bool(enabled)
        or request.supplier_id != (supplier.pk if supplier else None)
        or request.maintenance_reference != (reference or "").strip()
    )
    if not changed:
        return request

    request.is_external_maintenance = bool(enabled)
    request.supplier = supplier if enabled else None
    request.maintenance_reference = (reference or "").strip() if enabled else ""
    _validate_maintenance(request, enabling=request.is_external_maintenance)
    if changed:
        reset_facilities_approval(request)
    request.save(
        update_fields=[
            "is_external_maintenance",
            "supplier",
            "maintenance_reference",
            "updated",
        ]
    )

    LoanEvent.record(
        request=request,
        event_type=LoanEventType.MAINTENANCE_UPDATED,
        actor=actor,
        notes=(
            f"Maintenance dispatch: {supplier.name}"
            if enabled and supplier
            else "External maintenance disabled"
        ),
    )

    from .responsible import refresh_approval_status

    previous_status = request.status
    refresh_approval_status(request)
    if request.status == LoanRequestStatus.FACILITIES_APPROVAL:
        from .notifications import (
            notify_facilities_requested,
            notify_request_awaiting_facilities,
        )

        notify_facilities_requested(request)
        notify_request_awaiting_facilities(request)
    return request


@transaction.atomic
def approve_facilities(request: LoanRequest, actor, notes: str = "") -> LoanRequest:
    """Approve an external maintenance dispatch as Facilities."""
    if not user_can_approve_facilities(actor):
        raise PermissionDenied(
            "You do not have permission to approve maintenance dispatches"
        )

    request = (
        LoanRequest.objects.select_for_update()
        .prefetch_related("lines__allocations")
        .get(pk=request.pk)
    )
    if request.status != LoanRequestStatus.FACILITIES_APPROVAL:
        raise ValidationError(
            _("This request is not awaiting facilities approval")
        )
    if not request.is_fully_allocated:
        raise ValidationError(
            _("All approved stock must be allocated before facilities approval")
        )

    from .responsible import has_pending_owner_approvals

    if has_pending_owner_approvals(request):
        raise ValidationError(
            _("Part and stock owner approvals must be complete first")
        )

    request.facilities_approved_at = timezone.now()
    request.facilities_approved_by = actor
    request.facilities_notes = (notes or "").strip()
    request.save(
        update_fields=[
            "facilities_approved_at",
            "facilities_approved_by",
            "facilities_notes",
            "updated",
        ]
    )
    LoanEvent.record(
        request=request,
        event_type=LoanEventType.FACILITIES_APPROVED,
        actor=actor,
        notes=(notes or "").strip() or "Facilities approved the dispatch",
    )

    from .responsible import refresh_approval_status

    refresh_approval_status(request)
    from .notifications import notify_facilities_complete, notify_request_decided

    notify_request_decided(request)
    notify_facilities_complete(request)
    return request
