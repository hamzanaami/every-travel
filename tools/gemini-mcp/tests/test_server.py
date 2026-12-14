"""Tests that never touch the network or need a real key: Gemini is replaced by a fake."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from google.genai import errors
from mcp import Client

from gemini_mcp import server
from gemini_mcp.advisor import Advisor, AdvisorError
from gemini_mcp.config import ConfigError, Settings

FAKE_KEY = "test-key-not-real-1234567890"
DIFF = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"


class FakeModels:
    def __init__(self, text="ok", exc=None, delay=0.0):
        self.text, self.exc, self.delay, self.calls = text, exc, delay, []

    async def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return SimpleNamespace(text=self.text, candidates=[])


def make_advisor(**fake_kwargs):
    settings = Settings(api_key=FAKE_KEY, model="fake-model", timeout_seconds=5, max_retries=0, max_input_chars=2_000)
    fake = FakeModels(**fake_kwargs)
    return Advisor(settings, models=fake), fake


@pytest.fixture(autouse=True)
def reset_advisor():
    yield
    server.set_advisor(None)


# --- config -----------------------------------------------------------------
def test_settings_require_key_and_model(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    with pytest.raises(ConfigError, match="GEMINI_API_KEY, GEMINI_MODEL"):
        Settings.from_env()


def test_settings_read_from_env_and_hide_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    monkeypatch.setenv("GEMINI_MODEL", "some-model")
    monkeypatch.setenv("GEMINI_TIMEOUT_SECONDS", "30")
    s = Settings.from_env()
    assert (s.model, s.timeout_seconds) == ("some-model", 30)
    assert FAKE_KEY not in repr(s)


# --- advisor ----------------------------------------------------------------
async def test_ask_sends_model_from_settings_and_context():
    advisor, fake = make_advisor(text="  use Python  ")
    assert await advisor.ask("Which stack?", "snippet") == "use Python"
    call = fake.calls[0]
    assert call["model"] == "fake-model"
    assert "Which stack?" in call["contents"] and "snippet" in call["contents"]
    assert "advisory" in call["config"].system_instruction


async def test_review_rejects_descriptions_instead_of_diffs():
    advisor, fake = make_advisor()
    with pytest.raises(AdvisorError, match="unified diff"):
        await advisor.review("I changed x from 1 to 2")
    assert fake.calls == []


async def test_inputs_with_secrets_or_too_large_are_refused():
    advisor, fake = make_advisor()
    with pytest.raises(AdvisorError, match="API key"):
        await advisor.ask("q", f"GEMINI_API_KEY={FAKE_KEY}")
    with pytest.raises(AdvisorError, match="secret"):
        await advisor.ask("q", "-----BEGIN RSA PRIVATE KEY-----")
    with pytest.raises(AdvisorError, match="limit"):
        await advisor.ask("q", "x" * 5_000)
    assert fake.calls == []


@pytest.mark.parametrize(
    "code,status,expected",
    [
        (429, "RESOURCE_EXHAUSTED", "Rate limit"),
        (403, "PERMISSION_DENIED", "API key was rejected"),
        (400, "INVALID_ARGUMENT", "API key was rejected"),
        (404, "NOT_FOUND", "fake-model"),
        (503, "UNAVAILABLE", "server error"),
    ],
)
async def test_api_errors_become_readable(code, status, expected):
    msg = "API key not valid." if code == 400 else "boom"
    exc = errors.APIError(code, {"error": {"code": code, "status": status, "message": msg}})
    advisor, _ = make_advisor(exc=exc)
    with pytest.raises(AdvisorError, match=expected):
        await advisor.ask("q")


async def test_network_error_does_not_leak_key():
    advisor, _ = make_advisor(exc=ConnectionError(f"failed with key {FAKE_KEY}"))
    with pytest.raises(AdvisorError) as info:
        await advisor.ask("q")
    assert FAKE_KEY not in str(info.value)


async def test_overall_timeout(monkeypatch):
    advisor, _ = make_advisor(delay=1.0)
    import gemini_mcp.advisor as mod

    real_wait_for = asyncio.wait_for
    # Shrink the hard ceiling so the test runs fast.
    monkeypatch.setattr(mod.asyncio, "wait_for", lambda aw, timeout: real_wait_for(aw, 0.05))
    with pytest.raises(AdvisorError, match="did not answer"):
        await advisor.ask("q")


async def test_empty_answer_is_an_error():
    advisor, _ = make_advisor(text="")
    with pytest.raises(AdvisorError, match="empty answer"):
        await advisor.ask("q")


# --- MCP layer (in-process client, real protocol) ----------------------------
async def test_tools_are_listed_and_callable():
    advisor, fake = make_advisor(text="LGTM")
    server.set_advisor(advisor)
    async with Client(server.mcp) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert names == {"ask_gemini", "review_code"}
        result = await client.call_tool("review_code", {"diff": DIFF, "focus": "bugs"})
    assert not result.is_error
    assert result.content[0].text == "LGTM"
    assert "bugs" in fake.calls[0]["contents"]


async def test_tool_errors_are_reported_as_tool_errors():
    advisor, _ = make_advisor(exc=errors.APIError(429, {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "quota"}}))
    server.set_advisor(advisor)
    async with Client(server.mcp) as client:
        result = await client.call_tool("ask_gemini", {"question": "q"})
    assert result.is_error
    assert "Rate limit" in result.content[0].text


async def test_missing_config_is_a_readable_tool_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_MODEL", "m")
    async with Client(server.mcp) as client:
        result = await client.call_tool("ask_gemini", {"question": "q"})
    assert result.is_error
    assert "GEMINI_API_KEY" in result.content[0].text
