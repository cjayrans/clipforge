"""Linked requirement documents (finder-v3, 2026-12-04): a campaign page or brief that points to "the requirement doc"
(Google Docs, Notion, a web page) gets that document read, so every rule in it is extracted and judged like the page's
own rules (its quotes must be found in the combined text).

Read-only and signed out (COMPLIANCE invariant 14, documentation pages; operator approval 2026-12-04):
- Google Docs / Sheets / Slides through their public export URLs (plain text / CSV);
- any other page with one plain HTTP GET (visible text);
- a page whose text needs JavaScript (Notion, other app-like pages) in a fresh headless Chromium with no profile, no
  cookies and no stored state: `goto` and `inner_text` only, never a click or a keystroke, every navigation checked.
Never whop.com, platforms, Vyro, chat invites or Content Rewards (`compliance.assert_doc_url`). Media files and
Drive folders are not documents (assets are handled by `discover/assets.py`).
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx

from clipforge import compliance
from clipforge.compliance import ComplianceError
from clipforge.discover.directory import USER_AGENT, visible_text
from clipforge.discover.verdict import doc_key

log = logging.getLogger(__name__)

URL_RE = re.compile(r"https?://[^\s\"'<>()\[\]]+", re.I)
MAX_DOCS = 10  # 2026-12-08: a joined brief links its socials and reference files too (4 was too few)
MAX_CHARS = 60_000
MIN_TEXT_CHARS = 300  # less than this from plain HTTP: the page needs JavaScript, render it
TIMEOUT_S = 30.0
MAX_BYTES = 5 * 1024 * 1024
NOT_DOCS = re.compile(
    r"\.(?:png|jpe?g|gif|webp|svg|mp4|mov|m4v|webm|mkv|mp3|wav|zip|rar|7z)(?:$|[?#])|drive\.google\.com/drive/folders|"
    r"drive\.google\.com/file/|dropbox\.com/(?:s|sh|scl)/",
    re.I,
)

Renderer = Callable[[str], str]  # url -> visible text (headless, read-only)


@dataclass(frozen=True)
class Doc:
    url: str
    key: str
    text: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text) and not self.error


def doc_links(text: str) -> list[str]:
    """Documentation links in `text`, in order, without duplicates: http(s) pages we may read that are not media
    files, Drive folders or file downloads (those are assets)."""
    out: list[str] = []
    seen: set[str] = set()
    for m in URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:!")
        if "\u2026" in m.group(0) or m.group(0).endswith("..."):
            continue  # a link shortened for display ("edit?…"): its real address is in the brief's link list
        if NOT_DOCS.search(url) or not compliance.is_readable_doc_url(url):
            continue
        key = doc_key(url)
        if key not in seen:
            seen.add(key)
            out.append(url)
    return out


def export_url(url: str) -> str | None:
    """The public plain-text export of a Google Docs / Sheets / Slides link."""
    m = re.search(r"docs\.google\.com/(document|spreadsheets|presentation)/d/([A-Za-z0-9_-]{10,})", url)
    if m is None:
        return None
    kind, file_id = m.groups()
    fmt = "csv" if kind == "spreadsheets" else "txt"
    return f"https://docs.google.com/{kind}/d/{file_id}/export?format={fmt}"


def _check_redirect(response: httpx.Response) -> None:
    compliance.assert_doc_url(str(response.url))
    if response.has_redirect_location:
        compliance.assert_doc_url(str(response.request.url.join(response.headers["location"])))


def _get(http: httpx.Client, url: str) -> tuple[str, str]:
    """(content type, text) of one GET, at most MAX_BYTES."""
    with http.stream("GET", url) as resp:
        if resp.status_code >= 400:
            raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
        body = b""
        for chunk in resp.iter_bytes():
            body += chunk
            if len(body) > MAX_BYTES:
                break
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        return ctype, body.decode(resp.encoding or "utf-8", errors="replace")


def read_doc(url: str, *, http: httpx.Client | None = None, render: Renderer | None = None) -> Doc:
    """One linked document's text, or the reason it could not be read."""
    key = doc_key(url)
    try:
        compliance.assert_doc_url(url)
    except ComplianceError as exc:
        return Doc(url, key, error=str(exc))
    own = http is None
    http = http or httpx.Client(
        timeout=TIMEOUT_S,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
        event_hooks={"response": [_check_redirect]},
    )
    text = ""
    try:
        export = export_url(url)
        ctype, body = _get(http, export or url)
        if export or ctype.startswith("text/plain") or ctype == "text/csv":
            text = body
        elif "html" in ctype or not ctype:
            text = visible_text(body)
        else:
            return Doc(url, key, error=f"not a document ({ctype})")
    except ComplianceError as exc:
        return Doc(url, key, error=str(exc))
    except httpx.HTTPError as exc:
        if render is None:
            return Doc(url, key, error=f"{type(exc).__name__}: {exc}"[:200])
    finally:
        if own:
            http.close()
    if len(text.strip()) < MIN_TEXT_CHARS and render is not None and export_url(url) is None:
        try:
            text = render(url)
        except ComplianceError as exc:
            return Doc(url, key, error=str(exc))
        except Exception as exc:  # noqa: BLE001 - any browser failure: the doc stays unread (rule unclear)
            return Doc(url, key, error=f"could not render: {type(exc).__name__}: {exc}"[:200])
    text = text.strip()
    if len(text) < 40:
        return Doc(url, key, error="the page has no readable text (not shared publicly?)")
    return Doc(url, key, text=text[:MAX_CHARS])


def read_docs(
    urls: Iterable[str], *, http: httpx.Client | None = None, render: Renderer | None = None, limit: int = MAX_DOCS
) -> list[Doc]:
    """The first `limit` links are read; the others are reported as not read (a rule pointing to "the doc" is then
    unclear, never supported on a guess)."""
    out: list[Doc] = []
    for i, url in enumerate(urls):
        doc = (
            read_doc(url, http=http, render=render)
            if i < limit
            else Doc(url, doc_key(url), error=f"not read: more than {limit} linked documents")
        )
        if doc.error:
            log.warning("linked document %s not read: %s", url, doc.error)
        out.append(doc)
    return out


def append_docs(text: str, docs: Iterable[Doc]) -> str:
    """The page text plus every document that was read (the rule model reads it; quotes are checked against it)."""
    parts = [text]
    for d in docs:
        if d.ok:
            parts.append(f"\n\nLinked document {d.url}:\n{d.text}")
    return "".join(parts)


def headless_text(url: str) -> str:  # pragma: no cover - real browser
    """Render a documentation page in a fresh, signed-out headless Chromium and return its visible text. No profile,
    no cookies, no clicks, no typing; any navigation to a refused host is aborted."""
    from playwright.sync_api import sync_playwright

    compliance.assert_doc_url(url)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(user_agent=USER_AGENT, java_script_enabled=True, accept_downloads=False)

            def guard(route: object) -> None:  # every request, not only navigations
                req = route.request  # type: ignore[attr-defined]
                if not compliance.is_readable_doc_url(req.url):
                    route.abort()  # type: ignore[attr-defined]
                else:
                    route.continue_()  # type: ignore[attr-defined]

            ctx.route("**/*", guard)
            page = ctx.new_page()
            page.goto(url, timeout=TIMEOUT_S * 1000, wait_until="domcontentloaded")
            with contextlib.suppress(Exception):  # some pages never go idle; read what is there
                page.wait_for_load_state("networkidle", timeout=10_000)
            compliance.assert_doc_url(page.url)
            return str(page.locator("body").inner_text(timeout=10_000))[:MAX_CHARS]
        finally:
            browser.close()
