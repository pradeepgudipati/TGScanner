"""Unit tests for configuration precedence in paths.load_env."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paths

ENV_KEYS = (
    "OPENAI_MODEL",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "MAGAZINE_MAX_AGE_DAYS",
)


class LoadEnvTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = {key: os.environ.get(key) for key in ENV_KEYS}
        for key in ENV_KEYS:
            os.environ.pop(key, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.install_env = self.root / ".env"
        self.bundle_dir = self.root / "bundle"
        self.bundle_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def _load(self) -> Path:
        with (
            patch.object(paths, "env_file", return_value=self.install_env),
            patch.object(paths, "bundle_dir", return_value=self.bundle_dir),
            patch.object(
                paths,
                "env_fallbacks",
                return_value=[self.bundle_dir / ".env"],
            ),
        ):
            return paths.load_env()

    def test_install_env_overrides_stale_process_environment(self) -> None:
        """Editing .env must win over values exported by a parent shell."""
        os.environ["OPENAI_MODEL"] = "old-model"
        self.install_env.write_text(
            "OPENAI_MODEL=new-model\nOPENAI_BASE_URL=https://example.test/v1\n",
            encoding="utf-8",
        )

        loaded = self._load()

        self.assertEqual(loaded, self.install_env)
        self.assertEqual(os.environ["OPENAI_MODEL"], "new-model")
        self.assertEqual(os.environ["OPENAI_BASE_URL"], "https://example.test/v1")

    def test_fallback_only_fills_missing_keys(self) -> None:
        self.install_env.write_text("OPENAI_MODEL=install-model\n", encoding="utf-8")
        (self.bundle_dir / ".env").write_text(
            "OPENAI_MODEL=bundled-model\nOPENAI_BASE_URL=https://bundled.test/v1\n",
            encoding="utf-8",
        )

        loaded = self._load()

        self.assertEqual(loaded, self.install_env)
        self.assertEqual(os.environ["OPENAI_MODEL"], "install-model")
        self.assertEqual(os.environ["OPENAI_BASE_URL"], "https://bundled.test/v1")

    def test_missing_install_env_uses_bundled_env(self) -> None:
        (self.bundle_dir / ".env").write_text(
            "OPENAI_MODEL=bundled-model\n", encoding="utf-8"
        )

        loaded = self._load()

        self.assertEqual(loaded, self.bundle_dir / ".env")
        self.assertEqual(os.environ["OPENAI_MODEL"], "bundled-model")

    def test_sample_used_when_no_env_exists(self) -> None:
        (self.bundle_dir / ".env.sample").write_text(
            "OPENAI_MODEL=sample-model\n", encoding="utf-8"
        )

        loaded = self._load()

        self.assertEqual(loaded, self.bundle_dir / ".env.sample")
        self.assertEqual(os.environ["OPENAI_MODEL"], "sample-model")


if __name__ == "__main__":
    unittest.main()
