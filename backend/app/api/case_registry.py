"""盲测案例目录授权注册表（强制防越界与留出集隔离）。"""
from __future__ import annotations

import json
import logging
from pathlib import Path
import re
from typing import Any, Optional

_CASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
logger = logging.getLogger(__name__)


class CaseAccessError(PermissionError):
    """请求了未授权或属于留出测试集的案例。"""


class CaseNotFoundError(FileNotFoundError):
    """请求的匿名案例不存在。"""


class CaseSplitError(RuntimeError):
    """案例切分清单不可用。"""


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

    def _split_sets(self) -> tuple[set[str], set[str]]:
        if self.split_file is None:
            raise CaseSplitError("未配置案例切分清单")
        try:
            raw = json.loads(self.split_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CaseSplitError("无法读取有效的案例切分清单") from exc

        if not isinstance(raw, dict):
            raise CaseSplitError("案例切分清单必须为 JSON 对象")
        partitions: dict[str, set[str]] = {}
        for name in ("dev", "test"):
            partition = raw.get(name)
            if not isinstance(partition, dict) or not isinstance(partition.get("case_ids"), list):
                raise CaseSplitError("案例切分清单必须包含 dev 和 test 的 case_ids 列表")
            ids = partition["case_ids"]
            if any(not isinstance(case_id, str) or not _CASE_ID_RE.fullmatch(case_id) for case_id in ids):
                raise CaseSplitError("案例切分清单包含无效的 case_id")
            partitions[name] = set(ids)
            if len(partitions[name]) != len(ids):
                raise CaseSplitError("案例切分清单包含重复的 case_id")

        dev_ids, test_ids = partitions["dev"], partitions["test"]
        if not dev_ids.isdisjoint(test_ids):
            raise CaseSplitError("案例切分清单的 dev 和 test 集合存在重叠")
        return dev_ids, test_ids

    def resolve_case_dir(self, case_id: str) -> Path:
        """校验 case_id 并返回经授权的盲测案例绝对路径。"""
        if not isinstance(case_id, str) or not _CASE_ID_RE.fullmatch(case_id):
            raise ValueError("非法的 case_id 格式")

        dev_ids, test_ids = self._split_sets()
        if case_id not in dev_ids:
            if case_id not in test_ids:
                raise CaseAccessError("指定案例未列入案例切分清单")
            if not self.allow_holdout:
                raise CaseAccessError("当前阶段禁止诊断留出测试集（holdout）案例")

        cases_dir = (self.blind_root / "cases").resolve()
        candidate = cases_dir / case_id
        if candidate.resolve() != candidate or not candidate.is_dir():
            raise CaseNotFoundError("指定的匿名案例不存在")
        task_path = candidate / "task.json"
        if not task_path.is_file() or task_path.is_symlink():
            raise CaseNotFoundError("案例缺少有效的 task.json")
        return candidate

    def list_cases(self) -> list[dict[str, Any]]:
        """列出当前允许访问的盲测案例摘要。"""
        dev_ids, test_ids = self._split_sets()
        allowed_ids = dev_ids | test_ids if self.allow_holdout else dev_ids
        cases_dir = (self.blind_root / "cases").resolve()
        if not cases_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for child in sorted(cases_dir.iterdir(), key=lambda p: p.name):
            if child.name not in allowed_ids or child.resolve() != child or not child.is_dir():
                continue
            task_file = child / "task.json"
            try:
                if task_file.is_symlink() or not task_file.is_file():
                    continue
                task = json.loads(task_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                logger.warning("跳过无法读取或解析 task.json 的案例 %s（%s）", child.name, type(exc).__name__)
                continue
            if not isinstance(task, dict) or task.get("case_id") != child.name:
                continue
            items.append(
                {
                    "case_id": task["case_id"],
                    "dataset": task.get("dataset"),
                    "system": task.get("system"),
                    "inject_time": task.get("inject_time"),
                    "standard_window": task.get("standard_window"),
                    "split": "test" if child.name in test_ids else "dev",
                }
            )
        return items
