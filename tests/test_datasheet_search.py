from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from diodebug.config import Settings
from diodebug.datasheets import MAX_BRAVE_QUERIES, Datasheets
from diodebug.gemini_provider import Gemini
from diodebug.provider import ProviderError


@pytest.mark.parametrize("with_key", [True, False])
def test_gemini_discovers_through_brave_only_when_configured(
    tmp_path, monkeypatch, with_key
):
    key = "test-brave"
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", f" {key} " if with_key else "")
    provider = Mock(settings=Settings.load())
    docs = Datasheets(None, provider)
    part = {"ref": "U1", "part_number": "BME280", "manufacturer": "Bosch Sensortec"}
    hint = "https://example.com/old.pdf"
    pdf = "https://example.com/bme280.pdf"
    review = {
        "id": "test",
        "settings": {"backend": "gemini"},
        "graph": {"components": {"U1": {"datasheet_url": hint}}},
        "prompt": "private board description",
    }
    get = Mock(
        return_value=httpx.Response(
            200,
            json={
                "web": {
                    "results": [{"url": pdf}, {"url": "http://example.com/plain.pdf"}]
                }
            },
            request=httpx.Request(
                "GET", "https://api.search.brave.com/res/v1/web/search"
            ),
        )
    )
    monkeypatch.setattr("diodebug.datasheets.httpx.get", get)
    monkeypatch.setattr(docs, "cached", lambda *_: None)
    docs.pending_document = None

    def download(url):
        if url == hint:
            raise OSError("the embedded link is broken")
        assert url == pdf
        return b"pdf fixture", pdf

    monkeypatch.setattr(docs, "download", download)
    match = {"id": "verified-pdf", "identity_confirmed": True}
    monkeypatch.setattr(docs, "ingest", Mock(return_value=match))

    result = docs.acquire(review, part)
    provider.call.assert_not_called()
    if with_key:
        assert result == match
        get.assert_called_once_with(
            "https://api.search.brave.com/res/v1/web/search",
            headers={"X-Subscription-Token": key},
            params={
                "q": '"BME280" Bosch Sensortec datasheet filetype:pdf',
                "count": 5,
                "result_filter": "web",
            },
            timeout=8,
            follow_redirects=False,
        )
        docs.ingest.assert_called_once_with(
            b"pdf fixture", "BME280", "Bosch Sensortec", pdf, pdf
        )
    else:
        get.assert_not_called()
        assert result["id"] is None
        assert "BRAVE_SEARCH_API_KEY" in result["note"]


def test_brave_failure_is_cached_and_counts_toward_limit(monkeypatch):
    docs = Datasheets(
        None, Mock(settings=SimpleNamespace(brave_search_key="test-brave"))
    )
    get = Mock(side_effect=httpx.ConnectError("network unavailable"))
    monkeypatch.setattr("diodebug.datasheets.httpx.get", get)
    review = {"id": "test"}
    for index in range(MAX_BRAVE_QUERIES):
        part = {"part_number": f"PART{index}", "manufacturer": ""}
        assert docs.discover_brave(review, part) == (
            [],
            "Brave Search is temporarily unavailable.",
        )
        assert docs.discover_brave(review, part) == (
            [],
            "Brave Search is temporarily unavailable.",
        )
    assert docs.discover_brave(
        review, {"part_number": "PART-X", "manufacturer": ""}
    ) == ([], "Brave Search query limit reached.")
    assert get.call_count == MAX_BRAVE_QUERIES


def test_google_grounding_rejected_before_provider_access():
    store = Mock()
    factory = Mock()
    provider = Gemini(
        SimpleNamespace(gemini_key="example"), store, client_factory=factory
    )
    with pytest.raises(ProviderError, match="Google Search grounding is disabled"):
        provider.call({}, "discovery", "", {}, None, search=True)
    store.rows.assert_not_called()
    factory.assert_not_called()
