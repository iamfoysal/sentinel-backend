# Generated manually for Monitor TLS certificate expiry fields

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("uptime", "0020_backfill_heartbeat_last_check_in"),
    ]

    # Postgres appends new columns physically in operation order. Emit the two
    # 8-byte timestamptz columns before the 2-byte smallint to avoid alignment
    # padding holes. No backfill: cert values populate on the next check cycle
    # and a null cached_cert_warning_sent_for correctly means "never warned".
    operations = [
        migrations.AddField(
            model_name="monitor",
            name="cached_cert_expires_at",
            field=models.DateTimeField(
                default=None,
                help_text="TLS certificate notAfter, captured during HTTPS uptime checks. Null when the URL is not https:// or no cert has been read.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="monitor",
            name="cached_cert_warning_sent_for",
            field=models.DateTimeField(
                default=None,
                editable=False,
                help_text="The cached_cert_expires_at value a warning was already sent for. Sweep idempotency latch; a renewed cert changes cached_cert_expires_at and re-arms the alert automatically.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="monitor",
            name="cert_expiry_alert_days",
            field=models.PositiveSmallIntegerField(
                default=14,
                help_text="Warn this many days before the TLS certificate expires. 0 disables certificate expiry alerts for this monitor.",
                validators=[
                    django.core.validators.MinValueValidator(0),
                    django.core.validators.MaxValueValidator(365),
                ],
            ),
        ),
        migrations.AddIndex(
            model_name="monitor",
            index=models.Index(
                condition=models.Q(("cached_cert_expires_at__isnull", False)),
                fields=["cached_cert_expires_at"],
                name="uptime_monitor_cert_exp_idx",
            ),
        ),
    ]
