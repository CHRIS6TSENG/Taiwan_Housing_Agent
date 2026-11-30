"""比較不同的計分方式，看哪一種對「換一種說法問」最準（留一法）。

        docker compose run --rm -e PYTHONPATH=/app/MCP agent python -m housing.eval_tune

資料都從資料庫讀（內文向量、問法向量），不需要載入模型，幾秒就跑完。
每句問法都排除「它自己」，再看正確那則排第幾。
"""

import os

import numpy as np
import psycopg2
from pgvector.psycopg2 import register_vector


def evaluate(bodies, qvecs, qowner, n_chunks, scorers):
    """bodies: (C,D)；qvecs: (Q,D)；qowner: (Q,) 每句問法屬於哪則（索引）。回傳 {名稱: (top1, top5)}。"""
    sb = qvecs @ bodies.T            # (Q,C) 問法對各則內文
    sq = qvecs @ qvecs.T             # (Q,Q) 問法對所有問法
    np.fill_diagonal(sq, -1.0)       # 排除自己
    Q = len(qvecs)
    qmax = np.full((Q, n_chunks), -1.0)
    for c in range(n_chunks):
        cols = np.where(qowner == c)[0]
        if len(cols):
            qmax[:, c] = sq[:, cols].max(axis=1)
    out = {}
    for name, f in scorers.items():
        s = f(sb, qmax)
        order = np.argsort(-s, axis=1)[:, :5]
        top1 = float(np.mean(order[:, 0] == qowner))
        top5 = float(np.mean([qowner[i] in order[i] for i in range(Q)]))
        out[name] = (top1, top5)
    return out


def to_arr(v):
    """pgvector 不同版本可能回傳 numpy 陣列、Vector 物件或字串，統一轉成 float 陣列。"""
    if hasattr(v, "to_numpy"):
        return np.asarray(v.to_numpy(), dtype=np.float64)
    if isinstance(v, str):
        return np.array([float(x) for x in v.strip("[]").split(",")], dtype=np.float64)
    return np.asarray(v, dtype=np.float64)


def scorers():
    d = {"只用內文 (w=0)": lambda b, q: b}
    for w in (1.0, 0.97, 0.95, 0.92, 0.90, 0.85):
        d[f"max(內文, {w}×問法)  ← w={w}" + ("（原本）" if w == 1.0 else "")] = (
            lambda b, q, w=w: np.maximum(b, w * q))
    for a in (0.9, 0.8, 0.7, 0.5):
        d[f"{a}×內文 + {1 - a:.1f}×問法"] = lambda b, q, a=a: a * b + (1 - a) * q
    return d


def main():
    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    register_vector(conn)
    cur = conn.cursor()
    cur.execute("SELECT id, embedding FROM housing_chunks ORDER BY id")
    rows = cur.fetchall()
    ids = [r[0] for r in rows]
    bodies = np.array([to_arr(r[1]) for r in rows])
    idx = {c: i for i, c in enumerate(ids)}
    cur.execute("SELECT chunk_id, embedding FROM housing_queries")
    qr = cur.fetchall()
    qowner = np.array([idx[r[0]] for r in qr])
    qvecs = np.array([to_arr(r[1]) for r in qr])
    conn.close()
    res = evaluate(bodies, qvecs, qowner, len(ids), scorers())
    print(f"{len(ids)} 則內文、{len(qr)} 句問法（留一法）\n")
    print(f"{'計分方式':<34}{'第1名':>8}{'前5名':>8}")
    for k, (t1, t5) in res.items():
        print(f"{k:<34}{t1:>8.0%}{t5:>8.0%}")


if __name__ == "__main__":
    main()
