"""把知識庫匯入 Postgres(pgvector)。在專案根目錄執行:
    docker compose run --rm agent python -m housing.ingest
DATABASE_URL 取自 compose。模型預設 BAAI/bge-m3(1024 維);改模型請同步改 schema.sql 的 vector(N)。
"""

import json
import os
from pathlib import Path

import psycopg2
from pgvector.psycopg2 import register_vector

from . import core

D = Path(__file__).parent


def embed_text(c: dict) -> str:  # 載入時組出,不存檔
    return f"{c['title']}\n{c['text']}\n關鍵字:{'、'.join(c['keywords'])}"


def main() -> None:
    rows = [json.loads(l) for l in open(D / "corpus_slim.jsonl", encoding="utf-8") if l.strip()]
    srcs = json.load(open(D / "sources.json", encoding="utf-8"))
    vecs = core.embed([embed_text(c) for c in rows])
    qs = [(c["id"], q) for c in rows for q in c["queries"]]
    qvecs = core.embed([q for _, q in qs])

    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    with conn, conn.cursor() as cur:
        cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
        cur.execute(open(D / "schema.sql", encoding="utf-8").read())
        register_vector(conn)
        for s in srcs:
            cur.execute(
                """INSERT INTO housing_sources VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET title=EXCLUDED.title, publisher=EXCLUDED.publisher,
                urls=EXCLUDED.urls, fetch_status=EXCLUDED.fetch_status""",
                (s["id"], s["title"], s["publisher"], s["type"], s["urls"], s["fetch_status"], s["accessed"]),
            )
        for c, v in zip(rows, vecs):
            cur.execute(
                """INSERT INTO housing_chunks VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (id) DO UPDATE SET topic=EXCLUDED.topic, audience=EXCLUDED.audience,
                title=EXCLUDED.title, text=EXCLUDED.text, keywords=EXCLUDED.keywords,
                legal_basis=EXCLUDED.legal_basis, source_ids=EXCLUDED.source_ids,
                evidence_level=EXCLUDED.evidence_level, time_sensitivity=EXCLUDED.time_sensitivity,
                note=EXCLUDED.note, embedding=EXCLUDED.embedding""",
                (c["id"], c["topic"], c["audience"], c["title"], c["text"], c["keywords"],
                 c["legal_basis"], c["source_ids"], c["evidence_level"], c["time_sensitivity"],
                 c.get("note"), v),
            )
        cur.execute("TRUNCATE housing_queries")
        for (cid, q), v in zip(qs, qvecs):
            cur.execute("INSERT INTO housing_queries VALUES (%s,%s,%s)", (cid, q, v))
    conn.close()
    print(f"ingested {len(rows)} chunks, {len(qs)} queries, {len(srcs)} sources")


if __name__ == "__main__":
    main()
