from model_bakery import baker

from apps.ai.constants import DEFAULT_MODELS, AIProvider
from apps.ai.models import OrganizationAIConfig
from apps.organizations_ext.constants import OrganizationUserRole
from sentinel.test_utils.test_case import GlitchTestCase

SECRET_KEY_VALUE = "sk-ant-secret-1234"


class AIConfigAPITestCase(GlitchTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_user()
        cls.url = f"/api/0/organizations/{cls.organization.slug}/ai-config/"

    def setUp(self):
        self.client.force_login(self.user)

    def test_put_and_get_config(self):
        res = self.client.put(
            self.url,
            {"provider": AIProvider.ANTHROPIC, "apiKey": SECRET_KEY_VALUE},
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)

        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertNotIn(SECRET_KEY_VALUE, res.content.decode())
        data = res.json()
        self.assertNotIn("apiKey", data)
        self.assertIs(data["hasApiKey"], True)
        self.assertEqual(data["apiKeyHint"], "…1234")
        self.assertEqual(data["modelName"], "claude-opus-4-8")

    def test_get_unconfigured_returns_null(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json())

    def test_put_without_key_preserves_existing(self):
        self.client.put(
            self.url,
            {"provider": AIProvider.ANTHROPIC, "apiKey": SECRET_KEY_VALUE},
            content_type="application/json",
        )
        res = self.client.put(
            self.url,
            {"provider": AIProvider.ANTHROPIC, "modelOverride": "claude-opus-4-7"},
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["modelName"], "claude-opus-4-7")

        config = OrganizationAIConfig.objects.get(organization=self.organization)
        self.assertEqual(config.api_key, SECRET_KEY_VALUE)

    def test_member_role_forbidden(self):
        user = baker.make("users.user")
        self.organization.add_user(user, OrganizationUserRole.MEMBER)
        self.client.force_login(user)

        self.assertEqual(self.client.get(self.url).status_code, 403)
        res = self.client.put(
            self.url,
            {"provider": AIProvider.OPENAI, "apiKey": "sk-openai-key"},
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 403)

        org_user = self.organization.organization_users.get(user=user)
        org_user.role = OrganizationUserRole.MANAGER
        org_user.save()
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_other_org_404(self):
        other_org = baker.make("organizations_ext.Organization")
        url = f"/api/0/organizations/{other_org.slug}/ai-config/"
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_default_model_per_provider(self):
        for provider, expected in DEFAULT_MODELS.items():
            with self.subTest(provider=provider):
                res = self.client.put(
                    self.url,
                    {"provider": int(provider), "apiKey": "some-secret-key"},
                    content_type="application/json",
                )
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json()["modelName"], expected)

    def test_delete_removes_config(self):
        self.client.put(
            self.url,
            {"provider": AIProvider.ANTHROPIC, "apiKey": SECRET_KEY_VALUE},
            content_type="application/json",
        )
        res = self.client.delete(self.url)
        self.assertEqual(res.status_code, 204)
        qs = OrganizationAIConfig.objects.filter(organization=self.organization)
        self.assertFalse(qs.exists())
