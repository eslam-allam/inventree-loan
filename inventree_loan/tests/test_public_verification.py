"""Public request email verification tests."""

import re
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.utils import timezone
from InvenTree.unit_test import InvenTreeAPITestCase
from part.models import Part, PartCategory
from plugin.registry import registry
from stock.models import StockItem, StockLocation
from stock.status_codes import StockStatus

from inventree_loan.models import (
    LoanRequest,
    PublicRequestVerification,
)
from inventree_loan.tasks import purge_public_verifications

from .base import LoanPluginTestMixin

TEST_SIGNATURE = "data:image/png;base64,AAAA"


class PublicEmailVerificationTests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """Optional one-time email code before an anonymous request is created."""

    def setUp(self):
        super().setUp()
        self.category = PartCategory.objects.create(name="Verification Category")
        self.part = Part.objects.create(
            name="Verification Part",
            category=self.category,
            IPN="VERIFY-1",
        )
        self.location = StockLocation.objects.create(name="Verification Shelf")
        StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("10"),
            status=StockStatus.OK.value,
        )

    @contextmanager
    def settings(self, *, verification=True, email=True):
        config_values = {
            "REQUIRE_PUBLIC_EMAIL_VERIFICATION": verification,
            "ENABLE_EMAIL": email,
            "ALLOW_ANONYMOUS_REQUESTS": True,
        }
        notification_values = {
            "ENABLE_EMAIL": email,
            "EMAIL_FROM": "loans@example.test",
            "EMAIL_LINK_BASE": "https://inventory.example.test",
        }

        def config_setting(key, default=None):
            return config_values.get(key, default)

        def notification_setting(key, default=None):
            return notification_values.get(key, default)

        with patch(
            "inventree_loan.config.get_setting", side_effect=config_setting
        ), patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=notification_setting,
        ):
            yield

    def payload(self, **overrides):
        data = {
            "requester_name": "Public Requester",
            "requester_email": "public@example.test",
            "purpose": "Verification testing",
            "responsibility_ack": True,
            "signature": TEST_SIGNATURE,
            "lines": [{"part_id": self.part.pk, "quantity": 1}],
        }
        data.update(overrides)
        return data

    def submit(self, **overrides):
        return self.client.post(
            "/plugin/loan/api/public/requests/",
            self.payload(**overrides),
            format="json",
        )

    def verify(self, verification_id, code):
        return self.client.post(
            "/plugin/loan/api/public/requests/verify/",
            {"verification_id": str(verification_id), "code": code},
            format="json",
        )

    def resend(self, verification_id):
        return self.client.post(
            "/plugin/loan/api/public/requests/verify/resend/",
            {"verification_id": str(verification_id)},
            format="json",
        )

    def issue_code(self):
        with self.settings(), patch(
            "InvenTree.tasks.offload_task"
        ) as offload:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.submit()
        self.assertEqual(response.status_code, 202, response.data)
        verification = PublicRequestVerification.objects.get()
        self.assertEqual(offload.call_count, 1)
        body = offload.call_args.args[2]
        recipient = offload.call_args.args[4]
        self.assertEqual(recipient, "public@example.test")
        match = re.search(r"\b(\d{6})\b", body)
        self.assertIsNotNone(match)
        code = match.group(1)
        self.assertNotEqual(verification.code_hash, code)
        return verification, code

    def test_legacy_submission_without_verification(self):
        with self.settings(verification=False, email=False), patch(
            "InvenTree.tasks.offload_task"
        ) as offload:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.submit()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(LoanRequest.objects.count(), 1)
        self.assertEqual(PublicRequestVerification.objects.count(), 0)
        offload.assert_not_called()

    def test_request_is_created_only_after_valid_code(self):
        verification, code = self.issue_code()
        self.assertEqual(LoanRequest.objects.count(), 0)
        self.assertEqual(verification.email, "public@example.test")
        self.assertIsNone(verification.consumed_at)
        self.assertGreater(verification.expires_at, timezone.now())

        wrong_code = "000000" if code != "000000" else "111111"
        with self.settings():
            response = self.verify(verification.token, wrong_code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(LoanRequest.objects.count(), 0)
        verification.refresh_from_db()
        self.assertEqual(verification.attempts, 1)

        with self.settings(), patch(
            "InvenTree.tasks.offload_task"
        ), self.captureOnCommitCallbacks(execute=True):
            response = self.verify(verification.token, code)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["requester_email"], "public@example.test")
        self.assertEqual(LoanRequest.objects.count(), 1)
        created = LoanRequest.objects.get()
        self.assertEqual(created.requester_email_display, "public@example.test")
        self.assertEqual(created.lines.count(), 1)
        verification.refresh_from_db()
        self.assertIsNotNone(verification.consumed_at)

        with self.settings():
            reused = self.verify(verification.token, code)
        self.assertEqual(reused.status_code, 400)
        self.assertIn("already been used", str(reused.data["detail"]))
        self.assertEqual(LoanRequest.objects.count(), 1)

    def test_initial_submission_respects_per_email_cooldown(self):
        with patch(
            "inventree_loan.services.public_verification._generate_code",
            side_effect=["111111", "222222"],
        ):
            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    first = self.submit()
            self.assertEqual(first.status_code, 202, first.data)
            self.assertEqual(offload.call_count, 1)
            old = PublicRequestVerification.objects.get()

            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    second = self.submit()
            self.assertEqual(second.status_code, 429)
            self.assertIn("retry_after_seconds", second.data)
            offload.assert_not_called()
            self.assertEqual(PublicRequestVerification.objects.count(), 1)

            PublicRequestVerification.objects.filter(pk=old.pk).update(
                sent_at=timezone.now() - timedelta(seconds=31)
            )
            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    third = self.submit()
            self.assertEqual(third.status_code, 202, third.data)
            self.assertEqual(offload.call_count, 1)
            self.assertIn("222222", offload.call_args.args[2])
            self.assertNotIn("111111", offload.call_args.args[2])
            replacement = PublicRequestVerification.objects.get()
            self.assertNotEqual(replacement.pk, old.pk)

            with self.settings():
                rejected = self.verify(old.token, "111111")
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(LoanRequest.objects.count(), 0)

            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ), self.captureOnCommitCallbacks(execute=True):
                verified = self.verify(replacement.token, "222222")
            self.assertEqual(verified.status_code, 201, verified.data)
            self.assertEqual(LoanRequest.objects.count(), 1)

    def test_invalid_payload_is_rejected_before_code_email(self):
        self.part.active = False
        self.part.save(update_fields=["active"])
        with self.settings(), patch(
            "InvenTree.tasks.offload_task"
        ) as offload:
            with self.captureOnCommitCallbacks(execute=True):
                inactive = self.submit()
        self.assertEqual(inactive.status_code, 400)
        self.assertIn("lines", inactive.data)
        self.assertEqual(PublicRequestVerification.objects.count(), 0)
        offload.assert_not_called()

        self.part.active = True
        self.part.save(update_fields=["active"])
        with self.settings(), patch(
            "InvenTree.tasks.offload_task"
        ) as offload:
            with self.captureOnCommitCallbacks(execute=True):
                unavailable = self.submit(
                    lines=[{"part_id": self.part.pk, "quantity": 99}]
                )
        self.assertEqual(unavailable.status_code, 400)
        self.assertIn("quantity", unavailable.data)
        self.assertEqual(PublicRequestVerification.objects.count(), 0)
        offload.assert_not_called()
        self.assertEqual(LoanRequest.objects.count(), 0)

    def test_verification_setting_requires_email_delivery(self):
        plugin = registry.get_plugin("loan")
        plugin.set_setting("ENABLE_EMAIL", False)
        with self.assertRaises(ValidationError):
            plugin.set_setting("REQUIRE_PUBLIC_EMAIL_VERIFICATION", True)
        self.assertFalse(
            bool(
                plugin.get_setting(
                    "REQUIRE_PUBLIC_EMAIL_VERIFICATION",
                    backup_value=False,
                )
            )
        )
        plugin.set_setting("ENABLE_EMAIL", True)
        plugin.set_setting("REQUIRE_PUBLIC_EMAIL_VERIFICATION", True)
        self.assertTrue(plugin.get_setting("REQUIRE_PUBLIC_EMAIL_VERIFICATION"))

    def test_email_disabled_rejects_verification_submission(self):
        with self.settings(verification=True, email=False), patch(
            "InvenTree.tasks.offload_task"
        ) as offload:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.submit()
        self.assertEqual(response.status_code, 503)
        self.assertIn("email delivery", str(response.data["detail"]).lower())
        self.assertEqual(LoanRequest.objects.count(), 0)
        self.assertEqual(PublicRequestVerification.objects.count(), 0)
        offload.assert_not_called()

    def test_disabling_email_blocks_pending_code_verification(self):
        verification, code = self.issue_code()
        with self.settings(verification=True, email=False), patch(
            "InvenTree.tasks.offload_task"
        ):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.verify(verification.token, code)
        self.assertEqual(response.status_code, 503)
        self.assertIn("email delivery", str(response.data["detail"]).lower())
        self.assertEqual(LoanRequest.objects.count(), 0)
        verification.refresh_from_db()
        self.assertIsNone(verification.consumed_at)

    def test_expired_code_is_rejected(self):
        verification, code = self.issue_code()
        PublicRequestVerification.objects.filter(pk=verification.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with self.settings():
            response = self.verify(verification.token, code)
        self.assertEqual(response.status_code, 400)
        self.assertIn("expired", str(response.data["detail"]).lower())
        self.assertEqual(LoanRequest.objects.count(), 0)
        verification.refresh_from_db()
        self.assertIsNone(verification.consumed_at)

    def test_wrong_code_attempt_limit(self):
        verification, code = self.issue_code()
        wrong_code = "000000" if code != "000000" else "111111"
        with self.settings():
            for attempt in range(1, 6):
                response = self.verify(verification.token, wrong_code)
                self.assertEqual(response.status_code, 400)
                verification.refresh_from_db()
                self.assertEqual(verification.attempts, attempt)
            locked = self.verify(verification.token, code)
        self.assertEqual(locked.status_code, 400)
        self.assertIn("too many", str(locked.data["detail"]).lower())
        self.assertEqual(LoanRequest.objects.count(), 0)

    def test_resend_is_throttled_and_replaces_code(self):
        with patch(
            "inventree_loan.services.public_verification._generate_code",
            side_effect=["111111", "222222"],
        ):
            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.submit()
            self.assertEqual(response.status_code, 202, response.data)
            verification = PublicRequestVerification.objects.get()

            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    throttled = self.resend(verification.token)
            self.assertEqual(throttled.status_code, 429)
            self.assertIn("retry_after_seconds", throttled.data)
            offload.assert_not_called()

            PublicRequestVerification.objects.filter(
                pk=verification.pk
            ).update(sent_at=timezone.now() - timedelta(seconds=31))
            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ) as offload:
                with self.captureOnCommitCallbacks(execute=True):
                    resent = self.resend(verification.token)
            self.assertEqual(resent.status_code, 200, resent.data)
            self.assertEqual(offload.call_count, 1)
            self.assertIn("222222", offload.call_args.args[2])
            self.assertNotIn("111111", offload.call_args.args[2])

            with self.settings():
                old = self.verify(verification.token, "111111")
            self.assertEqual(old.status_code, 400)
            self.assertEqual(LoanRequest.objects.count(), 0)

            with self.settings(), patch(
                "InvenTree.tasks.offload_task"
            ), self.captureOnCommitCallbacks(execute=True):
                created = self.verify(verification.token, "222222")
            self.assertEqual(created.status_code, 201, created.data)
            self.assertEqual(LoanRequest.objects.count(), 1)

    def test_signed_in_request_skips_verification(self):
        with self.settings(verification=True, email=True), patch(
            "InvenTree.tasks.offload_task"
        ), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                "/plugin/loan/api/requests/",
                {
                    "purpose": "Authenticated request",
                    "responsibility_ack": True,
                    "signature": TEST_SIGNATURE,
                    "lines": [{"part_id": self.part.pk, "quantity": 1}],
                },
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(LoanRequest.objects.count(), 1)
        self.assertEqual(PublicRequestVerification.objects.count(), 0)

    def test_purge_removes_expired_and_consumed_verifications(self):
        now = timezone.now()
        active = PublicRequestVerification.objects.create(
            email="active@example.test",
            code_hash="x",
            payload={},
            expires_at=now + timedelta(minutes=5),
        )
        expired = PublicRequestVerification.objects.create(
            email="expired@example.test",
            code_hash="x",
            payload={},
            expires_at=now - timedelta(minutes=1),
        )
        consumed = PublicRequestVerification.objects.create(
            email="used@example.test",
            code_hash="x",
            payload={},
            expires_at=now + timedelta(minutes=5),
            consumed_at=now,
        )
        deleted = purge_public_verifications()
        self.assertEqual(deleted, 2)
        self.assertTrue(
            PublicRequestVerification.objects.filter(pk=active.pk).exists()
        )
        self.assertFalse(
            PublicRequestVerification.objects.filter(pk=expired.pk).exists()
        )
        self.assertFalse(
            PublicRequestVerification.objects.filter(pk=consumed.pk).exists()
        )

        out = StringIO()
        call_command("purge_public_verifications", stdout=out)
        self.assertIn("Purged 0 public request verification record(s).", out.getvalue())

    def test_signed_in_public_form_uses_account_request_endpoint(self):
        response = self.client.get("/plugin/loan/request/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "accountRequestAllowed: true")

        self.logout()
        response = self.client.get("/plugin/loan/request/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "accountRequestAllowed: false")

    def test_public_form_announces_verification_requirement(self):
        self.logout()
        with self.settings(verification=True, email=True):
            response = self.client.get("/plugin/loan/request/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-require-email-verification="true"')
        self.assertContains(response, "6-digit verification code")

        with self.settings(verification=True, email=False):
            response = self.client.get("/plugin/loan/request/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "email delivery is disabled")
