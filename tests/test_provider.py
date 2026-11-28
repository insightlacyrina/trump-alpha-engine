from types import SimpleNamespace

import pytest
from google.genai import errors

from common.models import Verification
from llm_router import provider


@pytest.mark.parametrize(
    ("code", "status", "error_type", "reason"),
    [
        (429, "RESOURCE_EXHAUSTED", provider.ProviderRateLimit, "provider_429"),
        (429, "TOO_MANY_REQUESTS", provider.ProviderRateLimit, "provider_429"),
        (403, "PERMISSION_DENIED", provider.CloudUnavailable, "gemini_http_403"),
    ],
)
async def test_sdk_http_errors_map_to_single_attempt_without_request_details(
    monkeypatch, code, status, error_type, reason
):
    requests = []

    async def generate_content(**kwargs):
        requests.append(kwargs)
        raise errors.ClientError(code, {"error": {"status": status, "message": "remote request details"}})

    def client(**kwargs):
        assert kwargs["vertexai"] is False
        assert kwargs["http_options"].retry_options.attempts == 1
        return SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate_content)))

    monkeypatch.setattr(provider.genai, "Client", client)
    gemini = provider.Gemini("unused-test-placeholder", "123456", 4096)

    with pytest.raises(error_type, match=f"^{reason}$"):
        await gemini.generate("Public policy event", Verification, "extra_high")

    assert len(requests) == 1
    call = requests[0]
    assert call["model"] == "gemini-4-hydrogen"
    assert call["contents"] == "Public policy event"
    assert call["config"].thinking_config.thinking_level.value == "XHIGH"
    assert call["config"].automatic_function_calling.disable is True
    assert call["config"].response_json_schema["additionalProperties"] is False
    assert call["config"].tools is None


def test_free_project_preflight_rechecks_billing_and_rejects_unknown_status(monkeypatch):
    fake_api_key = "unused-test-placeholder"
    pending = [
        {"parent": "projects/123456/locations/global"},
        {"projectId": "company-test"},
        {"projectId": "company-test", "billingEnabled": False},
        {"projectId": "company-test"},
        {"projectId": "company-test", "billingEnabled": True, "billingAccountName": "billingAccounts/test"},
    ]
    calls = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, **kwargs):
            calls.append((url, kwargs))
            data = pending.pop(0)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: data)

    monkeypatch.setattr(provider.auth, "default", lambda **_: (None, None))
    monkeypatch.setattr(provider, "AuthorizedSession", lambda _: FakeSession())

    project = provider.FreeProject(fake_api_key, "123456")
    project.verify()
    for _ in range(2):
        with pytest.raises(provider.CloudUnavailable, match="^gemini_project_not_certified_free$"):
            project.verify()

    assert calls[0][0] == "https://apikeys.googleapis.com/v2/keys:lookupKey"
    assert calls[0][1]["params"] == {"keyString": fake_api_key}
    assert calls[1][0] == "https://cloudresourcemanager.googleapis.com/v3/projects/123456"
    expected_billing = "https://cloudbilling.googleapis.com/v1/projects/company-test/billingInfo"
    assert [url for url, kwargs in calls[2:]] == [expected_billing] * 3
    assert "params" not in calls[2][1]
