"""Part and stock owner approval helpers."""

from __future__ import annotations

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..config import (
    require_responsible_approval,
    require_stock_owner_approval,
    stock_owner_approval_policy,
)
from ..models import (
    LoanEvent,
    LoanEventType,
    LoanRequest,
    LoanRequestAllocation,
    LoanRequestStatus,
)


def responsible_owner_ids_for_user(user) -> set[int]:
    """Return owner ids (user and group owners) matching the given user.

    Query the content types directly rather than relying on Django's
    per-model cache.  The cache can be stale when tests switch databases.
    """
    if not user or not user.is_authenticated:
        return set()

    from django.contrib.contenttypes.models import ContentType

    from users.models import Owner

    owner_ids = set()
    user_type = ContentType.objects.filter(
        app_label="auth", model="user"
    ).first()
    if user_type is not None:
        owner_ids.update(
            Owner.objects.filter(
                owner_type=user_type, owner_id=user.pk
            ).values_list("pk", flat=True)
        )

    group_type = ContentType.objects.filter(
        app_label="auth", model="group"
    ).first()
    if group_type is not None:
        group_ids = user.groups.values_list("pk", flat=True)
        if group_ids:
            owner_ids.update(
                Owner.objects.filter(
                    owner_type=group_type, owner_id__in=group_ids
                ).values_list("pk", flat=True)
            )
    return owner_ids


def owner_users(owner) -> list:
    """Return active users who can approve on behalf of an owner."""
    if owner is None:
        return []

    try:
        owner_type = owner.owner_type
        target = owner.owner
    except Exception:  # pragma: no cover - stale generic relation
        return []

    if target is None or owner_type is None:
        return []

    if owner_type.model == "user":
        return [target] if getattr(target, "is_active", False) else []

    if owner_type.model == "group":
        return list(target.user_set.filter(is_active=True))

    return []


def user_matches_responsible_owner(user, line) -> bool:
    """Return True when the user may approve this line's responsible owner."""
    return line.responsible_owner_id in responsible_owner_ids_for_user(user)


def part_approval_required(line) -> bool:
    """Return True when this line needs its part responsible owner."""
    if not require_responsible_approval():
        return False
    if line.approved_quantity <= 0 or line.responsible_owner_id is None:
        return False
    if require_stock_owner_approval() and stock_owner_approval_policy() == "stock_owner":
        # The stock owner replaces the part owner for this line.
        if any(
            allocation.stock_owner_id
            for allocation in line.allocations.all()
        ):
            return False
    return True


def stock_approval_required(allocation: LoanRequestAllocation) -> bool:
    """Return True when this allocation needs its stock owner."""
    return (
        require_stock_owner_approval()
        and allocation.quantity > 0
        and allocation.stock_owner_id is not None
    )


def pending_part_lines(request: LoanRequest) -> list:
    """Return lines still awaiting a part responsible-owner decision."""
    return [
        line
        for line in request.lines.all()
        if part_approval_required(line) and not line.responsible_approved
    ]


def pending_stock_allocations(request: LoanRequest) -> list:
    """Return allocations still awaiting a stock-owner decision."""
    allocations = (
        LoanRequestAllocation.objects.filter(line__request=request)
        .select_related("line__part", "stock_item", "stock_owner")
        .order_by("line_id", "pk")
    )
    return [
        allocation
        for allocation in allocations
        if stock_approval_required(allocation)
        and not allocation.stock_owner_approved
    ]


def pending_owner_approvals(request: LoanRequest) -> tuple[list, list]:
    """Return pending ``(part lines, stock allocations)``."""
    return pending_part_lines(request), pending_stock_allocations(request)


def has_pending_owner_approvals(request: LoanRequest) -> bool:
    """Return True when any part or stock owner still needs to approve."""
    parts, stock = pending_owner_approvals(request)
    return bool(parts or stock)


def refresh_approval_status(request: LoanRequest) -> bool:
    """Move an open request into or out of responsible-approval state.

    Returns True when owner approvals are still pending.
    """
    if request.status not in {
        LoanRequestStatus.RESPONSIBLE_APPROVAL,
        LoanRequestStatus.FACILITIES_APPROVAL,
        LoanRequestStatus.APPROVED,
        LoanRequestStatus.PARTIALLY_APPROVED,
        LoanRequestStatus.READY_FOR_PICKUP,
    }:
        return False

    from .maintenance import facilities_approval_pending

    pending_owners = has_pending_owner_approvals(request)
    pending_facilities = facilities_approval_pending(request)
    fully_approved = all(
        line.approved_quantity >= line.quantity for line in request.lines.all()
    )
    if pending_owners:
        new_status = LoanRequestStatus.RESPONSIBLE_APPROVAL
    elif pending_facilities:
        new_status = LoanRequestStatus.FACILITIES_APPROVAL
    else:
        new_status = (
            LoanRequestStatus.APPROVED
            if fully_approved
            else LoanRequestStatus.PARTIALLY_APPROVED
        )

    if request.status == LoanRequestStatus.READY_FOR_PICKUP:
        if not pending_owners and not pending_facilities:
            return False
        # New approvals invalidate the packed state.
        from ..models import LoanPickup, LoanPickupStatus

        pickup = LoanPickup.objects.filter(request=request).first()
        if pickup is not None and pickup.status == LoanPickupStatus.READY:
            pickup.status = LoanPickupStatus.PACKING
            pickup.ready_at = None
            pickup.save(update_fields=["status", "ready_at", "updated"])

    if request.status != new_status:
        request.status = new_status
        request.save(update_fields=["status", "updated"])
    return pending_owners or pending_facilities


def release_disabled_responsible_approval(request: LoanRequest) -> bool:
    """Recalculate an approval status after settings or allocations change."""
    if request.status not in {
        LoanRequestStatus.RESPONSIBLE_APPROVAL,
        LoanRequestStatus.FACILITIES_APPROVAL,
    }:
        return False

    previous = request.status
    refresh_approval_status(request)
    return request.status != previous


def _parse_ids(values) -> set[int] | None:
    if values is None:
        return None
    parsed = set()
    for value in values:
        try:
            parsed.add(int(value))
        except (TypeError, ValueError):
            raise ValidationError(_("Enter valid request line or allocation ids")) from None
    return parsed


@transaction.atomic
def approve_owner_approvals(
    request: LoanRequest,
    actor,
    *,
    line_ids=None,
    allocation_ids=None,
    notes: str = "",
) -> LoanRequest:
    """Approve pending part lines or stock allocations as their owner.

    With no ids, every pending part line and stock allocation the actor owns
    is approved.  Explicit ids which the actor cannot approve are rejected.
    """
    if not actor or not actor.is_authenticated:
        raise PermissionDenied("You must be signed in to approve request items")

    request = (
        LoanRequest.objects.select_for_update()
        .prefetch_related(
            "lines__part",
            "lines__allocations__stock_item",
            "lines__allocations__stock_owner",
        )
        .get(pk=request.pk)
    )
    if request.status != LoanRequestStatus.RESPONSIBLE_APPROVAL:
        raise ValidationError(
            _("This request is not awaiting owner approval")
        )

    owner_ids = responsible_owner_ids_for_user(actor)
    if not owner_ids:
        raise PermissionDenied("You are not responsible for any request items")

    lines = list(request.lines.all())
    pending_parts = pending_part_lines(request)
    pending_stock = pending_stock_allocations(request)
    part_ids = _parse_ids(line_ids)
    stock_ids = _parse_ids(allocation_ids)
    if part_ids is not None and not part_ids:
        raise ValidationError(_("Select at least one request line"))
    if stock_ids is not None and not stock_ids:
        raise ValidationError(_("Select at least one stock allocation"))

    # Determine what this actor is approving.
    if part_ids is None and stock_ids is None:
        selected_parts = [
            line
            for line in pending_parts
            if line.responsible_owner_id in owner_ids
        ]
        selected_stock = [
            allocation
            for allocation in pending_stock
            if allocation.stock_owner_id in owner_ids
        ]
    else:
        by_line = {line.pk: line for line in pending_parts}
        by_allocation = {
            allocation.pk: allocation for allocation in pending_stock
        }
        if part_ids is not None:
            missing = part_ids - set(by_line)
            if missing:
                raise ValidationError(
                    _("Some selected lines are not awaiting part-owner approval")
                )
            selected_parts = [by_line[pk] for pk in part_ids]
            for line in selected_parts:
                if line.responsible_owner_id not in owner_ids:
                    raise PermissionDenied(
                        _("You are not responsible for %(part)s")
                        % {"part": line.part.name}
                    )
        else:
            selected_parts = []

        if stock_ids is not None:
            missing = stock_ids - set(by_allocation)
            if missing:
                raise ValidationError(
                    _("Some selected allocations are not awaiting stock-owner approval")
                )
            selected_stock = [by_allocation[pk] for pk in stock_ids]
            for allocation in selected_stock:
                if allocation.stock_owner_id not in owner_ids:
                    raise PermissionDenied(
                        _("You do not own the stock item %(item)s")
                        % {"item": allocation.stock_item}
                    )
        else:
            selected_stock = []

    if not selected_parts and not selected_stock:
        raise PermissionDenied(
            "You are not responsible for any pending request items"
        )

    for line in selected_parts:
        if not line.is_fully_allocated:
            raise ValidationError(
                _(
                    "Allocate the approved quantity for %(part)s before part-owner approval"
                )
                % {"part": line.part.name}
            )
    for allocation in selected_stock:
        if not allocation.line.is_fully_allocated:
            raise ValidationError(
                _(
                    "Allocate the approved quantity for %(part)s before stock-owner approval"
                )
                % {"part": allocation.line.part.name}
            )

    approved_at = timezone.now()
    for line in selected_parts:
        line.responsible_approved_at = approved_at
        line.responsible_approved_by = actor
        line.responsible_notes = (notes or "").strip()
        line.save(
            update_fields=[
                "responsible_approved_at",
                "responsible_approved_by",
                "responsible_notes",
            ]
        )
        LoanEvent.record(
            request=request,
            event_type=LoanEventType.RESPONSIBLE_APPROVED,
            actor=actor,
            notes=(notes or "").strip()
            or f"{line.part.name} approved by responsible owner",
            line_id=line.pk,
            part_id=line.part_id,
        )

    for allocation in selected_stock:
        allocation.stock_owner_approved_at = approved_at
        allocation.stock_owner_approved_by = actor
        allocation.stock_owner_notes = (notes or "").strip()
        allocation.save(
            update_fields=[
                "stock_owner_approved_at",
                "stock_owner_approved_by",
                "stock_owner_notes",
            ]
        )
        LoanEvent.record(
            request=request,
            event_type=LoanEventType.STOCK_OWNER_APPROVED,
            actor=actor,
            notes=(notes or "").strip()
            or f"{allocation.stock_item} approved by stock owner",
            line_id=allocation.line_id,
            part_id=allocation.line.part_id,
            allocation_id=allocation.pk,
            stock_item_id=allocation.stock_item_id,
        )

    previous_status = request.status
    still_pending = refresh_approval_status(request)
    if not still_pending:
        from .notifications import notify_request_decided, notify_responsible_complete

        notify_request_decided(request)
        notify_responsible_complete(request)
    elif (
        request.status == LoanRequestStatus.FACILITIES_APPROVAL
        and previous_status != LoanRequestStatus.FACILITIES_APPROVAL
    ):
        from .notifications import (
            notify_facilities_requested,
            notify_request_awaiting_facilities,
        )

        notify_facilities_requested(request)
        notify_request_awaiting_facilities(request)

    return request
