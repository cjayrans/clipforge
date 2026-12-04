"""A campaign-supplied overlay image (banner, logo, watermark) for rules like "use the provided banner in every video"
(finder-v3, 2026-12-04). Generic for every campaign.

1. Find image files among the links of the page, the brief and its linked documents: a Google Drive folder (files
   listed by name), a Dropbox link or a direct URL whose name is an image (.png/.jpg/.jpeg/.webp). Never whop.com,
   platforms, Vyro, Content Rewards or local addresses (`compliance.is_readable_doc_url`, checked for every
   redirect too). Only image files, at most 20 MB, are ever downloaded: this is a campaign asset, never footage
   (invariant 1).
2. Pick the image whose name best matches the rule ("banner", "logo", ...), download it (at most 20 MB) and save it as
   an RGBA PNG at `campaigns/assets/<slug>/overlay.png` (git-ignored; writable mount in the worker).
3. Find a legal spot with the render's own clearance checks (`render.campaign_overlay`): never over the captions, the
   hook, the platform UI zones, the "Ad" label or, in the stacked layout, the facecam panel. Biggest size first.
Nothing here names a campaign; the rule text and the file names decide.
"""

from __future__ import annotations

import logging
import re
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx

from clipforge import compliance
from clipforge.config import Style
from clipforge.discover.docs import URL_RE
from clipforge.render import campaign_overlay
from clipforge.render import layout as layouts
from clipforge.schemas import CampaignOverlay, LayoutName, OverlayPosition, SourceHost

log = logging.getLogger(__name__)

IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp")
MAX_IMAGE_BYTES = 20 * 1024 * 1024
OVERLAY_WORDS = ("banner", "logo", "overlay", "watermark", "brand", "badge", "stream")
ASSET_DIR = Path("campaigns") / "assets"
SCALES = (0.7, 0.65, 0.6, 0.55, 0.5, 0.45, 0.4, 0.35, 0.3)
X_PCTS = (50.0, 42.0)
Y_PCTS = tuple(float(y) for y in range(8, 62, 2))


class AssetError(RuntimeError):
    pass


@dataclass(frozen=True)
class RemoteFile:
    name: str
    url: str  # a downloadable link (Drive file id link, Dropbox, direct)
    host: SourceHost


class Fetcher(Protocol):
    def list_drive_folder(self, url: str) -> list[RemoteFile]: ...
    def download(self, f: RemoteFile, dest: Path) -> Path: ...


class LiveFetcher:  # pragma: no cover - network (gdown / httpx); tests pass a fake
    def list_drive_folder(self, url: str) -> list[RemoteFile]:
        import gdown

        try:
            files = gdown.download_folder(url=url, skip_download=True, quiet=True)
        except Exception as exc:  # noqa: BLE001 - gdown raises its own errors
            raise AssetError(f"Drive folder not listed: {type(exc).__name__}: {exc}") from exc
        out = []
        for f in files or []:
            fid, name = getattr(f, "id", None), str(getattr(f, "path", ""))
            if fid:
                out.append(RemoteFile(Path(name).name, f"https://drive.google.com/uc?id={fid}", SourceHost.GDRIVE))
        return out

    def download(self, f: RemoteFile, dest: Path) -> Path:
        from clipforge.ingest.download import GDriveClient, dropbox_direct_url

        if f.host is SourceHost.GDRIVE:
            path = GDriveClient().download(f.url, dest.parent / "dl")
            if path.stat().st_size > MAX_IMAGE_BYTES:
                path.unlink(missing_ok=True)
                raise AssetError("image larger than 20 MB")
            path.replace(dest)
            return dest
        url = dropbox_direct_url(f.url) if f.host is SourceHost.DROPBOX else f.url
        return download_image(url, dest)


def _check_hop(response: httpx.Response) -> None:
    compliance.assert_doc_url(str(response.url))
    if response.has_redirect_location:
        compliance.assert_doc_url(str(response.request.url.join(response.headers["location"])))


def download_image(url: str, dest: Path, *, http: httpx.Client | None = None) -> Path:
    """Stream one image (content-type image/*, at most 20 MB) to `dest`; every redirect is checked."""
    compliance.assert_doc_url(url)
    own = http is None
    http = http or httpx.Client(timeout=30.0, follow_redirects=True, event_hooks={"response": [_check_hop]})
    try:
        with http.stream("GET", url) as resp:
            if resp.status_code >= 400:
                raise AssetError(f"HTTP {resp.status_code}")
            ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
            if not ctype.startswith("image/") and ctype != "application/octet-stream":
                raise AssetError(f"not an image ({ctype or 'no content type'})")
            size = 0
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(dest, "wb") as fh:
                for chunk in resp.iter_bytes():
                    size += len(chunk)
                    if size > MAX_IMAGE_BYTES:
                        raise AssetError("image larger than 20 MB")
                    fh.write(chunk)
    except BaseException:
        dest.unlink(missing_ok=True)
        raise
    finally:
        if own:
            http.close()
    return dest


def is_folder(url: str) -> bool:
    low = url.lower()
    return "drive.google.com/drive/folders" in low or "drive.google.com/drive/u/" in low


def asset_links(text: str) -> list[str]:
    """Links that can hold the image: Drive folders, and Dropbox or direct links whose file name is an image. Never
    whop.com, platforms, Vyro, Content Rewards or local addresses."""
    out: list[str] = []
    for m in URL_RE.finditer(text):
        url = m.group(0).rstrip(".,;:!")
        if not compliance.is_readable_doc_url(url) or url in out:
            continue
        if is_folder(url) or url.lower().split("?", 1)[0].endswith(IMAGE_EXT):
            out.append(url)
    return out


def _name_score(name: str, hints: Sequence[str]) -> int:
    low = name.lower()
    return 2 * sum(1 for h in hints if h and h in low) + sum(1 for w in OVERLAY_WORDS if w in low)


def candidates(links: Iterable[str], fetcher: Fetcher, hints: Sequence[str]) -> list[RemoteFile]:
    """Image files reachable from `links`, best name match first."""
    found: list[RemoteFile] = []
    for url in links:
        low = url.lower()
        try:
            if not compliance.is_readable_doc_url(url):
                continue
            if is_folder(url):
                found += [f for f in fetcher.list_drive_folder(url) if f.name.lower().endswith(IMAGE_EXT)]
            elif low.split("?", 1)[0].endswith(IMAGE_EXT):  # a single Drive file has no name: never taken
                host = compliance.classify_source_host(url)
                kind = SourceHost.DROPBOX if host is SourceHost.DROPBOX else SourceHost.DIRECT
                if host is not SourceHost.GDRIVE:
                    found.append(RemoteFile(Path(url.split("?", 1)[0]).name, url, kind))
        except AssetError as exc:
            log.warning("asset link %s: %s", url, exc)
    return sorted(found, key=lambda f: -_name_score(f.name, hints))


def to_rgba_png(src: Path, dest: Path) -> Path:
    """Any image cv2 reads, saved as an 8-bit RGBA PNG (opaque when it had no alpha)."""
    import cv2
    import numpy as np

    data = src.read_bytes()
    if len(data) > MAX_IMAGE_BYTES:
        raise AssetError("image larger than 20 MB")
    img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise AssetError("not an image file")
    if img.dtype != np.uint8:
        img = (img / 257).astype(np.uint8)
    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGRA)
    elif img.shape[2] == 3:
        img = cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(dest), img):
        raise AssetError(f"could not write {dest}")
    return dest


def hints_from(rule_texts: Iterable[str]) -> list[str]:
    words: list[str] = []
    for t in rule_texts:
        words += [w for w in re.findall(r"[a-z]{4,}", t.lower()) if w in OVERLAY_WORDS or w.endswith("banner")]
    return sorted(set(words))


def fetch_overlay(
    links: Iterable[str], *, slug: str, root: Path, rule_texts: Sequence[str], fetcher: Fetcher | None = None
) -> tuple[str | None, str]:
    """(repo-relative overlay path, problem). The first candidate that downloads and decodes is used."""
    fetcher = fetcher or LiveFetcher()
    files = candidates(links, fetcher, hints_from(rule_texts))
    if not files:
        return None, "no image file found among the campaign's links (assets folder, image links)"
    rel = ASSET_DIR / slug / "overlay.png"
    problems: list[str] = []
    with tempfile.TemporaryDirectory(prefix="asset-") as tmp:
        for f in files[:5]:
            try:
                raw = fetcher.download(f, Path(tmp) / "raw")
                to_rgba_png(raw, root / rel)
            except Exception as exc:  # noqa: BLE001 - try the next file; every failure is reported
                problems.append(f"{f.name or f.url}: {type(exc).__name__}: {exc}"[:200])
                continue
            log.info("overlay image %s saved as %s", f.name or f.url, rel)
            return rel.as_posix(), ""
    return None, "no image could be downloaded: " + "; ".join(problems)


def find_spot(
    rel_path: str, root: Path, styles: Sequence[Style], ad_text: str, layout: LayoutName
) -> tuple[CampaignOverlay | None, str]:
    """The biggest legal placement of the overlay for `layout` (stacked: also clear of the facecam panel), by the
    render's own checks. (overlay, "") or (None, why)."""
    panel = layouts.facecam_panel()
    last = ""
    for scale in SCALES:
        for x in X_PCTS:
            for y in Y_PCTS:
                cfg = CampaignOverlay(path=rel_path, position=OverlayPosition(x_pct=x, y_pct=y), scale=scale)
                try:
                    placement = campaign_overlay.load_placement(cfg, root)
                    if layout == "stacked":
                        if placement.opaque_rect.intersects(panel):
                            continue
                        campaign_overlay.place_texts(ad_text, placement, styles, panel=panel)
                    else:
                        campaign_overlay.resolve(cfg, root, styles, ad_text)
                except campaign_overlay.OverlayPlacementError as exc:
                    last = str(exc)
                    if "not found" in last or "alpha" in last or "PNG" in last or "transparent" in last:
                        return None, last
                    continue
                return cfg, ""
    return None, f"no place on the 1080x1920 frame where the image misses captions, hook and UI ({last[:200]})"
