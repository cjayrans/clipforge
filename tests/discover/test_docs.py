"""Linked requirement documents: which links are read, how (Google export, plain GET, rendered when the page needs
JavaScript), and that refused hosts are never fetched (invariant 14, documentation pages)."""

from __future__ import annotations

import httpx
import pytest

from clipforge.discover.docs import append_docs, doc_links, export_url, read_doc, read_docs

GDOC = "https://docs.google.com/document/d/DOCabcdefghij1234/edit?tab=t.0#heading=h.x"


def test_doc_links_keep_documents_and_drop_assets_platforms_and_whop() -> None:
    text = (
        f"Requirements {GDOC} and again {GDOC.split('#')[0]} "
        "https://teamx.notion.site/Rules-123abc https://example.org/rules. "
        "https://whop.com/some-community https://www.youtube.com/shorts/abc https://m.twitch.tv/streamer_a/home "
        "https://drive.google.com/drive/folders/FOLDERabc123 https://cdn.example.org/banner.png "
        "https://contentrewards.com/c/campaigns/x https://discord.gg/abc"
    )
    assert doc_links(text) == [GDOC, "https://teamx.notion.site/Rules-123abc", "https://example.org/rules"]


def test_google_docs_sheets_and_slides_use_their_export() -> None:
    assert export_url(GDOC) == "https://docs.google.com/document/d/DOCabcdefghij1234/export?format=txt"
    assert export_url("https://docs.google.com/spreadsheets/d/SHEETabcdefgh123/edit").endswith("export?format=csv")
    assert export_url("https://example.org/doc") is None


def _client(handler: httpx.MockTransport) -> httpx.Client:
    return httpx.Client(transport=handler, follow_redirects=True)


def test_a_plain_page_is_read_and_a_js_page_is_rendered() -> None:
    long_html = "<html><body><p>" + "Rule one: tag the streamer. " * 30 + "</p></body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.org":
            return httpx.Response(200, text=long_html, headers={"content-type": "text/html"})
        return httpx.Response(
            200, text="<html><body><div id=app></div></body></html>", headers={"content-type": "text/html"}
        )

    rendered: list[str] = []

    def render(url: str) -> str:
        rendered.append(url)
        return "Rendered rules: " + "no reposts. " * 10

    http = _client(httpx.MockTransport(handler))
    plain = read_doc("https://example.org/rules", http=http, render=render)
    assert plain.ok
    assert "tag the streamer" in plain.text
    assert rendered == []
    app = read_doc("https://teamx.notion.site/Rules-123abc", http=http, render=render)
    assert app.ok
    assert rendered == ["https://teamx.notion.site/Rules-123abc"]
    assert "Linked document https://teamx.notion.site/Rules-123abc:" in append_docs("page", [plain, app])


def test_unreadable_and_refused_docs_report_why_and_are_never_fetched() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(403)

    http = _client(httpx.MockTransport(handler))
    whop = read_doc("https://whop.com/some-community", http=http, render=lambda _u: pytest.fail("never rendered"))
    assert not whop.ok
    assert "documentation page" in whop.error
    assert seen == []
    private = read_docs([GDOC], http=http, render=None)[0]
    assert not private.ok
    assert "403" in private.error


def test_a_redirect_to_a_refused_host_is_not_followed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.org":
            return httpx.Response(302, headers={"location": "https://whop.com/login"})
        pytest.fail("the refused host was fetched")

    from clipforge.discover.docs import _check_redirect

    http = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True, event_hooks={"response": [_check_redirect]}
    )
    doc = read_doc("https://example.org/rules", http=http, render=None)
    assert not doc.ok
    assert "whop.com" in doc.error
