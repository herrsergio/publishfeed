"""Unit tests for RSS date parsing and min_date filtering."""

import importlib
import os
import sys
import time
import types
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _install_missing_stubs():
    """Install lightweight module stubs for optional third-party deps if absent."""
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
    ensure_pkg("atproto", {"Client": MagicMock(), "models": MagicMock()})


_install_missing_stubs()

import dynamo_ops  # noqa: E402
import helpers  # noqa: E402
from management import sync_feeds  # noqa: E402


class TestParseEntryDate(unittest.TestCase):
    """Tests for _parse_entry_date fallback order."""

    def test_prefers_published_parsed(self):
        entry = types.SimpleNamespace(
            published_parsed=time.struct_time((2026, 12, 10, 8, 30, 0, 0, 0, 0)),
            updated_parsed=time.struct_time((2026, 12, 20, 9, 0, 0, 0, 0, 0)),
        )
        self.assertEqual(helpers._parse_entry_date(entry), datetime(2026, 12, 10, 8, 30, 0))

    def test_falls_back_to_updated_parsed_when_published_missing(self):
        entry = types.SimpleNamespace(
            updated_parsed=time.struct_time((2025, 6, 1, 12, 0, 0, 0, 0, 0))
        )
        self.assertEqual(helpers._parse_entry_date(entry), datetime(2025, 6, 1, 12, 0, 0))

    def test_falls_back_to_iso_or_rfc2822_string(self):
        iso_entry = types.SimpleNamespace(published="2026-11-15T10:00:00Z")
        self.assertEqual(helpers._parse_entry_date(iso_entry), datetime(2026, 11, 15, 10, 0, 0))

        rfc_entry = types.SimpleNamespace(updated="Mon, 15 Jan 2024 10:00:00 GMT")
        self.assertEqual(helpers._parse_entry_date(rfc_entry), datetime(2024, 1, 15, 10, 0, 0))

    def test_returns_none_when_no_date_available(self):
        entry = types.SimpleNamespace(title="Undated article")
        self.assertIsNone(helpers._parse_entry_date(entry))


class TestFeedSetHelperMinDate(unittest.TestCase):
    """Tests that FeedSetHelper filters entries older than min_date on fetch."""

    def test_skips_entries_before_min_date_including_updated_only_feeds(self):
        with patch("helpers.ConfigLoader") as mock_loader_cls, patch(
            "helpers.DynamoDBOps"
        ) as mock_db_cls:
            mock_loader_cls.return_value.load_feed_config.return_value = {
                "urls": ["https://example.com/atom.xml"],
                "hashtags": "",
                "min_date": "2026-12-01",
            }
            mock_db = mock_db_cls.return_value
            mock_db.check_rss_item_exists.return_value = False

            helper = helpers.FeedSetHelper("Tech")

        old_atom_entry = types.SimpleNamespace(
            link="https://example.com/old",
            title="Old Atom Post",
            updated_parsed=time.struct_time((2026, 11, 20, 10, 0, 0, 0, 0, 0)),
        )
        new_entry = types.SimpleNamespace(
            link="https://example.com/new",
            title="New Post",
            published_parsed=time.struct_time((2026, 12, 5, 14, 0, 0, 0, 0, 0)),
        )

        mock_resp = MagicMock(status_code=200, content=b"<feed/>")
        mock_parsed = types.SimpleNamespace(entries=[old_atom_entry, new_entry])

        with patch("helpers.requests.get", return_value=mock_resp), patch(
            "helpers.feedparser.parse", return_value=mock_parsed
        ):
            helper.get_pages_from_feeds()

        mock_db.batch_write_rss_items.assert_called_once()
        saved_items = mock_db.batch_write_rss_items.call_args[0][0]
        self.assertEqual(len(saved_items), 1)
        self.assertEqual(saved_items[0]["url"], "https://example.com/new")
        self.assertEqual(saved_items[0]["dateAdded"], "2026-12-05T14:00:00")


class TestDynamoOpsMinDate(unittest.TestCase):
    """Tests for Python-side date validation and pagination in DynamoDBOps."""

    def test_filters_out_non_iso_and_older_items_and_paginates(self):
        with patch("dynamo_ops.boto3.resource") as mock_res:
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            ops = dynamo_ops.DynamoDBOps()

        page1 = {
            "Items": [
                {"url": "https://old-rfc", "dateAdded": "Mon, 15 Jan 2024 10:00:00 GMT"},
                {"url": "https://old-iso", "dateAdded": "2026-11-30T23:59:59"},
                {"url": "https://bad-date", "dateAdded": "not-a-date"},
            ],
            "LastEvaluatedKey": {"url": "https://bad-date"},
        }
        page2 = {
            "Items": [
                {"url": "https://valid", "dateAdded": "2026-12-01T08:00:00"},
            ]
        }
        mock_table.query.side_effect = [page1, page2]

        with patch("dynamo_ops.Key") as mock_key:
            result = ops.get_random_unpublished_item("2026-12-01")

        self.assertEqual(result["url"], "https://valid")
        mock_key.return_value.gte.assert_called_once_with("2026-12-01")
        self.assertEqual(mock_table.query.call_count, 2)

    def test_returns_none_when_only_older_or_malformed_items_exist(self):
        with patch("dynamo_ops.boto3.resource") as mock_res:
            mock_table = MagicMock()
            mock_res.return_value.Table.return_value = mock_table
            ops = dynamo_ops.DynamoDBOps()

        mock_table.query.return_value = {
            "Items": [
                {"url": "https://old-rfc", "dateAdded": "Tue, 05 Nov 2024 10:00:00 GMT"},
            ]
        }

        with patch("dynamo_ops.Key"):
            self.assertIsNone(ops.get_random_unpublished_item("2026-12-01"))


class TestSyncFeedsMinDate(unittest.TestCase):
    """Tests that sync_feeds coerces YAML date objects to YYYY-MM-DD strings."""

    def test_sync_feeds_coerces_unquoted_yaml_date(self):
        yaml_payload = {
            "TechnologyFeeds": {
                "urls": ["https://example.com/feed"],
                "hashtags": "#Tech",
                "min_date": date(2026, 12, 1),
            }
        }
        mock_table = MagicMock()
        mock_ddb = MagicMock()
        mock_ddb.Table.return_value = mock_table
        mock_ssm = MagicMock()

        with patch("management.sync_feeds.os.path.exists", side_effect=lambda p: p.endswith("feeds.yml")), \
             patch("management.sync_feeds.yaml.safe_load", return_value=yaml_payload), \
             patch("builtins.open", unittest.mock.mock_open(read_data="")), \
             patch("management.sync_feeds.boto3.resource", return_value=mock_ddb), \
             patch("management.sync_feeds.boto3.client", return_value=mock_ssm):
            sync_feeds.sync_feeds("us-east-1", "FeedConfigurations")

        mock_table.put_item.assert_called_once()
        written_item = mock_table.put_item.call_args.kwargs["Item"]
        self.assertEqual(written_item["min_date"], "2026-12-01")


if __name__ == "__main__":
    unittest.main()
