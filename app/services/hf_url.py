"""Parse a canonical Hugging Face repository URL into structured parts.

Only HTTPS URLs on huggingface.co are accepted. Model repositories use
``https://huggingface.co/<org>/<name>`` and datasets use
``https://huggingface.co/datasets/<org>/<name>``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from app.domain.errors import UrlParseError
from app.domain.models import RepoType

_ALLOWED_HOST = "huggingface.co"


@dataclass
class ParsedRef:
    repo_id: str
    repo_type: str  # "model" | "dataset"
    revision: str
    subpath: str | None


def parse_hf_url(raw: str) -> ParsedRef:
    if not raw or not raw.strip():
        raise UrlParseError("empty url")

    text = raw.strip()
    parsed = urlparse(text)
    if parsed.scheme != "https" or parsed.hostname != _ALLOWED_HOST:
        raise UrlParseError(
            "expected a canonical Hugging Face URL: "
            "https://huggingface.co/<owner>/<repo> or "
            "https://huggingface.co/datasets/<owner>/<repo>"
        )
    if parsed.username or parsed.password or parsed.port:
        raise UrlParseError("the URL must not carry credentials or a custom port")
    if parsed.query or parsed.fragment:
        raise UrlParseError("the URL must not carry a query string or fragment")

    segments = [s for s in parsed.path.split("/") if s]
    repo_type = RepoType.MODEL.value
    if segments and segments[0] == "datasets":
        repo_type = RepoType.DATASET.value
        segments = segments[1:]

    if len(segments) < 2:
        raise UrlParseError(
            f"the URL is missing the owner or repository name: {raw!r}"
        )

    org, name = segments[0], segments[1]
    repo_id = f"{org}/{name}"
    if not _valid_repo_id(repo_id):
        raise UrlParseError(f"invalid Hugging Face repository path: {repo_id!r}")

    revision = "main"
    subpath: str | None = None
    rest = segments[2:]
    if rest:
        if rest[0] not in ("tree", "blob", "resolve") or len(rest) < 2:
            raise UrlParseError(f"invalid Hugging Face repository URL: {raw!r}")
        revision = rest[1]
        if len(rest) > 2:
            subpath = "/".join(rest[2:])

    return ParsedRef(
        repo_id=repo_id,
        repo_type=repo_type,
        revision=revision,
        subpath=subpath,
    )


_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")


def _valid_repo_id(repo_id: str) -> bool:
    return bool(_REPO_RE.fullmatch(repo_id))
