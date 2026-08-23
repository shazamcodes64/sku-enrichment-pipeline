"""
Tests for the hardened LLM extraction path in enrich.py and the
content-quality stub gate in retrieve.py.

All network access is mocked — no test ever reaches OpenRouter.
The autouse `_force_offline_enrich` fixture in conftest.py neutralizes API
config; tests here opt back in with `llm_on` and patch urllib directly.
"""
import json
import socket
import urllib.error
import urllib.request
from email.message import Message

import pytest

import enrich
from retrieve import validate_source_identity, has_usable_spec_content


# ---------------------------------------------------------------------------
# Mock plumbing
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def api_body(content: str, finish_reason: str = "stop") -> dict:
    return {"choices": [{"message": {"content": content}, "finish_reason": finish_reason}]}


@pytest.fixture
def llm_on(monkeypatch):
    """Re-enable the LLM path (conftest forces it off) with a fake endpoint."""
    monkeypatch.setattr(enrich, "_API_KEY", "test-key")
    monkeypatch.setattr(enrich, "_API_URL", "https://llm.test/v1/chat/completions")
    monkeypatch.setattr(enrich, "_MODEL", "test-model")
    return monkeypatch


@pytest.fixture
def no_sleep(monkeypatch):
    """Retry backoffs would otherwise slow tests; record instead of sleeping."""
    sleeps: list[float] = []
    monkeypatch.setattr(enrich.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


MILWAUKEE_SRC = (
    '5" x .045" x 7/8" Metal Cut Off Wheel\n'
    "Options :\n"
    'Diameter : 5"\n'
    "Type : 1\n"
    "Arbor Size : 7/8 in\n"
    "Thickness : .045 in\n"
    "Pack Quantity : 25"
)


# ---------------------------------------------------------------------------
# enrich._llm_extract_from_source — success paths
# ---------------------------------------------------------------------------

def test_valid_json_response_parsed(llm_on, monkeypatch):
    content = json.dumps({
        "Diameter": {"value": '5"', "evidence": 'Diameter : 5"'},
        "Thickness": {"value": ".045 in", "evidence": "Thickness : .045 in"},
    })
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(json.loads(req.data.decode()))
        return FakeResponse(api_body(content))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    attrs = enrich._llm_extract_from_source(MILWAUKEE_SRC, "https://www.milwaukeetool.com/p/x")

    by_label = {a.label: a for a in attrs}
    assert by_label["Diameter"].value == '5"'
    assert by_label["Diameter"].status == "VERIFIED"
    assert len(calls) == 1
    assert calls[0]["max_tokens"] == enrich.LLM_MAX_TOKENS


def test_meta_labels_filtered(llm_on, monkeypatch):
    content = json.dumps({
        "Title": {"value": "Cut Off Wheel", "evidence": "Metal Cut Off Wheel"},
        "Product code": {"value": "49-94-0013", "evidence": "Pack Quantity : 25"},
        "Specifications listed on page": {"value": "- 2700K", "evidence": "Type : 1"},
        "Arbor Size": {"value": "7/8 in", "evidence": "Arbor Size : 7/8 in"},
    })
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResponse(api_body(content)))
    attrs = enrich._llm_extract_from_source(MILWAUKEE_SRC, "https://www.milwaukeetool.com/p/x")

    labels = {a.label for a in attrs}
    assert "Title" not in labels
    assert "Product code" not in labels
    assert "Specifications listed on page" not in labels
    assert "Arbor Size" in labels


def test_think_blocks_stripped(llm_on, monkeypatch):
    content = "<think>reasoning about specs</think>" + json.dumps({
        "Diameter": {"value": '5"', "evidence": 'Diameter : 5"'},
    })
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResponse(api_body(content)))
    attrs = enrich._llm_extract_from_source(MILWAUKEE_SRC, "https://www.milwaukeetool.com/p/x")

    by_label = {a.label: a for a in attrs}
    assert "Diameter" in by_label


def test_finish_reason_length_retries_with_doubled_tokens(llm_on, monkeypatch):
    full_json = json.dumps({"Diameter": {"value": '5"', "evidence": 'Diameter : 5"'}})
    seen_tokens = []

    def fake_urlopen(req, timeout=None):
        body = json.loads(req.data.decode())
        seen_tokens.append(body["max_tokens"])
        if len(seen_tokens) == 1:
            return FakeResponse(api_body('{"Diameter": {"valu', finish_reason="length"))
        return FakeResponse(api_body(full_json))

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    attrs = enrich._llm_extract_from_source(MILWAUKEE_SRC, "https://www.milwaukeetool.com/p/x")

    assert seen_tokens == [enrich.LLM_MAX_TOKENS, enrich.LLM_MAX_TOKENS * 2]
    assert {a.label for a in attrs} >= {"Diameter"}


def test_truncated_trace_parsed_and_regex_fills_gaps(llm_on, monkeypatch):
    """
    Reasoning model cut off before emitting JSON: trace parser salvages the
    numbered-list pairs AND the deterministic floor adds Lumens from text the
    model never reached.
    """
    src = MILWAUKEE_SRC + "\nBrightness : 1100lm"
    content = (
        "I will extract the specifications.\n"
        '1. Diameter: 5" (from "Diameter : 5")\n'
        '2. Thickness: .045 in (from "Thickness : .045 in")\n'
    )
    monkeypatch.setattr(urllib.request, "urlopen",
                        lambda req, timeout=None: FakeResponse(api_body(content, finish_reason="length")))
    attrs = enrich._llm_extract_from_source(src, "https://www.milwaukeetool.com/p/x")

    by_label = {a.label: a for a in attrs}
    assert by_label["Diameter"].extraction_method == "llm_source"
    assert by_label["Lumens"].value == "1100"
    assert by_label["Lumens"].extraction_method == "deterministic_source"


def test_hybrid_merge_fills_canonical_gaps_after_clean_json(llm_on, monkeypatch):
    """LLM succeeds but ignores Lumens/Rated Life that regex finds reliably."""
    src = "Options :\nPack Quantity : 25\n1100lm\n11000h\ndimmable"
    content = json.dumps({
        "Title": {"value": "Bulb", "evidence": "Pack Quantity : 25"},
    })
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: FakeResponse(api_body(content)))
    attrs = enrich._llm_extract_from_source(src, "https://www.usa.lighting.philips.com/p/046677589233")

    by_label = {a.label: a for a in attrs}
    assert by_label["Lumens"].value == "1100"
    assert by_label["Rated Life"].value == "11000"
    assert by_label["Dimmable"].value == "Yes"


# ---------------------------------------------------------------------------
# Failure paths — bounded retries then regex fallback, never raises
# ---------------------------------------------------------------------------

def test_timeout_falls_back_to_regex(llm_on, no_sleep, monkeypatch):
    calls = []

    def flaky(req, timeout=None):
        calls.append(1)
        raise socket.timeout("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", flaky)
    attrs = enrich._llm_extract_from_source(
        "Brightness 1100lm rated 11000h dimmable lamp",
        "https://www.usa.lighting.philips.com/p/046677589233",
    )

    assert len(calls) == enrich.LLM_RETRIES + 1  # bounded, no infinite retry
    by_label = {a.label: a for a in attrs}
    assert by_label["Lumens"].value == "1100"
    assert all(a.extraction_method.startswith("deterministic") for a in attrs)


def test_retry_after_capped(llm_on, no_sleep, monkeypatch):
    headers = Message()
    headers["Retry-After"] = "99999"
    attempts = []

    def rate_limited_then_ok(req, timeout=None):
        if len(attempts) == 0:
            attempts.append(1)
            raise urllib.error.HTTPError("url", 429, "Too Many Requests", headers, None)
        return FakeResponse(api_body(json.dumps({})))

    monkeypatch.setattr(urllib.request, "urlopen", rate_limited_then_ok)
    enrich._llm_extract_from_source(MILWAUKEE_SRC, "https://www.milwaukeetool.com/p/x")

    assert len(attempts) == 1          # retried after 429
    assert no_sleep and max(no_sleep) <= enrich._MAX_RETRY_AFTER_SLEEP


def test_no_api_key_uses_regex_without_network(monkeypatch):
    def must_not_call(req, timeout=None):
        raise AssertionError("network call attempted without API key")

    monkeypatch.setattr(urllib.request, "urlopen", must_not_call)
    attrs = enrich._llm_extract_from_source(
        "1100lm 11000h dimmable",
        "https://www.usa.lighting.philips.com/p/046677589233",
    )
    assert {a.label for a in attrs} == {"Lumens", "Rated Life", "Dimmable"}


def test_search_engine_url_skips_llm(llm_on, monkeypatch):
    def must_not_call(req, timeout=None):
        raise AssertionError("LLM called for a search-engine source")

    monkeypatch.setattr(urllib.request, "urlopen", must_not_call)
    attrs = enrich._llm_extract_from_source("1100lm", "https://duckduckgo.com/cache/xyz")
    assert len(attrs) == 3  # full canonical triple, BLANKs included
    found = {a.label: a for a in attrs if a.state == "FOUND"}
    assert set(found) == {"Lumens"}
    assert found["Lumens"].value == "1100"


# ---------------------------------------------------------------------------
# retrieve.py — content-quality stub gate
# ---------------------------------------------------------------------------

STUB_TEXT = ("DBD090094101F | Cut-Off & Grinding Discs | Metal Cutting | "
             "Bonded Abrasive - Diablo Tools")


def test_title_only_stub_is_not_usable():
    assert has_usable_spec_content(STUB_TEXT) is False


def test_short_but_spec_dense_page_is_usable():
    terse_table = 'DBD090094101F Diameter : 5" Arbor : 7/8 in Thickness : .045 in'
    assert len(terse_table) < 200
    assert has_usable_spec_content(terse_table) is True


def test_long_prose_page_is_usable():
    assert has_usable_spec_content("word " * 60) is True


def test_empty_text_is_not_usable():
    assert has_usable_spec_content("") is False
    assert has_usable_spec_content(None) is False


def test_stub_page_demoted_to_possible():
    # MPN (0.60) + brand "diablo" (0.25) both appear in the title-only stub,
    # so raw score clears VERIFIED — but the gate must cap it at POSSIBLE.
    score, status, signals = validate_source_identity(
        "DBD090094101F", "Diablo", "Diablo cut off disc", STUB_TEXT,
        "https://www.diablotools.com/products/DBD090094101F",
    )
    assert score >= 0.85
    assert status == "POSSIBLE"
    assert signals.get("content_gate") == "thin_or_stub_page"


def test_real_spec_page_stays_verified():
    dense = ('DBD090094101F Diablo\nDiameter : 5" Arbor : 7/8 in '
             "Thickness : .045 in Pack Quantity : 25 RPM : 13000")
    score, status, _signals = validate_source_identity(
        "DBD090094101F", "Diablo", "Diablo 5 inch cut off disc 25 pack", dense,
        "https://www.diablotools.com/products/DBD090094101F",
    )
    assert status == "VERIFIED"
