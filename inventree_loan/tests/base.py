"""Shared test helpers for the loan plugin."""

from __future__ import annotations

import importlib

from django.conf import settings
from django.urls import clear_url_caches
from plugin.models import PluginConfig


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
        clear_url_caches()
        importlib.reload(importlib.import_module(settings.ROOT_URLCONF))
        clear_url_caches()
