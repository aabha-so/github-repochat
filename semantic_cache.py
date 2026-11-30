"""Semantic cache for similar past questions.

Stores past questions as embeddings in a dedicated ChromaDB collection
("query_history", cosine space) so an almost identical question can reuse
its stored answer without an LLM call. Reuses the existing
all-MiniLM-L6-v2 embedding model from indexer.py.
"""

import json
import time
import uuid
from typing import Any

import chromadb
from chromadb.config import Settings

from config import QUERY_HISTORY_DIR
from indexer import get_embedding_model

COLLECTION_NAME = "query_history"


def get_collection() -> Any:
    """Open (or create) the query_history collection in its own folder."""
    client = chromadb.PersistentClient(
        path=str(QUERY_HISTORY_DIR),
        settings=Settings(anonymized_telemetry=False),
    )
    return client.get_or_create_collection(
        name=COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


def _embed(text: str) -> list[float]:
    """Embed one question with the shared MiniLM model."""
    return get_embedding_model().encode([text]).tolist()[0]


def store(user: str, repo_key: str, question: str, answer: str, sources: list[str]) -> None:
    """Save a question/answer pair for one user and repository."""
    collection = get_collection()
    collection.add(
        ids=[str(uuid.uuid4())],
        embeddings=[_embed(question)],
        documents=[question],
        metadatas=[{
            "user": user,
            "repo_key": repo_key,
            "answer": answer,
            "sources": json.dumps(sources),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        }],
    )


def find_similar(user: str, repo_key: str, question: str) -> dict | None:
    """Best match for this question within the same user AND repo_key."""
    collection = get_collection()
    if collection.count() == 0:
        return None
    where = {"$and": [
        {"user": {"$eq": user}},
        {"repo_key": {"$eq": repo_key}},
    ]}
    res = collection.query(
        query_embeddings=[_embed(question)],
        n_results=1,
        where=where,
        include=["documents", "metadatas", "distances"],
    )
    if not res or not res.get("ids") or not res["ids"][0]:
        return None
    meta = res["metadatas"][0][0]
    return {
        "question": res["documents"][0][0],
        "similarity": 1.0 - res["distances"][0][0],
        "answer": meta.get("answer", ""),
        "sources": meta.get("sources", "[]"),
        "timestamp": meta.get("timestamp", ""),
    }


def top_similar(user: str, question: str, k: int = 3) -> list[dict]:
    """Top-k similar past questions for a user (viewer test box)."""
    collection = get_collection()
    if collection.count() == 0:
        return []
    res = collection.query(
        query_embeddings=[_embed(question)],
        n_results=min(k, collection.count()),
        where={"user": {"$eq": user}},
        include=["documents", "metadatas", "distances"],
    )
    out = []
    for doc, meta, dist in zip(
        res["documents"][0], res["metadatas"][0], res["distances"][0]
    ):
        out.append({
            "question": doc,
            "similarity": 1.0 - dist,
            "repo_key": meta.get("repo_key", ""),
            "timestamp": meta.get("timestamp", ""),
        })
    return out


def list_entries(user: str) -> list[dict]:
    """All past questions for one user, newest first (viewer table)."""
    collection = get_collection()
    if collection.count() == 0:
        return []
    res = collection.get(
        where={"user": {"$eq": user}},
        include=["documents", "metadatas"],
    )
    rows = []
    for doc, meta in zip(res["documents"], res["metadatas"]):
        rows.append({
            "question": doc,
            "repo_key": meta.get("repo_key", ""),
            "timestamp": meta.get("timestamp", ""),
        })
    rows.sort(key=lambda r: r["timestamp"], reverse=True)
    return rows
