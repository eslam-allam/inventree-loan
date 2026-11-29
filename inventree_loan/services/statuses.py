"""Stock status rules for loan availability.

InvenTree stores a stock item's *logical* status code in ``status`` and an
optional custom status key in ``status_custom_key``.  The plugin lets an
administrator exclude either kind of status from loan requests.  All
availability calculations flow through the helpers in this module so the
public catalogue, allocation and handout agree on the same rules.
"""

from __future__ import annotations

from django.db import transaction
from django.utils.translation import gettext_lazy as _


def _available_logical_codes() -> set[int]:
    """Return the logical stock status codes which InvenTree treats as available."""
    from stock.status_codes import StockStatusGroups

    return {int(code) for code in StockStatusGroups.AVAILABLE_CODES}


def _builtin_status_codes() -> set[int]:
    """Return all built-in logical stock status codes."""
    from stock.status_codes import StockStatus

    return {int(status.value) for status in StockStatus.values()}


def requestable_status_options() -> list[dict]:
    """Return the built-in and custom statuses which are normally requestable.

    Statuses which InvenTree already treats as unavailable (lost, destroyed,
    quarantined, ...) are omitted: excluding them would have no effect.
    """
    from stock.status_codes import StockStatus

    available = _available_logical_codes()
    options: list[dict] = []

    for status in StockStatus.values():
        key = int(status.value)
        if key not in available:
            continue
        options.append(
            {
                "key": key,
                "label": str(status.label),
                "custom": False,
                "logical_key": key,
                "logical_label": str(status.label),
            }
        )

    try:
        custom_values = StockStatus.custom_values() or []
    except Exception:  # pragma: no cover - DB may not be ready yet
        custom_values = []

    for item in custom_values:
        logical_key = int(getattr(item, "logical_key", 0) or 0)
        if logical_key not in available:
            continue
        options.append(
            {
                "key": int(item.key),
                "label": str(item.label),
                "custom": True,
                "logical_key": logical_key,
                "logical_label": str(StockStatus.text(logical_key)),
            }
        )

    options.sort(key=lambda option: (option["custom"], option["key"]))
    return options


def stored_excluded_keys() -> set[int]:
    """Return the raw status keys stored in the database."""
    from ..models import LoanExcludedStatus

    return set(LoanExcludedStatus.objects.values_list("key", flat=True))


def excluded_status_keys() -> set[int]:
    """Return configured exclusions which still map to a requestable status."""
    known = {option["key"] for option in requestable_status_options()}
    return stored_excluded_keys() & known


def status_exclusions() -> tuple[set[int], set[int]]:
    """Return ``(built-in, custom)`` status keys excluded from loans.

    This is the hot-path helper used by availability calculations, so it does
    not query the custom status table.  Keys which do not match any built-in
    status are treated as custom keys; stale keys simply never match a stock
    item and are harmless.
    """
    excluded = stored_excluded_keys()
    if not excluded:
        return set(), set()

    logical = excluded & _builtin_status_codes()
    return logical, excluded - logical


def status_is_excluded(
    status,
    custom_key=None,
    *,
    logical_excluded: set[int] | None = None,
    custom_excluded: set[int] | None = None,
) -> bool:
    """Return True if the effective stock status is excluded from loans.

    Callers which check many items should compute ``status_exclusions()`` once
    and pass the result in to avoid repeated database lookups.
    """
    if logical_excluded is None or custom_excluded is None:
        logical_excluded, custom_excluded = status_exclusions()

    if custom_key is not None:
        try:
            return int(custom_key) in custom_excluded
        except (TypeError, ValueError):
            return False

    try:
        return int(status) in logical_excluded
    except (TypeError, ValueError):
        return False


def availability_payload() -> dict:
    """Return status options and current exclusions for the settings UI."""
    options = requestable_status_options()
    excluded = excluded_status_keys()
    return {
        "excluded": sorted(excluded),
        "statuses": [
            {**option, "excluded": option["key"] in excluded} for option in options
        ],
    }


def save_excluded_stock_statuses(keys) -> set[int]:
    """Validate and persist the excluded status keys.

    Raises ``ValueError`` for keys which are not currently requestable.  This
    prevents a stale or fabricated status key from being stored.
    """
    from ..models import LoanExcludedStatus

    options = {option["key"]: option for option in requestable_status_options()}
    cleaned: dict[int, dict] = {}

    for value in keys or []:
        try:
            key = int(value)
        except (TypeError, ValueError):
            raise ValueError(
                str(_("Invalid stock status key: %(value)s")) % {"value": value}
            ) from None
        if key not in options:
            raise ValueError(
                str(_("Stock status %(key)s is not available for loan requests"))
                % {"key": key}
            )
        cleaned[key] = options[key]

    with transaction.atomic():
        LoanExcludedStatus.objects.all().delete()
        label_max = LoanExcludedStatus._meta.get_field("label").max_length
        LoanExcludedStatus.objects.bulk_create(
            [
                LoanExcludedStatus(
                    key=key, label=str(options[key]["label"])[:label_max]
                )
                for key in sorted(cleaned)
            ]
        )
    return set(cleaned)
