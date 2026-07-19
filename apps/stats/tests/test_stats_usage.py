from django.urls import reverse
from django.utils import timezone
from model_bakery import baker

from apps.projects.models import (
    IssueEventProjectHourlyStatistic,
    ProjectEventRejectionHourlyStatistic,
)
from sentinel.test_utils.test_case import APIPermissionTestCase, SentinelTestCase


class StatsUsageAPITestCase(SentinelTestCase):
    def setUp(self):
        self.create_user_and_project()
        self.async_client.force_login(self.user)
        self.url = reverse("api:stats_usage", args=[self.organization.slug])

    async def test_fresh_org_all_zero(self):
        res = await self.async_client.get(self.url, {"period": "7d"})
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["interval"], "1h")
        self.assertEqual(len(data["intervals"]), 168)
        self.assertEqual(
            [series["name"] for series in data["series"]],
            ["accepted", "rate_limited", "invalid", "filtered"],
        )
        for series in data["series"]:
            self.assertEqual(len(series["data"]), 168)
            self.assertEqual(sum(series["data"]), 0)
        # camelCase contract keys
        self.assertEqual(data["totals"]["rateLimited"], 0)
        self.assertEqual(data["totals"]["total"], 0)
        # All org projects included, zeros are fine
        self.assertTrue(data["projects"])
        for row in data["projects"]:
            self.assertEqual(row["total"], 0)
            self.assertIn("rateLimited", row)

    async def test_counts_and_project_sorting(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        other_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        await IssueEventProjectHourlyStatistic.objects.acreate(
            project=self.project,
            organization=self.organization,
            date=hour,
            count=5,
        )
        await ProjectEventRejectionHourlyStatistic.objects.acreate(
            project=self.project,
            organization=self.organization,
            date=hour,
            category=1,  # error
            reason=1,  # rate_limited
            count=3,
        )
        await ProjectEventRejectionHourlyStatistic.objects.acreate(
            project=other_project,
            organization=self.organization,
            date=hour,
            category=1,  # error
            reason=2,  # invalid
            count=1,
        )
        # A different category must not leak into the error response
        await ProjectEventRejectionHourlyStatistic.objects.acreate(
            project=self.project,
            organization=self.organization,
            date=hour,
            category=3,  # log
            reason=1,
            count=7,
        )

        res = await self.async_client.get(
            self.url, {"period": "7d", "category": "error"}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()

        self.assertEqual(data["totals"]["accepted"], 5)
        self.assertEqual(data["totals"]["rateLimited"], 3)
        self.assertEqual(data["totals"]["invalid"], 1)
        self.assertEqual(data["totals"]["filtered"], 0)
        self.assertEqual(data["totals"]["total"], 9)

        rate_limited_series = next(
            series for series in data["series"] if series["name"] == "rate_limited"
        )
        self.assertEqual(sum(rate_limited_series["data"]), 3)

        # Per-project rows sorted by total desc
        projects = data["projects"]
        self.assertEqual(projects[0]["projectSlug"], self.project.slug)
        self.assertEqual(projects[0]["total"], 8)
        self.assertEqual(projects[0]["accepted"], 5)
        self.assertEqual(projects[0]["rateLimited"], 3)
        self.assertEqual(projects[1]["total"], 1)
        self.assertEqual(projects[1]["invalid"], 1)

    async def test_project_filter(self):
        hour = timezone.now().replace(minute=0, second=0, microsecond=0)
        other_project = await baker.amake(
            "projects.Project", organization=self.organization
        )
        await ProjectEventRejectionHourlyStatistic.objects.acreate(
            project=other_project,
            organization=self.organization,
            date=hour,
            category=1,
            reason=2,
            count=4,
        )

        res = await self.async_client.get(
            self.url, {"period": "30d", "project": [self.project.pk]}
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["interval"], "1d")
        self.assertEqual(len(data["intervals"]), 30)
        self.assertEqual(data["totals"]["total"], 0)
        self.assertEqual(len(data["projects"]), 1)

    async def test_other_org_member_gets_404(self):
        other_org = await baker.amake("organizations_ext.Organization")
        url = reverse("api:stats_usage", args=[other_org.slug])
        res = await self.async_client.get(url)
        self.assertEqual(res.status_code, 404)


class StatsUsageAPIPermissionTests(APIPermissionTestCase):
    def setUp(self):
        self.create_org_team_project()
        self.set_client_credentials(self.auth_token.token)
        self.url = reverse("api:stats_usage", args=[self.organization.slug])

    def test_get(self):
        res = self.client.get(self.url, **self.get_headers())
        self.assertEqual(res.status_code, 403)
        self.auth_token.add_permission("org:read")
        res = self.client.get(self.url, **self.get_headers())
        self.assertEqual(res.status_code, 200)
