"""Query helpers that keep user data scoped to the current user."""

from __future__ import annotations

from django.db.models import Q, QuerySet

from .models import Loan, LoanEvent, LoanRequest, LoanRequestStatus
from .permissions import can_view_all


def visible_requests(user) -> QuerySet[LoanRequest]:
    """Return only requests the user is allowed to see.

    Keep this queryset light: list endpoints annotate the few aggregate fields
    they need, while detail views add the related rows explicitly.
    """
    queryset = LoanRequest.objects.select_related(
        "requester", "decided_by", "loan", "pickup", "supplier"
    )
    if can_view_all(user):
        return queryset

    from .config import (
        require_responsible_approval,
        require_stock_owner_approval,
    )
    from .services.responsible import responsible_owner_ids_for_user

    owner_ids = responsible_owner_ids_for_user(user)
    condition = Q(requester=user)
    approval_statuses = [
        LoanRequestStatus.RESPONSIBLE_APPROVAL,
        LoanRequestStatus.FACILITIES_APPROVAL,
        LoanRequestStatus.APPROVED,
        LoanRequestStatus.PARTIALLY_APPROVED,
        LoanRequestStatus.READY_FOR_PICKUP,
        LoanRequestStatus.PARTIALLY_FULFILLED,
    ]
    if owner_ids:
        if require_responsible_approval():
            condition |= Q(
                lines__responsible_owner_id__in=owner_ids,
                lines__approved_quantity__gt=0,
                status__in=approval_statuses,
            )
        if require_stock_owner_approval():
            condition |= Q(
                lines__allocations__stock_owner_id__in=owner_ids,
                lines__allocations__quantity__gt=0,
                lines__approved_quantity__gt=0,
                status__in=approval_statuses,
            )
    from .config import require_facilities_approval
    from .services.maintenance import user_can_approve_facilities

    if require_facilities_approval() and user_can_approve_facilities(user):
        condition |= Q(
            is_external_maintenance=True,
            status__in=approval_statuses,
        )
    return queryset.filter(condition).distinct()


def visible_loans(user) -> QuerySet[Loan]:
    """Return only loans the user is allowed to see."""
    queryset = Loan.objects.select_related(
        "borrower",
        "issued_by",
        "request",
        "request__requester",
        "request__supplier",
        "checkout_location",
    )
    if can_view_all(user):
        return queryset
    return queryset.filter(borrower=user)


def visible_events(user) -> QuerySet[LoanEvent]:
    """Return audit events for loans/requests the user may see."""
    queryset = LoanEvent.objects.select_related(
        "actor", "loan", "request", "loan__borrower", "request__requester"
    )
    if can_view_all(user):
        return queryset
    return queryset.filter(
        models_q_for_user(user)
    )


def models_q_for_user(user):
    """Build a Q object for events belonging to the user."""

    return Q(loan__borrower=user) | Q(request__requester=user)


def request_with_lines(user, pk: int) -> LoanRequest | None:
    """Return a visible request with its lines preloaded."""
    return (
        visible_requests(user)
        .prefetch_related(
            "lines__part",
            "lines__stock_item",
            "lines__responsible_owner",
            "lines__allocations__stock_owner",
            "lines__allocations__stock_item__location",
            "events",
        )
        .filter(pk=pk)
        .first()
    )


def loan_with_items(user, pk: int) -> Loan | None:
    """Return a visible loan with its items preloaded."""
    return (
        visible_loans(user)
        .prefetch_related(
            "items__part",
            "items__stock_item",
            "items__original_location",
            "events",
        )
        .filter(pk=pk)
        .first()
    )


def pending_requests(user) -> QuerySet[LoanRequest]:
    """Pending requests visible to the user."""
    return visible_requests(user).filter(status="pending")


def active_loans(user) -> QuerySet[Loan]:
    """Open loans visible to the user."""
    return visible_loans(user).filter(status__in=["active", "partially_returned", "overdue"])
