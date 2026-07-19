# Generated manually for Monitor heartbeat fields

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("uptime", "0018_monitor_cached_consecutive_down_and_more"),
    ]

    # Postgres appends new columns physically in operation order. Emit
    # 8-byte -> 4-byte -> 1-byte to avoid alignment padding holes.
    operations = [
        migrations.AddField(
            model_name="monitor",
            name="cached_last_check_in",
            field=models.DateTimeField(default=None, null=True),
        ),
        migrations.AddField(
            model_name="monitor",
            name="grace_period",
            field=models.PositiveIntegerField(
                default=0,
                help_text="Extra seconds allowed past the expected period before a heartbeat monitor is considered down. Heartbeat monitors only.",
                validators=[
                    django.core.validators.MaxValueValidator(86400),
                    django.core.validators.MinValueValidator(0),
                ],
            ),
        ),
        migrations.AddField(
            model_name="monitor",
            name="enabled",
            field=models.BooleanField(default=True),
        ),
    ]
