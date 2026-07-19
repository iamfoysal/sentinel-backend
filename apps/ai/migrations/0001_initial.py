import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = [
        ("issue_events", "0022_drop_issue_hot_columns"),
        ("organizations_ext", "0012_organization_metered_billing"),
    ]

    operations = [
        migrations.CreateModel(
            name="OrganizationAIConfig",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "organization",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ai_config",
                        to="organizations_ext.organization",
                    ),
                ),
                ("created", models.DateTimeField(auto_now_add=True)),
                ("updated", models.DateTimeField(auto_now=True)),
                ("api_key", models.TextField(blank=True, default="")),
                (
                    "model_override",
                    models.CharField(blank=True, default="", max_length=100),
                ),
                (
                    "provider",
                    models.PositiveSmallIntegerField(
                        choices=[
                            (1, "OpenAI"),
                            (2, "Google Gemini"),
                            (3, "Anthropic Claude"),
                        ]
                    ),
                ),
            ],
            options={
                "db_table": "ai_organizationaiconfig",
            },
        ),
        migrations.CreateModel(
            name="IssueAIExplanation",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "issue",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="ai_explanation",
                        to="issue_events.issue",
                    ),
                ),
                ("generated_at", models.DateTimeField(auto_now=True)),
                ("explanation", models.TextField()),
                ("model_name", models.CharField(max_length=100)),
                (
                    "provider",
                    models.PositiveSmallIntegerField(
                        choices=[
                            (1, "OpenAI"),
                            (2, "Google Gemini"),
                            (3, "Anthropic Claude"),
                        ]
                    ),
                ),
            ],
            options={
                "db_table": "ai_issueaiexplanation",
            },
        ),
    ]
