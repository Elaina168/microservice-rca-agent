"""从只读录制包加载开发案例，沿用诊断 API 的领域模型。"""
import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.models import EvidenceItem, FinalReport, InvestigationEvent, RawEvidenceSlice, RunRecord


class RecordedReplay(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run: RunRecord
    events: list[InvestigationEvent] = Field(min_length=1)
    evidence: dict[str, EvidenceItem]
    report: FinalReport
    raw_slices: dict[str, RawEvidenceSlice]

    @model_validator(mode="after")
    def validate_links(self) -> "RecordedReplay":
        run_id, case_id = self.run.run_id, self.run.case_id
        if self.run.mode != "replay" or self.run.status != "completed":
            raise ValueError("录制包必须是已完成的回放")
        if self.events[0].event_type != "run_started" or self.events[-1].event_type != "run_completed":
            raise ValueError("录制包缺少首尾事件")
        for seq, event in enumerate(self.events, 1):
            if (event.seq, event.run_id, event.case_id) != (seq, run_id, case_id):
                raise ValueError("录制事件序号或归属不一致")
        if (self.report.run_id, self.report.case_id) != (run_id, case_id):
            raise ValueError("录制报告归属不一致")
        citations = {
            eid
            for row in (
                *self.report.service_rankings,
                *self.report.observations,
                *self.report.unverified_mechanisms,
            )
            for eid in row.evidence_ids
        }
        for event in self.events:
            for field in ("registered_evidence_ids", "new_evidence_ids", "existing_evidence_ids", "valid_evidence_ids"):
                citations.update(event.payload.get(field, []))
            citations.update(item["evidence_id"] for item in event.payload.get("items", []))
        if self.raw_slices.keys() != self.evidence.keys() or not citations <= self.evidence.keys():
            raise ValueError("录制证据索引、引用与原始片段不一致")
        for key, evidence in self.evidence.items():
            raw = self.raw_slices[key]
            if (
                (evidence.evidence_id, evidence.case_id) != (key, case_id)
                or raw.raw_file != evidence.locator.file
                or (not raw.records and not evidence.locator.zero_match)
            ):
                raise ValueError(f"录制证据归属或原始片段不一致：{key}")
        return self

    @classmethod
    def load(cls) -> "RecordedReplay":
        path = Path(__file__).resolve().parents[1] / "replays" / "re2-tt-0009.json"
        bundle = json.loads(path.read_text(encoding="utf-8"))
        run = bundle["run"]
        bundle["raw_slices"] = {
            key: RawEvidenceSlice(
                run_id=run["run_id"],
                case_id=run["case_id"],
                evidence=bundle["evidence"][key],
                **raw,
            )
            for key, raw in bundle["raw_slices"].items()
        }
        return cls.model_validate(bundle)
