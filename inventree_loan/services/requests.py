"""Request creation and decision services."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..config import (
    approval_snapshot_settings,
    get_loanable_category,
    get_setting,
)
from ..models import (
    Loan,
    LoanEvent,
    LoanEventType,
    LoanRequest,
    LoanRequestLine,
    LoanRequestStatus,
)
from ..permissions import can_approve, can_handout, can_request
from ..utils import clean_signature, local_today
from .notifications import (
    notify_request_awaiting_responsible,
    notify_request_decided,
    notify_request_submitted,
    notify_responsible_requested,
)
from .statuses import status_exclusions, status_is_excluded


def _decimal(value, default=Decimal("1")) -> Decimal:
    if value is None or value == "":
        return default
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({"quantity": _("Enter a valid quantity")}) from None


def _loan_location():
    from .setup import get_loan_location

    return get_loan_location()


def part_family_ids(part) -> list[int]:
    """Return the part and its variant/descendant part IDs.

    InvenTree template parts usually hold no stock themselves; their stock is
    held by variant parts.  Availability and allocation must therefore consider
    the whole variant family.
    """
    if part is None:
        return []
    if not getattr(part, "is_template", False):
        return [part.pk]
    try:
        ids = list(
            part.get_descendants(include_self=True).values_list("pk", flat=True)
        )
    except Exception:  # pragma: no cover - defensive for unusual part loaders
        ids = [part.pk]
    return ids or [part.pk]


def _active_loan_stock_ids():
    from ..models import LoanItem

    return LoanItem.objects.filter(returned_at__isnull=True, lost=False).values(
        "stock_item_id"
    )


def loan_allocated_quantity(stock_item, exclude_request=None) -> Decimal:
    """Return the quantity of a stock item reserved by live loan requests."""
    from ..models import LoanRequestAllocation, LoanRequestStatus

    queryset = LoanRequestAllocation.objects.filter(
        stock_item=stock_item,
        line__request__status__in=[
            LoanRequestStatus.PENDING,
            LoanRequestStatus.APPROVED,
            LoanRequestStatus.PARTIALLY_APPROVED,
            LoanRequestStatus.READY_FOR_PICKUP,
            LoanRequestStatus.PARTIALLY_FULFILLED,
        ],
    )
    if exclude_request is not None:
        queryset = queryset.exclude(line__request=exclude_request)
    return queryset.aggregate(total=Sum("quantity"))["total"] or Decimal(0)


def available_stock_queryset(part=None, part_ids=None):
    """Return stock items for a part family that may currently be loaned."""
    from stock.models import StockItem
    from stock.status_codes import StockStatusGroups

    if part is not None:
        part_ids = part_family_ids(part)
    if not part_ids:
        return StockItem.objects.none()

    logical_excluded, custom_excluded = status_exclusions()
    # Built-in exclusions only apply to items without a custom status.  A
    # custom status is the effective status for that item, so an item with a
    # custom status remains requestable even if its logical status is excluded.
    status_query = Q(status__in=StockStatusGroups.AVAILABLE_CODES)
    if logical_excluded:
        status_query &= Q(status_custom_key__isnull=False) | ~Q(
            status__in=logical_excluded
        )
    if custom_excluded:
        # Keep items without a custom status, and remove items carrying one of
        # the excluded custom status keys.
        status_query &= Q(status_custom_key__isnull=True) | ~Q(
            status_custom_key__in=custom_excluded
        )

    queryset = StockItem.objects.filter(
        status_query,
        part_id__in=part_ids,
        part__active=True,
        part__virtual=False,
        quantity__gt=0,
        location__isnull=False,
        customer__isnull=True,
        sales_order__isnull=True,
        belongs_to__isnull=True,
        build__isnull=True,
    ).exclude(pk__in=_active_loan_stock_ids())

    location = _loan_location()
    if location is not None:
        queryset = queryset.exclude(location=location)
    return queryset


def stock_item_available_quantity(item, exclude_request=None) -> Decimal:
    """Return the quantity of a stock item that can be loaned right now."""
    if item is None or item.quantity <= 0:
        return Decimal(0)
    if not item.is_in_stock():
        return Decimal(0)
    if status_is_excluded(item.status, item.get_custom_status()):
        return Decimal(0)
    location = _loan_location()
    if location is not None and item.location_id == location.pk:
        return Decimal(0)
    from ..models import LoanItem

    if LoanItem.objects.filter(
        stock_item=item, returned_at__isnull=True, lost=False
    ).exists():
        return Decimal(0)
    reserved = loan_allocated_quantity(item, exclude_request=exclude_request)
    return max(item.unallocated_quantity() - reserved, Decimal(0))


def stock_item_available_bulk(items, exclude_request=None) -> dict[int, Decimal]:
    """Return available quantities for many stock items in a fixed query count."""
    from stock.models import StockItem
    from stock.status_codes import StockStatusGroups

    from ..models import LoanItem, LoanRequestAllocation, LoanRequestStatus

    items = list(items)
    if not items:
        return {}

    logical_excluded, custom_excluded = status_exclusions()
    available_codes = {int(code) for code in StockStatusGroups.AVAILABLE_CODES}

    # `bulk_allocation_count` is available on InvenTree 1.7+.  Fall back to
    # the per-item calculation on 1.6 so the plugin keeps its supported range.
    bulk_allocations = (
        StockItem.bulk_allocation_count(items)
        if hasattr(StockItem, "bulk_allocation_count")
        else None
    )
    loan_reserved = {
        row["stock_item"]: row["total"]
        for row in LoanRequestAllocation.objects.filter(
            stock_item__in=items,
            line__request__status__in=[
                LoanRequestStatus.PENDING,
                LoanRequestStatus.APPROVED,
                LoanRequestStatus.PARTIALLY_APPROVED,
                LoanRequestStatus.READY_FOR_PICKUP,
                LoanRequestStatus.PARTIALLY_FULFILLED,
            ],
        )
        .exclude(line__request=exclude_request)
        .values("stock_item")
        .annotate(total=Sum("quantity"))
    }
    open_loan_items = set(
        LoanItem.objects.filter(
            stock_item__in=items, returned_at__isnull=True, lost=False
        ).values_list("stock_item_id", flat=True)
    )

    result = {}
    for item in items:
        if item.pk in open_loan_items:
            result[item.pk] = Decimal(0)
            continue
        if int(item.status) not in available_codes or status_is_excluded(
            item.status,
            item.get_custom_status(),
            logical_excluded=logical_excluded,
            custom_excluded=custom_excluded,
        ):
            result[item.pk] = Decimal(0)
            continue
        allocated = (
            item.unallocated_quantity()
            if bulk_allocations is None
            else item.quantity - bulk_allocations.get(item.pk, Decimal(0))
        )
        result[item.pk] = max(
            allocated - loan_reserved.get(item.pk, Decimal(0)), Decimal(0)
        )
    return result


def part_availability_bulk(parts, exclude_request=None) -> dict[int, dict]:
    """Return availability for many parts using a fixed number of queries.

    This is the hot path for the public catalogue.  Computing availability one
    part at a time causes an N+1 explosion across stock items, open loans and
    loan allocations.
    """
    from ..models import LoanItem

    parts = list(parts)
    if not parts:
        return {}

    families = {part.pk: part_family_ids(part) for part in parts}
    all_part_ids = set()
    for ids in families.values():
        all_part_ids.update(ids)

    items = list(
        available_stock_queryset(part_ids=list(all_part_ids)).select_related("part")
    )
    item_available = stock_item_available_bulk(
        items, exclude_request=exclude_request
    )
    items_by_part: dict[int, list[int]] = {}
    for item in items:
        if item_available.get(item.pk, Decimal(0)) > 0:
            items_by_part.setdefault(item.part_id, []).append(item.pk)

    remaining = ExpressionWrapper(
        F("quantity") - F("returned_quantity"),
        output_field=DecimalField(max_digits=15, decimal_places=5),
    )
    on_loan_by_part = {
        row["part_id"]: row["total"]
        for row in LoanItem.objects.filter(
            part_id__in=all_part_ids, returned_at__isnull=True, lost=False
        )
        .values("part_id")
        .annotate(total=Sum(remaining))
    }

    result = {}
    for part in parts:
        ids = set(families[part.pk])
        available = sum(
            (
                item_available[item_pk]
                for part_id in ids
                for item_pk in items_by_part.get(part_id, [])
            ),
            Decimal(0),
        )
        on_loan = sum(
            (on_loan_by_part.get(part_id, Decimal(0)) for part_id in ids),
            Decimal(0),
        )
        result[part.pk] = {
            "available": available,
            "on_loan": on_loan,
            "total": available + on_loan,
        }
    return result


def part_availability(part, exclude_request=None) -> dict:
    """Return available and on-loan quantities for a part family."""
    return part_availability_bulk([part], exclude_request=exclude_request).get(
        part.pk,
        {"available": Decimal(0), "on_loan": Decimal(0), "total": Decimal(0)},
    )


def _part_image(part):
    if not part.image:
        return None
    from django.urls import reverse

    try:
        return reverse("plugin:loan:api_public_part_image", args=[part.pk])
    except Exception:  # pragma: no cover
        return None


def catalog_part_count() -> int:
    """Return the number of parts visible in the public catalogue."""
    from part.models import Part

    queryset = Part.objects.filter(active=True, virtual=False)
    base = get_loanable_category()
    if base:
        queryset = queryset.filter(
            Q(category__pathstring=base.pathstring)
            | Q(category__pathstring__startswith=f"{base.pathstring}/")
        )
    return queryset.count()


def catalog_categories() -> list[dict]:
    """Return the category tree available to public requesters."""
    from part.models import Part, PartCategory

    base = get_loanable_category()

    # Only expose branches which contain at least one active part.  Empty
    # placeholder categories make the public catalogue harder to browse.
    part_paths = (
        Part.objects.filter(active=True, virtual=False, category__isnull=False)
        .values_list("category__pathstring", flat=True)
        .distinct()
    )
    prefixes = set()
    for path in part_paths:
        if not path:
            continue
        bits = path.split("/")
        for index in range(1, len(bits) + 1):
            prefixes.add("/".join(bits[:index]))

    queryset = PartCategory.objects.filter(pathstring__in=prefixes)
    if base:
        queryset = queryset.filter(
            Q(pathstring=base.pathstring)
            | Q(pathstring__startswith=f"{base.pathstring}/")
        )

    exact_counts = {
        row["category_id"]: row["total"]
        for row in Part.objects.filter(
            active=True, virtual=False, category__isnull=False
        )
        .values("category_id")
        .annotate(total=Count("pk"))
    }

    category_rows = list(queryset.order_by("tree_id", "lft"))
    parent_ids = {category.parent_id for category in category_rows if category.parent_id}

    # A category filter includes all of its descendants, so the number shown
    # next to a category must include descendant parts too.
    rolled_counts = {}
    for category in category_rows:
        count = exact_counts.get(category.pk, 0)
        if not count:
            continue
        bits = category.pathstring.split("/")
        for index in range(1, len(bits) + 1):
            path = "/".join(bits[:index])
            rolled_counts[path] = rolled_counts.get(path, 0) + count

    return [
        {
            "pk": category.pk,
            "name": category.name,
            "parent": category.parent_id,
            "path": category.pathstring,
            "depth": category.pathstring.count("/"),
            "part_count": rolled_counts.get(category.pathstring, 0),
            "has_children": category.pk in parent_ids,
        }
        for category in category_rows
    ]


def catalog_parts(
    search: str = "",
    limit: int = 20,
    category_id: int | None = None,
    offset: int = 0,
) -> dict:
    """Return a limited, requester-safe part catalog."""
    from part.models import Part, PartCategory

    queryset = Part.objects.filter(active=True, virtual=False).select_related("category")
    if search:
        queryset = queryset.filter(
            Q(name__icontains=search)
            | Q(IPN__icontains=search)
            | Q(description__icontains=search)
        )

    base = get_loanable_category()
    if base:
        queryset = queryset.filter(
            Q(category__pathstring=base.pathstring)
            | Q(category__pathstring__startswith=f"{base.pathstring}/")
        )

    if category_id:
        category = PartCategory.objects.filter(pk=category_id).first()
        if category:
            queryset = queryset.filter(
                Q(category__pathstring=category.pathstring)
                | Q(category__pathstring__startswith=f"{category.pathstring}/")
            )

    total = queryset.count()
    page_parts = list(queryset.order_by("name")[offset : offset + limit])
    availability_map = part_availability_bulk(page_parts)
    results = []
    for part in page_parts:
        availability = availability_map.get(
            part.pk,
            {"available": Decimal(0), "on_loan": Decimal(0)},
        )
        is_template = bool(getattr(part, "is_template", False))
        variant_count = (
            max(part.get_descendant_count(), 0) if is_template else 0
        )
        results.append({
            "pk": part.pk,
            "name": part.name,
            "ipn": part.IPN or "",
            "description": part.description or "",
            "category": part.category.name if part.category else "",
            "category_id": part.category_id,
            "units": getattr(part, "units", "") or "",
            "trackable": bool(getattr(part, "trackable", False)),
            "is_template": is_template,
            "variant_count": variant_count,
            "available": float(availability["available"]),
            "on_loan": float(availability["on_loan"]),
            "image": _part_image(part),
        })
    return {"results": results, "total": total, "offset": offset, "limit": limit}


def part_detail(
    part_id: int, exclude_request=None, include_stock_items: bool = True
) -> dict | None:
    """Return public part details and the individual units available to loan."""
    from part.models import Part

    part = (
        Part.objects.select_related("category")
        .filter(pk=part_id, active=True, virtual=False)
        .first()
    )
    if part is None:
        return None

    base = get_loanable_category()
    if base and (
        not part.category
        or not (
            part.category.pathstring == base.pathstring
            or part.category.pathstring.startswith(f"{base.pathstring}/")
        )
    ):
        return None

    availability = part_availability(part, exclude_request=exclude_request)
    stock_items = []
    if include_stock_items:
        page_items = list(
            available_stock_queryset(part)
            .select_related("location", "part")
            .order_by("serial", "batch", "pk")[:100]
        )
        item_available = stock_item_available_bulk(
            page_items, exclude_request=exclude_request
        )
        for item in page_items:
            available = item_available.get(item.pk, Decimal(0))
            if available <= 0:
                continue
            stock_items.append({
                "pk": item.pk,
                "part": item.part_id,
                "part_name": item.part.name,
                "ipn": item.part.IPN or "",
                "label": item.serial or item.batch or f"Item #{item.pk}",
                "serial": item.serial or "",
                "batch": item.batch or "",
                "quantity": float(item.quantity),
                "available": float(available),
                "location": item.location.pathstring if item.location else "",
                "serialized": bool(item.serialized),
                "trackable": bool(getattr(item.part, "trackable", False)),
            })

    is_template = bool(getattr(part, "is_template", False))
    variants = []
    variant_count = 0
    if is_template:
        family = part_family_ids(part)
        variant_parts = list(
            Part.objects.filter(pk__in=family, active=True, virtual=False)
            .exclude(pk=part.pk)
            .order_by("name")
        )
        variant_count = len(variant_parts)
        variant_availability = part_availability_bulk(
            variant_parts, exclude_request=exclude_request
        )
        variants = [
            {
                "pk": variant.pk,
                "name": variant.name,
                "ipn": variant.IPN or "",
                "trackable": bool(getattr(variant, "trackable", False)),
                "available": float(
                    variant_availability.get(
                        variant.pk, {"available": Decimal(0)}
                    )["available"]
                ),
            }
            for variant in variant_parts
        ]

    result = {
        "pk": part.pk,
        "name": part.name,
        "ipn": part.IPN or "",
        "description": part.description or "",
        "category": part.category.name if part.category else "",
        "category_id": part.category_id,
        "units": getattr(part, "units", "") or "",
        "trackable": bool(getattr(part, "trackable", False)),
        "is_template": is_template,
        "variant_count": variant_count,
        "variants": variants,
        "available": float(availability["available"]),
        "on_loan": float(availability["on_loan"]),
        "image": _part_image(part),
    }
    if include_stock_items:
        result["stock_items"] = stock_items
    return result


def _validate_dates(needed_by, return_by):
    today = local_today()
    needed_by = needed_by or today
    if needed_by < today:
        raise ValidationError({"needed_by": _("Pickup date cannot be in the past")})

    if return_by is None:
        days = int(get_setting("LOAN_DURATION_DAYS", 14) or 14)
        return_by = needed_by + timedelta(days=max(days, 1))
    if return_by < needed_by:
        raise ValidationError(
            {"return_by": _("Return date must be on or after the pickup date")}
        )
    return needed_by, return_by


def _validate_lines(lines: list[dict]) -> list[dict]:
    from part.models import Part
    from stock.models import StockItem

    if not lines:
        raise ValidationError({"lines": _("At least one item is required")})

    max_items = int(get_setting("MAX_ITEMS_PER_REQUEST", 25) or 25)
    if len(lines) > max_items:
        raise ValidationError({"lines": _("Too many items in one request")})

    category = get_loanable_category()
    cleaned = []

    for raw in lines:
        part_id = raw.get("part_id") or raw.get("part")
        part = raw.get("part") if isinstance(raw.get("part"), Part) else None
        if part is None:
            if not part_id:
                raise ValidationError({"lines": _("Each line requires a part")})
            try:
                part = Part.objects.get(pk=part_id)
            except (Part.DoesNotExist, ValueError, TypeError):
                raise ValidationError({"lines": _("A selected part no longer exists")}) from None

        if not part.active:
            raise ValidationError({"lines": _("Inactive parts cannot be requested")})
        if category and (
            not part.category
            or not (
                part.category.pathstring == category.pathstring
                or part.category.pathstring.startswith(f"{category.pathstring}/")
            )
        ):
            raise ValidationError(
                {"lines": _("This part is not in the loanable category")}
            )

        quantity = _decimal(raw.get("quantity"), Decimal("1"))
        if quantity <= 0:
            raise ValidationError({"quantity": _("Quantity must be greater than zero")})
        if getattr(part, "trackable", False) and quantity != quantity.to_integral_value():
            raise ValidationError(
                {"quantity": _("Trackable parts must be requested in whole units")}
            )

        stock_item = raw.get("stock_item") if isinstance(raw.get("stock_item"), StockItem) else None
        stock_item_id = raw.get("stock_item_id") or raw.get("stock_item")
        if stock_item is None and stock_item_id:
            try:
                stock_item = StockItem.objects.get(pk=stock_item_id)
            except (StockItem.DoesNotExist, ValueError, TypeError):
                raise ValidationError(
                    {"stock_item": _("The selected stock item no longer exists")}
                ) from None

        if stock_item is not None:
            if stock_item.part_id not in part_family_ids(part):
                raise ValidationError(
                    {"stock_item": _("The stock item does not belong to the selected part")}
                )
            if stock_item.serialized:
                quantity = Decimal(1)
            available = stock_item_available_quantity(stock_item)
            if available <= 0:
                raise ValidationError(
                    {"stock_item": _("This stock item is not available to loan")}
                )
            if quantity > available:
                raise ValidationError(
                    {"quantity": _("Only %(available)s are available") % {"available": available}}
                )
        else:
            availability = part_availability(part)
            available = availability["available"]
            if available <= 0:
                raise ValidationError(
                    {"lines": _("%(part)s is not available to loan") % {"part": part}}
                )
            if quantity > available:
                raise ValidationError(
                    {
                        "quantity": _("Only %(available)s of %(part)s are available")
                        % {"available": available, "part": part}
                    }
                )

        cleaned.append({
            "part": part,
            "stock_item": stock_item,
            "quantity": quantity,
            "notes": (raw.get("notes") or "").strip(),
        })

    return cleaned


def _check_active_loan_limit(user):
    limit = int(get_setting("MAX_ACTIVE_LOANS_PER_USER", 0) or 0)
    if limit <= 0:
        return
    active = Loan.objects.filter(
        borrower=user, status__in=["active", "partially_returned", "overdue"]
    ).count()
    if active >= limit:
        raise ValidationError(
            _("This user already has the maximum number of active loans")
        )


def validate_anonymous_request(
    lines: list[dict],
    *,
    purpose: str = "",
    needed_by: date | None = None,
    return_by: date | None = None,
    notes: str = "",
    responsibility_ack: bool = False,
    requester_name: str = "",
    requester_email: str = "",
    signature: str = "",
    purpose_required: bool = True,
    custom_fields: dict | None = None,
) -> None:
    """Validate an anonymous public request without creating any records."""
    from django.core.validators import validate_email

    from .custom_fields import normalize_custom_fields

    requester_name = (requester_name or "").strip()
    requester_email = (requester_email or "").strip()
    if not requester_name:
        raise ValidationError({"requester_name": _("Enter your name")})
    if not requester_email:
        raise ValidationError({"requester_email": _("Enter your email address")})
    try:
        validate_email(requester_email)
    except Exception:
        raise ValidationError(
            {"requester_email": _("Enter a valid email address")}
        ) from None

    if get_setting("REQUIRE_RESPONSIBILITY_ACK", True) and not responsibility_ack:
        raise ValidationError(
            {
                "responsibility_ack": _(
                    "Please acknowledge the loan responsibility statement"
                )
            }
        )
    if purpose_required and not (purpose or "").strip():
        raise ValidationError({"purpose": _("Please describe the purpose of the loan")})

    require_signature = bool(get_setting("REQUIRE_REQUEST_SIGNATURE", True))
    clean_signature(signature, required=require_signature)
    for raw in lines:
        if raw.get("stock_item") or raw.get("stock_item_id"):
            raise ValidationError(
                {
                    "lines": _(
                        "Choose a part; the loan desk assigns the stock item"
                    )
                }
            )
    normalize_custom_fields(custom_fields)
    _validate_lines(lines)
    _validate_dates(needed_by, return_by)


@transaction.atomic
def create_request(
    user,
    lines: list[dict],
    *,
    purpose: str = "",
    needed_by: date | None = None,
    return_by: date | None = None,
    notes: str = "",
    responsibility_ack: bool = False,
    requester_name: str = "",
    requester_email: str = "",
    signature: str = "",
    allow_anonymous: bool = False,
    require_signature: bool = True,
    purpose_required: bool = True,
    custom_fields: dict | None = None,
    is_external_maintenance: bool = False,
    supplier_id=None,
    maintenance_reference: str = "",
) -> LoanRequest:
    """Create a loan request with validated lines.

    Authenticated requesters use their account; anonymous requesters provide
    their own contact details and signature through the public form.
    """
    staff_user = bool(
        user is not None and (can_approve(user) or can_handout(user))
    )
    staff_dispatch = bool(staff_user and is_external_maintenance)
    approval_snapshot = approval_snapshot_settings()

    supplier = None
    if is_external_maintenance:
        if not staff_dispatch:
            raise PermissionDenied(
                "External maintenance requests require loan staff"
            )
        from company.models import Company

        from ..config import get_facilities_group
        from .setup import is_maintenance_configured

        try:
            supplier = Company.objects.get(pk=supplier_id)
        except (Company.DoesNotExist, TypeError, ValueError):
            raise ValidationError(
                {"supplier_id": _("Select a maintenance supplier")}
            ) from None
        if not supplier.is_supplier:
            raise ValidationError(
                {"supplier_id": _("The selected company is not a supplier")}
            )
        if not is_maintenance_configured():
            raise ValidationError(
                _(
                    "Configure the maintenance location and status before creating a maintenance dispatch"
                )
            )
        if (
            approval_snapshot["require_facilities_approval"]
            and get_facilities_group() is None
        ):
            raise ValidationError(
                _(
                    "Configure the facilities approval group before creating a maintenance dispatch"
                )
            )

    if user is None:
        if not allow_anonymous:
            raise PermissionDenied("You do not have permission to request loans")
        requester_name = (requester_name or "").strip()
        requester_email = (requester_email or "").strip()
        if not requester_name:
            raise ValidationError({"requester_name": _("Enter your name")})
        if not requester_email:
            raise ValidationError({"requester_email": _("Enter your email address")})
        from django.core.validators import validate_email

        try:
            validate_email(requester_email)
        except Exception:
            raise ValidationError(
                {"requester_email": _("Enter a valid email address")}
            ) from None
    else:
        if not staff_user and not can_request(user):
            raise PermissionDenied("You do not have permission to request loans")
        requester_name = (
            (requester_name or "").strip()
            or user.get_full_name()
            or user.username
        )
        requester_email = (requester_email or "").strip() or user.email

    if staff_dispatch and not requester_email:
        raise ValidationError(
            {
                "requester_email": _(
                    "Enter an email address for maintenance notifications"
                )
            }
        )

    if get_setting("REQUIRE_RESPONSIBILITY_ACK", True) and not responsibility_ack:
        raise ValidationError(
            {"responsibility_ack": _("Please acknowledge the loan responsibility statement")}
        )
    if purpose_required and not (purpose or "").strip():
        raise ValidationError({"purpose": _("Please describe the purpose of the loan")})

    require_signature = require_signature and not staff_dispatch and bool(
        get_setting("REQUIRE_REQUEST_SIGNATURE", True)
    )
    signature = clean_signature(signature, required=require_signature)

    for raw in lines:
        if raw.get("stock_item") or raw.get("stock_item_id"):
            raise ValidationError(
                {
                    "lines": _(
                        "Choose a part; the loan desk assigns the stock item"
                    )
                }
            )
    from .custom_fields import normalize_custom_fields

    custom_fields = normalize_custom_fields(custom_fields)

    if user is not None:
        _check_active_loan_limit(user)
    cleaned = _validate_lines(lines)
    needed_by, return_by = _validate_dates(needed_by, return_by)

    request = LoanRequest.objects.create(
        requester=user,
        requester_name=requester_name,
        requester_email=requester_email,
        signature=signature,
        purpose=(purpose or "").strip(),
        needed_by=needed_by,
        return_by=return_by,
        notes=(notes or "").strip(),
        responsibility_ack=responsibility_ack,
        custom_fields=custom_fields,
        is_external_maintenance=staff_dispatch,
        supplier=supplier if staff_dispatch else None,
        maintenance_reference=(maintenance_reference or "").strip()
        if staff_dispatch
        else "",
        **approval_snapshot,
    )

    for line in cleaned:
        LoanRequestLine.objects.create(
            request=request,
            part=line["part"],
            stock_item=line["stock_item"],
            quantity=line["quantity"],
            notes=line["notes"],
        )

    LoanEvent.record(
        request=request,
        event_type=LoanEventType.REQUESTED,
        actor=user,
        actor_name="" if user is not None else requester_name,
        notes=(purpose or "").strip(),
        lines=len(cleaned),
        signed=bool(signature),
    )
    if staff_dispatch:
        LoanEvent.record(
            request=request,
            event_type=LoanEventType.MAINTENANCE_UPDATED,
            actor=user,
            notes=f"Maintenance dispatch to {supplier.name}",
        )
    notify_request_submitted(request)
    return request


@transaction.atomic
def approve_request(
    request: LoanRequest,
    actor,
    notes: str = "",
    approvals: dict[int, Decimal] | None = None,
) -> LoanRequest:
    """Approve or increase approved quantities for request lines."""
    from ..permissions import can_approve

    if not can_approve(actor):
        raise PermissionDenied("You do not have permission to approve requests")

    request = (
        LoanRequest.objects.select_for_update()
        .prefetch_related("lines__allocations", "lines__part__responsible_owner")
        .get(pk=request.pk)
    )
    if request.status not in {
        LoanRequestStatus.PENDING,
        LoanRequestStatus.RESPONSIBLE_APPROVAL,
        LoanRequestStatus.FACILITIES_APPROVAL,
        LoanRequestStatus.PARTIALLY_APPROVED,
    }:
        raise ValidationError(
            _(
                "Only pending, responsible-approval, facilities-approval or partially approved requests can be approved"
            )
        )

    lines = list(request.lines.all())
    if not lines:
        raise ValidationError(_("This request has no items"))

    approval_map = {}
    if approvals is not None:
        for line_id, value in approvals.items():
            try:
                line_id = int(line_id)
                quantity = Decimal(str(value))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError(
                    {"lines": _("Enter a valid approved quantity")}
                ) from None
            approval_map[line_id] = quantity

    changed_lines = []
    for line in lines:
        if approvals is None:
            target = line.quantity
        elif line.pk in approval_map:
            target = approval_map[line.pk]
        else:
            target = line.approved_quantity

        if target < 0:
            raise ValidationError(
                {"lines": _("Approved quantity cannot be negative")}
            )
        if target > line.quantity:
            raise ValidationError(
                {
                    "lines": _(
                        "Approved quantity for %(part)s cannot exceed the requested quantity"
                    )
                    % {"part": line.part}
                }
            )

        allocated = sum(
            (allocation.quantity for allocation in line.allocations.all()),
            Decimal(0),
        )
        if target < allocated:
            raise ValidationError(
                {
                    "lines": _(
                        "Approved quantity for %(part)s cannot be lower than the allocated quantity"
                    )
                    % {"part": line.part}
                }
            )
        if target < line.approved_quantity and allocated > 0:
            raise ValidationError(
                {
                    "lines": _(
                        "Approved quantities can only be increased once allocations exist for %(part)s"
                    )
                    % {"part": line.part}
                }
            )

        if target != line.approved_quantity:
            line.approved_quantity = target
            # A changed approval needs a fresh decision from the part's
            # responsible owner.  Snapshot the owner now so later changes to
            # the part do not disturb an in-flight request.
            if request.require_responsible_approval:
                line.responsible_owner = (
                    line.part.responsible_owner if target > 0 else None
                )
            else:
                line.responsible_owner = None
            line.responsible_approved_at = None
            line.responsible_approved_by = None
            line.responsible_notes = ""
            line.save(
                update_fields=[
                    "approved_quantity",
                    "responsible_owner",
                    "responsible_approved_at",
                    "responsible_approved_by",
                    "responsible_notes",
                ]
            )
            changed_lines.append(line)

    if changed_lines:
        from .maintenance import reset_facilities_approval

        reset_facilities_approval(request)

    lines = list(request.lines.select_related("part"))
    if not any(line.approved_quantity > 0 for line in lines):
        raise ValidationError(
            _("Approve at least one item or quantity before approving the request")
        )

    fully_approved = all(
        line.approved_quantity >= line.quantity for line in lines
    )
    from .maintenance import facilities_approval_pending
    from .responsible import has_pending_owner_approvals

    awaiting_responsible = has_pending_owner_approvals(request)
    awaiting_facilities = (
        not awaiting_responsible and facilities_approval_pending(request)
    )
    if awaiting_responsible:
        request.status = LoanRequestStatus.RESPONSIBLE_APPROVAL
    elif awaiting_facilities:
        request.status = LoanRequestStatus.FACILITIES_APPROVAL
    else:
        request.status = (
            LoanRequestStatus.APPROVED
            if fully_approved
            else LoanRequestStatus.PARTIALLY_APPROVED
        )
    if request.decided_by_id is None:
        request.decided_by = actor
        request.decided_at = timezone.now()
    request.decision_notes = (notes or "").strip()
    request.save(
        update_fields=[
            "status",
            "decided_by",
            "decided_at",
            "decision_notes",
            "updated",
        ]
    )

    from .pickups import ensure_pickup

    ensure_pickup(request, actor)

    approved_text = ", ".join(
        f"{line.part.name} x {line.approved_quantity}"
        for line in lines
        if line.approved_quantity > 0
    )
    LoanEvent.record(
        request=request,
        event_type=LoanEventType.APPROVED,
        actor=actor,
        notes=(notes or "").strip()
        or f"Approved quantities: {approved_text}",
    )
    if awaiting_responsible:
        if changed_lines:
            notify_responsible_requested(request, changed_lines)
            notify_request_awaiting_responsible(request)
    elif awaiting_facilities:
        from .notifications import (
            notify_facilities_requested,
            notify_request_awaiting_facilities,
        )

        notify_facilities_requested(request)
        notify_request_awaiting_facilities(request)
    else:
        notify_request_decided(request)
    return request


@transaction.atomic
def reject_request(request: LoanRequest, actor, notes: str = "") -> LoanRequest:
    """Reject a pending request."""
    from ..permissions import can_approve

    if not can_approve(actor):
        raise PermissionDenied("You do not have permission to reject requests")

    request = LoanRequest.objects.select_for_update().get(pk=request.pk)
    if request.status not in {
        LoanRequestStatus.PENDING,
        LoanRequestStatus.RESPONSIBLE_APPROVAL,
        LoanRequestStatus.FACILITIES_APPROVAL,
        LoanRequestStatus.PARTIALLY_APPROVED,
    }:
        raise ValidationError(
            _(
                "Only pending, responsible-approval, facilities-approval or partially approved requests can be rejected"
            )
        )

    from ..models import LoanRequestAllocation

    LoanRequestAllocation.objects.filter(line__request=request).delete()
    request.status = LoanRequestStatus.REJECTED
    request.decided_by = actor
    request.decided_at = timezone.now()
    request.decision_notes = (notes or "").strip()
    request.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated"])

    from .pickups import cancel_pickup

    cancel_pickup(request, actor)

    LoanEvent.record(
        request=request,
        event_type=LoanEventType.REJECTED,
        actor=actor,
        notes=(notes or "").strip(),
    )
    notify_request_decided(request)
    return request


@transaction.atomic
def cancel_request(request: LoanRequest, actor, notes: str = "") -> LoanRequest:
    """Cancel a request, respecting ownership and state."""
    from ..permissions import can_cancel_request

    if not can_cancel_request(actor, request):
        raise PermissionDenied("You cannot cancel this request")

    request = LoanRequest.objects.select_for_update().get(pk=request.pk)
    if request.status in {
        LoanRequestStatus.FULFILLED,
        LoanRequestStatus.REJECTED,
        LoanRequestStatus.CANCELLED,
    }:
        raise ValidationError(_("This request can no longer be cancelled"))

    from ..models import LoanRequestAllocation

    LoanRequestAllocation.objects.filter(line__request=request).delete()
    request.status = LoanRequestStatus.CANCELLED
    request.decided_by = actor
    request.decided_at = timezone.now()
    request.decision_notes = (notes or "").strip()
    request.save(update_fields=["status", "decided_by", "decided_at", "decision_notes", "updated"])

    from .pickups import cancel_pickup

    cancel_pickup(request, actor)

    LoanEvent.record(
        request=request,
        event_type=LoanEventType.CANCELLED,
        actor=actor,
        notes=(notes or "").strip(),
    )
    from .notifications import notify_request_cancelled

    notify_request_cancelled(request)
    return request
