import logging
import os
import re
import requests
import feedparser
from bs4 import BeautifulSoup
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime

import config
from dynamo_ops import DynamoDBOps
from config_loader import ConfigLoader
from generate_hashtags_fuzzy import generate_hashtags_fuzzy
from llm_helpers import extract_article_text, summarize_text
from ln_oauth import ln_headers
from ln_post import ln_user_info, post_2_linkedin_new
from bluesky import Bluesky
from text_utils import strip_wrapping_quotes

# Matches "#word" style hashtags so they can be rendered as clickable
# AT Protocol tag facets instead of plain text.
HASHTAG_RE = re.compile(r'(#\w+)')
MAX_FEED_CONTENT_CHARS = 2500
MIN_FEED_CONTENT_CHARS = 50


def _html_to_plain_text(raw_html):
    """Strip HTML tags and normalize whitespace."""
    if not raw_html or not isinstance(raw_html, str):
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for element in soup(["script", "style", "noscript"]):
        element.decompose()
    return " ".join(soup.get_text(separator=" ", strip=True).split())


def _extract_entry_feed_content(entry, max_chars=MAX_FEED_CONTENT_CHARS):
    """Extract capped plain text from feedparser entry content or summary."""
    candidates = []
    content_list = _get_entry_field(entry, 'content')
    if isinstance(content_list, list):
        for part in content_list:
            val = part.get('value') if isinstance(part, dict) else getattr(part, 'value', None)
            text = _html_to_plain_text(val)
            if text:
                candidates.append(text)

    for field in ('summary', 'description'):
        text = _html_to_plain_text(_get_entry_field(entry, field))
        if text:
            candidates.append(text)

    if not candidates:
        return ""

    best = max(candidates, key=len)
    if len(best) < MIN_FEED_CONTENT_CHARS:
        return ""
    return best[:max_chars]


def append_text_with_hashtags(tb, text):
    """Append text to an atproto TextBuilder, turning #hashtags into clickable
    tag facets. Plain tb.text() renders hashtags as non-interactive text."""
    for segment in HASHTAG_RE.split(text):
        if not segment:
            continue
        # Treat as a tag only if it has at least one letter (avoids #123 etc.)
        if segment.startswith('#') and any(c.isalpha() for c in segment[1:]):
            tb.tag(segment, segment[1:])
        else:
            tb.text(segment)


def _get_entry_field(entry, field):
    """Read a field from either a dict or an attribute-based feed entry."""
    if isinstance(entry, dict):
        return entry.get(field)
    return getattr(entry, field, None)


def _parse_entry_date(entry):
    """Extract a naive UTC datetime from a feedparser entry, or None if unavailable."""
    for field in ('published_parsed', 'updated_parsed', 'created_parsed'):
        parsed = _get_entry_field(entry, field)
        if parsed:
            return datetime(*parsed[:6])

    for field in ('published', 'updated', 'created'):
        raw = _get_entry_field(entry, field)
        if not raw or not isinstance(raw, str):
            continue
        raw_str = raw.strip()
        try:
            dt = datetime.fromisoformat(raw_str.replace('Z', '+00:00'))
        except ValueError:
            try:
                dt = parsedate_to_datetime(raw_str)
            except (TypeError, ValueError):
                dt = None
        if dt is not None:
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            return dt

    return None


def _parse_min_date(min_date_val):
    """Parse min_date (YYYY-MM-DD string or date) into a datetime.date, or None."""
    if not min_date_val:
        return None
    if isinstance(min_date_val, datetime):
        return min_date_val.date()
    if isinstance(min_date_val, date):
        return min_date_val
    try:
        return date.fromisoformat(str(min_date_val).strip()[:10])
    except ValueError:
        logging.warning("Invalid min_date %r; ignoring date filter.", min_date_val)
        return None


class Helper:
    def __init__(self, feed_id):
        self.feed_id = feed_id
        self.config_loader = ConfigLoader()
        self.db_ops = DynamoDBOps()
        
        # Load config from DynamoDB
        self.feed_config = self.config_loader.load_feed_config(feed_id)
        if not self.feed_config:
            print(f"Warning: No configuration found for feed_id: {feed_id}")
            self.feed_config = {'urls': [], 'hashtags': ''}

class FeedSetHelper(Helper):
    def get_pages_from_feeds(self):
        urls = self.feed_config.get('urls', [])
        min_date = _parse_min_date(self.feed_config.get('min_date'))
        
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/114.0.0.0 Safari/537.36"
            )
        }
        
        new_items = []

        for url in urls:
            print(f"  Fetching URL: {url}")
            try:
                response = requests.get(url, headers=headers, timeout=10)
                if response.status_code == 200:
                    parsed_feed = feedparser.parse(response.content)
                    print(f"    - Parsed {len(parsed_feed.entries)} entries")
                    
                    for entry in parsed_feed.entries:
                        item_url = entry.link
                        
                        # Check if exists in DynamoDB
                        if self.db_ops.check_rss_item_exists(item_url):
                            # print(f"      - Skipped (Exists): {item_url}")
                            continue
                            
                        item_title = entry.title
                        if "squid" in item_title.lower():
                            print(f"      - Skipped (Filter 'squid'): {item_title}")
                            continue

                        try:
                            # Parse date (checking published, updated, created before falling back to now)
                            item_date = _parse_entry_date(entry)
                            if item_date is None:
                                logging.warning(
                                    "No date found for entry %r; defaulting to current time.",
                                    item_url,
                                )
                                item_date = datetime.now()
                            elif min_date and item_date.date() < min_date:
                                print(f"      - Skipped (Before min_date {min_date}): {item_title}")
                                continue

                            item = {
                                'url': item_url,
                                'title': item_title,
                                'dateAdded': item_date.isoformat(), # DynamoDB needs string
                                'status': 'unpublished',
                                'feed_id': self.feed_id # Track source feed
                            }
                            feed_content = _extract_entry_feed_content(entry)
                            if feed_content:
                                item['feed_content'] = feed_content
                            new_items.append(item)
                            print(f"      + New Item: {item_title}")
                            
                        except AttributeError as e:
                            print(f"      ! Error parsing entry: {e}")
                            continue
                else:
                    print(f"    ! Failed to fetch {url}. Status: {response.status_code}")
            except Exception as e:
                print(f"    ! Error fetching URL {url}: {e}")
                continue

        if new_items:
            print(f"  Saving {len(new_items)} new items for {self.feed_id}...")
            self.db_ops.batch_write_rss_items(new_items)
            print(f"  Saved {len(new_items)} items.")
        else:
            print(f"  No new items found for {self.feed_id} (or all were filtered/existed).")


class RSSContentHelper(Helper):
    def tweet_rsscontent(self):
        # 1. Get a random unpublished item
        min_date = self.feed_config.get('min_date')
        rsscontent = self.db_ops.get_random_unpublished_item(min_date)
        if not rsscontent:
            print("No unpublished items found.")
            return

        print(f"Processing: {rsscontent['title']}")

        # 2. Get Bluesky secrets
        bluesky_secrets = self.config_loader.load_bluesky_secrets(self.feed_id)
        if not bluesky_secrets:
            print("No Bluesky credentials found. Cannot post to Bluesky.")
            return

        handle = bluesky_secrets.get('handle')
        password = bluesky_secrets.get('password')
        if not handle or not password:
            print("Invalid Bluesky credentials. Must contain handle and password.")
            return

        bluesky = Bluesky(handle, password)

        tweet_url = rsscontent['url']
        tweet_hashtag = self.feed_config.get('hashtags', '')
        
        # Generate hashtags
        the_hashtags = generate_hashtags_fuzzy(rsscontent['title'])
        content = strip_wrapping_quotes(rsscontent['title'])
        content += "\n" + " ".join(list(the_hashtags))

        # OpenAI Summary
        article_text = extract_article_text(rsscontent['url'])
        feed_content = rsscontent.get('feed_content', '')
        source_text = article_text
        if not source_text and feed_content:
            logging.info(
                "Using RSS feed_content fallback (%d chars) for %s",
                len(feed_content),
                rsscontent['url'],
            )
            source_text = f"Title: {rsscontent['title']}\n\n{feed_content}"

        tweet_text = None
        
        from atproto import client_utils

        summary = ""
        if source_text:
            summary = strip_wrapping_quotes(summarize_text(source_text))

        if summary:
            self._post_to_linkedin(rsscontent['title'], rsscontent['url'], summary)

            max_body_length = self._calculate_max_post_body_length(include_hashtags=False)
            if len(summary) > max_body_length:
                tweet_body = summary[:max_body_length].rsplit(" ", 1)[0]
            else:
                tweet_body = summary

            tb = client_utils.TextBuilder()
            append_text_with_hashtags(tb, tweet_body)
            tweet_text = tb
        else:
            if source_text:
                logging.warning(
                    "LLM summary was empty for %s; falling back to title + hashtags.",
                    rsscontent['url'],
                )

            self._post_to_linkedin(
                rsscontent['title'], rsscontent['url'], content, is_fallback=True
            )

            body_length = self._calculate_max_post_body_length(include_hashtags=True)
            tweet_body = content[:body_length]

            tb = client_utils.TextBuilder()
            append_text_with_hashtags(tb, tweet_body)
            if tweet_hashtag:
                tb.text(" ")
                tb.tag(tweet_hashtag, tweet_hashtag.lstrip('#'))
            tweet_text = tb

        # Post to Bluesky
        try:
            bluesky.update_status(tweet_text, link_url=tweet_url)
            print("Posted to Bluesky.")
            
            # Mark as published
            self.db_ops.mark_as_published(rsscontent['url'])
            
        except Exception as e:
            print(f"Error posting to Bluesky: {e}")

    def _post_to_linkedin(self, title, url, text, is_fallback=False):
        """Post the given article and body text to LinkedIn if credentials exist."""
        ln_secrets = self.config_loader.load_linkedin_secrets()
        if not ln_secrets:
            return

        suffix = " (Fallback)" if is_fallback else ""
        try:
            access_token = ln_secrets.get('access_token')
            if not access_token:
                print("LinkedIn access_token not found in secrets.")
                return

            linkedin_headers = ln_headers(access_token)
            user_info = ln_user_info(linkedin_headers)
            urn = user_info['id']
            author = f"urn:li:person:{urn}"
            api_url = "https://api.linkedin.com/rest/posts"

            posted = post_2_linkedin_new(
                title,
                url,
                text,
                author,
                api_url,
                linkedin_headers,
            )
            if posted:
                print(f"Posted to LinkedIn{suffix}.")
            else:
                print(f"Failed to post to LinkedIn{suffix} (see status above).")
        except Exception as e:
            print(f"Error posting to LinkedIn: {e}")

    def _calculate_max_post_body_length(self, include_hashtags=True):
        """Calculate maximum length for post body on Bluesky.

        The article URL is attached as a preview card (external embed), which
        does not count toward the 300-character limit, so the URL length is no
        longer subtracted. Only the optional feed hashtag is reserved for."""
        available_length = config.POST_MAX_LENGTH
        if include_hashtags:
            ht = self.feed_config.get('hashtags', '')
            if ht:
                available_length -= (len(ht) + 1)  # +1 for space separator
        return available_length
