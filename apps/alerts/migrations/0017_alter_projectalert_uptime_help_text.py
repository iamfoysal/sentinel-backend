from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("alerts", "0016_add_telegram_recipient_type"),
    ]

    operations = [
        migrations.AlterField(
            model_name="projectalert",
            name="uptime",
            field=models.BooleanField(
                default=False,
                help_text="Send alert on any uptime or heartbeat monitor failure",
            ),
        ),
    ]
