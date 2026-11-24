"""Image URL helpers shared by import and download."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import urlparse, urlunparse

# Geocaching serves reduced versions as <guid>_l.jpg (sometimes typed as _I); the
# full-size original is the same name without the suffix.
_SIZE_SUFFIX_RE = re.compile(r"_[lI](?=\.[A-Za-z0-9]+$)")


def full_size_url(url: str) -> str:
    """Return the URL of the full-size image (strip a trailing '_l' / '_I' size suffix)."""
    parts = urlparse(url)
    path = PurePosixPath(parts.path)
    name = _SIZE_SUFFIX_RE.sub("", path.name)
    if name == path.name:
        return url
    return urlunparse(parts._replace(path=str(path.with_name(name))))


def url_file_name(url: str) -> str:
    return PurePosixPath(urlparse(url).path).name
