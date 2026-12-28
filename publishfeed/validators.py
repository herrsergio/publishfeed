"""Validation functions for LLM-generated content.

These are used with Mellea's simple_validate() to check generated text
without additional LLM calls. Each function returns (passed: bool, reason: str).
"""

import re
from typing import Tuple, List


FIRST_PERSON_PATTERNS = [
    r'\bI\b',
    r'\bwe\b',
    r'\bmy\b',
    r'\bour\b',
    r'\bmine\b',
    r'\bus\b',
    r'\bme\b',
    r'\bmyself\b',
    r'\bourselves\b',
    r'\bjoin us\b',
    r'\bwe created\b',
    r'\bwe are\b',
    r"\bwe're\b",
    r"\bwe've\b",
    r"\bwe'll\b",
    r'\bour team\b',
    r'\bour new\b',
    r'\blet us\b',
    r"\blet's\b",
    r'\bwe believe\b',
    r'\bwe think\b',
    r'\bwe built\b',
    r'\bwe launched\b',
    r'\bwe released\b',
    r'\bwe developed\b',
    r'\bwe introduced\b',
    r'\bwe announce\b',
]

_FIRST_PERSON_REGEX = re.compile(
    '|'.join(FIRST_PERSON_PATTERNS),
    re.IGNORECASE
)


def no_first_person_pronouns(text: str) -> Tuple[bool, str]:
    """Check that text contains no first-person pronouns or related phrases.

    Args:
        text: The generated text to validate

    Returns:
        A tuple of (passed: bool, reason: str).
        If passed is False, reason explains what was found (fed back to model on retry).
    """
    match = _FIRST_PERSON_REGEX.search(text)
    if match:
        found = match.group()
        return (
            False,
            f"Found first-person language: '{found}'. "
            "Rewrite using third-person perspective only."
        )
    return (True, "No first-person pronouns found.")


def get_all_first_person_matches(text: str) -> List[str]:
    """Return all first-person matches in the text (for debugging/logging)."""
    return _FIRST_PERSON_REGEX.findall(text)


_HASHTAG_WITH_LETTER_RE = re.compile(r'(?<!\w)#\w*[A-Za-z]\w*')
_EMOJI_RE = re.compile(r'[\U0001F300-\U0001FAFF\u2600-\u27BF]')


def has_emojis(text: str) -> Tuple[bool, str]:
    """Check that text includes at least one emoji."""
    if _EMOJI_RE.search(text or ""):
        return (True, "Summary contains emojis.")
    return (False, "Include 2-3 relevant emojis in the summary.")


def valid_summary_format(
    text: str,
    min_length: int = 40,
    max_length: int = 290,
    min_hashtags: int = 2,
) -> Tuple[bool, str]:
    """Check that summary is complete, within length bounds, and has hashtags.

    Prevents truncated fragments (e.g. from hitting token limits), missing
    hashtags, or oversized posts from being accepted.
    """
    stripped = (text or "").strip()
    if len(stripped) < min_length:
        return (
            False,
            f"Summary is too short ({len(stripped)} chars). Write a complete "
            f"insight with emojis and 2-4 hashtags (at least {min_length} chars).",
        )
    if len(stripped) > max_length:
        return (
            False,
            f"Summary is too long ({len(stripped)} chars). Keep it under "
            f"{max_length} characters including emojis and hashtags.",
        )
    hashtags = {tag.lower() for tag in _HASHTAG_WITH_LETTER_RE.findall(stripped)}
    if len(hashtags) < min_hashtags:
        return (
            False,
            f"Summary must include at least {min_hashtags} relevant hashtags "
            "(e.g. #Cloud #AI).",
        )
    if "\u2014" in stripped:
        return (
            False,
            "Do not use em dashes ('—'). Use commas or periods instead.",
        )
    return (True, "Summary format is valid.")
