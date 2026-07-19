from django.db import migrations

# Existing heartbeat monitors have no cached_last_check_in, which the overdue
# sweep reads as "never checked in" and would alert on immediately. Seed it
# from the last known up-transition so healthy monitors stay quiet.
BACKFILL_SQL = """
UPDATE uptime_monitor
SET cached_last_check_in = cached_last_change
WHERE monitor_type = 'Heartbeat'
  AND cached_is_up IS TRUE
  AND cached_last_check_in IS NULL
  AND cached_last_change IS NOT NULL;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("uptime", "0019_monitor_heartbeat_fields"),
    ]

    operations = [
        migrations.RunSQL(
            sql=BACKFILL_SQL,
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
