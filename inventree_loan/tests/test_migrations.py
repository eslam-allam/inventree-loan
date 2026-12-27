"""Migration regression tests for the loan plugin."""

from importlib import import_module

from django.apps import apps
from InvenTree.unit_test import InvenTreeTestCase
from plugin.models import PluginConfig, PluginSetting

from inventree_loan.models import LoanRequest, LoanRequestStatus

from .base import LoanPluginTestMixin


class ApprovalSnapshotMigrationTests(LoanPluginTestMixin, InvenTreeTestCase):
    """Check migration dependencies and in-flight snapshot backfill."""

    def test_stock_dependencies_use_initial_stock_migration(self):
        for migration_name in (
            "0004_loanrequestallocation",
            "0005_loanrequestallocation_loan_allocation_quantity_positive",
        ):
            module = import_module(
                f"inventree_loan.migrations.{migration_name}"
            )
            dependencies = [
                tuple(dependency)
                for dependency in module.Migration.dependencies
                if isinstance(dependency, tuple) and len(dependency) == 2
            ]
            self.assertIn(("stock", "__first__"), dependencies)

    def test_backfill_preserves_in_flight_gates(self):
        config = PluginConfig.objects.get(key="loan")
        values = {
            "REQUIRE_RESPONSIBLE_APPROVAL": "False",
            "REQUIRE_STOCK_OWNER_APPROVAL": "True",
            "REQUIRE_FACILITIES_APPROVAL": "False",
            "STOCK_OWNER_APPROVAL_POLICY": "stock_owner",
        }
        for key, value in values.items():
            PluginSetting.objects.update_or_create(
                plugin=config, key=key, defaults={"value": value}
            )

        in_flight_responsible = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.RESPONSIBLE_APPROVAL,
            purpose="Responsible migration test",
            responsibility_ack=True,
        )
        in_flight_facilities = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.FACILITIES_APPROVAL,
            purpose="Facilities migration test",
            responsibility_ack=True,
        )
        legacy_pending = LoanRequest.objects.create(
            requester=self.user,
            status=LoanRequestStatus.PENDING,
            purpose="Legacy pending migration test",
            responsibility_ack=True,
        )

        migration = import_module(
            "inventree_loan.migrations.0014_loanrequest_approval_snapshots"
        )
        migration.backfill_in_flight_snapshots(apps, None)

        in_flight_responsible.refresh_from_db()
        self.assertTrue(in_flight_responsible.require_responsible_approval)
        self.assertTrue(in_flight_responsible.require_stock_owner_approval)
        self.assertFalse(in_flight_responsible.require_facilities_approval)
        self.assertEqual(
            in_flight_responsible.stock_owner_approval_policy, "stock_owner"
        )

        in_flight_facilities.refresh_from_db()
        self.assertFalse(in_flight_facilities.require_responsible_approval)
        self.assertTrue(in_flight_facilities.require_stock_owner_approval)
        self.assertTrue(in_flight_facilities.require_facilities_approval)
        self.assertEqual(
            in_flight_facilities.stock_owner_approval_policy, "stock_owner"
        )

        legacy_pending.refresh_from_db()
        self.assertFalse(legacy_pending.require_responsible_approval)
        self.assertFalse(legacy_pending.require_stock_owner_approval)
        self.assertFalse(legacy_pending.require_facilities_approval)
        self.assertEqual(legacy_pending.stock_owner_approval_policy, "both")
