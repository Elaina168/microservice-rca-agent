"""Runbook 28+8 题四路检索消融评测脚本（基于真实 PostgreSQL 16 + pgvector）。

同口径对比 4 组配置：
1. lexical_only: PostgreSQL jieba 分词 + tsvector / ts_rank_cd
2. vector_only:  PostgreSQL pgvector <=> 余弦相似度（固定 BAAI/bge-small-zh-v1.5 512 维）
3. hybrid_rrf:   PG 全文 + pgvector 双路并行 + RRF (k=60)
4. hybrid_rrf_rerank: Hybrid RRF + 确定性词项覆盖/标题加权精排（并验证超时异常降级）

评测严格拆分：
- 28 道可回答题：Recall@3、Recall@5、MRR@5、误拒率（false_refusal_rate）、平均检索耗时
- 8 道超范围题：正确拒答率（true_refusal_rate）
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import statistics
import sys
import time
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.rag.index import (
    EMBEDDING_MODEL,
    EMBEDDING_REVISION,
    REPLAY_QUERY_PREFIX,
    RunbookIndex,
    _tokens,
)


def encode_queries_with_bge(checkpoint: Path, queries: list[str]) -> list[list[float]]:
    """使用与语料完全一致的固定 BGE 检查点为全部评测查询编码 512 维向量。"""
    import torch
    from transformers import AutoModel, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(checkpoint, local_files_only=True)
    model = AutoModel.from_pretrained(checkpoint, local_files_only=True, use_safetensors=True).eval()
    torch.set_num_threads(2)
    texts = [REPLAY_QUERY_PREFIX + q for q in queries]
    vectors: list[list[float]] = []
    with torch.inference_mode():
        for start in range(0, len(texts), 8):
            encoded = tokenizer(
                texts[start:start + 8],
                padding=True,
                truncation=True,
                max_length=512,
                return_tensors="pt",
            )
            hidden = model(**encoded).last_hidden_state[:, 0]
            normed = torch.nn.functional.normalize(hidden, p=2, dim=1)
            vectors.extend([[round(float(v), 9) for v in row] for row in normed.tolist()])
    return vectors


def lexical_overlap_reranker(query: str, rows: list[dict[str, Any]]) -> list[float]:
    """轻量确定性词项覆盖 + 标题匹配精排器（无外部 GPU 依赖，用于诚实对照精排收益与耗时）。"""
    q_tokens = set(_tokens(query))
    scores: list[float] = []
    for row in rows:
        title_tokens = set(_tokens(f"{row['doc_title']} {row['section_title']}"))
        body_tokens = set(_tokens(row["text"]))
        all_tokens = title_tokens | body_tokens
        cov_all = len(q_tokens & all_tokens) / max(len(q_tokens), 1)
        cov_title = len(q_tokens & title_tokens) / max(len(q_tokens), 1)
        vec = float(row.get("vector_score") or 0.0)
        rrf = float(row.get("rrf_score") or 0.0)
        scores.append(0.55 * vec + 0.25 * cov_title + 0.20 * cov_all + 2.0 * rrf)
    return scores


def is_refused(config_name: str, chunks: list[dict[str, Any]]) -> bool:
    """按各检索通道的透明阈值判断查询是否超出 Runbook 语料覆盖范围。"""
    if not chunks:
        return True
    top = chunks[0]
    lex = float(top.get("lexical_score") or 0.0)
    vec = float(top.get("vector_score") or 0.0)
    if config_name == "lexical_only":
        return lex < 0.06
    if config_name == "vector_only":
        return vec < 0.62
    # hybrid_rrf / hybrid_rrf_rerank：语义相似度低于阈值且词法分数微弱时拒答
    return vec < 0.62 and lex < 0.12


def evaluate_all(dsn: str, eval_set: dict[str, Any], query_vectors: dict[str, list[float]]) -> dict[str, Any]:
    index = RunbookIndex(dsn)
    index.setup()

    # 额外验证一次 Reranker 异常降级机制
    def _boom(_q, _rows):
        raise TimeoutError("simulated rerank timeout")

    sample_q = eval_set["queries"][0]
    degrade_res = index.search(
        sample_q["query"],
        fault_type=None,
        limit=5,
        strategy="hybrid",
        query_embedding=query_vectors[sample_q["id"]],
        reranker=_boom,
    )
    assert degrade_res["rerank_degraded"] is True and len(degrade_res["chunks"]) == 5

    configs = [
        ("lexical_only", "lexical_only", None, "PostgreSQL jieba + tsvector / ts_rank_cd"),
        ("vector_only", "vector_only", None, f"pgvector 余弦检索（{EMBEDDING_MODEL} 512维）"),
        ("hybrid_rrf", "hybrid", None, "PG 全文 + pgvector 双路并行 + RRF (k=60)"),
        ("hybrid_rrf_rerank", "hybrid", lexical_overlap_reranker, "Hybrid RRF + 确定性标题/词项覆盖精排（含超时降级）"),
    ]

    answerable = [q for q in eval_set["queries"] if q["answerable"]]
    out_of_scope = [q for q in eval_set["queries"] if not q["answerable"]]

    results: dict[str, Any] = {}
    for cfg_name, strategy, reranker, desc in configs:
        r3_hits = 0
        r5_hits = 0
        recall3_sum = 0.0
        recall5_sum = 0.0
        mrr_sum = 0.0
        false_refusals = 0
        true_refusals = 0
        latencies_ms: list[float] = []
        per_query: list[dict[str, Any]] = []

        for q in answerable:
            expected = set(q["expected_chunk_ids"])
            t0 = time.perf_counter()
            res = index.search(
                q["query"],
                fault_type=None,
                limit=5,
                strategy=strategy,
                query_embedding=query_vectors[q["id"]] if strategy != "lexical_only" else None,
                reranker=reranker,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            latencies_ms.append(dt_ms)
            chunks = res["chunks"]
            refused = is_refused(cfg_name, chunks)
            if refused:
                false_refusals += 1
            returned_ids = [c["chunk_id"] for c in chunks]
            # Recall 按题计算相关条款找回比例；任意命中单独计入 Hit@K。
            recall3 = len(expected & set(returned_ids[:3])) / len(expected) if not refused else 0.0
            recall5 = len(expected & set(returned_ids[:5])) / len(expected) if not refused else 0.0
            recall3_sum += recall3
            recall5_sum += recall5
            if recall3:
                r3_hits += 1
            if recall5:
                r5_hits += 1
            rr = 0.0
            if not refused:
                for rank, cid in enumerate(returned_ids[:5], start=1):
                    if cid in expected:
                        rr = 1.0 / rank
                        break
            mrr_sum += rr
            per_query.append({
                "id": q["id"],
                "category": q["category"],
                "answerable": True,
                "refused": refused,
                "top3_hit": bool(recall3),
                "top5_hit": bool(recall5),
                "recall_at_3": round(recall3, 4),
                "recall_at_5": round(recall5, 4),
                "rr": round(rr, 4),
                "top3_ids": returned_ids[:3],
                "top5_ids": returned_ids[:5],
                "top1_vector": chunks[0].get("vector_score") if chunks else None,
                "top1_lexical": chunks[0].get("lexical_score") if chunks else None,
                "latency_ms": round(dt_ms, 2),
            })

        for q in out_of_scope:
            t0 = time.perf_counter()
            res = index.search(
                q["query"],
                fault_type=None,
                limit=5,
                strategy=strategy,
                query_embedding=query_vectors[q["id"]] if strategy != "lexical_only" else None,
                reranker=reranker,
            )
            dt_ms = (time.perf_counter() - t0) * 1000.0
            chunks = res["chunks"]
            refused = is_refused(cfg_name, chunks)
            if refused:
                true_refusals += 1
            per_query.append({
                "id": q["id"],
                "category": q["category"],
                "answerable": False,
                "refused": refused,
                "top1_id": chunks[0]["chunk_id"] if chunks else None,
                "top1_vector": chunks[0].get("vector_score") if chunks else None,
                "top1_lexical": chunks[0].get("lexical_score") if chunks else None,
                "latency_ms": round(dt_ms, 2),
            })

        n_ans = len(answerable)
        n_oos = len(out_of_scope)
        results[cfg_name] = {
            "description": desc,
            "answerable_total": n_ans,
            "hit_at_3_count": r3_hits,
            "recall_at_3": round(recall3_sum / n_ans, 4),
            "hit_at_5_count": r5_hits,
            "recall_at_5": round(recall5_sum / n_ans, 4),
            "mrr_at_5": round(mrr_sum / n_ans, 4),
            "false_refusals": false_refusals,
            "false_refusal_rate": round(false_refusals / n_ans, 4),
            "out_of_scope_total": n_oos,
            "true_refusals": true_refusals,
            "true_refusal_rate": round(true_refusals / n_oos, 4),
            "latency_mean_ms": round(statistics.mean(latencies_ms), 2),
            "latency_p95_ms": round(sorted(latencies_ms)[int(0.95 * (len(latencies_ms) - 1))], 2),
            "per_query": per_query,
        }

    # 按真实指标给出默认策略决定
    rrf = results["hybrid_rrf"]
    rrk = results["hybrid_rrf_rerank"]
    keep_rerank = (rrk["mrr_at_5"] > rrf["mrr_at_5"] + 0.01) or (rrk["recall_at_3"] > rrf["recall_at_3"] + 0.02)
    decision_note = (
        f"Hybrid RRF+精排 MRR@5={rrk['mrr_at_5']} vs Hybrid RRF={rrf['mrr_at_5']}，"
        f"Recall@3={rrk['recall_at_3']} vs {rrf['recall_at_3']}；"
        + ("精排达到预设收益阈值，保留为可选精排策略。" if keep_rerank else "精排未达到预设收益阈值，默认保留双路 Hybrid RRF（精排按需开启并在异常时自动降级原序）。")
    )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dataset_version": eval_set["dataset_version"],
        "embedding_model": EMBEDDING_MODEL,
        "embedding_revision": EMBEDDING_REVISION,
        "answerable_total": len(answerable),
        "out_of_scope_total": len(out_of_scope),
        "recall_definition": "macro_average_over_answerable_queries_with_refusals_as_zero",
        "rerank_degradation_verified": True,
        "default_strategy_decision": "hybrid_rrf_rerank" if keep_rerank else "hybrid_rrf",
        "decision_rationale": decision_note,
        "configs": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval-set", type=Path, default=Path(__file__).with_name("runbook_eval_set.json"))
    parser.add_argument("--checkpoint", type=Path, default=None, help="本地固定 BGE 检查点目录")
    parser.add_argument("--query-vectors-out", type=Path, default=None, help="仅编码并输出查询向量 JSON（便于跨环境运行）")
    parser.add_argument("--query-vectors-in", type=Path, default=None, help="读取已编码的查询向量 JSON")
    parser.add_argument("--dsn", type=str, default=os.environ.get("RCA_DATABASE_URL"))
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent / "phase4-results" / "rag-eval-summary.json",
    )
    args = parser.parse_args()

    eval_set = json.loads(args.eval_set.read_text(encoding="utf-8"))
    queries = eval_set["queries"]

    if args.query_vectors_out is not None:
        if args.checkpoint is None:
            parser.error("编码查询向量必须指定 --checkpoint")
        vecs = encode_queries_with_bge(args.checkpoint, [q["query"] for q in queries])
        mapping = {q["id"]: vec for q, vec in zip(queries, vecs, strict=True)}
        args.query_vectors_out.parent.mkdir(parents=True, exist_ok=True)
        args.query_vectors_out.write_text(
            json.dumps(mapping, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8"
        )
        print(f"已编码 {len(mapping)} 条评测查询向量至 {args.query_vectors_out}")
        return

    if args.query_vectors_in is not None:
        query_vectors = json.loads(args.query_vectors_in.read_text(encoding="utf-8"))
    elif args.checkpoint is not None:
        vecs = encode_queries_with_bge(args.checkpoint, [q["query"] for q in queries])
        query_vectors = {q["id"]: vec for q, vec in zip(queries, vecs, strict=True)}
    else:
        parser.error("必须提供 --checkpoint 或 --query-vectors-in")

    if not args.dsn:
        parser.error("必须通过 --dsn 或 RCA_DATABASE_URL 提供真实 PostgreSQL 16 + pgvector 连接串")

    summary = evaluate_all(args.dsn, eval_set, query_vectors)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, m in summary["configs"].items():
        print(
            f"{name:18s} | R@3={m['recall_at_3']:.2%} R@5={m['recall_at_5']:.2%} "
            f"Hit@3={m['hit_at_3_count']}/{m['answerable_total']} Hit@5={m['hit_at_5_count']}/{m['answerable_total']} "
            f"MRR@5={m['mrr_at_5']:.4f} | false_ref={m['false_refusals']}/{m['answerable_total']} "
            f"true_ref={m['true_refusals']}/{m['out_of_scope_total']} | mean={m['latency_mean_ms']}ms"
        )
    print("DECISION:", summary["decision_rationale"])


if __name__ == "__main__":
    main()
