"""Property-based tests (hypothesis) for the pure text-classification helpers
in app.cache: normalize_query, get_prompt_category, get_adaptive_threshold,
and get_ttl. The existing example-based tests in test_cache.py pin down
specific inputs/outputs; these instead assert invariants that should hold
for *any* input, which is better suited to catching regressions in string
handling (ordering, precedence, idempotence) than hand-picked examples.
"""

import re
import string

from hypothesis import given, settings
from hypothesis import strategies as st

from app.cache import (
    _CATEGORY_THRESHOLDS,
    CACHE_TTL_LONG,
    CACHE_TTL_SHORT,
    get_adaptive_threshold,
    get_prompt_category,
    get_ttl,
    normalize_query,
)

# Printable ASCII (space through ~) covers casing/punctuation/digit edge
# cases without unicode casefold quirks (e.g. "ß".upper() == "SS") that
# would make case-insensitivity properties non-trivial to state correctly.
ascii_text = st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=126), max_size=200)

FACTUAL_PATTERNS = ["capital", "who invented", "when was", "how many", "what year", "speed of"]


@given(ascii_text)
@settings(max_examples=200)
def test_normalize_query_is_idempotent(text):
    once = normalize_query(text)
    assert normalize_query(once) == once


@given(ascii_text)
@settings(max_examples=200)
def test_normalize_query_output_has_no_uppercase_ascii(text):
    result = normalize_query(text)
    assert not any(c in string.ascii_uppercase for c in result)


@given(ascii_text)
@settings(max_examples=200)
def test_normalize_query_has_no_leading_trailing_or_double_whitespace(text):
    result = normalize_query(text)
    assert result == result.strip()
    assert "  " not in result


@given(ascii_text)
@settings(max_examples=200)
def test_normalize_query_only_contains_word_chars_separated_by_single_spaces(text):
    result = normalize_query(text)
    assert re.fullmatch(r"\w*( \w+)*", result)


@given(ascii_text)
@settings(max_examples=200)
def test_get_adaptive_threshold_always_returns_a_known_category_value(text):
    assert get_adaptive_threshold(text) in _CATEGORY_THRESHOLDS.values()


@given(ascii_text)
@settings(max_examples=200)
def test_get_adaptive_threshold_is_deterministic(text):
    assert get_adaptive_threshold(text) == get_adaptive_threshold(text)


@given(ascii_text, st.sampled_from(FACTUAL_PATTERNS), ascii_text)
@settings(max_examples=200)
def test_factual_pattern_wins_regardless_of_surrounding_text(prefix, pattern, suffix):
    # get_prompt_category checks factual patterns first and returns
    # immediately on a match, so this should hold no matter what noise
    # (including other patterns' keywords) surrounds the match.
    prompt = f"{prefix}{pattern}{suffix}"
    assert get_prompt_category(prompt) == "factual"
    assert get_adaptive_threshold(prompt) == _CATEGORY_THRESHOLDS["factual"]


@given(ascii_text, st.sampled_from(FACTUAL_PATTERNS), ascii_text)
@settings(max_examples=200)
def test_factual_pattern_detection_is_case_insensitive(prefix, pattern, suffix):
    prompt = f"{prefix}{pattern.upper()}{suffix}"
    assert get_prompt_category(prompt) == "factual"


@given(ascii_text)
@settings(max_examples=200)
def test_get_ttl_always_returns_short_or_long(text):
    assert get_ttl(text) in (CACHE_TTL_SHORT, CACHE_TTL_LONG)
