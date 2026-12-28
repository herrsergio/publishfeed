"""Unit tests for llm_helpers error logging and helpers empty-summary fallback."""

import importlib
import os
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _install_missing_stubs():
    """Install lightweight module stubs for optional third-party deps if absent."""
    stubs = {}

    def ensure_pkg(name, attrs=None):
        if name in sys.modules:
            return sys.modules[name]
        try:
            return importlib.import_module(name)
        except ImportError:
            mod = types.ModuleType(name)
            if attrs:
                for k, v in attrs.items():
                    setattr(mod, k, v)
            stubs[name] = mod
            sys.modules[name] = mod
            return mod

    ensure_pkg("newspaper", {"Config": MagicMock(), "settings": MagicMock(), "Article": MagicMock()})

    ensure_pkg("mellea", {"MelleaSession": MagicMock()})
    ensure_pkg("mellea.backends", {})
    ensure_pkg("mellea.backends.litellm", {"LiteLLMBackend": MagicMock()})
    ensure_pkg("mellea.stdlib", {})
    ensure_pkg("mellea.stdlib.requirements", {"Requirement": MagicMock(), "simple_validate": MagicMock()})
    ensure_pkg("mellea.stdlib.sampling", {"RejectionSamplingStrategy": MagicMock()})

    ensure_pkg("boto3", {"resource": MagicMock(), "client": MagicMock()})
    ensure_pkg("boto3.dynamodb", {})
    ensure_pkg("boto3.dynamodb.conditions", {"Key": MagicMock(), "Attr": MagicMock()})
    ensure_pkg("feedparser", {"parse": MagicMock()})
    ensure_pkg("rapidfuzz", {"fuzz": MagicMock()})
    ensure_pkg("opengraph_py3", {"OpenGraph": MagicMock()})

    class _FakeTextBuilder:
        def __init__(self):
            self.parts = []

        def text(self, val):
            self.parts.append(val)
            return self

        def tag(self, display, value):
            self.parts.append(display)
            return self

        def build_text(self):
            return "".join(self.parts)

    client_utils_mod = types.ModuleType("atproto.client_utils")
    client_utils_mod.TextBuilder = _FakeTextBuilder
    ensure_pkg(
        "atproto",
        {
            "Client": MagicMock(),
            "models": MagicMock(),
            "client_utils": client_utils_mod,
        },
    )
    if "atproto.client_utils" not in sys.modules:
        stubs["atproto.client_utils"] = client_utils_mod
        sys.modules["atproto.client_utils"] = client_utils_mod

    return stubs


_ADDED_STUBS = _install_missing_stubs()

import helpers  # noqa: E402
import llm_helpers  # noqa: E402


class TestSummarizeTextErrorLogging(unittest.TestCase):
    """Tests for LLM summarization error handling and logging."""

    def setUp(self):
        llm_helpers._mellea_session = None

    def tearDown(self):
        llm_helpers._mellea_session = None

    def test_empty_input_returns_empty_without_error_log(self):
        with self.assertNoLogs(level="ERROR"):
            self.assertEqual(llm_helpers.summarize_text(""), "")

    def test_logs_marker_when_instruct_raises(self):
        mock_session = MagicMock()
        mock_session.instruct.side_effect = RuntimeError(
            "litellm.NotFoundError: model openai/gpt-5.4-nano is deprecated"
        )

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            with self.assertLogs(level="ERROR") as logs_ctx:
                result = llm_helpers.summarize_text("Some article body text.")

        self.assertEqual(result, "")
        joined = "\n".join(logs_ctx.output)
        self.assertIn(llm_helpers.LLM_ERROR_TAG, joined)
        self.assertIn("deprecated", joined)

    def test_logs_marker_when_instruct_returns_empty_value(self):
        mock_session = MagicMock()
        mock_session.instruct.return_value = MagicMock(value="   ")

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            with self.assertLogs(level="ERROR") as logs_ctx:
                result = llm_helpers.summarize_text("Some article body text.")

        self.assertEqual(result, "")
        self.assertIn(llm_helpers.LLM_ERROR_TAG, "\n".join(logs_ctx.output))

    def test_logs_marker_when_openai_key_missing(self):
        with patch.object(llm_helpers, "load_openai_key", return_value=None):
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OPENAI_API_KEY", None)
                with self.assertLogs(level="ERROR") as logs_ctx:
                    result = llm_helpers.summarize_text("Some article body text.")

        self.assertEqual(result, "")
        self.assertIn(llm_helpers.LLM_ERROR_TAG, "\n".join(logs_ctx.output))

    def test_uses_openai_model_id_env_var_and_returns_summary(self):
        mock_session_instance = MagicMock()
        mock_session_instance.instruct.return_value = MagicMock(
            value="  Kubernetes 1.30 ships native sidecars. 🚀 #K8s #CloudNative  "
        )

        with patch.object(llm_helpers, "load_openai_key", return_value="sk-test"):
            with patch.dict(os.environ, {"OPENAI_MODEL_ID": "openai/gpt-4.1-nano"}):
                with patch.object(llm_helpers, "LiteLLMBackend") as mock_backend:
                    with patch.object(
                        llm_helpers, "MelleaSession", return_value=mock_session_instance
                    ):
                        result = llm_helpers.summarize_text("Some article body text.")

        mock_backend.assert_called_once_with(model_id="openai/gpt-4.1-nano")
        self.assertEqual(
            result, "Kubernetes 1.30 ships native sidecars. 🚀 #K8s #CloudNative"
        )

    def test_rejects_summary_without_hashtags_and_logs_error(self):
        mock_session = MagicMock()
        mock_session.instruct.return_value = MagicMock(
            value="BigQuery now supports native document chunking and layout parsing"
        )

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            with self.assertLogs(level="ERROR") as logs_ctx:
                result = llm_helpers.summarize_text("Long article body about BigQuery.")

        self.assertEqual(result, "")
        self.assertIn(llm_helpers.LLM_ERROR_TAG, "\n".join(logs_ctx.output))

    def test_allows_summary_with_hashtags_even_without_emojis(self):
        mock_session = MagicMock()
        mock_session.instruct.return_value = MagicMock(
            value="BigQuery now supports native document chunking. #BigQuery #GoogleCloud"
        )

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            result = llm_helpers.summarize_text("Long article body about BigQuery.")

        self.assertEqual(
            result,
            "BigQuery now supports native document chunking. #BigQuery #GoogleCloud",
        )
        # Emoji check is still passed to Mellea requirements for retries
        call_kwargs = mock_session.instruct.call_args.kwargs
        self.assertEqual(len(call_kwargs["requirements"]), 3)

    def test_rejects_truncated_summary_and_logs_error(self):
        mock_session = MagicMock()
        mock_session.instruct.return_value = MagicMock(value="BigQuery’s AI.AGG")

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            with self.assertLogs(level="ERROR") as logs_ctx:
                result = llm_helpers.summarize_text("Long article body about BigQuery AI.")

        self.assertEqual(result, "")
        self.assertIn(llm_helpers.LLM_ERROR_TAG, "\n".join(logs_ctx.output))

    def test_uses_expanded_default_token_budget_and_caps_article_text(self):
        mock_session = MagicMock()
        mock_session.instruct.return_value = MagicMock(
            value="BigQuery AI adds AI.AGG for unstructured table insights. 🚀 #BigQuery #AI"
        )
        long_text = "x" * (llm_helpers.MAX_ARTICLE_CHARS + 500)

        with patch.object(llm_helpers, "_get_mellea_session", return_value=mock_session):
            result = llm_helpers.summarize_text(long_text)

        self.assertIn("#BigQuery", result)
        call_kwargs = mock_session.instruct.call_args.kwargs
        self.assertEqual(call_kwargs["model_options"]["max_tokens"], llm_helpers.DEFAULT_MAX_TOKENS)
        self.assertGreaterEqual(call_kwargs["model_options"]["max_tokens"], 500)
        self.assertEqual(
            len(call_kwargs["user_variables"]["article_text"]),
            llm_helpers.MAX_ARTICLE_CHARS,
        )


class TestEmptySummaryFallback(unittest.TestCase):
    """Tests that RSSContentHelper falls back to title + hashtags on empty summary."""

    def _make_helper(self):
        with patch("helpers.ConfigLoader") as mock_loader_cls, patch(
            "helpers.DynamoDBOps"
        ) as mock_db_cls:
            mock_loader = mock_loader_cls.return_value
            mock_loader.load_feed_config.return_value = {
                "urls": ["https://example.com/feed"],
                "hashtags": "#Tech",
            }
            mock_loader.load_bluesky_secrets.return_value = {
                "handle": "test.bsky.social",
                "password": "app-password",
            }
            mock_loader.load_linkedin_secrets.return_value = {
                "access_token": "ln-token"
            }

            mock_db = mock_db_cls.return_value
            mock_db.get_random_unpublished_item.return_value = {
                "url": "https://example.com/post",
                "title": "New Cloud Release",
            }
            helper = helpers.RSSContentHelper("TestFeed")
            return helper

    def test_falls_back_to_title_and_hashtags_when_summary_empty(self):
        helper = self._make_helper()

        with patch("helpers.extract_article_text", return_value="Full article body"), \
             patch("helpers.summarize_text", return_value=""), \
             patch("helpers.generate_hashtags_fuzzy", return_value=["#Cloud"]), \
             patch("helpers.ln_headers", return_value={"Authorization": "Bearer ln-token"}), \
             patch("helpers.ln_user_info", return_value={"id": "user123"}), \
             patch("helpers.post_2_linkedin_new", return_value=True) as mock_ln_post, \
             patch("helpers.Bluesky") as mock_bsky_cls:
            with self.assertLogs(level="WARNING") as logs_ctx:
                helper.tweet_rsscontent()

        self.assertIn("falling back to title + hashtags", "\n".join(logs_ctx.output))
        # LinkedIn received the fallback title + hashtags, not an empty string
        ln_body = mock_ln_post.call_args[0][2]
        self.assertIn("New Cloud Release", ln_body)
        self.assertIn("#Cloud", ln_body)

        # Bluesky received the fallback title + hashtags + feed hashtag
        mock_bsky_cls.return_value.update_status.assert_called_once()
        bsky_arg = mock_bsky_cls.return_value.update_status.call_args[0][0]
        if hasattr(bsky_arg, "build_text"):
            bsky_text = bsky_arg.build_text()
        else:
            bsky_text = str(bsky_arg)
        self.assertIn("New Cloud Release", bsky_text)
        self.assertIn("#Tech", bsky_text)

    def test_posts_summary_when_summarization_succeeds(self):
        helper = self._make_helper()

        with patch("helpers.extract_article_text", return_value="Full article body"), \
             patch("helpers.summarize_text", return_value="Concise AI summary #AI"), \
             patch("helpers.generate_hashtags_fuzzy", return_value=["#Cloud"]), \
             patch("helpers.ln_headers", return_value={"Authorization": "Bearer ln-token"}), \
             patch("helpers.ln_user_info", return_value={"id": "user123"}), \
             patch("helpers.post_2_linkedin_new", return_value=True) as mock_ln_post, \
             patch("helpers.Bluesky") as mock_bsky_cls:
            helper.tweet_rsscontent()

        ln_body = mock_ln_post.call_args[0][2]
        self.assertEqual(ln_body, "Concise AI summary #AI")
        mock_bsky_cls.return_value.update_status.assert_called_once()


if __name__ == "__main__":
    unittest.main()
