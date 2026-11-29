"""按 run_id 落盘并读取结构化事件、证据索引、诊断报告与完整轨迹包。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
from typing import Any, Optional

from app.models import EvidenceItem, FinalReport, InvestigationEvent, RunRecord

_RUN_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{4,80}$")


def _atomic_write_json(target: Path, data: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)


class RunStore:
    """线程安全的本地 JSON 运行存储，支持实时追加事件与页面刷新恢复。"""

    def __init__(self, runs_dir: Path) -> None:
        self.runs_dir = Path(runs_dir)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def _run_dir(self, run_id: str) -> Path:
        if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
            raise ValueError("非法的 run_id 格式")
        resolved = (self.runs_dir / run_id).resolve()
        if resolved.parent != self.runs_dir.resolve():
            raise ValueError("非法的 run_id 路径")
        return resolved

    def create_run(self, record: RunRecord) -> None:
        with self._lock:
            rdir = self._run_dir(record.run_id)
            rdir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(rdir / "run.json", record.model_dump())
            (rdir / "events.jsonl").write_text("", encoding="utf-8")
            _atomic_write_json(rdir / "events.json", [])
            _atomic_write_json(rdir / "evidence.json", {})

    def update_run(self, record: RunRecord) -> None:
        with self._lock:
            rdir = self._run_dir(record.run_id)
            _atomic_write_json(rdir / "run.json", record.model_dump())

    def append_event(self, event: InvestigationEvent) -> None:
        with self._lock:
            rdir = self._run_dir(event.run_id)
            rdir.mkdir(parents=True, exist_ok=True)
            jsonl_path = rdir / "events.jsonl"
            with open(jsonl_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event.model_dump(), ensure_ascii=False) + "\n")
                handle.flush()

    def add_evidence(self, run_id: str, items: list[EvidenceItem]) -> None:
        with self._lock:
            path = self._run_dir(run_id) / "evidence.json"
            evidence = json.loads(path.read_text(encoding="utf-8"))
            evidence.update({item.evidence_id: item.model_dump() for item in items})
            _atomic_write_json(path, evidence)

    def finalize_run(
        self,
        *,
        record: RunRecord,
        events: list[InvestigationEvent],
        evidence_map: dict[str, EvidenceItem],
        report: Optional[FinalReport],
    ) -> None:
        """归档运行数据后，将事件列表末尾的终止事件追加到实时日志。"""
        with self._lock:
            rdir = self._run_dir(record.run_id)
            rdir.mkdir(parents=True, exist_ok=True)
            run_dict = record.model_dump()
            events_list = [e.model_dump() for e in events]
            evidence_dict = {eid: ev.model_dump() for eid, ev in evidence_map.items()}

            _atomic_write_json(rdir / "events.json", events_list)
            _atomic_write_json(rdir / "evidence.json", evidence_dict)
            if report is not None:
                report_dict = report.model_dump()
                _atomic_write_json(rdir / "report.json", report_dict)
                _atomic_write_json(
                    rdir / "trajectory.json",
                    {
                        "run": run_dict,
                        "events": events_list,
                        "evidence": evidence_dict,
                        "report": report_dict,
                    },
                )
            _atomic_write_json(rdir / "run.json", run_dict)
            self.append_event(events[-1])

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        with self._lock:
            rdir = self._run_dir(run_id)
            path = rdir / "run.json"
            if not path.is_file():
                return None
            return RunRecord.model_validate_json(path.read_text(encoding="utf-8"))

    def list_runs(self) -> list[RunRecord]:
        with self._lock:
            if not self.runs_dir.is_dir():
                return []
            records: list[RunRecord] = []
            for child in self.runs_dir.iterdir():
                if not child.is_dir():
                    continue
                run_file = child / "run.json"
                if run_file.is_file():
                    try:
                        records.append(RunRecord.model_validate_json(run_file.read_text(encoding="utf-8")))
                    except Exception:
                        continue
            records.sort(key=lambda r: r.created_at, reverse=True)
            return records

    def get_events(self, run_id: str, *, after_seq: int = 0) -> list[InvestigationEvent]:
        with self._lock:
            rdir = self._run_dir(run_id)
            jsonl_path = rdir / "events.jsonl"
            json_path = rdir / "events.json"
            events: list[InvestigationEvent] = []
            if jsonl_path.is_file():
                with jsonl_path.open(encoding="utf-8") as handle:
                    for line in handle:
                        if line.strip():
                            evt = InvestigationEvent.model_validate_json(line)
                            if evt.seq > after_seq:
                                events.append(evt)
                return events
            if json_path.is_file():
                raw_list = json.loads(json_path.read_text(encoding="utf-8"))
                return [
                    InvestigationEvent.model_validate(item)
                    for item in raw_list
                    if int(item.get("seq", 0)) > after_seq
                ]
            return []

    def get_report(self, run_id: str) -> Optional[FinalReport]:
        with self._lock:
            rdir = self._run_dir(run_id)
            path = rdir / "report.json"
            if not path.is_file():
                return None
            return FinalReport.model_validate_json(path.read_text(encoding="utf-8"))

    def get_evidence_map(self, run_id: str) -> dict[str, EvidenceItem]:
        with self._lock:
            rdir = self._run_dir(run_id)
            path = rdir / "evidence.json"
            if not path.is_file():
                return {}
            raw = json.loads(path.read_text(encoding="utf-8"))
            return {eid: EvidenceItem.model_validate(val) for eid, val in raw.items()}

    def get_evidence_item(self, run_id: str, evidence_id: str) -> Optional[EvidenceItem]:
        return self.get_evidence_map(run_id).get(evidence_id)
