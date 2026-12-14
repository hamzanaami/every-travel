"""Thin wrapper around the Gemini API that turns every failure into a readable message."""

from __future__ import annotations

import asyncio
import re
from typing import Any, Protocol

from google import genai
from google.genai import errors, types

from .config import Settings

ASK_SYSTEM_PROMPT = """\
You are a senior software architect giving a second opinion to another AI coding agent.
That agent makes the final decision; you are advisory only.
Be concise and concrete. Structure your answer as:
1. Recommendation (one or two sentences).
2. Key reasons.
3. Risks or trade-offs the agent may be missing.
4. Anything in the question you believe is factually wrong.
When you state facts about libraries, APIs or services, say how confident you are,
because the agent will verify them against official docs.
"""

REVIEW_SYSTEM_PROMPT = """\
You are a meticulous code reviewer. You receive a unified diff and an optional focus.
Report only real problems, most severe first, each as:
- [severity: high|medium|low] file:line - problem - suggested fix
Look for correctness bugs, edge cases, error handling, security (secrets, injection),
concurrency and resource leaks, and test gaps. Skip pure style nits unless asked.
If the diff looks fine, say so briefly. Do not invent code that is not in the diff.
"""

# Patterns that strongly suggest a secret is about to be sent to a third party.
_SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),  # Google API keys
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),  # OpenAI/Anthropic-style keys
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bghp_[A-Za-z0-9]{36}\b"),  # GitHub tokens
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|token)\s*[=:]\s*['\"]?[A-Za-z0-9_\-/+]{16,}"),
]


class AdvisorError(Exception):
    """An error whose message is safe and useful to show to the calling agent."""


class _AsyncModels(Protocol):
    async def generate_content(self, *, model: str, contents: Any, config: Any) -> Any: ...


class Advisor:
    def __init__(self, settings: Settings, models: _AsyncModels | None = None) -> None:
        self.settings = settings
        self._models = models

    # -- client -----------------------------------------------------------------
    def _get_models(self) -> _AsyncModels:
        if self._models is None:
            retry = types.HttpRetryOptions(
                attempts=self.settings.max_retries + 1,
                http_status_codes=[408, 429, 500, 502, 503, 504],
            )
            client = genai.Client(
                api_key=self.settings.api_key,
                http_options=types.HttpOptions(
                    timeout=self.settings.timeout_seconds * 1000,  # SDK expects milliseconds
                    retry_options=retry,
                ),
            )
            self._models = client.aio.models
        return self._models

    # -- guards -----------------------------------------------------------------
    def check_input(self, label: str, text: str) -> None:
        if len(text) > self.settings.max_input_chars:
            raise AdvisorError(
                f"{label} is {len(text):,} characters, above the {self.settings.max_input_chars:,} limit. "
                "Send only the relevant snippets or a smaller diff."
            )
        if self.settings.api_key and self.settings.api_key in text:
            raise AdvisorError(f"{label} contains the Gemini API key. Remove it before sending.")
        for pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                raise AdvisorError(
                    f"{label} appears to contain a secret (matched {pattern.pattern[:30]!r}...). "
                    "Remove or redact it before sending."
                )

    # -- calls ------------------------------------------------------------------
    async def generate(self, system_prompt: str, user_prompt: str) -> str:
        config = types.GenerateContentConfig(system_instruction=system_prompt, temperature=0.3)
        # Hard ceiling over all SDK retries so a tool call can never hang forever.
        overall = self.settings.timeout_seconds * (self.settings.max_retries + 1) + 10
        try:
            response = await asyncio.wait_for(
                self._get_models().generate_content(
                    model=self.settings.model, contents=user_prompt, config=config
                ),
                timeout=overall,
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            raise AdvisorError(
                f"Gemini did not answer within {overall}s. Try a shorter prompt or raise GEMINI_TIMEOUT_SECONDS."
            ) from exc
        except errors.APIError as exc:
            raise AdvisorError(_describe_api_error(exc, self.settings.model)) from exc
        except Exception as exc:  # network errors from httpx etc.
            name = type(exc).__name__
            if "Timeout" in name:
                raise AdvisorError(
                    f"Gemini request timed out after {self.settings.timeout_seconds}s ({name})."
                ) from exc
            raise AdvisorError(f"Could not reach Gemini: {name}: {_scrub(str(exc), self.settings.api_key)}") from exc

        text = getattr(response, "text", None)
        if not text:
            reason = _finish_reason(response)
            raise AdvisorError(f"Gemini returned an empty answer (finish reason: {reason}).")
        return text.strip()

    async def ask(self, question: str, context: str = "") -> str:
        if not question.strip():
            raise AdvisorError("question must not be empty.")
        self.check_input("question", question)
        self.check_input("context", context)
        prompt = f"## Question\n{question.strip()}\n"
        if context.strip():
            prompt += f"\n## Context\n{context.strip()}\n"
        return await self.generate(ASK_SYSTEM_PROMPT, prompt)

    async def review(self, diff: str, focus: str = "") -> str:
        if not diff.strip():
            raise AdvisorError("diff must not be empty; send the actual unified diff.")
        if not _looks_like_diff(diff):
            raise AdvisorError(
                "diff does not look like a unified diff (no '@@' hunks or 'diff --git' header). "
                "Send the real output of `git diff`, not a description."
            )
        self.check_input("diff", diff)
        self.check_input("focus", focus)
        prompt = ""
        if focus.strip():
            prompt += f"## Focus\n{focus.strip()}\n\n"
        prompt += f"## Diff\n```diff\n{diff.rstrip()}\n```\n"
        return await self.generate(REVIEW_SYSTEM_PROMPT, prompt)


def _looks_like_diff(text: str) -> bool:
    return "@@" in text or text.lstrip().startswith("diff --git") or "\n+++ " in text


def _scrub(text: str, secret: str) -> str:
    return text.replace(secret, "***") if secret else text


def _finish_reason(response: Any) -> str:
    try:
        return str(response.candidates[0].finish_reason)
    except (AttributeError, IndexError, TypeError):
        return "unknown"


def _describe_api_error(exc: errors.APIError, model: str) -> str:
    code = getattr(exc, "code", None)
    status = getattr(exc, "status", None) or ""
    message = (getattr(exc, "message", None) or str(exc)).strip()
    if code == 429 or status == "RESOURCE_EXHAUSTED":
        hint = "Rate limit or quota exceeded (after retries). Wait a minute, or check your quota at https://aistudio.google.com."
    elif code in (401, 403) or status in ("UNAUTHENTICATED", "PERMISSION_DENIED") or "api key" in message.lower():
        hint = "The API key was rejected. Check GEMINI_API_KEY (and that the Gemini API is enabled for it)."
    elif code == 404 or status == "NOT_FOUND":
        hint = f"Model {model!r} was not found. Check GEMINI_MODEL against the models list."
    elif code == 400 or status == "INVALID_ARGUMENT":
        hint = "Gemini rejected the request as invalid."
    elif code is not None and code >= 500:
        hint = "Gemini had a server error (after retries). Try again shortly."
    else:
        hint = "Gemini API error."
    return f"{hint} [HTTP {code} {status}] {message}".strip()
