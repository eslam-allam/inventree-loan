"""External maintenance and facilities approval tests."""

from decimal import Decimal
from unittest.mock import patch

from company.models import Company
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from InvenTree.unit_test import InvenTreeAPITestCase
from part.models import Part, PartCategory
from stock.models import StockItem, StockLocation
from stock.status_codes import StockStatus

from inventree_loan.models import (
    LoanRequest,
    LoanRequestLine,
    LoanRequestStatus,
    LoanStaff,
    LoanStaffRole,
)
from inventree_loan.services.setup import ensure_maintenance_status

from .base import LoanPluginTestMixin

TEST_SIGNATURE = "data:image/png;base64,AAAA"


def maintenance_settings(group, enabled=True):
    def _setting(key, default=None):
        if key == "REQUIRE_FACILITIES_APPROVAL":
            return enabled
        if key == "FACILITIES_GROUP":
            return group
        if key in {"REQUIRE_RESPONSIBLE_APPROVAL", "REQUIRE_STOCK_OWNER_APPROVAL"}:
            return False
        return default

    return _setting


class MaintenanceDispatchTests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """Facilities approval around an external maintenance request."""

    def setUp(self):
        super().setUp()
        self.approver = get_user_model().objects.create_user(
            username="maintenance-approver", password="password"
        )
        LoanStaff.objects.create(user=self.approver, role=LoanStaffRole.DESK)
        self.facilities_user = get_user_model().objects.create_user(
            username="facilities-user", password="password"
        )
        self.other = get_user_model().objects.create_user(
            username="maintenance-other", password="password"
        )
        self.facilities_group = Group.objects.create(name="Facilities")
        self.facilities_user.groups.add(self.facilities_group)

        self.supplier = Company.objects.create(
            name="Maintenance Supplier",
            is_supplier=True,
            email="supplier@example.com",
        )
        self.other_supplier = Company.objects.create(
            name="Second Maintenance Supplier",
            is_supplier=True,
        )

        self.category = PartCategory.objects.create(name="Maintenance Category")
        self.part = Part.objects.create(
            name="Maintenance Part", category=self.category, IPN="MAINT-1"
        )
        self.location = StockLocation.objects.create(name="Maintenance Shelf")
        self.stock_item = StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("5"),
            status=StockStatus.OK.value,
        )

        self.request = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.PENDING,
            purpose="Maintenance test",
            responsibility_ack=True,
            require_facilities_approval=True,
        )
        self.line = LoanRequestLine.objects.create(
            request=self.request,
            part=self.part,
            quantity=Decimal("1"),
        )

        self.setting_patcher = patch(
            "inventree_loan.config.get_setting",
            side_effect=maintenance_settings(self.facilities_group),
        )
        self.setting_patcher.start()
        self.addCleanup(self.setting_patcher.stop)
        self.client.force_authenticate(user=self.approver)

    def _configured(self):
        return patch(
            "inventree_loan.services.setup.is_maintenance_configured",
            return_value=True,
        )

    def _maintenance(self, supplier_id=None, enabled=True):
        with self._configured():
            return self.client.post(
                f"/plugin/loan/api/requests/{self.request.pk}/maintenance/",
                {
                    "is_external_maintenance": enabled,
                    "supplier_id": supplier_id
                    if supplier_id is not None
                    else self.supplier.pk,
                    "maintenance_reference": "M-100",
                },
                format="json",
            )

    def _approve(self):
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/approve/",
            {"lines": [{"line_id": self.line.pk, "quantity": "1"}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.request.refresh_from_db()
        return response

    def _allocate(self):
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/allocate/",
            {"auto": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.request.refresh_from_db()
        return response

    def _facilities_approve(self, user=None):
        self.client.force_authenticate(user=user or self.facilities_user)
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/facilities-approve/",
            {"notes": "Approved for dispatch"},
            format="json",
        )
        self.request.refresh_from_db()
        return response

    def test_needs_my_approval_filter_and_stats(self):
        self._maintenance()
        self._approve()

        self.client.force_authenticate(user=self.facilities_user)
        before_allocation = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(before_allocation.data["total"], 0)

        self.client.force_authenticate(user=self.approver)
        self._allocate()

        self.client.force_authenticate(user=self.facilities_user)
        response = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["total"], 1)
        self.assertEqual(response.data["results"][0]["pk"], self.request.pk)
        stats = self.client.get("/plugin/loan/api/stats/")
        self.assertEqual(stats.data["needs_my_approval_requests"], 1)

        self.client.force_authenticate(user=self.other)
        other = self.client.get("/plugin/loan/api/requests/?approval=needs_me")
        self.assertEqual(other.data["total"], 0)

        approved = self._facilities_approve()
        self.assertEqual(approved.status_code, 200, approved.data)
        self.client.force_authenticate(user=self.facilities_user)
        after = self.client.get("/plugin/loan/api/requests/?approval=needs_me")
        self.assertEqual(after.data["total"], 0)
        stats = self.client.get("/plugin/loan/api/stats/")
        self.assertEqual(stats.data["needs_my_approval_requests"], 0)

    def test_maintenance_request_waits_for_facilities(self):
        response = self._maintenance()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["is_external_maintenance"])
        self.assertEqual(response.data["supplier_name"], self.supplier.name)

        response = self._approve()
        self.assertEqual(
            response.data["status"], LoanRequestStatus.FACILITIES_APPROVAL
        )
        self.assertTrue(response.data["facilities_approval_pending"])

        # Facilities cannot approve before allocation.
        response = self._facilities_approve()
        self.assertEqual(response.status_code, 400)
        self.assertIn("allocated", str(response.data).lower())

        self.client.force_authenticate(user=self.approver)
        self._allocate()
        response = self._facilities_approve()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)
        self.assertFalse(response.data["facilities_approval_pending"])
        self.assertEqual(
            response.data["facilities_approved_by"], self.facilities_user.username
        )

    def test_non_member_cannot_see_or_approve_dispatch(self):
        self._maintenance()
        self._approve()
        self.client.force_authenticate(user=self.approver)
        self._allocate()

        self.client.force_authenticate(user=self.other)
        detail = self.client.get(
            f"/plugin/loan/api/requests/{self.request.pk}/"
        )
        self.assertEqual(detail.status_code, 404)
        response = self._facilities_approve(self.other)
        self.assertEqual(response.status_code, 404)

    def test_facilities_approval_required_toggle_off(self):
        self.request.require_facilities_approval = False
        self.request.save(update_fields=["require_facilities_approval"])
        response = self._maintenance()
        self.assertEqual(response.status_code, 200, response.data)
        response = self._approve()
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)
        self.assertFalse(response.data["facilities_approval_required"])

    def test_setting_toggle_does_not_affect_existing_maintenance_request(self):
        self._maintenance()
        with patch(
            "inventree_loan.config.get_setting",
            side_effect=maintenance_settings(
                self.facilities_group, enabled=False
            ),
        ):
            response = self._approve()
        self.assertEqual(
            response.data["status"], LoanRequestStatus.FACILITIES_APPROVAL
        )
        self.assertTrue(response.data["facilities_approval_required"])

    def test_supplier_is_required(self):
        with self._configured():
            response = self.client.post(
                f"/plugin/loan/api/requests/{self.request.pk}/maintenance/",
                {
                    "is_external_maintenance": True,
                    "supplier_id": None,
                    "maintenance_reference": "M-100",
                },
                format="json",
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("supplier", str(response.data).lower())

    def test_changing_supplier_resets_facilities_approval(self):
        self._maintenance()
        self._approve()
        self.client.force_authenticate(user=self.approver)
        self._allocate()
        response = self._facilities_approve()
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)

        self.client.force_authenticate(user=self.approver)
        response = self._maintenance(supplier_id=self.other_supplier.pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.FACILITIES_APPROVAL
        )
        self.assertTrue(response.data["facilities_approval_pending"])

    def test_staff_can_create_maintenance_from_request_form_api(self):
        with self._configured():
            response = self.client.post(
                "/plugin/loan/api/requests/",
                {
                    "lines": [{"part_id": self.part.pk, "quantity": 1}],
                    "purpose": "Send for supplier maintenance",
                    "requester_email": "maintenance-requester@example.test",
                    "responsibility_ack": True,
                    "signature": "",
                    "is_external_maintenance": True,
                    "supplier_id": self.supplier.pk,
                    "maintenance_reference": "M-200",
                },
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertTrue(response.data["is_external_maintenance"])
        self.assertEqual(response.data["supplier_name"], self.supplier.name)
        self.assertEqual(response.data["maintenance_reference"], "M-200")
        self.assertEqual(response.data["status"], LoanRequestStatus.PENDING)
        self.assertTrue(response.data["receipt_url"])
        request = LoanRequest.objects.get(pk=response.data["pk"])
        self.assertTrue(request.require_facilities_approval)

    def test_anonymous_cannot_create_maintenance_request(self):
        self.client.force_authenticate(user=None)
        response = self.client.post(
            "/plugin/loan/api/public/requests/",
            {
                "requester_name": "Anonymous",
                "requester_email": "anon@example.com",
                "signature": TEST_SIGNATURE,
                "responsibility_ack": True,
                "lines": [{"part_id": self.part.pk, "quantity": 1}],
                "is_external_maintenance": True,
                "supplier_id": self.supplier.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("staff", str(response.data).lower())

    def test_non_staff_user_cannot_create_maintenance_request(self):
        self.client.force_authenticate(user=self.other)
        response = self.client.post(
            "/plugin/loan/api/requests/",
            {
                "lines": [{"part_id": self.part.pk, "quantity": 1}],
                "purpose": "Should fail",
                "responsibility_ack": True,
                "is_external_maintenance": True,
                "supplier_id": self.supplier.pk,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 403)

    def test_request_form_shows_maintenance_option_to_staff_only(self):
        with self._configured(), patch(
            "inventree_loan.services.setup.is_maintenance_configured",
            return_value=True,
        ):
            self.client.force_login(self.approver)
            response = self.client.get("/plugin/loan/request/")
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Maintenance dispatch")
            self.assertContains(response, "is_external_maintenance")

            self.client.logout()
            response = self.client.get("/plugin/loan/request/")
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, "Maintenance dispatch")

    def test_maintenance_handout_uses_supplier_and_maintenance_location(self):
        self._maintenance()
        self._approve()
        self.client.force_authenticate(user=self.approver)
        self._allocate()
        self._facilities_approve()
        self.client.force_authenticate(user=self.approver)

        maintenance_location = StockLocation.objects.create(
            name="At Supplier", structural=False
        )
        status = ensure_maintenance_status()
        with patch(
            "inventree_loan.services.setup.get_maintenance_location",
            return_value=maintenance_location,
        ), patch(
            "inventree_loan.services.setup.get_maintenance_status_key",
            return_value=status.key,
        ), patch(
            "inventree_loan.config.get_setting",
            side_effect=lambda key, default=None: False
            if key == "REQUIRE_SIGNATURE_ON_HANDOUT"
            else maintenance_settings(self.facilities_group)(key, default),
        ):
            response = self.client.post(
                "/plugin/loan/api/checkout/",
                {"request_id": self.request.pk, "signature": TEST_SIGNATURE},
                format="json",
            )
        self.assertEqual(response.status_code, 201, response.data)
        loan = response.data
        self.assertEqual(loan["borrower"], self.supplier.name)
        self.assertEqual(loan["checkout_location"], maintenance_location.pk)
