"""仅用盲测案例计算 Phase 0 的描述性证据。"""
import argparse
import csv
import json
from pathlib import Path
import subprocess
import sys


if sys.argv[0] != "-":
    from blind_case import sandbox_command

    parser = argparse.ArgumentParser()
    parser.add_argument("case_dir", type=Path)
    args = parser.parse_args()
    source = Path(__file__).read_text(encoding="utf-8")
    completed = subprocess.run(
        sandbox_command(args.case_dir) + ["-"],
        input=source, encoding="utf-8", check=True,
    )
    sys.exit(completed.returncode)

import pandas as pd

task = json.loads(Path("task.json").read_text(encoding="utf-8"))
inject = task["inject_time"]
window = task["standard_window"]
start, end = window["start"], window["end"]
evidence = {"case_id": task["case_id"], "inject": inject, "window": window, "csv": {}}
for name in task["files"].values():
    if not name.endswith(".csv"):
        continue
    with open(name, encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        evidence["csv"][name] = {"columns": reader.fieldnames, "first": {
            key: value for key, value in next(reader).items()
            if key in ("time", "timestamp", "startTime", "startTimeMillis", "duration")
        }}

metrics = pd.read_csv("metrics.csv")
frames = [metrics[metrics.time.between(start, inject - 1)],
          metrics[metrics.time.between(inject, end - 1)]]
evidence["metrics_window"] = {
    "rows": [len(frame) for frame in frames],
    "range": [int(metrics.time.min()), int(metrics.time.max())],
    "steps": metrics.time.diff().value_counts().head(4).to_dict(),
}
for name in ("logts.csv", "tracets_lat.csv", "tracets_err.csv"):
    times = pd.read_csv(name, usecols=["time"]).time
    evidence["csv"][name]["steps"] = times.diff().value_counts().head(4).to_dict()

for suffix in ("cpu", "mem", "diskio", "socket", "error", "latency-90"):
    columns = metrics.filter(regex=f"_{suffix}$").columns
    before, after = [frame[columns].quantile([0.5, 0.95]) for frame in frames]
    score = ((after.loc[0.95] - before.loc[0.95]) /
             before.loc[0.95].where(before.loc[0.95] > 0))
    rankings = score.nlargest(5).index
    evidence.setdefault("metrics", {})[suffix] = [
        [column, float(before.loc[0.95, column]), float(after.loc[0.95, column]),
         round(float(score[column]), 3)]
        for column in rankings if pd.notna(score[column])
    ]

logs = pd.read_csv("logs.csv", usecols=["timestamp", "container_name", "level", "error"])
log_seconds = logs.timestamp // 10**9
evidence["logs_range"] = [int(log_seconds.min()), int(log_seconds.max())]
evidence["log_level_counts"] = logs.level.value_counts(dropna=False).head(10).to_dict()
evidence["log_vocab_diff"] = sorted(set(logs.container_name.dropna()) - set(task["candidate_services"]))
logs = logs[log_seconds.between(start, end - 1)].copy()
logs["after"] = logs.timestamp >= inject * 10**9
flags = logs.level.astype("string").str.lower().isin(["error", "fatal"]) | logs.error.eq(True)
evidence["log_errors"] = logs[flags].groupby(["container_name", "after"]).size().reset_index(
    name="n").sort_values("n", ascending=False).head(12).to_dict("records")

spans = pd.read_csv("traces.csv", dtype={"traceID": str, "spanID": str, "parentSpanID": str})
spans.insert(0, "row", spans.index + 2)
spans["end"] = spans.startTime + spans.duration
spans["after"] = spans.startTime >= inject * 10**6
has_parent = spans.parentSpanID.notna()
keys = ["traceID", "spanID"]
dup = spans.duplicated(keys, keep=False)
unique = spans[~dup & spans[keys].notna().all(axis=1)]
parents = unique[["traceID", "spanID", "serviceName", "startTime", "end"]].rename(columns={
    "spanID": "parentSpanID", "serviceName": "caller", "startTime": "parent_start", "end": "parent_end",
})
links = spans[has_parent & ~dup & spans.traceID.notna()].merge(
    parents, on=["traceID", "parentSpanID"], validate="many_to_one")
contained = (links.startTime >= links.parent_start) & (links.end <= links.parent_end)
roots = spans[~has_parent]
root_counts = roots.groupby("traceID").size()
unlinked = spans[has_parent & ~spans.row.isin(links.row)].traceID.dropna()
incomplete = set(unlinked) | set(spans.loc[dup, "traceID"].dropna()) | set(root_counts[root_counts != 1].index)
rooted = set(root_counts.index) - incomplete
evidence["span_quality"] = {
    "rows": len(spans),
    "range_s": [int(spans.startTime.min()) // 10**6, int(spans.startTime.max()) // 10**6],
    "missing": spans[["traceID", "spanID", "parentSpanID", "startTime", "startTimeMillis",
                      "duration", "statusCode"]].isna().sum().to_dict(),
    "status": spans.statusCode.value_counts().head(10).to_dict(),
    "nonpositive_duration": int((spans.duration <= 0).sum()),
    "duplicate_key_rows": int(dup.sum()),
    "trace_count": int(spans.traceID.nunique()),
    "rooted_without_unresolved_link": len(rooted),
    "exact_parent_rows": len(links),
    "contained_rows": int(contained.sum()),
    "matching_ms": int((spans.startTime // 1000 == spans.startTimeMillis).sum()),
    "services_outside_candidates": sorted(set(spans.serviceName.dropna()) - set(task["candidate_services"])),
}
selected = spans[spans.startTime.between(start * 10**6, end * 10**6 - 1)]
evidence["span_window_counts"] = selected.after.value_counts().to_dict()
evidence["edges"] = links[links.caller != links.serviceName].groupby(
    ["caller", "serviceName"]).size().nlargest(10).reset_index(name="n").to_dict("records")

profile = (selected.groupby(["serviceName", "operationName", "after"]).duration
           .agg(n="size", p50="median", p95=lambda values: values.quantile(0.95)).unstack("after"))
if set(selected.after) == {True, False}:
    profile = profile[(profile["n"][False] >= 10) & (profile["n"][True] >= 10)]
    delta = profile["p95"][True] - profile["p95"][False]
    evidence["operations"] = [
        [service, operation, int(row["n"][False]), int(row["n"][True]),
         round(row["p95"][False] / 1000, 2), round(row["p95"][True] / 1000, 2)]
        for (service, operation), row in profile.loc[delta.nlargest(19).index].iterrows()
    ]

entry = selected[selected.serviceName == "ts-ui-dashboard"]
evidence["dashboard_spans"] = int((spans.serviceName == "ts-ui-dashboard").sum())
evidence["entry_roots_in_window"] = entry[entry.parentSpanID.isna()].after.value_counts().to_dict()
evidence["root_services_in_window"] = selected[selected.parentSpanID.isna()].serviceName.value_counts().to_dict()
for service, operation, _, _, _, duration in evidence["operations"][:10]:
    sample = selected[selected.after & selected.serviceName.eq(service) & selected.operationName.eq(operation)]
    span = sample.loc[(sample.duration - duration * 1000).abs().idxmin()]
    tree = spans[spans.traceID == span.traceID]
    children = tree[tree.parentSpanID == span.spanID]
    fields = ["row", "serviceName", "operationName", "spanID", "parentSpanID", "startTime", "duration"]
    evidence.setdefault("slow_operations", []).append({
        "trace": span.traceID, "row": int(span.row), "span": span.spanID,
        "service": service, "operation": operation, "ms": float(span.duration) / 1000,
        "n_spans": len(tree), "root": tree[tree.parentSpanID.isna()][fields].fillna("").to_dict("records"),
        "structurally_rooted": span.traceID in rooted,
        "direct": children.nlargest(5, "duration")[fields].fillna("").to_dict("records"),
        "longest": tree.nlargest(10, "duration")[fields].fillna("").to_dict("records"),
    })

print(json.dumps(evidence, ensure_ascii=True))
