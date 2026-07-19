-- ProjectEventRejectionHourlyStatistic - partitioned by date with HASH sub-partitions by org
-- Stores hourly counts of events rejected at ingest, by category and reason
-- Column order is alignment-optimal: 8,8,8,2,2,4 bytes - the int4 lands on a
-- 4-byte boundary with zero padding
CREATE TABLE IF NOT EXISTS projects_projecteventrejectionhourlystatistic (
    project_id BIGINT NOT NULL,
    organization_id BIGINT NOT NULL,
    date TIMESTAMPTZ NOT NULL,
    category SMALLINT NOT NULL,
    reason SMALLINT NOT NULL,
    count INTEGER CHECK (count >= 0),
    PRIMARY KEY (project_id, organization_id, date, category, reason)
) PARTITION BY RANGE (date);

ALTER TABLE projects_projecteventrejectionhourlystatistic
    ADD CONSTRAINT projects_projecteventrejectionhourlystat_project_id_fkey
    FOREIGN KEY (project_id) REFERENCES projects_project(id)
    ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;

ALTER TABLE projects_projecteventrejectionhourlystatistic
    ADD CONSTRAINT projects_projecteventrejectionhourlystat_organization_id_fkey
    FOREIGN KEY (organization_id) REFERENCES organizations_ext_organization(id)
    ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED;

-- Mirror of migration 0022: PK leads with project_id; org-scoped range queries need this
CREATE INDEX IF NOT EXISTS projects_projecteventrejection_org_date_idx
    ON projects_projecteventrejectionhourlystatistic (organization_id, date);
