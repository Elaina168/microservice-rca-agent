"""以已下载的固定 BGE 检查点生成 Runbook 索引，不在服务启动时下载。"""
import argparse
import hashlib
import json
from pathlib import Path

from app.rag.index import (
    EMBEDDING_CHECKPOINT_SHA256,
    EMBEDDING_DIM,
    EMBEDDING_MODEL,
    EMBEDDING_REVISION,
    REPLAY_QUERY,
    REPLAY_QUERY_PREFIX,
    _corpus_sha,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkpoint", type=Path, help="固定修订版本的 Hugging Face 本地目录")
    args = parser.parse_args()
    with (args.checkpoint / "model.safetensors").open("rb") as source:
        sha = hashlib.file_digest(source, "sha256").hexdigest()
    if sha != EMBEDDING_CHECKPOINT_SHA256:
        parser.error("权重文件 SHA-256 与 BGE 固定版本不一致")

    import torch
    import transformers
    from transformers import AutoModel, AutoTokenizer

    data = Path(__file__).resolve().parent
    docs = json.loads((data / "corpus.json").read_text(encoding="utf-8"))
    entries = {
        c["chunk_id"]: f"{d['title']}：{c['section_title']}\n{c['text']}"
        for d in docs
        for c in d["chunks"]
    }
    texts = [*entries.values(), REPLAY_QUERY_PREFIX + REPLAY_QUERY]
    tokenizer = AutoTokenizer.from_pretrained(args.checkpoint, local_files_only=True)
    model = AutoModel.from_pretrained(args.checkpoint, local_files_only=True, use_safetensors=True).eval()
    torch.set_num_threads(2)
    vectors = []
    with torch.inference_mode():
        for start in range(0, len(texts), 8):
            encoded = tokenizer(
                texts[start:start + 8], padding=True, truncation=True, max_length=512, return_tensors="pt",
            )
            hidden = model(**encoded).last_hidden_state[:, 0]
            vectors.extend(torch.nn.functional.normalize(hidden, p=2, dim=1).tolist())

    seed = {
        "model": EMBEDDING_MODEL,
        "dimensions": EMBEDDING_DIM,
        "revision": EMBEDDING_REVISION,
        "checkpoint_sha256": sha,
        "corpus_sha256": _corpus_sha(docs),
        "pooling": "cls_l2",
        "max_length": 512,
        "torch_version": torch.__version__,
        "transformers_version": transformers.__version__,
        "replay": {
            "case_id": "re2-tt-0009",
            "query": REPLAY_QUERY,
            "query_prefix": REPLAY_QUERY_PREFIX,
            "vector": [round(value, 9) for value in vectors[-1]],
        },
        "vectors": {key: [round(value, 9) for value in row] for key, row in zip(entries, vectors[:-1], strict=True)},
    }
    (data / "embeddings.json").write_text(
        json.dumps(seed, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n", encoding="utf-8",
    )
    print(f"已生成 {len(entries)} 个条款和 1 个演示查询的 {EMBEDDING_DIM} 维向量")


if __name__ == "__main__":
    main()
