import json
import os
import subprocess

import pytest

from eval.blind_case import sandbox_command, query


@pytest.fixture
def dataset(tmp_path):
    source = "ts-secret_cpu/1"
    original = tmp_path / "raw" / source
    original.mkdir(parents=True)
    (original / "metrics.csv").write_text("private", encoding="utf-8")
    answers = tmp_path / "re2-tt.answers.jsonl"
    answers.write_text(json.dumps({"source": source, "service": "ts-secret"}), encoding="utf-8")
    cases = tmp_path / "blind" / "cases"
    case = cases / "re2-tt-0001"
    case.mkdir(parents=True)
    other = cases / "re2-tt-0002"
    other.mkdir()
    (other / "task.json").write_text("private", encoding="utf-8")
    (case / "task.json").write_text(json.dumps({
        "case_id": case.name,
        "dataset": "re2-tt",
        "system": "Train Ticket",
        "inject_time": 1000,
        "standard_window": {"start": 400, "end": 1600},
        "files": {"metrics": "metrics.csv"},
        "candidate_services": ["ts-public", "ts-secret"],
        "candidate_indicators": ["ts-public_cpu", "ts-secret_cpu"],
    }), encoding="utf-8")
    (case / "metrics.csv").write_text("time,ts-public_cpu,ts-secret_cpu\n999,1,2\n1000,2,3\n", encoding="utf-8")
    return case, other, answers, original


def test_task_responses_and_errors_exclude_label_mapping(dataset):
    case, other, answers, original = dataset
    secret_path = original.as_posix()
    requests = [
        {"tool": "describe_case", "args": {}},
        {"tool": "get_metric", "args": {"name": "ts-public_cpu"}},
        {"tool": "get_metric", "args": {"name": secret_path}},
        {"tool": secret_path, "args": {}},
        {"tool": "describe_case", "case_id": other.name},
        {"tool": "describe_case", "args": {secret_path: answers.as_posix()}},
    ]
    outputs = query(case, requests)
    assert "ts-secret" in outputs[0]["candidate_services"]
    assert "error" not in outputs[1]
    assert all("error" in output for output in outputs[2:])
    wire = json.dumps(outputs)
    for private in (answers.name, "ts-secret_cpu/1", other.name, '"source"', '"root_cause_service"'):
        assert private not in wire
        assert private not in (case / "task.json").read_text(encoding="utf-8")


def test_worker_cannot_read_other_cases_or_answers_or_modify_case(dataset):
    case, other, answers, original = dataset
    files = [other / "task.json", answers, original / "metrics.csv"]
    paths = [file.as_posix() for file in files]
    command = sandbox_command(case)
    if os.name == "nt":
        paths = [subprocess.check_output(command[:4] + ["wslpath", "-a", path],
                                         encoding="utf-8").strip() for path in paths]
    result = subprocess.run(
        command + ["-c", """
import sys
from pathlib import Path
assert Path('/case/metrics.csv').read_text().startswith('time,')
for path in sys.argv[1:]:
    try:
        Path(path).read_bytes()
    except FileNotFoundError:
        continue
    raise AssertionError(path)
try:
    Path('/case/metrics.csv').write_text('changed')
except OSError as error:
    assert error.errno == 30
else:
    raise AssertionError('writable')
print('isolated')
""", f"/case/../cases/{other.name}/task.json", f"/case/../{answers.name}",
            f"/case/../raw/{original.parent.name}/{original.name}/metrics.csv",
            *paths],
        capture_output=True, check=True,
    )
    assert result.stdout.strip() == b"isolated"


def test_unlisted_file_in_case_is_not_exposed(dataset):
    case, _, answers, _ = dataset
    (case / answers.name).write_bytes(answers.read_bytes())
    result = subprocess.run(
        sandbox_command(case) + ["-c",
            "import os; assert sorted(os.listdir('/case')) == ['metrics.csv', 'task.json']"],
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_rejects_task_with_evaluation_fields(dataset):
    case, _, _, _ = dataset
    task_file = case / "task.json"
    task = json.loads(task_file.read_text(encoding="utf-8"))
    task["source"] = "ts-secret_cpu/1"
    task_file.write_text(json.dumps(task), encoding="utf-8")
    with pytest.raises(ValueError, match="无效的匿名任务清单"):
        query(case, [{"tool": "describe_case", "args": {}}])
