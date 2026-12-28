import logging
import os
import random
import time
from urllib.parse import urlparse

import newspaper
import requests
from bs4 import BeautifulSoup
from newspaper import Config, settings

from mellea import MelleaSession
from mellea.backends.litellm import LiteLLMBackend
from mellea.stdlib.requirements import Requirement, simple_validate
from mellea.stdlib.sampling import RejectionSamplingStrategy
from validators import has_emojis, no_first_person_pronouns, valid_summary_format

_mellea_session = None
LLM_ERROR_TAG = "LLM_SUMMARIZATION_ERROR"
DEFAULT_OPENAI_MODEL_ID = "openai/gpt-5.4-nano"
DEFAULT_MAX_TOKENS = 500
MAX_ARTICLE_CHARS = 12000


def _is_access_denied(exc):
    """Return True when an exception indicates HTTP 401/403 access denial."""
    response = getattr(exc, "response", None)
    if response is not None and getattr(response, "status_code", None) in (401, 403):
        return True
    msg = str(exc)
    return "403 Client Error" in msg or "401 Client Error" in msg


def _clean_soup(soup):
    """Remove non-article HTML elements from a BeautifulSoup tree."""
    for element in soup(
        [
            "script",
            "style",
            "nav",
            "header",
            "footer",
            "aside",
            "iframe",
            "noscript",
        ]
    ):
        element.decompose()


def _get_model_id():
    """Return the configured LiteLLM model ID for summarization."""
    return os.environ.get("OPENAI_MODEL_ID", DEFAULT_OPENAI_MODEL_ID)


def load_openai_key():
    """Load OpenAI API key from file, environment variable, or SSM."""
    key_file_path = os.path.join(os.path.dirname(__file__), "openai_key.txt")

    if os.path.exists(key_file_path):
        with open(key_file_path, "r", encoding="utf-8") as f:
            file_key = f.read().strip()
            if file_key:
                return file_key

    # Fallback to environment variable
    env_key = os.environ.get("OPENAI_KEY") or os.environ.get("OPENAI_API_KEY")
    if env_key:
        return env_key

    # Last resort: Try SSM Parameter Store (for Lambda)
    try:
        import boto3
        ssm = boto3.client('ssm')
        parameter_name = "/rss-feed/global/openai_key"
        response = ssm.get_parameter(Name=parameter_name, WithDecryption=True)
        return response['Parameter']['Value']
    except Exception as e:
        logging.warning("Could not load OpenAI key from SSM: %s", str(e))
        return None



def _extract_with_advanced_requests(url):
    """Advanced fallback extraction with sophisticated bot evasion."""
    strategies = [
        # Strategy 1: Simulate coming from Google
        {
            "headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate, br",
                "Referer": "https://www.google.com/",
                "Sec-Ch-Ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
                "Sec-Ch-Ua-Mobile": "?0",
                "Sec-Ch-Ua-Platform": '"Windows"',
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
                "Sec-Fetch-User": "?1",
                "Upgrade-Insecure-Requests": "1",
                "Cache-Control": "max-age=0",
            },
            "delay": random.uniform(2, 4),
        },
        # Strategy 2: Simulate coming from social media
        {
            "headers": {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "Referer": "https://twitter.com/",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
                "Upgrade-Insecure-Requests": "1",
            },
            "delay": random.uniform(1, 3),
        },
        # Strategy 3: Mobile browser simulation
        {
            "headers": {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Mobile/15E148 Safari/604.1",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "Referer": "https://www.google.com/",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
            },
            "delay": random.uniform(1.5, 3.5),
        },
        # Strategy 4: Firefox with different approach
        {
            "headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:121.0) Gecko/20100101 Firefox/121.0",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.5",
                "Accept-Encoding": "gzip, deflate, br",
                "Referer": "https://duckduckgo.com/",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "cross-site",
                "Upgrade-Insecure-Requests": "1",
            },
            "delay": random.uniform(2, 5),
        },
    ]

    for i, strategy in enumerate(strategies):
        try:
            logging.info("Trying advanced request strategy %d", i + 1)

            # Random delay to appear human
            time.sleep(strategy["delay"])

            session = requests.Session()

            # First, visit the homepage to get cookies
            parsed_url = urlparse(url)
            homepage = f"{parsed_url.scheme}://{parsed_url.netloc}"

            try:
                session.get(homepage, headers=strategy["headers"], timeout=10)
                time.sleep(random.uniform(0.5, 1.5))
            except:
                pass  # Continue even if homepage visit fails

            # Now get the actual page
            response = session.get(
                url, headers=strategy["headers"], timeout=20, allow_redirects=True
            )
            response.raise_for_status()

            soup = BeautifulSoup(response.content, "html.parser")
            _clean_soup(soup)

            # Try to find main content areas
            content_selectors = [
                "article",
                '[role="main"]',
                "main",
                ".content",
                ".post-content",
                ".entry-content",
                ".article-content",
                ".post-body",
                ".story-body",
                ".post",
                ".entry",
                ".article",
                ".blog-post",
                ".single-post",
            ]

            text = ""
            for selector in content_selectors:
                elements = soup.select(selector)
                if elements:
                    text = " ".join([elem.get_text(strip=True) for elem in elements])
                    if len(text) > 200:
                        break

            # Fallback to body if no specific content found
            if not text or len(text) < 200:
                body = soup.find("body")
                if body:
                    text = body.get_text(strip=True)

            # Clean up the text
            lines = [line.strip() for line in text.split("\n") if line.strip()]
            text = " ".join(lines)

            if len(text) > 100:
                logging.info("Successfully extracted with advanced strategy %d", i + 1)
                return text

        except Exception as e:
            logging.warning("Advanced strategy %d failed: %s", i + 1, str(e))
            if _is_access_denied(e):
                logging.info(
                    "Access denied for %s; skipping remaining request strategies.", url
                )
                break
            continue

    return ""


def _extract_with_requests(url):
    """Fallback extraction using requests and BeautifulSoup."""
    return _extract_with_advanced_requests(url)


def extract_article_text(url):
    """Extract article text from URL with multiple fallback strategies."""
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.1 Safari/605.1.15",
    ]

    # First try newspaper with different user agents
    saw_access_denied = False
    for i, user_agent in enumerate(user_agents):
        try:
            config = Config()
            config.browser_user_agent = user_agent
            config.request_timeout = 10
            config.number_threads = 1

            article = newspaper.Article(url, config=config)
            article.download()
            article.parse()

            if article.text and len(article.text.strip()) > 100:
                logging.info(
                    "Successfully extracted article with newspaper (user agent %d)",
                    i + 1,
                )
                return article.text

            logging.warning("Article text too short or empty with user agent %d", i + 1)

        except Exception as e:
            logging.warning(
                "Failed to extract article with user agent %d: %s", i + 1, str(e)
            )
            if _is_access_denied(e):
                saw_access_denied = True
                logging.info(
                    "Access denied in newspaper for %s; skipping remaining user agents.",
                    url,
                )
                break
            continue

    # Fallback to advanced requests + BeautifulSoup
    logging.info("Trying advanced requests fallback for URL: %s", url)
    text = _extract_with_requests(url)
    if text:
        logging.info("Successfully extracted article with advanced requests fallback")
        return text

    if not saw_access_denied:
        # Final fallback: Try with minimal curl-like request
        logging.info("Trying minimal curl-like request for URL: %s", url)
        try:
            response = requests.get(
                url, headers={"User-Agent": "curl/7.68.0"}, timeout=10, allow_redirects=True
            )
            if response.status_code == 200:
                soup = BeautifulSoup(response.content, "html.parser")
                _clean_soup(soup)
                text = soup.get_text(separator=" ", strip=True)
                if len(text) > 100:
                    logging.info("Successfully extracted with curl-like request")
                    return text
        except Exception as e:
            logging.warning("Curl-like request failed: %s", str(e))

    logging.warning("All extraction attempts failed for URL: %s", url)
    return ""


def extract_article_summary(url):
    """Extract article summary from URL with multiple fallback strategies."""
    user_agents = [
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) Gecko/20100101 Firefox/121.0",
    ]

    # First try newspaper with different user agents
    for i, user_agent in enumerate(user_agents):
        try:
            settings.MAX_SUMMARY_SENT = 3
            config = Config()
            config.browser_user_agent = user_agent
            config.request_timeout = 10
            config.number_threads = 1

            article = newspaper.Article(url, config=config)
            article.download()
            article.parse()
            article.nlp()

            if article.summary and len(article.summary.strip()) > 50:
                logging.info(
                    "Successfully extracted summary with newspaper (user agent %d)",
                    i + 1,
                )
                return article.summary

            logging.warning("Summary too short or empty with user agent %d", i + 1)

        except Exception as e:
            logging.warning(
                "Failed to extract summary with user agent %d: %s", i + 1, str(e)
            )
            continue

    # Fallback: extract full text and create summary from first few sentences
    logging.info("Trying advanced text extraction fallback for summary")
    text = _extract_with_requests(url)
    if text:
        # Create a simple summary from first 3 sentences
        sentences = text.split(". ")[:3]
        summary = ". ".join(sentences)
        if len(summary) > 50:
            logging.info("Successfully created summary from extracted text")
            return summary

    # Final fallback for summary
    logging.info("Trying minimal request for summary")
    try:
        response = requests.get(
            url, headers={"User-Agent": "curl/7.68.0"}, timeout=10, allow_redirects=True
        )
        if response.status_code == 200:
            soup = BeautifulSoup(response.content, "html.parser")
            text = soup.get_text(strip=True)
            if len(text) > 100:
                sentences = text.split(". ")[:3]
                summary = ". ".join(sentences)
                if len(summary) > 50:
                    logging.info("Successfully created summary with minimal request")
                    return summary
    except Exception as e:
        logging.warning("Minimal request for summary failed: %s", str(e))

    logging.error("All summary extraction attempts failed for URL: %s", url)
    return ""


def _get_mellea_session():
    """Lazily initialize the Mellea session for LLM calls."""
    global _mellea_session
    if _mellea_session is None:
        api_key = load_openai_key()
        if api_key:
            os.environ.setdefault("OPENAI_API_KEY", api_key)
        elif not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError(
                "OpenAI API key not found in openai_key.txt, environment, or SSM."
            )

        backend = LiteLLMBackend(model_id=_get_model_id())
        _mellea_session = MelleaSession(backend)
    return _mellea_session


def summarize_text(text, max_tokens=DEFAULT_MAX_TOKENS, max_retries=3):
    """Summarize article text for social media with CTAs, emojis, and hashtags.

    Uses Mellea to validate third-person perspective, completeness, length,
    hashtags, and formatting, automatically retrying if validation fails.
    """
    if not text:
        return ""

    model_id = _get_model_id()
    article_text = text[:MAX_ARTICLE_CHARS]
    try:
        session = _get_mellea_session()
        logging.info(
            "Summarizing article text (%d chars, sent %d chars) with model=%s",
            len(text),
            len(article_text),
            model_id,
        )

        prompt = """Summarize this article as a third-party social media post (under 250 characters).

STYLE:
- Write as a tech journalist reporting news, not as the company announcing it.
- Lead with the key insight or fact.
- Casual but professional tone.
- Do not wrap the post in quotation marks.
- Do not use em dashes.

GOOD EXAMPLE:
Kubernetes 1.30 introduces native sidecar containers, simplifying service mesh deployments. 🚀☸️ #Kubernetes #DevOps #CloudNative

BAD PHRASES TO AVOID: "Join us", "We're excited", "Our team", "Check this out"

FORMAT: [Fact/insight] [2-3 emojis] [2-4 hashtags]

Article:
{{ article_text }}"""

        requirements = [
            Requirement(
                "No first-person pronouns (I, we, my, our, us, etc.) or phrases like 'Join us', 'We created'.",
                validation_fn=simple_validate(no_first_person_pronouns),
            ),
            Requirement(
                "Complete summary (40-290 chars), includes at least 2 hashtags, and contains no em dashes.",
                validation_fn=simple_validate(valid_summary_format),
            ),
            Requirement(
                "Includes 2-3 relevant emojis.",
                validation_fn=simple_validate(has_emojis),
            ),
        ]

        result = session.instruct(
            prompt,
            requirements=requirements,
            user_variables={"article_text": article_text},
            strategy=RejectionSamplingStrategy(loop_budget=max_retries),
            model_options={"max_tokens": max_tokens, "temperature": 0.8},
        )

        summary = str(result.value).strip() if result and result.value else ""
        if not summary:
            logging.error(
                "%s model=%s: LLM returned an empty summary after %d retries",
                LLM_ERROR_TAG,
                model_id,
                max_retries,
            )
            return ""

        # Final guard in case Mellea exhausted retries and returned the last attempt
        for check_fn in (no_first_person_pronouns, valid_summary_format):
            passed, reason = check_fn(summary)
            if not passed:
                logging.error(
                    "%s model=%s: LLM summary failed validation (%s): %r",
                    LLM_ERROR_TAG,
                    model_id,
                    reason,
                    summary,
                )
                return ""

        logging.info("Generated summary (%d chars)", len(summary))
        return summary

    except Exception as e:
        logging.error(
            "%s model=%s: LLM summarization failed: %s",
            LLM_ERROR_TAG,
            model_id,
            str(e),
            exc_info=True,
        )
        return ""
