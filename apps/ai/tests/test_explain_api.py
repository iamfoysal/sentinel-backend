import json

from aioresponses import aioresponses
from model_bakery import baker

from apps.ai.constants import MAX_PROMPT_CHARS, AIProvider
from apps.ai.models import IssueAIExplanation, OrganizationAIConfig
from apps.ai.providers.anthropic import API_URL as ANTHROPIC_URL
from apps.ai.providers.gemini import API_URL_TEMPLATE as GEMINI_URL_TEMPLATE
from apps.ai.providers.openai import API_URL as OPENAI_URL
from sentinel.test_utils.test_case import GlitchTestCase

SECRET_KEY_VALUE = "sk-ant-secret-1234"
EXPLANATION = "This error means the database connection was refused."


def event_data(frames=None, exception_value="boom"):
    return {
        "exception": [
            {
                "type": "ValueError",
                "value": exception_value,
                "stacktrace": {"frames": frames or []},
            }
        ],
        "breadcrumbs": [{"category": "http", "level": "info", "message": "GET /"}],
    }


class IssueAIExplanationAPITestCase(GlitchTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.create_user()

    def setUp(self):
        self.client.force_login(self.user)
        self.issue = baker.make("issue_events.Issue", project=self.project)
        self.url = f"/api/0/issues/{self.issue.id}/ai-explanation/"

    def make_config(self, provider=AIProvider.ANTHROPIC, model_override=""):
        return OrganizationAIConfig.objects.create(
            organization=self.organization,
            provider=provider,
            api_key=SECRET_KEY_VALUE,
            model_override=model_override,
        )

    def make_event(self, data=None):
        return baker.make(
            "issue_events.IssueEvent",
            issue=self.issue,
            organization=self.organization,
            data=data if data is not None else event_data(),
        )

    def test_generate_anthropic(self):
        self.make_config()
        self.make_event()
        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL,
                status=200,
                payload={"content": [{"text": EXPLANATION}]},
            )
            res = self.client.post(self.url, content_type="application/json")
            request_key = next(iter(mocked.requests))
            call = mocked.requests[request_key][0]

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["explanation"], EXPLANATION)
        self.assertEqual(IssueAIExplanation.objects.count(), 1)

        body = call.kwargs["json"]
        self.assertEqual(body["model"], "claude-opus-4-8")
        self.assertIn("max_tokens", body)
        self.assertEqual(body["messages"][0]["role"], "user")
        self.assertNotIn("temperature", body)
        self.assertNotIn("budget_tokens", body)

        headers = call.kwargs["headers"]
        self.assertEqual(headers["x-api-key"], SECRET_KEY_VALUE)
        self.assertEqual(headers["anthropic-version"], "2023-06-01")

    def test_generate_openai(self):
        self.make_config(provider=AIProvider.OPENAI)
        self.make_event()
        with aioresponses() as mocked:
            mocked.post(
                OPENAI_URL,
                status=200,
                payload={"choices": [{"message": {"content": EXPLANATION}}]},
            )
            res = self.client.post(self.url, content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["explanation"], EXPLANATION)
        self.assertEqual(res.json()["modelName"], "gpt-4o-mini")

    def test_generate_gemini(self):
        self.make_config(provider=AIProvider.GEMINI)
        self.make_event()
        url = GEMINI_URL_TEMPLATE.format(model="gemini-2.0-flash")
        payload = {"candidates": [{"content": {"parts": [{"text": EXPLANATION}]}}]}
        with aioresponses() as mocked:
            mocked.post(url, status=200, payload=payload)
            res = self.client.post(self.url, content_type="application/json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["explanation"], EXPLANATION)

    def test_no_config_returns_400(self):
        self.make_event()
        res = self.client.post(self.url, content_type="application/json")
        self.assertEqual(res.status_code, 400)

    def test_provider_error_returns_502(self):
        self.make_config()
        self.make_event()
        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL,
                status=401,
                body=json.dumps(
                    {"error": {"message": f"invalid key {SECRET_KEY_VALUE}"}}
                ),
            )
            res = self.client.post(self.url, content_type="application/json")
        self.assertEqual(res.status_code, 502)
        self.assertNotIn(SECRET_KEY_VALUE, res.content.decode())

    def test_get_returns_cached_without_http(self):
        self.make_config()
        self.make_event()
        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL,
                status=200,
                payload={"content": [{"text": EXPLANATION}]},
            )
            self.client.post(self.url, content_type="application/json")

        # No mocks registered: a second outbound call would raise.
        with aioresponses():
            res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["explanation"], EXPLANATION)

    def test_get_unexplained_returns_null(self):
        res = self.client.get(self.url)
        self.assertEqual(res.status_code, 200)
        self.assertIsNone(res.json())

    def test_regenerate_overwrites(self):
        self.make_config()
        self.make_event()
        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL, status=200, payload={"content": [{"text": "first"}]}
            )
            self.client.post(self.url, content_type="application/json")
        first = IssueAIExplanation.objects.get()

        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL, status=200, payload={"content": [{"text": "second"}]}
            )
            res = self.client.post(self.url, content_type="application/json")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(IssueAIExplanation.objects.count(), 1)
        second = IssueAIExplanation.objects.get()
        self.assertEqual(second.explanation, "second")
        self.assertGreater(second.generated_at, first.generated_at)

    def test_prompt_truncation(self):
        self.make_config()
        frames = [
            {
                "filename": f"/app/module_{i}.py",
                "function": f"handler_{i}",
                "lineno": i,
                "in_app": True,
                "vars": {"password": "hunter2", "token": "supersecret"},
                "context_line": "secret_context_line",
            }
            for i in range(500)
        ]
        self.make_event(event_data(frames=frames, exception_value="x" * 1_000_000))

        with aioresponses() as mocked:
            mocked.post(
                ANTHROPIC_URL,
                status=200,
                payload={"content": [{"text": EXPLANATION}]},
            )
            res = self.client.post(self.url, content_type="application/json")
            request_key = next(iter(mocked.requests))
            call = mocked.requests[request_key][0]

        self.assertEqual(res.status_code, 200)
        prompt = call.kwargs["json"]["messages"][0]["content"]
        self.assertLess(len(prompt), MAX_PROMPT_CHARS + 1000)
        self.assertNotIn("vars", prompt)
        self.assertNotIn("hunter2", prompt)
        self.assertNotIn("supersecret", prompt)
        self.assertNotIn("secret_context_line", prompt)
