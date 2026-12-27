"""Shared test helpers for the loan plugin."""

from __future__ import annotations

from plugin.models import PluginConfig
from plugin.registry import registry


class LoanPluginTestMixin:
    """Ensure the loan plugin is active and its URLs are registered in tests."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        config, _created = PluginConfig.objects.get_or_create(
            key="loan", defaults={"name": "InvenTreeLoan"}
        )
        if not config.active:
            config.active = True
            config.save(no_reload=True)
        registry._update_urls()
