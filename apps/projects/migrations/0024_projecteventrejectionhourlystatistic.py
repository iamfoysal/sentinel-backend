# Generated manually for ProjectEventRejectionHourlyStatistic

from datetime import datetime, timedelta, timezone
from pathlib import Path

import django.db.models.deletion
from django.db import migrations, models


def load_sql(filename):
    sql_path = Path(__file__).parent / "sql" / filename
    return sql_path.read_text()


def create_initial_partitions(apps, schema_editor):
    """
    Create initial partitions for rejection stats.
    Structure: Range (Week) -> Hash (organization_id)
    """
    from sentinel.partition_manager import PartitionManager

    now = datetime.now(timezone.utc)
    start_of_week = now - timedelta(days=now.weekday())
    start_date = start_of_week.replace(hour=0, minute=0, second=0, microsecond=0)

    # Create partitions for next 4 weeks
    end_date = start_date + timedelta(weeks=4)

    manager = PartitionManager(db_connection=schema_editor.connection.alias)

    manager.create_partitions_for_date_range(
        parent_table="projects_projecteventrejectionhourlystatistic",
        start_date=start_date,
        end_date=end_date,
        partition_interval="WEEK",
        hash_buckets=None,
        hash_column="organization_id",
        key_type="datetime",
    )


class Migration(migrations.Migration):
    dependencies = [
        ("organizations_ext", "0012_organization_metered_billing"),
        ("projects", "0023_project_scrub_config"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.CreateModel(
                    name="ProjectEventRejectionHourlyStatistic",
                    fields=[
                        ("date", models.DateTimeField()),
                        ("count", models.PositiveIntegerField()),
                        (
                            "project",
                            models.ForeignKey(
                                on_delete=django.db.models.deletion.CASCADE,
                                to="projects.project",
                            ),
                        ),
                        (
                            "organization",
                            models.ForeignKey(
                                on_delete=django.db.models.deletion.CASCADE,
                                to="organizations_ext.organization",
                            ),
                        ),
                        (
                            "category",
                            models.PositiveSmallIntegerField(
                                help_text="Event category: 1=error, 2=transaction, 3=log"
                            ),
                        ),
                        (
                            "reason",
                            models.PositiveSmallIntegerField(
                                help_text="Rejection reason: 1=rate_limited, 2=invalid, 3=filtered"
                            ),
                        ),
                        (
                            "pk",
                            models.CompositePrimaryKey(
                                "project",
                                "organization",
                                "date",
                                "category",
                                "reason",
                                blank=True,
                                editable=False,
                                primary_key=True,
                                serialize=False,
                            ),
                        ),
                    ],
                    options={
                        "abstract": False,
                    },
                ),
            ],
            database_operations=[
                migrations.RunSQL(
                    sql=load_sql("create_rejection_stats.sql"),
                    reverse_sql="DROP TABLE IF EXISTS projects_projecteventrejectionhourlystatistic CASCADE;",
                ),
            ],
        ),
        migrations.RunPython(create_initial_partitions, migrations.RunPython.noop),
    ]
