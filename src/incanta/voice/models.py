"""Model file downloads for the voice stack.

Every model lives in ``cfg.cache_dir / "models"``. Downloads are atomic (write to
``.part`` then rename), size-checked, and optionally sha256-verified, so a
half-finished download never gets loaded.
"""

from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path

log = logging.getLogger("incanta.voice.models")


def models_dir() -> Path:
    from incanta.config import get_config

    p = get_config().cache_dir / "models"
    p.mkdir(parents=True, exist_ok=True)
    return p


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def ensure_file(
    name: str,
    url: str,
    *,
    min_bytes: int = 1,
    sha256: str | None = None,
    directory: Path | None = None,
    timeout: float = 600.0,
) -> Path:
    """Return the local path of ``name``, downloading it from ``url`` if missing.

    Raises RuntimeError if the download fails or does not verify.
    """
    dest = (directory or models_dir()) / name
    if dest.exists() and dest.stat().st_size >= min_bytes:
        if sha256 and sha256_of(dest) != sha256.lower():
            log.warning("%s failed its checksum; downloading again", dest)
        else:
            return dest
    if os.environ.get("INCANTA_OFFLINE"):
        raise RuntimeError(f"{name} is missing and INCANTA_OFFLINE is set")
    _download(url, dest, timeout=timeout)
    size = dest.stat().st_size
    if size < min_bytes:
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"{name}: download too small ({size} bytes)")
    if sha256 and sha256_of(dest) != sha256.lower():
        dest.unlink(missing_ok=True)
        raise RuntimeError(f"{name}: sha256 mismatch")
    return dest


def _download(url: str, dest: Path, *, timeout: float) -> None:
    import httpx

    part = dest.with_suffix(dest.suffix + ".part")
    log.info("downloading %s", url)
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=timeout) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            done = 0
            last_pct = -10
            with part.open("wb") as fh:
                for chunk in resp.iter_bytes(1 << 16):
                    fh.write(chunk)
                    done += len(chunk)
                    if total:
                        pct = done * 100 // total
                        if pct >= last_pct + 10:
                            last_pct = pct
                            log.info("  %s: %d%%", dest.name, pct)
        part.replace(dest)
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"download of {url} failed: {exc}") from exc
