from fastapi.testclient import TestClient

from app.api.app import create_app
from app.cli import collect_report_evidence_ids
from app.config import AppConfig


def test_recorded_replay_with_empty_data_directory(tmp_path):
    config = AppConfig(
        blind_root=tmp_path / "missing",
        split_file=tmp_path / "missing.json",
        runs_dir=tmp_path / "runs",
        live_enabled=False,
    )
    client = TestClient(create_app(config))
    assert client.get("/api/cases").json() == {"cases": []}
    assert client.post("/api/runs", json={"case_id": "re2-tt-0009"}).status_code == 503
    runs = client.get("/api/runs").json()["runs"]
    assert len(runs) == 1
    run = runs[0]
    assert (run["mode"], run["status"]) == ("replay", "completed")
    url = f'/api/runs/{run["run_id"]}'
    events = client.get(f"{url}/events").json()["events"]
    assert events[0]["event_type"] == "run_started"
    assert events[-1]["event_type"] == "run_completed"
    stream = client.get(f"{url}/events/stream", headers={"Last-Event-ID": str(events[-2]["seq"])})
    assert "event: run_completed" in stream.text
    assert stream.text.count("id: ") == 1
    report = client.get(f"{url}/report").json()
    assert report["rank_changes"][0]["baseline_rank"] == 11
    assert report["final_service_ranks"][0] == "ts-travel-service"
    ids = {row["evidence_id"] for row in client.get(f"{url}/evidence").json()["evidence"]}
    assert set(collect_report_evidence_ids(report)) <= ids
    for evidence_id in ids:
        raw = client.get(f"{url}/evidence/{evidence_id}").json()
        assert raw["case_id"] == "re2-tt-0009"
        assert raw["evidence"]["evidence_id"] == evidence_id
        assert raw["records"] or raw["evidence"]["locator"]["zero_match"]
    assert client.get(f"{url}/evidence/ev_missing").status_code == 404
    assert not list(config.runs_dir.iterdir())
