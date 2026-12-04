"""读写由掌柜智库从文档切片抽取的关系。"""

import os
from functools import lru_cache

from dotenv import load_dotenv
from neo4j import Driver, GraphDatabase

load_dotenv()


def graph_enabled() -> bool:
    return os.getenv("NEO4J_ENABLED", "false").strip().lower() in ("true", "1")


@lru_cache(maxsize=1)
def get_neo4j_driver() -> Driver:
    uri, username, password = (os.getenv(key) for key in ("NEO4J_URI", "NEO4J_USERNAME", "NEO4J_PASSWORD"))
    if not (uri and username and password):
        raise ValueError("请配置 NEO4J_URI、NEO4J_USERNAME、NEO4J_PASSWORD。")
    return GraphDatabase.driver(
        uri, auth=(username, password), connection_timeout=5, max_transaction_retry_time=5
    )


def replace_item_relations(collection: str, item_names: list[str], relations: list[dict]) -> None:
    """在同一 Neo4j 事务中替换该集合本次导入的商品关系。"""
    def replace(tx):
        tx.run(
            """
            MATCH ()-[r:KB_RELATION]->()
            WHERE r.collection = $collection AND r.item_name IN $item_names
            DELETE r
            """,
            collection=collection, item_names=item_names,
        ).consume()
        tx.run(
            """
            UNWIND $relations AS row
            MERGE (source:KbEntity {name: row.source})
            MERGE (target:KbEntity {name: row.target})
            MERGE (source)-[:KB_RELATION {
                collection: $collection, item_name: row.item_name,
                chunk_id: row.chunk_id, predicate: row.predicate
            }]->(target)
            """,
            collection=collection, relations=relations,
        ).consume()

    with get_neo4j_driver().session(database=os.getenv("NEO4J_DATABASE") or "neo4j") as session:
        session.execute_write(replace)


def find_chunk_ids(collection: str, item_names: list[str], question: str) -> list[str]:
    """按商品缩小范围，优先返回问题命中实体或关系的切片。"""
    records, _, _ = get_neo4j_driver().execute_query(
        """
        MATCH (source:KbEntity)-[r:KB_RELATION]->(target:KbEntity)
        WHERE r.collection = $collection
        WITH source, target, r, any(name IN $item_names WHERE toLower(r.item_name) = name) AS item_hit
        WITH r, item_hit, (
            $question CONTAINS toLower(source.name)
            OR $question CONTAINS toLower(target.name)
            OR $question CONTAINS toLower(r.predicate)
        ) AS fact_hit
        WHERE (size($item_names) = 0 AND fact_hit) OR item_hit
        RETURN r.chunk_id AS chunk_id, sum(CASE WHEN fact_hit THEN 1 ELSE 0 END) AS hits
        ORDER BY hits DESC, chunk_id
        LIMIT 20
        """,
        collection=collection, item_names=[name.lower() for name in item_names],
        question=question.lower(),
        database_=os.getenv("NEO4J_DATABASE") or "neo4j", routing_="r",
    )
    return [record["chunk_id"] for record in records]
