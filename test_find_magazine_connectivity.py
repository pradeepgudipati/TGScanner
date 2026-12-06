"""Unit tests for the magazine pre-scan AI connectivity probe."""

from __future__ import annotations

import asyncio
import os
import unittest
from unittest.mock import MagicMock, patch

from find_magazine import (
    DEFAULT_CONNECTIVITY_TIMEOUT,
    MagazineSearcher,
    resolve_connectivity_timeout,
)


class _FakeCompletions:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        return MagicMock(choices=[MagicMock(message=MagicMock(content="OK"))])


class _FakeClient:
    def __init__(self, error: Exception | None = None) -> None:
        self.completions = _FakeCompletions(error)
        self.chat = MagicMock(completions=self.completions)
        self.option_calls: list[dict] = []

    def with_options(self, **kwargs):
        self.option_calls.append(kwargs)
        return self


def _searcher(client, model: str = "test-model", keyword_only: bool = False):
    searcher = object.__new__(MagazineSearcher)
    searcher.keyword_only = keyword_only
    searcher.openai_client = client
    searcher.openai_model = model
    return searcher


class ValidateAiConnectivityTests(unittest.TestCase):
    """The probe must be bounded so a dead backend cannot hang the app."""

    def setUp(self) -> None:
        self._saved = os.environ.get("OPENAI_CONNECTIVITY_TIMEOUT")
        os.environ.pop("OPENAI_CONNECTIVITY_TIMEOUT", None)

    def tearDown(self) -> None:
        os.environ.pop("OPENAI_CONNECTIVITY_TIMEOUT", None)
        if self._saved is not None:
            os.environ["OPENAI_CONNECTIVITY_TIMEOUT"] = self._saved

    def test_probe_uses_bounded_timeout_without_sdk_retries(self) -> None:
        client = _FakeClient()

        asyncio.run(_searcher(client).validate_ai_connectivity())

        self.assertEqual(
            client.option_calls,
            [{"timeout": DEFAULT_CONNECTIVITY_TIMEOUT, "max_retries": 0}],
        )
        self.assertEqual(client.completions.calls[0]["model"], "test-model")
        self.assertEqual(client.completions.calls[0]["max_tokens"], 4)

    def test_timeout_env_override_is_used(self) -> None:
        os.environ["OPENAI_CONNECTIVITY_TIMEOUT"] = "12.5"
        client = _FakeClient()

        asyncio.run(_searcher(client).validate_ai_connectivity())

        self.assertEqual(client.option_calls, [{"timeout": 12.5, "max_retries": 0}])

    def test_probe_failure_reports_actionable_error(self) -> None:
        client = _FakeClient(error=RuntimeError("Error code: 503 Service Unavailable"))

        with self.assertRaises(RuntimeError) as ctx:
            asyncio.run(_searcher(client).validate_ai_connectivity())

        message = str(ctx.exception)
        self.assertIn("test-model", message)
        self.assertIn("OPENAI_BASE_URL", message)
        self.assertIn("503", message)

    def test_keyword_only_search_skips_probe(self) -> None:
        client = _FakeClient()

        asyncio.run(_searcher(client, keyword_only=True).validate_ai_connectivity())

        self.assertEqual(client.option_calls, [])
        self.assertEqual(client.completions.calls, [])


class ResolveConnectivityTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = os.environ.get("OPENAI_CONNECTIVITY_TIMEOUT")
        os.environ.pop("OPENAI_CONNECTIVITY_TIMEOUT", None)

    def tearDown(self) -> None:
        os.environ.pop("OPENAI_CONNECTIVITY_TIMEOUT", None)
        if self._saved is not None:
            os.environ["OPENAI_CONNECTIVITY_TIMEOUT"] = self._saved

    def test_defaults_to_constant(self) -> None:
        self.assertEqual(resolve_connectivity_timeout(), DEFAULT_CONNECTIVITY_TIMEOUT)

    def test_invalid_values_fall_back_to_default(self) -> None:
        for raw in ("", "abc", "0", "-5"):
            os.environ["OPENAI_CONNECTIVITY_TIMEOUT"] = raw
            with patch("find_magazine.logger"):
                self.assertEqual(
                    resolve_connectivity_timeout(), DEFAULT_CONNECTIVITY_TIMEOUT
                )

    def test_positive_value_is_used(self) -> None:
        os.environ["OPENAI_CONNECTIVITY_TIMEOUT"] = "120"
        self.assertEqual(resolve_connectivity_timeout(), 120.0)


if __name__ == "__main__":
    unittest.main()
