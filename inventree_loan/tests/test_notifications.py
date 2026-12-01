"""Notification email tests."""

from decimal import Decimal
from unittest.mock import patch

from InvenTree.unit_test import InvenTreeTestCase
from part.models import Part, PartCategory

from inventree_loan.models import LoanRequest, LoanRequestLine
from inventree_loan.services.notifications import send_email_address
from inventree_loan.tasks import send_email_task


def email_settings(enabled=True):
    def _setting(key, default=None):
        if key == "ENABLE_EMAIL":
            return enabled
        if key == "EMAIL_LINK_BASE":
            return "https://inventory.example.test"
        return default

    return _setting


class NotificationEmailTests(InvenTreeTestCase):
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
            f"https://inventory.example.test/plugin/loan/requests/{self.request.pk}/",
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
        with patch("django.core.mail.send_mail") as smtp:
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
