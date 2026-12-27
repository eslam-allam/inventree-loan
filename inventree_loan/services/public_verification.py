"""Email-code verification for anonymous public loan requests."""

from __future__ import annotations

import math
import re
import secrets
from datetime import date, timedelta

from django.contrib.auth.hashers import check_password, make_password
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ..config import email_enabled, get_public_field_config
from ..models import PublicRequestVerification
from .notifications import send_email_address

CODE_TTL = timedelta(minutes=10)
RESEND_COOLDOWN = timedelta(seconds=30)
MAX_ATTEMPTS = 5
CODE_LENGTH = 6


class PublicVerificationError(Exception):
    """A user-facing public verification failure."""

    def __init__(
        self,
        message,
        *,
        status_code: int = 400,
        retry_after_seconds: int | None = None,
    ):
        self.message = str(message)
        self.status_code = status_code
        self.retry_after_seconds = retry_after_seconds
        super().__init__(self.message)


def _require_email_delivery() -> None:
    if not email_enabled():
        raise PublicVerificationError(
            _("Email verification requires email delivery to be enabled."),
            status_code=503,
        )


def _generate_code() -> str:
    return f"{secrets.randbelow(10 ** CODE_LENGTH):0{CODE_LENGTH}d}"


def _iso_date(value) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, str):
        return value
    return value.isoformat()


def _serialize_payload(data: dict) -> dict:
    lines = []
    for raw in data.get("lines", []):
        line = dict(raw)
        line["quantity"] = str(line.get("quantity", 1))
        lines.append(line)
    return {
        "requester_name": str(data.get("requester_name") or "").strip(),
        "requester_email": str(data.get("requester_email") or "")
        .strip()
        .lower(),
        "lines": lines,
        "purpose": str(data.get("purpose") or ""),
        "needed_by": _iso_date(data.get("needed_by")),
        "return_by": _iso_date(data.get("return_by")),
        "notes": str(data.get("notes") or ""),
        "responsibility_ack": bool(data.get("responsibility_ack", False)),
        "signature": str(data.get("signature") or ""),
        "custom_fields": data.get("custom_fields") or {},
    }


def _parse_date(value):
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _create_anonymous_request(
    *,
    lines,
    purpose: str,
    needed_by,
    return_by,
    notes: str,
    responsibility_ack: bool,
    requester_name: str,
    requester_email: str,
    signature: str,
    custom_fields: dict,
):
    from .requests import create_request

    return create_request(
        None,
        lines,
        purpose=purpose,
        needed_by=needed_by,
        return_by=return_by,
        notes=notes,
        responsibility_ack=responsibility_ack,
        requester_name=requester_name,
        requester_email=requester_email,
        signature=signature,
        allow_anonymous=True,
        require_signature=True,
        purpose_required=get_public_field_config().get("purpose") == "required",
        custom_fields=custom_fields,
    )


def create_public_request(data: dict):
    """Create an anonymous request from validated serializer data."""
    return _create_anonymous_request(
        lines=data["lines"],
        purpose=data.get("purpose", ""),
        needed_by=data.get("needed_by"),
        return_by=data.get("return_by"),
        notes=data.get("notes", ""),
        responsibility_ack=data.get("responsibility_ack", False),
        requester_name=data.get("requester_name", ""),
        requester_email=data.get("requester_email", ""),
        signature=data.get("signature", ""),
        custom_fields=data.get("custom_fields", {}),
    )


def _create_request_from_payload(payload: dict):
    return _create_anonymous_request(
        lines=payload.get("lines", []),
        purpose=payload.get("purpose", ""),
        needed_by=_parse_date(payload.get("needed_by")),
        return_by=_parse_date(payload.get("return_by")),
        notes=payload.get("notes", ""),
        responsibility_ack=payload.get("responsibility_ack", False),
        requester_name=payload.get("requester_name", ""),
        requester_email=payload.get("requester_email", ""),
        signature=payload.get("signature", ""),
        custom_fields=payload.get("custom_fields", {}) or {},
    )


def _send_code(verification: PublicRequestVerification, code: str) -> None:
    minutes = int(CODE_TTL.total_seconds() // 60)
    message = str(
        _(
            "Your loan request verification code is %(code)s.\n\n"
            "Enter it on the request form within %(minutes)s minutes to send "
            "your request. If you did not start a loan request, you can ignore "
            "this email."
        )
        % {"code": code, "minutes": minutes}
    )
    send_email_address(
        verification.email,
        str(_("Your InvenTree loan request verification code")),
        message,
    )


def _validate_payload(payload: dict) -> None:
    """Validate that a pending payload can become a request right now."""
    from .requests import validate_anonymous_request

    validate_anonymous_request(
        payload.get("lines", []),
        purpose=payload.get("purpose", ""),
        needed_by=_parse_date(payload.get("needed_by")),
        return_by=_parse_date(payload.get("return_by")),
        notes=payload.get("notes", ""),
        responsibility_ack=payload.get("responsibility_ack", False),
        requester_name=payload.get("requester_name", ""),
        requester_email=payload.get("requester_email", ""),
        signature=payload.get("signature", ""),
        purpose_required=get_public_field_config().get("purpose") == "required",
        custom_fields=payload.get("custom_fields", {}) or {},
    )


def _cooldown_error(remaining_seconds: float) -> PublicVerificationError:
    wait = max(int(math.ceil(remaining_seconds)), 1)
    return PublicVerificationError(
        _(
            "Please wait %(seconds)s seconds before requesting another code."
        )
        % {"seconds": wait},
        status_code=429,
        retry_after_seconds=wait,
    )


def create_public_verification(data: dict) -> PublicRequestVerification:
    """Store a pending public request and email its one-time code."""
    _require_email_delivery()
    email = str(data.get("requester_email") or "").strip().lower()
    if not email:
        raise PublicVerificationError(_("Enter your email address."))
    payload = _serialize_payload(data)
    _validate_payload(payload)
    now = timezone.now()
    error = None
    verification = None
    with transaction.atomic():
        existing = (
            PublicRequestVerification.objects.select_for_update()
            .filter(email__iexact=email, consumed_at__isnull=True)
            .order_by("-sent_at")
            .first()
        )
        remaining = (
            (existing.sent_at + RESEND_COOLDOWN - now).total_seconds()
            if existing is not None
            else 0
        )
        if remaining > 0:
            error = _cooldown_error(remaining)
        else:
            # Replace any older pending codes for this email address.
            PublicRequestVerification.objects.filter(
                email__iexact=email, consumed_at__isnull=True
            ).delete()
            code = _generate_code()
            verification = PublicRequestVerification.objects.create(
                email=email,
                code_hash=make_password(code),
                payload=payload,
                expires_at=now + CODE_TTL,
                sent_at=now,
            )
            _send_code(verification, code)
    if error is not None:
        raise error
    return verification


def resend_public_verification(token) -> PublicRequestVerification:
    """Replace the code for a pending verification and email it again."""
    _require_email_delivery()
    now = timezone.now()
    error = None
    with transaction.atomic():
        verification = (
            PublicRequestVerification.objects.select_for_update()
            .filter(token=token)
            .first()
        )
        if verification is None:
            error = PublicVerificationError(
                _("This verification code is invalid or has expired.")
            )
        elif verification.consumed_at:
            error = PublicVerificationError(
                _("This verification code has already been used.")
            )
        else:
            remaining = (
                verification.sent_at + RESEND_COOLDOWN - now
            ).total_seconds()
            if remaining > 0:
                error = _cooldown_error(remaining)
            else:
                code = _generate_code()
                verification.code_hash = make_password(code)
                verification.expires_at = now + CODE_TTL
                verification.sent_at = now
                verification.attempts = 0
                verification.save(
                    update_fields=[
                        "code_hash",
                        "expires_at",
                        "sent_at",
                        "attempts",
                        "updated",
                    ]
                )
                _send_code(verification, code)
    if error is not None:
        raise error
    return verification


def verify_public_request(token, code) -> object:
    """Consume a valid code and create the pending loan request."""
    _require_email_delivery()
    code = re.sub(r"\s+", "", str(code or ""))
    now = timezone.now()
    error = None
    loan_request = None
    with transaction.atomic():
        verification = (
            PublicRequestVerification.objects.select_for_update()
            .filter(token=token)
            .first()
        )
        if verification is None:
            error = PublicVerificationError(
                _("This verification code is invalid or has expired.")
            )
        elif verification.consumed_at:
            error = PublicVerificationError(
                _("This verification code has already been used.")
            )
        elif verification.expires_at <= now:
            error = PublicVerificationError(
                _("This verification code has expired. Request a new code.")
            )
        elif verification.attempts >= MAX_ATTEMPTS:
            error = PublicVerificationError(
                _("Too many incorrect codes. Request a new code.")
            )
        elif not code or not check_password(code, verification.code_hash):
            verification.attempts += 1
            verification.save(update_fields=["attempts", "updated"])
            if verification.attempts >= MAX_ATTEMPTS:
                error = PublicVerificationError(
                    _("Too many incorrect codes. Request a new code.")
                )
            else:
                error = PublicVerificationError(
                    _("That verification code is incorrect.")
                )
        else:
            loan_request = _create_request_from_payload(verification.payload)
            verification.consumed_at = now
            verification.save(update_fields=["consumed_at", "updated"])
    if error is not None:
        raise error
    return loan_request


def verification_timing() -> dict:
    """Return timing values used by API responses."""
    return {
        "expires_in_seconds": int(CODE_TTL.total_seconds()),
        "resend_after_seconds": int(RESEND_COOLDOWN.total_seconds()),
    }


def purge_public_verifications() -> int:
    """Delete expired, consumed or stale verification records."""
    now = timezone.now()
    deleted, _detail = PublicRequestVerification.objects.filter(
        Q(expires_at__lte=now) | Q(consumed_at__isnull=False)
    ).delete()
    return deleted
