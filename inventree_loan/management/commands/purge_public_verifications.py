"""Purge expired and consumed public request verification records."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from inventree_loan.services.public_verification import (
    purge_public_verifications,
)


class Command(BaseCommand):
    """Remove expired or already-used public request verification codes."""

    help = "Purge expired and consumed public request verification codes."

    def handle(self, *args, **options):
        deleted = purge_public_verifications()
        self.stdout.write(
            self.style.SUCCESS(
                f"Purged {deleted} public request verification record(s)."
            )
        )
