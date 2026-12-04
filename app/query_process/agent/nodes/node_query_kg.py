"""查询图谱关系，并按主键取回对应的原始文档切片。"""

from neo4j.exceptions import DriverError, Neo4jError

from app.clients.milvus_utils import fetch_chunks_by_chunk_ids, get_milvus_client
from app.clients.neo4j_utils import find_chunk_ids, graph_enabled
from app.conf.milvus_config import milvus_config
from app.core.logger import logger
from app.query_process.agent.state import QueryGraphState
from app.utils.task_utils import add_running_task, add_done_task


def node_query_kg(state: QueryGraphState) -> dict:
    if not graph_enabled():
        return {"kg_chunks": []}

    session_id, is_stream = state["session_id"], state.get("is_stream")
    add_running_task(session_id, "node_query_kg", is_stream)
    try:
        collection = milvus_config.chunks_collection
        question = state.get("rewritten_query") or state.get("original_query", "")
        chunk_ids = find_chunk_ids(collection, state.get("item_names") or [], question)
        if not chunk_ids:
            return {"kg_chunks": []}
        docs = fetch_chunks_by_chunk_ids(get_milvus_client(), collection, chunk_ids)
        by_id = {str(doc["chunk_id"]): doc for doc in docs if "chunk_id" in doc}
        return {"kg_chunks": [by_id[str(chunk_id)] for chunk_id in chunk_ids if str(chunk_id) in by_id]}
    except (DriverError, Neo4jError, ValueError) as error:
        logger.warning("知识图谱检索暂不可用（{}）", type(error).__name__)
        return {"kg_chunks": []}
    finally:
        add_done_task(session_id, "node_query_kg", is_stream)
