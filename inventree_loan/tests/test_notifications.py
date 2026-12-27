"""Notification email tests."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from common.models import NotificationMessage
from company.models import Company
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from InvenTree.unit_test import InvenTreeAPITestCase, InvenTreeTestCase
from part.models import Part, PartCategory
from users.models import Owner

from inventree_loan.models import (
    Loan,
    LoanRequest,
    LoanRequestLine,
    LoanRequestStatus,
    LoanStaff,
    LoanStaffRole,
    LoanStatus,
)
from inventree_loan.services.notifications import (
    notify_facilities_complete,
    notify_facilities_requested,
    notify_loan_issued,
    notify_request_decided,
    notify_request_submitted,
    notify_responsible_requested,
    send_email_address,
)
from inventree_loan.tasks import send_email_task

from .base import LoanPluginTestMixin

BASE_URL = "https://inventory.example.test"


def email_settings(enabled=True):
    def _setting(key, default=None):
        if key == "ENABLE_EMAIL":
            return enabled
        if key == "EMAIL_LINK_BASE":
            return BASE_URL
        return default

    return _setting


class NotificationEmailTests(LoanPluginTestMixin, InvenTreeTestCase):
    """Background delivery and email content."""

    def setUp(self):
        super().setUp()
        category = PartCategory.objects.create(name="Email Category")
        self.part = Part.objects.create(
            name="Email Part", category=category, IPN="EMAIL-1"
        )
        self.request = LoanRequest.objects.create(
            requester=self.user,
            purpose="Email testing",
            responsibility_ack=True,
        )
        LoanRequestLine.objects.create(
            request=self.request,
            part=self.part,
            quantity=Decimal("3"),
        )

        self.staff = get_user_model().objects.create_user(
            username="notification-staff",
            email="staff@example.test",
            password="password",
        )
        LoanStaff.objects.create(
            user=self.staff, role=LoanStaffRole.APPROVER
        )
        self.owner_user = get_user_model().objects.create_user(
            username="notification-owner",
            email="owner@example.test",
            password="password",
        )
        self.owner, _ = Owner.objects.get_or_create(
            owner_type=ContentType.objects.filter(
                app_label="auth", model="user"
            ).get(),
            owner_id=self.owner_user.pk,
        )

        self.anon_request = LoanRequest.objects.create(
            requester=None,
            requester_name="Anonymous Requester",
            requester_email="anon@example.test",
            purpose="Anonymous email testing",
            responsibility_ack=True,
        )
        LoanRequestLine.objects.create(
            request=self.anon_request,
            part=self.part,
            quantity=Decimal("3"),
        )

    def test_email_is_queued_with_absolute_details(self):
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                send_email_address(
                    "requester@example.test",
                    "Loan request update",
                    "Your request was updated.",
                    request=self.request,
                )

        offload.assert_called_once()
        taskname, subject, body, from_email, recipient = offload.call_args.args
        self.assertEqual(taskname, "inventree_loan.tasks.send_email_task")
        self.assertEqual(subject, "Loan request update")
        self.assertEqual(recipient, "requester@example.test")
        self.assertIn(self.request.reference, body)
        self.assertIn("Email Part (EMAIL-1)", body)
        self.assertIn("requested 3", body)
        self.assertIn(
            f"{BASE_URL}/plugin/loan/requests/{self.request.pk}/",
            body,
        )
        self.assertEqual(
            offload.call_args.kwargs.get("group"), "loan-email"
        )

    def test_email_is_not_queued_when_disabled(self):
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(enabled=False),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                send_email_address(
                    "requester@example.test",
                    "Loan request update",
                    "Your request was updated.",
                    request=self.request,
                )
        offload.assert_not_called()

    def test_email_task_delivers_mail(self):
        with patch(
            "inventree_loan.tasks.get_setting",
            side_effect=email_settings(enabled=True),
        ), patch("django.core.mail.send_mail") as smtp:
            send_email_task(
                "Subject",
                "Body",
                "from@example.test",
                "to@example.test",
            )
        smtp.assert_called_once()
        self.assertEqual(smtp.call_args.args[0], "Subject")
        self.assertEqual(smtp.call_args.args[1], "Body")
        self.assertEqual(smtp.call_args.args[3], ["to@example.test"])

    def test_email_task_does_not_deliver_when_disabled(self):
        with patch(
            "inventree_loan.tasks.get_setting",
            side_effect=email_settings(enabled=False),
        ), patch("django.core.mail.send_mail") as smtp:
            send_email_task(
                "Subject",
                "Body",
                "from@example.test",
                "to@example.test",
            )
        smtp.assert_not_called()

    def test_email_task_logs_delivery_failure(self):
        with patch(
            "inventree_loan.tasks.get_setting",
            side_effect=email_settings(enabled=True),
        ), patch(
            "django.core.mail.send_mail",
            side_effect=RuntimeError("smtp down"),
        ), patch("inventree_loan.tasks.logger.exception") as logged:
            send_email_task(
                "Subject",
                "Body",
                "from@example.test",
                "to@example.test",
            )
        logged.assert_called_once()
        self.assertEqual(logged.call_args.args[0], "loan_email_delivery_failed")
        self.assertEqual(logged.call_args.kwargs["recipient"], "to@example.test")
        self.assertEqual(logged.call_args.kwargs["subject"], "Subject")

    def test_manager_email_for_anonymous_request_uses_native_link(self):
        expected = (
            f"{BASE_URL}/plugin/loan/requests/{self.anon_request.pk}/?approve=1"
        )
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_request_submitted(self.anon_request)

        message = NotificationMessage.objects.filter(
            user=self.staff, category="loan"
        ).latest("pk")
        self.assertEqual(message.link, expected)
        self.assertEqual(offload.call_count, 1)
        body = offload.call_args.args[2]
        self.assertIn(expected, body)
        self.assertNotIn("/plugin/loan/track/", body)

    def test_requester_email_for_anonymous_request_uses_public_link(self):
        expected = (
            f"{BASE_URL}/plugin/loan/track/"
            f"{self.anon_request.public_token}/"
        )
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_request_decided(self.anon_request)

        self.assertEqual(offload.call_count, 1)
        body = offload.call_args.args[2]
        self.assertIn(expected, body)
        self.assertNotIn(
            f"/plugin/loan/requests/{self.anon_request.pk}/", body
        )

    def test_responsible_owner_email_for_anonymous_request_uses_native_link(self):
        self.anon_request.require_responsible_approval = True
        self.anon_request.save(update_fields=["require_responsible_approval"])
        line = self.anon_request.lines.first()
        line.responsible_owner = self.owner
        line.approved_quantity = Decimal("1")
        line.save(update_fields=["responsible_owner", "approved_quantity"])

        expected = (
            f"{BASE_URL}/plugin/loan/requests/{self.anon_request.pk}/?action=owner"
        )
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_responsible_requested(self.anon_request, [line])

        message = NotificationMessage.objects.filter(
            user=self.owner_user, category="loan"
        ).latest("pk")
        self.assertEqual(message.link, expected)
        self.assertEqual(offload.call_count, 1)
        body = offload.call_args.args[2]
        self.assertIn(expected, body)
        self.assertNotIn("/plugin/loan/track/", body)

    def test_facilities_request_email_deep_links_to_facilities_panel(self):
        group = Group.objects.create(name="Facilities Link")
        facilities_user = get_user_model().objects.create_user(
            username="facilities-link",
            email="facilities@example.test",
            password="password",
        )
        facilities_user.groups.add(group)
        supplier = Company.objects.create(
            name="Facilities Link Supplier", is_supplier=True
        )
        request = LoanRequest.objects.create(
            requester=self.user,
            purpose="Facilities link testing",
            responsibility_ack=True,
            is_external_maintenance=True,
            supplier=supplier,
            status=LoanRequestStatus.FACILITIES_APPROVAL,
            require_facilities_approval=True,
        )
        expected = (
            f"{BASE_URL}/plugin/loan/requests/{request.pk}/?action=facilities"
        )

        def facilities_setting(key, default=None):
            if key == "FACILITIES_GROUP":
                return group
            return default

        with patch(
            "inventree_loan.config.get_setting",
            side_effect=facilities_setting,
        ), patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_facilities_requested(request)

        message = NotificationMessage.objects.filter(
            user=facilities_user, category="loan"
        ).latest("pk")
        self.assertEqual(message.link, expected)
        self.assertEqual(offload.call_count, 1)
        self.assertEqual(offload.call_args.args[4], facilities_user.email)
        self.assertIn(expected, offload.call_args.args[2])

    def test_maintenance_loan_notifications_use_requester_email(self):
        staff = get_user_model().objects.create_user(
            username="maintenance-notify-staff",
            email="maintenance-staff@example.test",
            password="password",
        )
        supplier = Company.objects.create(
            name="Notification Supplier",
            is_supplier=True,
            email="supplier@example.test",
        )
        request = LoanRequest.objects.create(
            requester=staff,
            requester_name="Maintenance Staff",
            requester_email="maintenance-staff@example.test",
            is_external_maintenance=True,
            supplier=supplier,
            status=LoanRequestStatus.APPROVED,
            purpose="Maintenance notification testing",
            responsibility_ack=True,
        )
        loan = Loan.objects.create(
            request=request,
            borrower=staff,
            borrower_name=supplier.name,
            borrower_email=supplier.email,
            issued_by=staff,
            issued_at=timezone.now(),
            due_at=timezone.now() + timedelta(days=7),
            status=LoanStatus.ACTIVE,
        )

        self.assertEqual(loan.borrower_email_display, supplier.email)
        self.assertEqual(loan.notification_email, staff.email)

        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_loan_issued(loan)

        recipients = [call.args[4] for call in offload.call_args_list]
        self.assertEqual(recipients, [staff.email])
        self.assertNotIn(supplier.email, recipients)

    def test_facilities_complete_splits_links_and_dedupes(self):
        self.anon_request.is_external_maintenance = True
        self.anon_request.decided_by = self.staff
        self.anon_request.save(
            update_fields=["is_external_maintenance", "decided_by"]
        )

        staff_link = f"{BASE_URL}/plugin/loan/requests/{self.anon_request.pk}/"
        requester_link = (
            f"{BASE_URL}/plugin/loan/track/"
            f"{self.anon_request.public_token}/"
        )
        with patch(
            "inventree_loan.services.notifications.get_setting",
            side_effect=email_settings(),
        ), patch("InvenTree.tasks.offload_task") as offload:
            with self.captureOnCommitCallbacks(execute=True):
                notify_facilities_complete(self.anon_request)

        # One email to the anonymous requester and one to the deduped staff
        # recipient even though the approver is both decided_by and manager.
        self.assertEqual(offload.call_count, 2)
        bodies = {call.args[4]: call.args[2] for call in offload.call_args_list}
        self.assertIn("anon@example.test", bodies)
        self.assertIn("staff@example.test", bodies)
        self.assertIn(requester_link, bodies["anon@example.test"])
        self.assertIn(staff_link, bodies["staff@example.test"])

        message = NotificationMessage.objects.filter(
            user=self.staff, category="loan"
        ).latest("pk")
        self.assertEqual(message.link, staff_link)


class RequestLinkRedirectTests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """Redirect and public-tracking fallbacks for request links."""

    def test_request_detail_preserves_approve_query(self):
        request = LoanRequest.objects.create(
            requester=self.user,
            purpose="Redirect testing",
            responsibility_ack=True,
        )
        response = self.client.get(
            f"/plugin/loan/requests/{request.pk}/?approve=1"
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.url.endswith(
                f"/web/plugin/loan/requests/{request.pk}?approve=1"
            )
        )

    def test_request_detail_preserves_action_query(self):
        request = LoanRequest.objects.create(
            requester=self.user,
            purpose="Redirect action testing",
            responsibility_ack=True,
        )
        response = self.client.get(
            f"/plugin/loan/requests/{request.pk}/?action=owner"
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            response.url.endswith(
                f"/web/plugin/loan/requests/{request.pk}?action=owner"
            )
        )

    def test_public_tracking_page_offers_staff_a_way_back(self):
        manager = get_user_model().objects.create_user(
            username="tracking-manager", password="password"
        )
        LoanStaff.objects.create(user=manager, role=LoanStaffRole.APPROVER)
        request = LoanRequest.objects.create(
            requester=None,
            requester_name="Anonymous Requester",
            requester_email="anon@example.test",
            purpose="Tracking rescue testing",
            responsibility_ack=True,
        )

        self.client.force_login(manager)
        response = self.client.get(
            f"/plugin/loan/track/{request.public_token}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open in Loan Manager")
        self.assertContains(
            response, f"/web/plugin/loan/requests/{request.pk}"
        )

        self.client.force_login(self.user)
        response = self.client.get(
            f"/plugin/loan/track/{request.public_token}/"
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Open in Loan Manager")
