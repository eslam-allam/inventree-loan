from django.db import migrations, models


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def backfill_in_flight_snapshots(apps, schema_editor):
    """Preserve the in-flight approval gates for existing pending requests."""
    LoanRequest = apps.get_model("inventree_loan", "LoanRequest")
    PluginSetting = apps.get_model("plugin", "PluginSetting")

    values = dict(
        PluginSetting.objects.filter(
            plugin__key="loan",
            key__in=[
                "REQUIRE_RESPONSIBLE_APPROVAL",
                "REQUIRE_STOCK_OWNER_APPROVAL",
                "REQUIRE_FACILITIES_APPROVAL",
                "STOCK_OWNER_APPROVAL_POLICY",
            ],
        ).values_list("key", "value")
    )
    policy = str(values.get("STOCK_OWNER_APPROVAL_POLICY") or "both")
    if policy not in {"both", "stock_owner"}:
        policy = "both"

    for request in LoanRequest.objects.filter(
        status__in=["responsible_approval", "facilities_approval"]
    ).iterator():
        request.require_responsible_approval = (
            _truthy(values.get("REQUIRE_RESPONSIBLE_APPROVAL"))
            or request.status == "responsible_approval"
        )
        request.require_stock_owner_approval = _truthy(
            values.get("REQUIRE_STOCK_OWNER_APPROVAL")
        )
        request.require_facilities_approval = (
            _truthy(values.get("REQUIRE_FACILITIES_APPROVAL"))
            or request.status == "facilities_approval"
        )
        request.stock_owner_approval_policy = policy
        request.save(
            update_fields=[
                "require_responsible_approval",
                "require_stock_owner_approval",
                "require_facilities_approval",
                "stock_owner_approval_policy",
            ]
        )


class Migration(migrations.Migration):

    dependencies = [
        ("inventree_loan", "0013_loanrequest_facilities_approved_at_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="loanrequest",
            name="require_responsible_approval",
            field=models.BooleanField(
                default=False,
                verbose_name="Require responsible owner approval",
            ),
        ),
        migrations.AddField(
            model_name="loanrequest",
            name="require_stock_owner_approval",
            field=models.BooleanField(
                default=False,
                verbose_name="Require stock owner approval",
            ),
        ),
        migrations.AddField(
            model_name="loanrequest",
            name="require_facilities_approval",
            field=models.BooleanField(
                default=False,
                verbose_name="Require facilities approval",
            ),
        ),
        migrations.AddField(
            model_name="loanrequest",
            name="stock_owner_approval_policy",
            field=models.CharField(
                choices=[
                    ("both", "Both must approve"),
                    ("stock_owner", "Stock owner takes precedence"),
                ],
                default="both",
                max_length=20,
                verbose_name="Stock owner approval policy",
            ),
        ),
        migrations.RunPython(
            backfill_in_flight_snapshots, migrations.RunPython.noop
        ),
    ]
