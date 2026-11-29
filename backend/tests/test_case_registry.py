"""校验案例授权仅来自有效的切分清单。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess

import pytest

from app.api.case_registry import CaseAccessError, CaseNotFoundError, CaseRegistry


@pytest.fixture
def blind_root(tmp_path: Path) -> Path:
    root = tmp_path / "blind"
    for case_id in ("dev-case", "test-case", "unlisted-case"):
        case_dir = root / "cases" / case_id
        case_dir.mkdir(parents=True)
        (case_dir / "task.json").write_text(json.dumps({"case_id": case_id}), encoding="utf-8")
    return root


@pytest.mark.parametrize("allow_holdout", [False, True])
def test_registry_only_authorizes_listed_ids(blind_root: Path, tmp_path: Path, allow_holdout: bool) -> None:
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "dev": {"case_ids": ["dev-case", "missing-case"]},
        "test": {"case_ids": ["test-case"]},
    }), encoding="utf-8")
    registry = CaseRegistry(blind_root=blind_root, split_file=split, allow_holdout=allow_holdout)

    expected = [("dev-case", "dev")]
    if allow_holdout:
        expected.append(("test-case", "test"))
        assert registry.resolve_case_dir("test-case") == blind_root / "cases" / "test-case"
    else:
        with pytest.raises(CaseAccessError):
            registry.resolve_case_dir("test-case")

    assert [(case["case_id"], case["split"]) for case in registry.list_cases()] == expected
    assert registry.resolve_case_dir("dev-case") == blind_root / "cases" / "dev-case"
    with pytest.raises(CaseAccessError):
        registry.resolve_case_dir("unlisted-case")
    with pytest.raises(CaseNotFoundError):
        registry.resolve_case_dir("missing-case")


def test_empty_dev_partition_does_not_authorize_unlisted_cases(blind_root: Path, tmp_path: Path) -> None:
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "dev": {"case_ids": []},
        "test": {"case_ids": ["test-case"]},
    }), encoding="utf-8")
    registry = CaseRegistry(blind_root=blind_root, split_file=split)

    assert registry.list_cases() == []
    with pytest.raises(CaseAccessError):
        registry.resolve_case_dir("dev-case")


@pytest.mark.parametrize("allow_holdout", [False, True])
@pytest.mark.parametrize("manifest", [
    None,
    "{",
    "[]",
    '{"dev":{"case_ids":["dev-case"]}}',
    '{"dev":{"case_ids":"dev-case"},"test":{"case_ids":[]}}',
    '{"dev":{"case_ids":["dev-case",42]},"test":{"case_ids":[]}}',
    '{"dev":{"case_ids":["dev-case","dev-case"]},"test":{"case_ids":[]}}',
    '{"dev":{"case_ids":["dev-case"]},"test":{"case_ids":["dev-case"]}}',
], ids=["missing", "malformed", "not-object", "partial", "not-list", "invalid-id", "duplicate", "overlap"])
def test_registry_denies_access_with_invalid_split(
    blind_root: Path, tmp_path: Path, allow_holdout: bool, manifest: str | None,
) -> None:
    split = tmp_path / "split.json"
    if manifest is not None:
        split.write_text(manifest, encoding="utf-8")
    registry = CaseRegistry(blind_root=blind_root, split_file=split, allow_holdout=allow_holdout)

    with pytest.raises(RuntimeError):
        registry.resolve_case_dir("dev-case")
    with pytest.raises(RuntimeError):
        registry.list_cases()


def test_registry_denies_access_without_configured_split(blind_root: Path) -> None:
    registry = CaseRegistry(blind_root=blind_root)

    with pytest.raises(RuntimeError):
        registry.resolve_case_dir("dev-case")
    with pytest.raises(RuntimeError):
        registry.list_cases()


def test_dev_directory_alias_cannot_expose_holdout(blind_root: Path, tmp_path: Path) -> None:
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "dev": {"case_ids": ["alias-case"]},
        "test": {"case_ids": ["test-case"]},
    }), encoding="utf-8")
    cases_dir = blind_root / "cases"
    alias = cases_dir / "alias-case"
    target = cases_dir / "test-case"
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(target)], check=True, capture_output=True)
    else:
        alias.symlink_to(target, target_is_directory=True)
    registry = CaseRegistry(blind_root=blind_root, split_file=split)

    with pytest.raises(CaseNotFoundError):
        registry.resolve_case_dir("alias-case")
    assert registry.list_cases() == []


def test_list_omits_tasks_with_a_mismatched_case_id(blind_root: Path, tmp_path: Path) -> None:
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "dev": {"case_ids": ["dev-case"]},
        "test": {"case_ids": ["test-case"]},
    }), encoding="utf-8")
    task = blind_root / "cases" / "dev-case" / "task.json"
    task.write_text(json.dumps({"case_id": "test-case"}), encoding="utf-8")
    registry = CaseRegistry(blind_root=blind_root, split_file=split)

    assert registry.list_cases() == []


@pytest.mark.parametrize(
    "bad_task",
    [b"{", b"\xff", b"[]", b"{}", None],
    ids=["malformed-json", "invalid-utf8", "not-object", "missing-case-id", "unreadable"],
)
def test_list_skips_invalid_task_and_keeps_valid_dev_case(
    blind_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_task: bytes | None,
) -> None:
    split = tmp_path / "split.json"
    split.write_text(json.dumps({
        "dev": {"case_ids": ["bad-case", "dev-case"]},
        "test": {"case_ids": ["test-case"]},
    }), encoding="utf-8")
    bad_task_file = blind_root / "cases" / "bad-case" / "task.json"
    bad_task_file.parent.mkdir()
    if bad_task is None:
        bad_task_file.write_text('{"case_id": "bad-case"}', encoding="utf-8")
        read_text = Path.read_text

        def deny_task_read(path: Path, *args, **kwargs) -> str:
            if path == bad_task_file:
                raise PermissionError(path)
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", deny_task_read)
    else:
        bad_task_file.write_bytes(bad_task)

    registry = CaseRegistry(blind_root=blind_root, split_file=split)

    assert [(case["case_id"], case["split"]) for case in registry.list_cases()] == [
        ("dev-case", "dev"),
    ]
