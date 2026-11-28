"""盲测案例目录授权注册表（强制防越界与留出集隔离）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Optional

_CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")


class CaseAccessError(PermissionError):
    """请求了未授权或属于留出测试集的案例。"""


class CaseNotFoundError(FileNotFoundError):
    """请求的匿名案例不存在。"""


class CaseRegistry:
    """仅读取盲测视图目录与切分清单，绝不触碰评测侧答案或带标签原始目录。"""

    def __init__(
        self,
        *,
        blind_root: Path,
        split_file: Optional[Path] = None,
        allow_holdout: bool = False,
    ) -> None:
        self.blind_root = Path(blind_root)
        self.split_file = Path(split_file) if split_file else None
        self.allow_holdout = allow_holdout

    def _split_sets(self) -> tuple[Optional[set[str]], Optional[set[str]]]:
        if self.split_file and self.split_file.is_file():
            raw = json.loads(self.split_file.read_text(encoding="utf-8"))
            dev_ids = set((raw.get("dev") or {}).get("case_ids") or [])
            test_ids = set((raw.get("test") or {}).get("case_ids") or [])
            return dev_ids, test_ids
        return None, None

    def resolve_case_dir(self, case_id: str) -> Path:
        """校验 case_id 并返回经授权的盲测案例绝对路径。"""
        if not isinstance(case_id, str) or not _CASE_ID_RE.match(case_id):
            raise ValueError("非法的 case_id 格式")

        dev_ids, test_ids = self._split_sets()
        if test_ids and case_id in test_ids and not self.allow_holdout:
            raise CaseAccessError("当前阶段禁止诊断留出测试集（holdout）案例")
        if dev_ids and not self.allow_holdout and case_id not in dev_ids:
            # 若存在明确划分清单，则仅放行 dev 集合内案例
            if test_ids and case_id in test_ids:
                raise CaseAccessError("当前阶段禁止诊断留出测试集（holdout）案例")

        cases_dir = (self.blind_root / "cases").resolve()
        candidate = (cases_dir / case_id).resolve()
        if candidate.parent != cases_dir or not candidate.is_dir():
            raise CaseNotFoundError("指定的匿名案例不存在")
        task_path = candidate / "task.json"
        if not task_path.is_file() or task_path.is_symlink():
            raise CaseNotFoundError("案例缺少有效的 task.json")
        return candidate

    def list_cases(self) -> list[dict[str, Any]]:
        """列出当前允许访问的盲测案例摘要。"""
        cases_dir = self.blind_root / "cases"
        if not cases_dir.is_dir():
            return []
        dev_ids, test_ids = self._split_sets()
        items: list[dict[str, Any]] = []
        for child in sorted(cases_dir.iterdir(), key=lambda p: p.name):
            if not child.is_dir() or not _CASE_ID_RE.match(child.name):
                continue
            if test_ids and child.name in test_ids and not self.allow_holdout:
                continue
            if dev_ids and not self.allow_holdout and child.name not in dev_ids:
                continue
            task_file = child / "task.json"
            if not task_file.is_file():
                continue
            task = json.loads(task_file.read_text(encoding="utf-8"))
            items.append(
                {
                    "case_id": task["case_id"],
                    "dataset": task.get("dataset"),
                    "system": task.get("system"),
                    "inject_time": task.get("inject_time"),
                    "standard_window": task.get("standard_window"),
                    "split": "test" if (test_ids and child.name in test_ids) else ("dev" if (dev_ids and child.name in dev_ids) else "unsplit"),
                }
            )
        return items
