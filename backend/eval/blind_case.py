import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

FILES = {
    "metrics": "metrics.csv",
    "metrics_raw": "metrics_raw.csv",
    "logs": "logs.csv",
    "logts": "logts.csv",
    "traces": "traces.csv",
    "tracets_err": "tracets_err.csv",
    "tracets_lat": "tracets_lat.csv",
    "log_templates": "log_templates.json",
}


def sandbox_command(case_dir):
    # 案例目录由评测侧授权，工具请求不能选择挂载目录。
    case_dir = case_dir.resolve(strict=True)
    metadata = case_dir / "task.json"
    if metadata.is_symlink():
        raise ValueError("任务文件必须是普通文件")
    task = json.loads(metadata.read_text(encoding="utf-8"))
    files = task["files"]
    keys = {"schema_version", "case_id", "dataset", "system", "inject_time",
            "standard_window", "files", "candidate_services", "candidate_indicators", "answer_format"}
    if (task.keys() - keys or task["case_id"] != case_dir.name
            or files.keys() - FILES.keys() or any(FILES[key] != name for key, name in files.items())):
        raise ValueError("无效的匿名任务清单")

    wsl = ["wsl.exe", "-d", os.environ.get("RCA_PHASE0_WSL_DISTRO", "Ubuntu-22.04"), "--"] if os.name == "nt" else []
    runtime = os.environ["RCA_PHASE0_RUNTIME"]
    command = wsl + ["bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
                     "--setenv", "OPENBLAS_NUM_THREADS", "1", "--setenv", "LANG", "C.UTF-8",
                     "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                     "--ro-bind", "/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                     "--ro-bind", runtime, runtime]
    worker = Path(__file__).with_name("blind_worker.py").resolve()
    base, worker_path = case_dir.as_posix(), worker.as_posix()
    if wsl:
        base, worker_path = (
            subprocess.check_output(wsl + ["wslpath", "-a", path], encoding="utf-8").strip()
            for path in (base, worker_path)
        )
    for name in ["task.json", *files.values()]:
        path = case_dir / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("遥测文件必须是普通文件")
        command += ["--ro-bind", f"{base}/{name}", f"/case/{name}"]
    return command + ["--ro-bind", worker_path, "/blind_worker.py", "--remount-ro", "/",
                      "--chdir", "/case", "--", f"{runtime}/venv/bin/python", "-B"]


def query(case_dir, requests):
    result = subprocess.run(
        sandbox_command(case_dir) + ["/blind_worker.py"],
        input="".join(json.dumps(request) + "\n" for request in requests),
        capture_output=True, encoding="utf-8", errors="replace", timeout=180,
    )
    if result.returncode:
        raise RuntimeError(f"诊断进程退出，状态码 {result.returncode}")
    responses = [json.loads(line) for line in result.stdout.splitlines()]
    if len(responses) != len(requests):
        raise RuntimeError("诊断响应数量与请求不一致")
    return responses


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("case_dir", type=Path)
    args = parser.parse_args()
    requests = [json.loads(line) for line in sys.stdin]
    for response in query(args.case_dir, requests):
        print(json.dumps(response))
