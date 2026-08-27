import pytest

from app.domain.errors import UrlParseError
from app.services.hf_url import parse_hf_url


@pytest.mark.parametrize(
    "url,repo_id,repo_type,revision,subpath",
    [
        (
            "https://huggingface.co/Qwen/Qwen3-Embedding-0.6B",
            "Qwen/Qwen3-Embedding-0.6B",
            "model",
            "main",
            None,
        ),
        ("https://huggingface.co/org/name/", "org/name", "model", "main", None),
        ("https://huggingface.co/datasets/org/ds", "org/ds", "dataset", "main", None),
        (
            "https://huggingface.co/org/name/tree/v1.0",
            "org/name",
            "model",
            "v1.0",
            None,
        ),
        (
            "https://huggingface.co/org/name/tree/main/subdir/x",
            "org/name",
            "model",
            "main",
            "subdir/x",
        ),
        (
            "https://huggingface.co/datasets/org/ds/blob/main/data/file.json",
            "org/ds",
            "dataset",
            "main",
            "data/file.json",
        ),
    ],
)
def test_parse_valid_huggingface_urls(url, repo_id, repo_type, revision, subpath):
    ref = parse_hf_url(url)
    assert ref.repo_id == repo_id
    assert ref.repo_type == repo_type
    assert ref.revision == revision
    assert ref.subpath == subpath


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "org/name",
        "huggingface.co/org/name",
        "http://huggingface.co/org/name",
        "https://www.huggingface.co/org/name",
        "https://hf.co/org/name",
        "https://hf-mirror.com/org/name",
        "https://huggingface.co/onlyorg",
        "https://huggingface.co/org/name/extra",
        "https://huggingface.co/org/name/tree",
        "https://huggingface.co/org/name?download=true",
        "https://huggingface.co/org/name#readme",
        "https://user@huggingface.co/org/name",
        "https://huggingface.co:443/org/name",
    ],
)
def test_reject_noncanonical_or_invalid_urls(bad):
    with pytest.raises(UrlParseError):
        parse_hf_url(bad)
