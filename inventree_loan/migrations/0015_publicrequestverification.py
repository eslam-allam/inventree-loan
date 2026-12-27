import uuid

import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("inventree_loan", "0014_loanrequest_approval_snapshots"),
    ]

    operations = [
        migrations.CreateModel(
            name="PublicRequestVerification",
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
                    "token",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        unique=True,
                        verbose_name="Verification token",
                    ),
                ),
                (
                    "email",
                    models.EmailField(
                        db_index=True,
                        max_length=254,
                        verbose_name="Email address",
                    ),
                ),
                (
                    "code_hash",
                    models.CharField(max_length=255, verbose_name="Code hash"),
                ),
                (
                    "payload",
                    models.JSONField(
                        blank=True,
                        default=dict,
                        verbose_name="Pending request payload",
                    ),
                ),
                (
                    "expires_at",
                    models.DateTimeField(
                        db_index=True, verbose_name="Expires at"
                    ),
                ),
                (
                    "attempts",
                    models.PositiveSmallIntegerField(
                        default=0, verbose_name="Failed attempts"
                    ),
                ),
                (
                    "consumed_at",
                    models.DateTimeField(
                        blank=True,
                        db_index=True,
                        null=True,
                        verbose_name="Consumed at",
                    ),
                ),
                (
                    "sent_at",
                    models.DateTimeField(
                        default=django.utils.timezone.now,
                        verbose_name="Code sent at",
                    ),
                ),
            ],
            options={
                "verbose_name": "Public request verification",
                "verbose_name_plural": "Public request verifications",
                "ordering": ["-created"],
            },
        ),
    ]
