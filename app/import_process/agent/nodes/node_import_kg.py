"""从本次导入的切片提取带原文证据的商品关系。"""

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from openai import APITimeoutError
from pydantic import BaseModel, Field, ValidationError

from app.clients.neo4j_utils import graph_enabled, replace_item_relations
from app.conf.milvus_config import milvus_config
from app.core.load_prompt import load_prompt
from app.core.logger import logger
from app.import_process.agent.state import ImportGraphState
from app.import_process.task_progress import write_task_json
from app.lm.lm_utils import get_llm_client
from app.utils.task_utils import add_done_task, add_running_task


class Relation(BaseModel):
    chunk_id: str
    source: str = Field(min_length=1, max_length=200)
    predicate: str = Field(min_length=1, max_length=100)
    target: str = Field(min_length=1, max_length=200)
    evidence: str = Field(min_length=1)


class Extraction(BaseModel):
    relations: list[Any]


def extract_relations(chunks: list[dict], checkpoint: Path | None = None) -> list[dict]:
    llm = get_llm_client(json_mode=True, timeout=90, max_retries=1)
    cached = {}
    if checkpoint is not None and checkpoint.is_file():
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                cached = saved
        except (OSError, ValueError):
            logger.warning("图谱批次缓存无法读取，将重新抽取")

    def divide_batch(batch_chunks):
        middle = len(batch_chunks) // 2
        return extract_batch(batch_chunks[:middle]) + extract_batch(batch_chunks[middle:])

    def extract_batch(batch_chunks, divide_first=False):
        if divide_first and len(batch_chunks) > 3:
            return divide_batch(batch_chunks)
        batch = {str(chunk["chunk_id"]): chunk for chunk in batch_chunks}
        prompt = load_prompt("extract_kg_relations", chunks_json=json.dumps(list(batch.values()), ensure_ascii=False))
        try:
            response = llm.invoke(prompt)
            extraction = Extraction.model_validate_json(response.content)
        except (APITimeoutError, ValidationError):
            if len(batch_chunks) == 1:
                raise
            logger.warning("图谱请求超时或响应格式有误，缩小批次重试")
            return divide_batch(batch_chunks)
        relations = []
        for candidate in extraction.relations:
            try:
                fact = Relation.model_validate(candidate)
            except ValidationError:
                continue
            chunk = batch.get(fact.chunk_id)
            if chunk is None or not fact.evidence.strip() or fact.evidence not in chunk["content"]:
                continue
            source, predicate, target = (value.strip() for value in (fact.source, fact.predicate, fact.target))
            if source and predicate and target:
                relations.append({
                    "chunk_id": fact.chunk_id, "item_name": chunk["item_name"],
                    "source": source, "predicate": predicate, "target": target,
                })
        return relations

    batches = [chunks[offset:offset + 6] for offset in range(0, len(chunks), 6)]
    by_key = {",".join(str(chunk["chunk_id"]) for chunk in batch): batch for batch in batches}
    completed = {key: cached[key] for key in by_key if key in cached}
    resuming = bool(completed)
    failures = []
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = {
            executor.submit(extract_batch, batch, divide_first=resuming): key
            for key, batch in by_key.items() if key not in completed
        }
        for future in as_completed(pending):
            try:
                completed[pending[future]] = future.result()
            except Exception as error:
                failures.append(error)
                logger.warning("图谱批次抽取失败（{}）", type(error).__name__)
                continue
            if checkpoint is not None:
                write_task_json(checkpoint, completed)
            logger.info("图谱批次已完成 {}/{}", len(completed), len(by_key))
    if failures:
        raise failures[0]
    return [relation for key in by_key for relation in completed[key]]


def node_import_kg(state: ImportGraphState) -> dict:
    task_id = state["task_id"]
    if not graph_enabled():
        return {}
    add_running_task(task_id, "node_import_kg")
    source_chunks = [chunk for chunk in state.get("chunks", []) if chunk.get("item_name") and chunk.get("content")]
    if any(not chunk.get("chunk_id") for chunk in source_chunks):
        raise RuntimeError("Milvus 未返回完整切片 ID，无法导入图谱。")
    chunks = [
        {"chunk_id": str(chunk["chunk_id"]), "item_name": chunk["item_name"], "content": chunk["content"]}
        for chunk in source_chunks
    ]
    if chunks:
        local_dir = state.get("local_dir")
        checkpoint = Path(local_dir) / "graph-checkpoint.json" if local_dir else None
        relations = extract_relations(chunks, checkpoint)
        replace_item_relations(
            milvus_config.chunks_collection, sorted({chunk["item_name"] for chunk in chunks}), relations,
        )
    add_done_task(task_id, "node_import_kg")
    return {}
