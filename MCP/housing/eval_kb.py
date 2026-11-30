"""匯入後的檢查：確認知識庫真的有向量、而且查得到。

    docker compose run --rm -e PYTHONPATH=/app/MCP agent python -m housing.eval_kb

做兩件事：
1. 數一下資料表筆數。
2. 對每一句口語問法做兩種檢索，看正確那則排第幾：
   A. 只對內文向量（最嚴格，問法沒參與內文向量，不是自己考自己）。
   B. 實際檢索流程（0.9×內文 + 0.1×問法最高分，權重為 core.BODY_W），但排除「這句問法自己」，
      這才接近真實使用者換一種說法來問的情形。
   加參數 --all 會印出全部沒進前 5 的問法（預設只印前 10 個）。
"""
"""

import json
import os
import sys
from pathlib import Path

import psycopg2
from pgvector.psycopg2 import register_vector

from . import core

D = Path(__file__).parent
SQL = "SELECT id FROM housing_chunks ORDER BY embedding <=> %s LIMIT 5"
# 與 core._SQL 相同的計分方式，但排除「這句問法本身」（留一法）
SQL_B = """
WITH b AS (SELECT id, 1-(embedding <=> %(v)s) AS bs FROM housing_chunks),
qm AS (
  SELECT q.chunk_id, max(1-(q.embedding <=> %(v)s)) AS qs FROM housing_queries q
   WHERE NOT (q.chunk_id=%(cid)s AND q.query=%(q)s)
   GROUP BY q.chunk_id
)
SELECT b.id FROM b LEFT JOIN qm ON qm.chunk_id=b.id
ORDER BY %(bw)s * b.bs + (1 - %(bw)s) * coalesce(qm.qs, b.bs) DESC LIMIT 5"""


def main() -> None:
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    register_vector(conn)
    cur = conn.cursor()
    for t in ("housing_chunks", "housing_queries", "housing_sources"):
        cur.execute(f"SELECT count(*) FROM {t}")
        print(f"{t}: {cur.fetchone()[0]} 筆")
    cur.execute("SELECT count(*) FROM housing_chunks WHERE embedding IS NULL")
    print("沒有向量的內文:", cur.fetchone()[0], "則（應為 0）")

    rows = [json.loads(l) for l in open(D / "corpus_slim.jsonl", encoding="utf-8") if l.strip()]
    pairs = [(c["id"], q) for c in rows for q in c["queries"]]
    vecs = core.embed([q for _, q in pairs])
    show_all = "--all" in sys.argv
    top1 = top5 = b1 = b5 = 0
    misses, misses_b = [], []
    for (cid, q), v in zip(pairs, vecs):
        cur.execute(SQL, (v,))
        got = [r[0] for r in cur.fetchall()]
        top1 += got[:1] == [cid]
        top5 += cid in got
        if cid not in got:
            misses.append((q, cid, got[:3]))
        cur.execute(SQL_B, {"v": v, "cid": cid, "q": q, "bw": core.BODY_W})
        gb = [r[0] for r in cur.fetchall()]
        b1 += gb[:1] == [cid]
        b5 += cid in gb
        if cid not in gb:
            misses_b.append((q, cid, gb[:3]))
    n = len(pairs)
    lim = None if show_all else 10
    print(f"\n{n} 句問法")
    print(f"A 只對內文向量：第 1 名命中 {top1 / n:.0%}，前 5 名命中 {top5 / n:.0%}")
    print(f"B 實際檢索（排除自己那句）：第 1 名命中 {b1 / n:.0%}，前 5 名命中 {b5 / n:.0%}")
    print(f"\n[B 沒進前 5 共 {len(misses_b)} 句]")
    for q, cid, got in misses_b[:lim]:
        print(f"  「{q}」應為 {cid}，實際前 3 = {got}")
    print(f"\n[A 沒進前 5 共 {len(misses)} 句]")
    for q, cid, got in misses[:lim]:
        print(f"  「{q}」應為 {cid}，實際前 3 = {got}")
    conn.close()


if __name__ == "__main__":
    main()
