"""Responsible-owner approval tests."""

from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from InvenTree.unit_test import InvenTreeAPITestCase
from part.models import Part, PartCategory
from stock.models import StockItem, StockLocation
from stock.status_codes import StockStatus
from users.models import Owner

from inventree_loan.models import (
    LoanRequest,
    LoanRequestLine,
    LoanRequestStatus,
    LoanStaff,
    LoanStaffRole,
)
from inventree_loan.services.requests import create_request

from .base import LoanPluginTestMixin

TEST_SIGNATURE = "data:image/png;base64,AAAA"


def fake_setting(part=True, stock=False, policy="both"):
    def _setting(key, default=None):
        if key == "REQUIRE_RESPONSIBLE_APPROVAL":
            return part
        if key == "REQUIRE_STOCK_OWNER_APPROVAL":
            return stock
        if key == "STOCK_OWNER_APPROVAL_POLICY":
            return policy
        return default

    return _setting


class ResponsibleApprovalTests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """Approval flow for parts with a responsible owner."""

    def setUp(self):
        super().setUp()
        self.approver = get_user_model().objects.create_user(
            username="responsible-approver", password="password"
        )
        LoanStaff.objects.create(user=self.approver, role=LoanStaffRole.DESK)
        self.owner_user = get_user_model().objects.create_user(
            username="responsible-owner", password="password"
        )
        self.other = get_user_model().objects.create_user(
            username="responsible-other", password="password"
        )

        self.category = PartCategory.objects.create(name="Responsible Category")
        self.part = Part.objects.create(
            name="Responsible Part", category=self.category, IPN="RESP-1"
        )
        self.location = StockLocation.objects.create(name="Responsible Shelf")
        self.stock_item = StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("5"),
            status=StockStatus.OK.value,
        )
        self.owner, _ = Owner.objects.get_or_create(
            owner_type=ContentType.objects.filter(app_label="auth", model="user").get(),
            owner_id=self.owner_user.pk,
        )
        self.part.responsible_owner = self.owner
        self.part.save(update_fields=["responsible_owner"])

        self.request = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.PENDING,
            purpose="Responsible approval test",
            responsibility_ack=True,
            require_responsible_approval=True,
        )
        self.line = LoanRequestLine.objects.create(
            request=self.request,
            part=self.part,
            quantity=Decimal("1"),
        )

        self.client.force_authenticate(user=self.approver)

    def _set_policy(self, part=True, stock=False, policy="both"):
        self.request.require_responsible_approval = part
        self.request.require_stock_owner_approval = stock
        self.request.stock_owner_approval_policy = policy
        self.request.save(
            update_fields=[
                "require_responsible_approval",
                "require_stock_owner_approval",
                "stock_owner_approval_policy",
            ]
        )

    def _approve(self, quantity="1"):
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/approve/",
            {"lines": [{"line_id": self.line.pk, "quantity": quantity}]},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def _allocate(self):
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/allocate/",
            {"auto": True},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.line.refresh_from_db()
        return response

    def _responsible_approve(self, user, line_ids=None, allocation_ids=None):
        self.client.force_authenticate(user=user)
        payload = {}
        if line_ids is not None:
            payload["line_ids"] = line_ids
        if allocation_ids is not None:
            payload["allocation_ids"] = allocation_ids
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/responsible-approve/",
            payload,
            format="json",
        )
        self.request.refresh_from_db()
        self.line.refresh_from_db()
        return response

    def _owner_for(self, user):
        owner, _ = Owner.objects.get_or_create(
            owner_type=ContentType.objects.filter(app_label="auth", model="user").get(),
            owner_id=user.pk,
        )
        return owner

    def _set_part_owner(self, owner):
        self.part.responsible_owner = owner
        self.part.save(update_fields=["responsible_owner"])

    def _set_stock_owner(self, owner):
        self.stock_item.owner = owner
        self.stock_item.save(update_fields=["owner"])

    def test_needs_my_approval_requires_allocation_and_precedence(self):
        self._approve()
        self.request.refresh_from_db()
        self.assertEqual(
            self.request.status, LoanRequestStatus.RESPONSIBLE_APPROVAL
        )

        self.client.force_authenticate(user=self.owner_user)
        unallocated = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(unallocated.data["total"], 0)
        stats = self.client.get("/plugin/loan/api/stats/")
        self.assertEqual(stats.data["needs_my_approval_requests"], 0)

        self.client.force_authenticate(user=self.approver)
        self._allocate()
        self.client.force_authenticate(user=self.owner_user)
        allocated = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(allocated.data["total"], 1)

    def test_needs_my_approval_respects_stock_owner_precedence(self):
        stock_user = get_user_model().objects.create_user(
            username="stock-owner-filter", password="password"
        )
        stock_owner = self._owner_for(stock_user)
        self._set_stock_owner(stock_owner)
        self._set_policy(part=True, stock=True, policy="stock_owner")
        self._approve()
        self.client.force_authenticate(user=self.approver)
        self._allocate()

        self.client.force_authenticate(user=self.owner_user)
        part_precedence = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(part_precedence.data["total"], 0)
        self.client.force_authenticate(user=stock_user)
        stock_precedence = self.client.get(
            "/plugin/loan/api/requests/?approval=needs_me"
        )
        self.assertEqual(stock_precedence.data["total"], 1)
        stats = self.client.get("/plugin/loan/api/stats/")
        self.assertEqual(stats.data["needs_my_approval_requests"], 1)

    def test_needs_my_approval_filter_and_stats(self):
        self._approve()
        self._allocate()
        self.request.refresh_from_db()
        self.assertEqual(
            self.request.status, LoanRequestStatus.RESPONSIBLE_APPROVAL
        )

        self.client.force_authenticate(user=self.owner_user)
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

        approved = self._responsible_approve(self.owner_user)
        self.assertEqual(approved.status_code, 200, approved.data)
        self.client.force_authenticate(user=self.owner_user)
        after = self.client.get("/plugin/loan/api/requests/?approval=needs_me")
        self.assertEqual(after.data["total"], 0)
        stats = self.client.get("/plugin/loan/api/stats/")
        self.assertEqual(stats.data["needs_my_approval_requests"], 0)

    def test_approval_waits_for_responsible_owner(self):
        response = self._approve()
        self.assertEqual(
            response.data["status"], LoanRequestStatus.RESPONSIBLE_APPROVAL
        )
        self.assertEqual(response.data["responsible_pending_count"], 1)
        self.assertFalse(response.data["can_mark_ready"])
        self.assertFalse(response.data["can_checkout"])

        # The owner can see the request but cannot approve before allocation.
        self.client.force_authenticate(user=self.owner_user)
        detail = self.client.get(
            f"/plugin/loan/api/requests/{self.request.pk}/"
        )
        self.assertEqual(detail.status_code, 200)
        before_allocation = self._responsible_approve(self.owner_user)
        self.assertEqual(before_allocation.status_code, 400)
        self.assertIn("Allocate", str(before_allocation.data))

        self.client.force_authenticate(user=self.approver)
        self._allocate()

        response = self._responsible_approve(self.owner_user, [self.line.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)
        self.assertTrue(response.data["responsible_approval_complete"])
        self.assertTrue(self.line.responsible_approved)
        self.assertEqual(self.line.responsible_approved_by, self.owner_user)

    def test_unrelated_user_cannot_approve_or_view(self):
        self._approve()

        self.client.force_authenticate(user=self.other)
        detail = self.client.get(
            f"/plugin/loan/api/requests/{self.request.pk}/"
        )
        self.assertEqual(detail.status_code, 404)
        response = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/responsible-approve/",
            {"line_ids": [self.line.pk]},
            format="json",
        )
        self.assertEqual(response.status_code, 404)

    def test_group_member_can_approve(self):
        group = Group.objects.create(name="Responsible Lab")
        self.owner_user.groups.add(group)
        group_owner, _ = Owner.objects.get_or_create(
            owner_type=ContentType.objects.filter(app_label="auth", model="group").get(),
            owner_id=group.pk,
        )
        self.part.responsible_owner = group_owner
        self.part.save(update_fields=["responsible_owner"])

        self._approve()
        self._allocate()

        response = self._responsible_approve(self.owner_user, [self.line.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)

    def test_ready_and_handout_wait_for_responsible_approval(self):
        self._approve()
        self._allocate()

        ready = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/ready/",
            {},
            format="json",
        )
        self.assertEqual(ready.status_code, 400)
        self.assertIn("responsible", str(ready.data).lower())

        checkout = self.client.post(
            "/plugin/loan/api/checkout/",
            {"request_id": self.request.pk, "signature": TEST_SIGNATURE},
            format="json",
        )
        self.assertEqual(checkout.status_code, 400)
        self.assertIn("responsible", str(checkout.data).lower())

        self._responsible_approve(self.owner_user, [self.line.pk])
        self.client.force_authenticate(user=self.approver)
        ready = self.client.post(
            f"/plugin/loan/api/requests/{self.request.pk}/ready/",
            {},
            format="json",
        )
        self.assertEqual(ready.status_code, 200, ready.data)

    def test_quantity_increase_resets_responsible_approval(self):
        self.line.quantity = Decimal("2")
        self.line.save(update_fields=["quantity"])
        response = self._approve(quantity="1")
        self.assertEqual(
            response.data["status"], LoanRequestStatus.RESPONSIBLE_APPROVAL
        )

        # Allocate and get the partial approval through.
        self._allocate()
        response = self._responsible_approve(self.owner_user, [self.line.pk])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.PARTIALLY_APPROVED
        )

        # The initial approver raises the quantity, which must reset the
        # responsible decision and return the request to the waiting state.
        self.client.force_authenticate(user=self.approver)
        response = self._approve(quantity="2")
        self.assertEqual(
            response.data["status"], LoanRequestStatus.RESPONSIBLE_APPROVAL
        )
        self.line.refresh_from_db()
        self.assertFalse(self.line.responsible_approved)
        self.assertIsNone(self.line.responsible_approved_at)

    def test_no_responsible_step_when_toggle_is_off(self):
        self._set_policy(part=False)
        response = self._approve()

        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)
        self.assertFalse(response.data["responsible_approval_required"])
        self.line.refresh_from_db()
        self.assertIsNone(self.line.responsible_owner_id)

    def test_setting_toggle_does_not_affect_existing_request(self):
        with patch(
            "inventree_loan.config.get_setting", side_effect=fake_setting(False)
        ):
            response = self._approve()

        self.assertEqual(
            response.data["status"], LoanRequestStatus.RESPONSIBLE_APPROVAL
        )
        self.assertEqual(response.data["responsible_pending_count"], 1)


    def test_stock_owner_must_approve_allocated_stock(self):
        stock_user = get_user_model().objects.create_user(
            username="stock-owner", password="password"
        )
        stock_owner = self._owner_for(stock_user)
        self._set_part_owner(None)
        self._set_stock_owner(stock_owner)
        self._set_policy(part=False, stock=True)

        response = self._approve()
        self.assertEqual(response.data["status"], LoanRequestStatus.APPROVED)
        self.assertFalse(response.data["responsible_approval_required"])

        self._allocate()
        self.request.refresh_from_db()
        self.assertEqual(
            self.request.status, LoanRequestStatus.RESPONSIBLE_APPROVAL
        )

        self.client.force_authenticate(user=stock_user)
        detail = self.client.get(
            f"/plugin/loan/api/requests/{self.request.pk}/"
        )
        self.assertEqual(detail.status_code, 200)
        allocation = self.line.allocations.first()
        response = self._responsible_approve(
            stock_user, allocation_ids=[allocation.pk]
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.APPROVED
        )
        allocation.refresh_from_db()
        self.assertTrue(allocation.stock_owner_approved)

    def test_both_part_and_stock_owners_must_approve(self):
        stock_user = get_user_model().objects.create_user(
            username="stock-owner-both", password="password"
        )
        stock_owner = self._owner_for(stock_user)
        self._set_stock_owner(stock_owner)
        self._set_policy(part=True, stock=True, policy="both")

        self._approve()
        self._allocate()

        response = self._responsible_approve(
            self.owner_user, line_ids=[self.line.pk]
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.RESPONSIBLE_APPROVAL
        )
        self.assertEqual(response.data["stock_approval_pending_count"], 1)

        allocation = self.line.allocations.first()
        response = self._responsible_approve(
            stock_user, allocation_ids=[allocation.pk]
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.APPROVED
        )

    def test_stock_owner_precedence_skips_part_owner(self):
        stock_user = get_user_model().objects.create_user(
            username="stock-owner-priority", password="password"
        )
        stock_owner = self._owner_for(stock_user)
        self._set_stock_owner(stock_owner)
        self._set_policy(part=True, stock=True, policy="stock_owner")

        self._approve()
        self._allocate()

        # The part owner is no longer required once stock has an owner.
        response = self._responsible_approve(
            self.owner_user, line_ids=[self.line.pk]
        )
        self.assertEqual(response.status_code, 400)

        allocation = self.line.allocations.first()
        response = self._responsible_approve(
            stock_user, allocation_ids=[allocation.pk]
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data["status"], LoanRequestStatus.APPROVED
        )


class RequestCreationResponsibleTests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """The responsible-owner setting does not alter request creation."""

    def test_request_creation_still_succeeds_with_responsible_part(self):
        category = PartCategory.objects.create(name="Creation Category")
        part = Part.objects.create(
            name="Creation Part", category=category, IPN="CREATE-RESP"
        )
        location = StockLocation.objects.create(name="Creation Shelf")
        StockItem.objects.create(
            part=part,
            location=location,
            quantity=Decimal("2"),
            status=StockStatus.OK.value,
        )
        owner_user = get_user_model().objects.create_user(
            username="creation-owner", password="password"
        )
        owner, _ = Owner.objects.get_or_create(
            owner_type=ContentType.objects.filter(app_label="auth", model="user").get(),
            owner_id=owner_user.pk,
        )
        part.responsible_owner = owner
        part.save(update_fields=["responsible_owner"])

        request = create_request(
            self.user,
            [{"part_id": part.pk, "quantity": 1}],
            purpose="Creation test",
            responsibility_ack=True,
            signature=TEST_SIGNATURE,
        )
        self.assertEqual(request.status, LoanRequestStatus.PENDING)

    def test_request_creation_snapshots_approval_settings(self):
        category = PartCategory.objects.create(name="Snapshot Category")
        part = Part.objects.create(
            name="Snapshot Part", category=category, IPN="CREATE-SNAP"
        )
        location = StockLocation.objects.create(name="Snapshot Shelf")
        StockItem.objects.create(
            part=part,
            location=location,
            quantity=Decimal("2"),
            status=StockStatus.OK.value,
        )

        def enabled_settings(key, default=None):
            settings = {
                "REQUIRE_RESPONSIBLE_APPROVAL": True,
                "REQUIRE_STOCK_OWNER_APPROVAL": True,
                "REQUIRE_FACILITIES_APPROVAL": True,
                "STOCK_OWNER_APPROVAL_POLICY": "stock_owner",
            }
            return settings.get(key, default)

        with patch(
            "inventree_loan.config.get_setting",
            side_effect=enabled_settings,
        ):
            request = create_request(
                self.user,
                [{"part_id": part.pk, "quantity": 1}],
                purpose="Snapshot test",
                responsibility_ack=True,
                signature=TEST_SIGNATURE,
            )

        self.assertTrue(request.require_responsible_approval)
        self.assertTrue(request.require_stock_owner_approval)
        self.assertTrue(request.require_facilities_approval)
        self.assertEqual(request.stock_owner_approval_policy, "stock_owner")

        def disabled_settings(key, default=None):
            settings = {
                "REQUIRE_RESPONSIBLE_APPROVAL": False,
                "REQUIRE_STOCK_OWNER_APPROVAL": False,
                "REQUIRE_FACILITIES_APPROVAL": False,
                "STOCK_OWNER_APPROVAL_POLICY": "both",
            }
            return settings.get(key, default)

        with patch(
            "inventree_loan.config.get_setting",
            side_effect=disabled_settings,
        ):
            second = create_request(
                self.user,
                [{"part_id": part.pk, "quantity": 1}],
                purpose="Snapshot test 2",
                responsibility_ack=True,
                signature=TEST_SIGNATURE,
            )

        self.assertFalse(second.require_responsible_approval)
        self.assertFalse(second.require_stock_owner_approval)
        self.assertFalse(second.require_facilities_approval)
        self.assertEqual(second.stock_owner_approval_policy, "both")
