"""Tests for excluded stock statuses and availability rules."""

from decimal import Decimal

from common.models import InvenTreeCustomUserStateModel
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from InvenTree.unit_test import InvenTreeAPITestCase, InvenTreeTestCase
from part.models import Part, PartCategory
from stock.models import StockItem, StockLocation
from stock.status_codes import StockStatus

from inventree_loan.models import (
    LoanExcludedStatus,
    LoanRequest,
    LoanRequestLine,
    LoanRequestStatus,
    LoanStaff,
    LoanStaffRole,
)
from inventree_loan.services.allocation import add_allocation
from inventree_loan.services.requests import (
    available_stock_queryset,
    create_request,
    part_availability,
    stock_item_available_quantity,
)
from inventree_loan.services.statuses import (
    availability_payload,
    excluded_status_keys,
    requestable_status_options,
    save_excluded_stock_statuses,
    status_exclusions,
)

TEST_SIGNATURE = "data:image/png;base64,AAAA"
CUSTOM_STATUS_KEY = 1001


from .base import LoanPluginTestMixin


class LoanAvailabilityTests(LoanPluginTestMixin, InvenTreeTestCase):
    """Availability filtering for built-in and custom statuses."""

    def setUp(self):
        super().setUp()
        self.category = PartCategory.objects.create(name="Availability Category")
        self.part = Part.objects.create(
            name="Availability Part", category=self.category, IPN="AVAIL-1"
        )
        self.location = StockLocation.objects.create(name="Availability Shelf")

        self.ok_item = StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("5"),
            status=StockStatus.OK.value,
        )
        self.damaged_item = StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("3"),
            status=StockStatus.DAMAGED.value,
        )

        self.custom_state = InvenTreeCustomUserStateModel.objects.create(
            reference_status="StockStatus",
            logical_key=StockStatus.OK.value,
            key=CUSTOM_STATUS_KEY,
            name="RESERVED",
            label="Reserved",
            model=ContentType.objects.get_for_model(StockItem),
        )
        self.custom_item = StockItem.objects.create(
            part=self.part,
            location=self.location,
            quantity=Decimal("4"),
            status=StockStatus.OK.value,
            status_custom_key=CUSTOM_STATUS_KEY,
        )

        self.desk_user = get_user_model().objects.create_user(
            username="availability-desk", password="availability-desk"
        )
        LoanStaff.objects.create(user=self.desk_user, role=LoanStaffRole.DESK)

    def _set_excluded(self, keys):
        LoanExcludedStatus.objects.all().delete()
        LoanExcludedStatus.objects.bulk_create(
            [LoanExcludedStatus(key=int(key)) for key in keys]
        )

    def test_status_options_include_custom_available_status(self):
        options = requestable_status_options()
        keys = {option["key"] for option in options}
        self.assertIn(StockStatus.OK.value, keys)
        self.assertIn(StockStatus.DAMAGED.value, keys)
        self.assertIn(CUSTOM_STATUS_KEY, keys)

        custom = next(
            option for option in options if option["key"] == CUSTOM_STATUS_KEY
        )
        self.assertTrue(custom["custom"])
        self.assertEqual(custom["logical_key"], StockStatus.OK.value)
        self.assertEqual(custom["label"], "Reserved")

    def test_builtin_status_exclusion(self):
        self._set_excluded([StockStatus.DAMAGED.value])

        ids = set(available_stock_queryset(self.part).values_list("pk", flat=True))
        self.assertIn(self.ok_item.pk, ids)
        self.assertIn(self.custom_item.pk, ids)
        self.assertNotIn(self.damaged_item.pk, ids)

        self.assertEqual(
            stock_item_available_quantity(self.damaged_item), Decimal("0")
        )
        self.assertEqual(
            stock_item_available_quantity(self.ok_item), Decimal("5")
        )
        self.assertEqual(part_availability(self.part)["available"], Decimal("9"))

    def test_logical_exclusion_does_not_hide_custom_status(self):
        self._set_excluded([StockStatus.OK.value])

        ids = set(available_stock_queryset(self.part).values_list("pk", flat=True))
        self.assertNotIn(self.ok_item.pk, ids)
        self.assertIn(self.custom_item.pk, ids)
        self.assertIn(self.damaged_item.pk, ids)

        self.assertEqual(
            stock_item_available_quantity(self.ok_item), Decimal("0")
        )
        self.assertEqual(
            stock_item_available_quantity(self.custom_item), Decimal("4")
        )
        self.assertEqual(part_availability(self.part)["available"], Decimal("7"))

    def test_custom_status_exclusion(self):
        self._set_excluded([CUSTOM_STATUS_KEY])

        ids = set(available_stock_queryset(self.part).values_list("pk", flat=True))
        self.assertIn(self.ok_item.pk, ids)
        self.assertIn(self.damaged_item.pk, ids)
        self.assertNotIn(self.custom_item.pk, ids)

        self.assertEqual(
            stock_item_available_quantity(self.custom_item), Decimal("0")
        )
        self.assertEqual(part_availability(self.part)["available"], Decimal("8"))

    def test_multiple_exclusions(self):
        self._set_excluded([StockStatus.DAMAGED.value, CUSTOM_STATUS_KEY])

        ids = set(available_stock_queryset(self.part).values_list("pk", flat=True))
        self.assertEqual(ids, {self.ok_item.pk})
        self.assertEqual(part_availability(self.part)["available"], Decimal("5"))

    def test_stale_status_key_is_ignored(self):
        self._set_excluded([99999])

        self.assertEqual(excluded_status_keys(), set())
        logical, custom = status_exclusions()
        self.assertEqual(logical, set())
        self.assertEqual(custom, {99999})
        self.assertEqual(part_availability(self.part)["available"], Decimal("12"))

    def test_excluded_stock_cannot_be_allocated(self):
        self._set_excluded([CUSTOM_STATUS_KEY])
        request = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.APPROVED,
            purpose="Availability testing",
            responsibility_ack=True,
        )
        line = LoanRequestLine.objects.create(
            request=request,
            part=self.part,
            quantity=Decimal("1"),
            approved_quantity=Decimal("1"),
        )

        with self.assertRaises(ValidationError):
            add_allocation(
                request,
                self.desk_user,
                line_id=line.pk,
                stock_item_id=self.custom_item.pk,
                quantity=Decimal("1"),
            )

    def test_request_creation_rejects_parts_with_only_excluded_stock(self):
        excluded_part = Part.objects.create(
            name="Excluded Only Part", category=self.category, IPN="EXCL-1"
        )
        StockItem.objects.create(
            part=excluded_part,
            location=self.location,
            quantity=Decimal("2"),
            status=StockStatus.DAMAGED.value,
        )
        self._set_excluded([StockStatus.DAMAGED.value])

        with self.assertRaises(ValidationError):
            create_request(
                self.user,
                [{"part_id": excluded_part.pk, "quantity": 1}],
                purpose="Should fail",
                responsibility_ack=True,
                signature=TEST_SIGNATURE,
            )

        loan_request = create_request(
            self.user,
            [{"part_id": self.part.pk, "quantity": 1}],
            purpose="Should pass",
            responsibility_ack=True,
            signature=TEST_SIGNATURE,
        )
        self.assertEqual(loan_request.lines.count(), 1)

    def test_availability_payload(self):
        self._set_excluded([StockStatus.DAMAGED.value])
        payload = availability_payload()
        self.assertEqual(payload["excluded"], [StockStatus.DAMAGED.value])
        damaged = next(
            item
            for item in payload["statuses"]
            if item["key"] == StockStatus.DAMAGED.value
        )
        self.assertTrue(damaged["excluded"])

    def test_long_custom_status_label_is_truncated(self):
        self.custom_state.label = "X" * 200
        self.custom_state.save()

        save_excluded_stock_statuses([CUSTOM_STATUS_KEY])

        stored = LoanExcludedStatus.objects.get(key=CUSTOM_STATUS_KEY)
        self.assertEqual(len(stored.label), 150)


class LoanAvailabilityAPITests(LoanPluginTestMixin, InvenTreeAPITestCase):
    """Permissions and persistence for the availability endpoint."""

    def setUp(self):
        super().setUp()
        InvenTreeCustomUserStateModel.objects.create(
            reference_status="StockStatus",
            logical_key=StockStatus.OK.value,
            key=CUSTOM_STATUS_KEY,
            name="RESERVED_API",
            label="Reserved API",
            model=ContentType.objects.get_for_model(StockItem),
        )

    def test_requires_loan_administrator(self):
        response = self.client.get("/plugin/loan/api/availability/")
        self.assertEqual(response.status_code, 403)

    def test_admin_can_read_and_save(self):
        admin_user = get_user_model().objects.create_user(
            username="availability-admin", password="availability-admin"
        )
        LoanStaff.objects.create(user=admin_user, role=LoanStaffRole.ADMIN)
        self.client.force_authenticate(user=admin_user)

        response = self.client.get("/plugin/loan/api/availability/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("statuses", response.data)

        response = self.client.post(
            "/plugin/loan/api/availability/",
            {"excluded": [StockStatus.DAMAGED.value, CUSTOM_STATUS_KEY]},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["excluded"],
            [StockStatus.DAMAGED.value, CUSTOM_STATUS_KEY],
        )
        self.assertEqual(
            set(LoanExcludedStatus.objects.values_list("key", flat=True)),
            {StockStatus.DAMAGED.value, CUSTOM_STATUS_KEY},
        )

        response = self.client.post(
            "/plugin/loan/api/availability/", {"excluded": []}, format="json"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(LoanExcludedStatus.objects.exists())

    def test_rejects_unknown_status_key(self):
        admin_user = get_user_model().objects.create_user(
            username="availability-admin-2", password="availability-admin-2"
        )
        LoanStaff.objects.create(user=admin_user, role=LoanStaffRole.ADMIN)
        self.client.force_authenticate(user=admin_user)

        response = self.client.post(
            "/plugin/loan/api/availability/",
            {"excluded": [99999]},
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LoanExcludedStatus.objects.exists())

    def test_plugin_settings_do_not_expose_availability_setting(self):
        from inventree_loan.core import InvenTreeLoanPlugin

        self.assertNotIn("EXCLUDED_STOCK_STATUSES", InvenTreeLoanPlugin.SETTINGS)
