import json

from django.db import migrations, models


def _parse_keys(raw) -> set[int]:
    """Parse the legacy plugin setting value into integer status keys."""
    if raw is None:
        return set()

    text = str(raw).strip()
    if not text:
        return set()

    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = text.split(",")

    values = parsed if isinstance(parsed, (list, tuple, set)) else [parsed]
    keys = set()
    for value in values:
        try:
            keys.add(int(str(value).strip()))
        except (TypeError, ValueError):
            continue
    return keys


def forwards(apps, schema_editor):
    """Move the excluded statuses out of the plugin settings table."""
    PluginSetting = apps.get_model("plugin", "PluginSetting")
    LoanExcludedStatus = apps.get_model("inventree_loan", "LoanExcludedStatus")

    settings = PluginSetting.objects.filter(
        plugin__key="loan", key__iexact="EXCLUDED_STOCK_STATUSES"
    )
    keys = set()
    for setting in settings:
        keys |= _parse_keys(setting.value)

    if keys:
        LoanExcludedStatus.objects.bulk_create(
            [LoanExcludedStatus(key=key) for key in sorted(keys)],
            ignore_conflicts=True,
        )

    # Remove the raw setting so it no longer appears in the generic plugin
    # settings list, which renders every PluginSetting row.
    settings.delete()


def backwards(apps, schema_editor):
    """Restore the legacy plugin setting when migrating backwards."""
    PluginConfig = apps.get_model("plugin", "PluginConfig")
    PluginSetting = apps.get_model("plugin", "PluginSetting")
    LoanExcludedStatus = apps.get_model("inventree_loan", "LoanExcludedStatus")

    plugin = PluginConfig.objects.filter(key="loan").first()
    if plugin is None:
        return

    keys = list(LoanExcludedStatus.objects.values_list("key", flat=True))
    PluginSetting.objects.update_or_create(
        plugin=plugin,
        key="EXCLUDED_STOCK_STATUSES",
        defaults={"value": json.dumps(sorted(keys))},
    )


class Migration(migrations.Migration):

    dependencies = [
        ("inventree_loan", "0010_loanrequestline_approved_quantity_and_more"),
        ("plugin", "0003_pluginsetting"),
    ]

    operations = [
        migrations.CreateModel(
            name="LoanExcludedStatus",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "created",
                    models.DateTimeField(
                        auto_now_add=True, verbose_name="Created"
                    ),
                ),
                (
                    "updated",
                    models.DateTimeField(auto_now=True, verbose_name="Updated"),
                ),
                (
                    "key",
                    models.PositiveIntegerField(
                        unique=True, verbose_name="Status key"
                    ),
                ),
                (
                    "label",
                    models.CharField(
                        blank=True, max_length=150, verbose_name="Label"
                    ),
                ),
            ],
            options={
                "verbose_name": "Excluded stock status",
                "verbose_name_plural": "Excluded stock statuses",
                "ordering": ["key"],
            },
        ),
        migrations.RunPython(forwards, backwards),
    ]
