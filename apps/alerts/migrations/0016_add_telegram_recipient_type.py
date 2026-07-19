from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("alerts", "0015_add_feishu_recipient_type"),
    ]

    operations = [
        migrations.AlterField(
            model_name="alertrecipient",
            name="recipient_type",
            field=models.CharField(
                choices=[
                    ("email", "Email"),
                    ("webhook", "General Slack-compatible webhook"),
                    ("discord", "Discord"),
                    ("googlechat", "Google Chat webhook"),
                    ("ntfy", "ntfy"),
                    ("teams", "Microsoft Teams"),
                    ("zulip", "Zulip"),
                    ("feishu", "Feishu (Lark) webhook"),
                    ("telegram", "Telegram"),
                ],
                max_length=16,
            ),
        ),
    ]
