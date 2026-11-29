"""宿主机侧 Bubblewrap 只读进程管理、超长结果预算裁剪与证据回查入口。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from queue import Empty, Queue
import subprocess
import threading
import time
from typing import Any, Optional

from app.models import EvidenceItem, RawEvidenceSlice

WHITELIST_FILES: dict[str, str] = {
    "metrics": "metrics.csv",
    "metrics_raw": "metrics_raw.csv",
    "logs": "logs.csv",
    "logts": "logts.csv",
    "traces": "traces.csv",
    "tracets_err": "tracets_err.csv",
    "tracets_lat": "tracets_lat.csv",
    "log_templates": "log_templates.json",
}

ALLOWED_TASK_KEYS = {
    "schema_version",
    "case_id",
    "dataset",
    "system",
    "inject_time",
    "standard_window",
    "files",
    "candidate_services",
    "candidate_indicators",
    "answer_format",
}


def build_sandbox_command(
    case_dir: Path,
    *,
    runtime: Optional[str] = None,
    wsl_distro: Optional[str] = None,
    timeout_s: Optional[float] = None,
    worker_script: Optional[Path] = None,
) -> list[str]:
    """校验匿名案例目录并构造严格的 Bubblewrap 只读挂载命令。"""
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    resolved_case = Path(case_dir).resolve(strict=True)
    metadata = resolved_case / "task.json"
    if metadata.is_symlink() or not metadata.is_file():
        raise ValueError("任务文件必须是普通文件")

    task = json.loads(metadata.read_text(encoding="utf-8"))
    files = task.get("files")
    if (
        not isinstance(files, dict)
        or set(task.keys()) - ALLOWED_TASK_KEYS
        or task.get("case_id") != resolved_case.name
        or set(files.keys()) - set(WHITELIST_FILES.keys())
        or any(WHITELIST_FILES[key] != name for key, name in files.items())
    ):
        raise ValueError("无效的匿名任务清单")

    distro = wsl_distro or os.environ.get("RCA_PHASE0_WSL_DISTRO", "Ubuntu-22.04")
    rt = runtime or os.environ.get("RCA_PHASE0_RUNTIME", "/home/elaina/.cache/rca-phase0-runtime")
    wsl_prefix = ["wsl.exe", "-d", distro, "--"] if os.name == "nt" else []

    worker = (Path(worker_script) if worker_script is not None else Path(__file__).with_name("sandbox_worker.py")).resolve(strict=True)
    guest_worker = f"/{worker.name}"
    base_path, worker_path = resolved_case.as_posix(), worker.as_posix()
    if wsl_prefix:
        base_path = subprocess.check_output(
            wsl_prefix + ["wslpath", "-a", base_path], encoding="utf-8",
            timeout=None if deadline is None else max(0.0, deadline - time.monotonic()),
        ).strip()
        worker_path = subprocess.check_output(
            wsl_prefix + ["wslpath", "-a", worker_path], encoding="utf-8",
            timeout=None if deadline is None else max(0.0, deadline - time.monotonic()),
        ).strip()

    cmd = wsl_prefix + [
        "bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--clearenv",
        "--setenv",
        "OPENBLAS_NUM_THREADS",
        "1",
        "--setenv",
        "LANG",
        "C.UTF-8",
        "--ro-bind",
        "/usr",
        "/usr",
        "--ro-bind",
        "/lib",
        "/lib",
        "--ro-bind",
        "/lib64",
        "/lib64",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--ro-bind",
        rt,
        rt,
    ]
    for name in ["task.json", *files.values()]:
        host_file = resolved_case / name
        if host_file.is_symlink() or not host_file.is_file():
            raise ValueError("遥测文件必须是普通文件")
        cmd += ["--ro-bind", f"{base_path}/{name}", f"/case/{name}"]

    cmd += [
        "--ro-bind",
        worker_path,
        guest_worker,
        "--remount-ro",
        "/",
        "--chdir",
        "/case",
        "--",
        f"{rt}/venv/bin/python",
        "-B",
        guest_worker,
    ]
    return cmd


def truncate_tool_result(result: dict[str, Any], max_chars: int = 6000) -> dict[str, Any]:
    """按字符预算裁剪超长工具输出，同时完整保留所有 locator 与 evidence_id 可回查字段。"""
    capped = copy.deepcopy(result)

    def _size(obj: Any) -> int:
        return len(json.dumps(obj, default=str, ensure_ascii=False))

    while _size(capped) > max_chars:
        list_fields = [
            (key, val)
            for key, val in capped.items()
            if isinstance(val, list) and len(val) > 1 and key != "missing_evidence_notes"
        ]
        if list_fields:
            biggest_key, biggest_list = max(list_fields, key=lambda kv: _size(kv[1]))
            new_len = max(1, len(biggest_list) // 2)
            capped[biggest_key] = biggest_list[:new_len]
            capped["truncated"] = True
            capped["truncated_field"] = biggest_key
            continue

        # 若列表已压至单元素仍超预算，裁剪 metrics_by_service 字典
        if isinstance(capped.get("metrics_by_service"), dict) and len(capped["metrics_by_service"]) > 5:
            keys = list(capped["metrics_by_service"].keys())
            capped["metrics_by_service"] = {k: capped["metrics_by_service"][k] for k in keys[: len(keys) // 2]}
            capped["truncated"] = True
            capped["truncated_field"] = "metrics_by_service"
            continue
        break
    return capped


class CaseSandboxSession:
    """面向单次诊断运行的长连接只读沙箱会话（单案绑定，不可中途切换案例）。"""

    def __init__(
        self,
        case_dir: Path,
        *,
        runtime: Optional[str] = None,
        wsl_distro: Optional[str] = None,
        timeout_s: int = 180,
        max_chars: int = 6000,
    ) -> None:
        self.case_dir = Path(case_dir).resolve(strict=True)
        self.runtime = runtime
        self.wsl_distro = wsl_distro
        self.timeout_s = timeout_s
        self.max_chars = max_chars
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()

    def __enter__(self) -> "CaseSandboxSession":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def start(self, timeout_s: float) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        cmd = build_sandbox_command(
            self.case_dir,
            runtime=self.runtime,
            wsl_distro=self.wsl_distro,
            timeout_s=timeout_s,
        )
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
            proc.wait(timeout=5)

    def _send_raw(self, payload: dict[str, Any], timeout_s: Optional[float] = None) -> dict[str, Any]:
        deadline = time.monotonic() + min(self.timeout_s, timeout_s if timeout_s is not None else self.timeout_s)
        with self._lock:
            available = deadline - time.monotonic()
            if available <= 0:
                raise TimeoutError("沙箱查询超时")
            try:
                self.start(available)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("沙箱启动超时") from exc
            assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
            proc = self._proc
            wire = json.dumps(payload, ensure_ascii=False) + "\n"
            received: Queue[str | OSError | ValueError] = Queue(maxsize=1)

            # 管道读写放到单次查询线程，预算到期后终止进程并解除阻塞。
            def exchange() -> None:
                try:
                    proc.stdin.write(wire)
                    proc.stdin.flush()
                    received.put(proc.stdout.readline())
                except (OSError, ValueError) as exc:
                    received.put(exc)

            threading.Thread(target=exchange, daemon=True).start()
            try:
                line = received.get(timeout=max(0.0, deadline - time.monotonic()))
            except Empty as exc:
                proc.kill()
                self.close()
                raise TimeoutError("沙箱查询超时") from exc
            if isinstance(line, (OSError, ValueError)):
                self.close()
                raise RuntimeError("沙箱进程通信异常") from line
            if not line:
                rc = self._proc.poll()
                self.close()
                raise RuntimeError(f"诊断沙箱进程意外退出（状态码 {rc}）")
            return json.loads(line)

    def call_tool(
        self, tool_name: str, args: dict[str, Any], *,
        timeout_s: Optional[float] = None, truncate: bool = True,
    ) -> dict[str, Any]:
        """在隔离沙箱内执行单个只读调查工具并按预算裁剪输出。"""
        raw = self._send_raw({"op": "tool", "tool": tool_name, "args": args}, timeout_s=timeout_s)
        if "error" in raw or not truncate:
            return raw
        if tool_name == "rank_anomalies" and raw.get("modality") == "metrics":
            raw["service_ranks"] = raw["service_ranks"][:len(raw["ranked"])]
        return truncate_tool_result(raw, max_chars=self.max_chars)

    def lookup(self, evidence: EvidenceItem) -> dict[str, Any]:
        """在隔离沙箱内按 EvidenceItem 的定位器回查原始片段。"""
        return self._send_raw(
            {
                "op": "lookup",
                "locator": evidence.locator.model_dump(),
                "time_window": evidence.time_window.model_dump(),
                "service": evidence.service,
            }
        )


def query_case_once(
    case_dir: Path,
    requests: list[dict[str, Any]],
    *,
    runtime: Optional[str] = None,
    wsl_distro: Optional[str] = None,
    timeout_s: int = 180,
    max_chars: int = 6000,
) -> list[dict[str, Any]]:
    """单批执行只读工具请求并关闭沙箱进程。"""
    cmd = build_sandbox_command(case_dir, runtime=runtime, wsl_distro=wsl_distro)
    payload_lines = "".join(
        json.dumps({"op": "tool", "tool": req.get("tool"), "args": req.get("args")}, ensure_ascii=False) + "\n"
        if isinstance(req, dict) and set(req.keys()) == {"tool", "args"}
        else json.dumps({"op": "invalid"}, ensure_ascii=False) + "\n"
        for req in requests
    )
    completed = subprocess.run(
        cmd,
        input=payload_lines,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"诊断沙箱进程退出，状态码 {completed.returncode}")
    lines = [ln for ln in completed.stdout.split("\n") if ln.strip()]
    if len(lines) != len(requests):
        raise RuntimeError("诊断沙箱响应数量与请求数量不一致")
    outputs = []
    for ln in lines:
        parsed = json.loads(ln)
        outputs.append(parsed if "error" in parsed else truncate_tool_result(parsed, max_chars=max_chars))
    return outputs


def lookup_raw_evidence(
    case_dir: Path,
    run_id: str,
    evidence: EvidenceItem,
    *,
    runtime: Optional[str] = None,
    wsl_distro: Optional[str] = None,
    timeout_s: int = 180,
) -> RawEvidenceSlice:
    """供 API 调用的原始遥测回查入口（强制经过 Bubblewrap 单案隔离）。"""
    if evidence.case_id != Path(case_dir).name:
        raise ValueError("证据所属案例与目标案例不一致")
    cmd = build_sandbox_command(case_dir, runtime=runtime, wsl_distro=wsl_distro)
    req_line = json.dumps(
        {
            "op": "lookup",
            "locator": evidence.locator.model_dump(),
            "time_window": evidence.time_window.model_dump(),
            "service": evidence.service,
        },
        ensure_ascii=False,
    ) + "\n"
    completed = subprocess.run(
        cmd,
        input=req_line,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"证据回查沙箱退出，状态码 {completed.returncode}")
    lines = [ln for ln in completed.stdout.split("\n") if ln.strip()]
    if len(lines) != 1:
        raise RuntimeError("证据回查响应异常")
    data = json.loads(lines[0])
    if "error" in data:
        raise ValueError(data["error"])
    return RawEvidenceSlice(
        run_id=run_id,
        case_id=evidence.case_id,
        evidence=evidence,
        raw_file=data["raw_file"],
        records=data.get("records", []),
        window_stats=data.get("window_stats", {}),
        note=data.get("note"),
    )
