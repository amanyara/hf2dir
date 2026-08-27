import pytest

from app.domain.errors import PathValidationError
from app.services.paths import normalize_dest, repository_dest


def test_normalize_relative_under_root():
    assert normalize_dest("data/x", "/storage") == "/storage/data/x"


def test_normalize_absolute_under_root():
    assert normalize_dest("/storage/models/gpt2", "/storage") == "/storage/models/gpt2"


def test_normalize_root_itself():
    assert normalize_dest("/storage", "/storage") == "/storage"


def test_reject_traversal():
    with pytest.raises(PathValidationError):
        normalize_dest("../etc/passwd", "/storage")
    with pytest.raises(PathValidationError):
        normalize_dest("/etc/passwd", "/storage")
    with pytest.raises(PathValidationError):
        normalize_dest("/storage/../root", "/storage")


def test_reject_empty():
    with pytest.raises(PathValidationError):
        normalize_dest("", "/storage")


def test_model_repository_destination():
    root = "/storage"
    assert repository_dest(root, "model", "Qwen/Qwen3-Embedding-0.6B") == (
        "/storage/hf_models/Qwen/Qwen3-Embedding-0.6B"
    )


def test_dataset_repository_destination():
    root = "/storage"
    assert repository_dest(root, "dataset", "org/dataset") == (
        "/storage/hf_datasets/org/dataset"
    )


def test_repository_destination_rejects_invalid_input():
    with pytest.raises(PathValidationError):
        repository_dest("/safe", "space", "org/name")
    with pytest.raises(PathValidationError):
        repository_dest("/safe", "model", "../name")
    with pytest.raises(PathValidationError):
        repository_dest("/safe", "model", "org/name/extra")
