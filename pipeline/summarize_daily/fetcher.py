"""URL → clean text dispatcher for the daily summarizer.

Dispatch:
    file://, plain path  -> read directly (z-library extracts live here)
    youtube.com / youtu.be -> youtube_transcript_api (if installed)
    *.pdf, arxiv.org/pdf -> httpx + pypdf (if installed)
    everything else      -> httpx.get + trafilatura.extract

Caches every successful fetch by SHA-256 of URL at
`briefs/.cache/<sha>.txt` so re-runs do not re-fetch.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from pipeline.runtime import PROJECT_ROOT, STATE_ROOT


# Binary book formats need to be text-extracted before they're fed to any LLM
# (raw PDF/EPUB bytes broke the daily-brief synthesis on 2026-05-16).
# `pdftotext` ships with poppler-utils; `ebook-convert` ships with calibre.
_PDFTOTEXT = shutil.which("pdftotext")
_EBOOK_CONVERT = shutil.which("ebook-convert")
_EXTRACT_TIMEOUT_S = 600
_MIN_EXTRACT_CHARS = 200

try:
    import trafilatura
except ImportError:  # pragma: no cover
    trafilatura = None  # type: ignore

try:
    from youtube_transcript_api import YouTubeTranscriptApi  # type: ignore
except ImportError:  # pragma: no cover
    YouTubeTranscriptApi = None  # type: ignore

try:
    from pypdf import PdfReader  # type: ignore
except ImportError:  # pragma: no cover
    PdfReader = None  # type: ignore

CACHE_DIR = STATE_ROOT / "briefs" / ".cache"
FETCH_TIMEOUT = 30.0
DENYLIST_FILE = PROJECT_ROOT / "config" / "fetch_denylist.txt"


class FetchError(Exception):
    pass


def _load_denylist() -> set[str]:
    if not DENYLIST_FILE.exists():
        return set()
    out: set[str] = set()
    for raw in DENYLIST_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        out.add(line)
    return out


def is_denylisted(url: str) -> bool:
    return bool(url) and url.strip() in _load_denylist()


def _cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:24]
    return CACHE_DIR / f"{digest}.txt"


_PDF_MAGIC = b"%PDF-"
_EPUB_MAGIC = b"PK\x03\x04"
# MOBI / AZW PalmDOC header puts "BOOKMOBI" at offset 60 in a virgin binary file.
# Older corrupted caches went through Python `errors="replace"` UTF-8 decode +
# re-encode, which inserts 3-byte U+FFFD sequences for every invalid byte and
# shifts later content by 4+ bytes (cache files we measured had BOOKMOBI at
# offset 64). Sniff with a substring search over the first 128 bytes instead
# of a fixed offset so both raw files AND already-corrupted caches are caught.
_MOBI_MAGIC = b"BOOKMOBI"
_BINARY_SNIFF_LEN = 128


def _looks_binary(head: bytes) -> bool:
    """Coarse sniff for PDF/EPUB/MOBI headers. Covers every binary format the
    z-library bridge drops into `books/`, plus already-corrupted text caches
    written by an earlier version of `_fetch_local` that read raw MOBI bytes
    through `errors="replace"`."""
    if head.startswith(_PDF_MAGIC) or head.startswith(_EPUB_MAGIC):
        return True
    return _MOBI_MAGIC in head[:_BINARY_SNIFF_LEN]


def _require_text(text: str, extractor: str) -> str:
    """Refuse an extract with next to no text, e.g. a scanned PDF, whose pages yield only line breaks."""
    chars = len(text.strip())
    if chars < _MIN_EXTRACT_CHARS:
        raise FetchError(f"{extractor} thin-extract: {chars} chars")
    return text


def _extract_pdf(path: Path) -> str:
    if _PDFTOTEXT is None:
        raise FetchError("binary pdftotext is not installed (apt package poppler-utils)")
    proc = subprocess.run(
        [_PDFTOTEXT, "-layout", "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        text=True,
        timeout=_EXTRACT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise FetchError(f"pdftotext failed (rc={proc.returncode}): {proc.stderr[:200]}")
    return _require_text(proc.stdout or "", "pdftotext")


def _extract_with_ebook_convert(path: Path) -> str:
    """Run calibre's `ebook-convert` to turn EPUB/MOBI/AZW3 into UTF-8 text.
    Calibre infers input format from file extension."""
    if _EBOOK_CONVERT is None:
        raise FetchError("binary ebook-convert is not installed (apt package calibre)")
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        proc = subprocess.run(
            [_EBOOK_CONVERT, str(path), str(tmp_path)],
            capture_output=True,
            text=True,
            timeout=_EXTRACT_TIMEOUT_S,
        )
        if proc.returncode != 0:
            raise FetchError(f"ebook-convert failed (rc={proc.returncode}): {proc.stderr[:200]}")
        text = tmp_path.read_text(errors="replace")
    finally:
        tmp_path.unlink(missing_ok=True)
    return _require_text(text, "ebook-convert")


# Back-compat alias for callers that imported the old name.
_extract_epub = _extract_with_ebook_convert


def _reanchor_local(p: Path) -> Optional[Path]:
    """Recover a `books/extracted/` file whose stored absolute path points at a
    deleted git worktree. Re-anchors the basename under the canonical checkout's
    `books/extracted/`. Returns the live path, or None if still absent.

    Heals rows baked before `canonical_project_root` rooting was added — an
    augment run inside a worktree persisted that worktree's absolute path to
    Notion, which dies when the worktree is removed (2026-06-02 self-compassion
    `local-file missing` incident)."""
    cand = STATE_ROOT / "books" / "extracted" / p.name
    return cand if cand.exists() else None


def _fetch_local(path: str) -> str:
    """Read a local file. If it's a PDF or EPUB (z-library bridge drops both
    into `books/`), extract the text — otherwise the raw bytes get cached and
    later fed to claude -p / litellm, which both choke on binary input (this
    was the 2026-05-16 daily-brief failure)."""
    if path.startswith("file://"):
        path = urlparse(path).path
    p = Path(path)
    if not p.is_absolute():
        # Project-relative refs (the portable form producers now store) resolve
        # against the canonical checkout, not the cwd of whatever invoked us.
        p = STATE_ROOT / p
    if not p.exists():
        healed = _reanchor_local(p)
        if healed is None:
            raise FetchError(f"local-file missing: {path}")
        p = healed
    head = p.read_bytes()[:_BINARY_SNIFF_LEN]
    if head.startswith(_PDF_MAGIC):
        return _extract_pdf(p)
    if head.startswith(_EPUB_MAGIC):
        return _extract_with_ebook_convert(p)
    if _MOBI_MAGIC in head:
        return _extract_with_ebook_convert(p)
    return p.read_text(errors="replace")


def _fetch_youtube(url: str) -> str:
    if YouTubeTranscriptApi is None:
        raise FetchError("package youtube-transcript-api is not installed")
    parsed = urlparse(url)
    if "youtu.be" in parsed.netloc:
        video_id = parsed.path.lstrip("/")
    else:
        from urllib.parse import parse_qs

        qs = parse_qs(parsed.query)
        video_id = (qs.get("v") or [""])[0]
    if not video_id:
        raise FetchError(f"cannot extract video_id from: {url}")
    transcript = YouTubeTranscriptApi.get_transcript(video_id)
    return "\n".join(seg.get("text", "") for seg in transcript)


def _fetch_pdf(url: str, client: httpx.Client) -> str:
    if PdfReader is None:
        raise FetchError("package pypdf is not installed")
    resp = client.get(url, follow_redirects=True, timeout=FETCH_TIMEOUT)
    if resp.status_code != 200:
        raise FetchError(f"pdf http-status {resp.status_code}")
    import io

    reader = PdfReader(io.BytesIO(resp.content))
    return _require_text("\n".join((page.extract_text() or "") for page in reader.pages), "pypdf")


def _fetch_html(url: str, client: httpx.Client) -> str:
    if trafilatura is None:
        raise FetchError("package trafilatura is not installed")
    resp = client.get(url, follow_redirects=True, timeout=FETCH_TIMEOUT)
    if resp.status_code != 200:
        raise FetchError(f"html http-status {resp.status_code}")
    return _require_text(trafilatura.extract(resp.text) or "", "html")


def fetcher_for(url: str) -> str:
    """Which fetcher handles this URL or path: local, youtube, pdf or html."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:  # malformed, e.g. "https://[x": httpx rejects it with its own error
        return "html"
    if not parsed.scheme.lower().startswith("http"):
        return "local"
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if url.lower().endswith(".pdf") or "arxiv.org/pdf" in url.lower():
        return "pdf"
    return "html"


_URL_USERINFO = re.compile(r"(://)[^/\s@]+@")
_URL_SECRET = re.compile(
    r"([?&#;][^=&\s]*(?:token|key|sig|secret|password|passwd|pwd|auth|credential|session)[^=&\s]*=)[^&#\s'\"]+", re.I)


def redact(text: str) -> str:
    """One line, without the credentials a URL can carry (user:password@, ?token=...)."""
    return _URL_SECRET.sub(r"\1***", _URL_USERINFO.sub(r"\1***@", " ".join(text.split())))


def fetch(url: str, *, client: Optional[httpx.Client] = None, use_cache: bool = True) -> str:
    """Return cleaned source text for any supported URL/path.

    Raises FetchError if the URL is unsupported or fetch/extract fails, and lets the errors of
    httpx, pypdf and youtube-transcript-api through: callers treat any exception as a failed source.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = _cache_path(url)
    if use_cache and cached.exists() and cached.stat().st_size > 0:
        # Older cache entries from before the binary-extraction fix may
        # contain raw PDF/EPUB/MOBI bytes. Detect by magic and invalidate so we
        # re-fetch through the new text-extraction path.
        head = cached.read_bytes()[:_BINARY_SNIFF_LEN]
        text = "" if _looks_binary(head) else cached.read_text()
        if text.strip():
            return text
        cached.unlink()  # binary, or the blank text of a scanned PDF

    own_client = client is None
    if own_client:
        client = httpx.Client(
            headers={"User-Agent": "Mozilla/5.0 painforwisdom-summarizer/4"},
            follow_redirects=True,
        )
    try:
        fetcher = fetcher_for(url)
        if fetcher == "local":
            text = _fetch_local(url)
        elif fetcher == "youtube":
            text = _fetch_youtube(url)
        elif fetcher == "pdf":
            text = _fetch_pdf(url, client)
        else:
            text = _fetch_html(url, client)
    finally:
        if own_client and client is not None:
            client.close()

    if not text.strip():  # a local text file or a transcript: short is fine, blank is not
        raise FetchError("the source has no text")
    cached.write_text(text)
    return text
