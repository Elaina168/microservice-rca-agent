import argparse
from collections import Counter, defaultdict
from hashlib import sha256
import json
from pathlib import Path


def split_cases(answers):
    groups = defaultdict(list)
    for answer in answers:
        groups[(answer["service"], answer["fault"])].append(answer["case_id"])
    if len({row["case_id"] for row in answers}) != len(answers):
        raise ValueError("案例 ID 重复")

    by_fault = defaultdict(list)
    for service, fault in groups:
        by_fault[fault].append(service)

    partitions = {"dev": [], "test": []}
    representatives = []
    for fault, services in sorted(by_fault.items()):
        ordered = sorted(services, key=lambda service: sha256(
            f"re2-tt-phase0-v1:{service}:{fault}".encode("utf-8")
        ).hexdigest())
        test_count = max(1, (len(ordered) + 2) // 5) if len(ordered) > 1 else 0
        dev_services, test_services = ordered[test_count:], ordered[:test_count]
        representatives.append(min(case_id for service in dev_services
                                   for case_id in groups[service, fault]))
        for name, group_services in (("dev", dev_services), ("test", test_services)):
            partitions[name].extend((service, fault) for service in group_services)

    manifest = {"dataset": "re2-tt"}
    for name, group_keys in partitions.items():
        ids = sorted(case_id for key in group_keys for case_id in groups[key])
        counts = Counter()
        for service, fault in group_keys:
            counts[fault] += len(groups[service, fault])
        manifest[name] = {
            "n_cases": len(ids),
            "n_groups": len(group_keys),
            "fault_counts": {fault: counts[fault] for fault in sorted(by_fault)},
            "case_ids": ids,
        }

    return manifest, sorted(representatives)[:5]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--answers", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--blind-selection", type=Path, required=True)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.answers.read_text(encoding="utf-8").splitlines()]
    manifest, selected = split_cases(rows)
    if len(selected) != 5:
        raise ValueError("开发集不足五种可供预选的故障类型")
    args.out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    args.blind_selection.write_text(json.dumps(selected, indent=2) + "\n", encoding="utf-8")

