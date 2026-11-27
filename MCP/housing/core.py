"""住宅法規知識庫核心邏輯:對 pgvector 做語意搜尋。

不依賴 agent_framework 或 MCP,兩邊都由這裡取用。
注意:stdio 模式下 stdout 是 MCP 的通訊管道,這個檔案不可以 print()。
"""

import os
import threading
from typing import Literal

import psycopg2
from pgvector.psycopg2 import register_vector

TopicName = Literal[
    "earthquake", "weather_aging", "illegal_building",
    "self_check", "contract", "post_contract",
]
AudienceName = Literal["買方", "承租人", "出租人", "屋主"]

TOPICS = {
    "earthquake": "地震與耐震(各年代耐震設計規範、評估與補強)",
    "weather_aging": "天氣與屋齡劣化(海砂屋、輻射屋、漏水、外牆、颱風)",
    "illegal_building": "違建與結構風險(定義、罰則、買賣與租賃風險、如何查)",
    "self_check": "看屋自我檢查與專業複驗(誰來複驗、要問什麼、要看什麼文件)",
    "contract": "簽約風險與注意事項(租約、成屋、預售屋、審閱期、押金、違約金)",
    "post_contract": "簽約後糾紛與求助管道(漏水、押金、調處、消保官、法扶)",
}
AUDIENCES = {"買方", "承租人", "出租人", "屋主"}

_MAX_K = 10
_model = None
_model_lock = threading.Lock()


def _get_model():
    global _model
    with _model_lock:
        if _model is None:
            from sentence_transformers import SentenceTransformer

            _model = SentenceTransformer(os.getenv("EMBED_MODEL", "BAAI/bge-m3"))
        return _model


def preload() -> None:
    """提前載入 embedding 模型(給 MCP server 在背景執行,避免第一次查詢等很久)。"""
    _get_model()


def embed(texts: list[str], batch_size: int = 16):
    """回傳 L2 正規化後的向量(numpy 2D array)。ingest 與查詢共用,確保兩邊用同一個模型。"""
    return _get_model().encode(
        texts, normalize_embeddings=True, batch_size=batch_size, show_progress_bar=False
    )


# 計分：0.9×內文相似度 + 0.1×(該則問法中最高的相似度)。
# 留一法測試（eval_tune）顯示：問法和內文取最高分，會讓別則的短問法搶走排名
# （前5名命中 95%→79%）；問法只當小幅加分則維持 95%。
BODY_W = 0.9
_SQL = """
WITH b AS (
  SELECT id, 1-(embedding <=> %(v)s) AS bs FROM housing_chunks
   WHERE (%(t)s::text IS NULL OR topic=%(t)s)
     AND (%(a)s::text[] IS NULL OR audience && %(a)s::text[])
), qm AS (
  SELECT q.chunk_id, max(1-(q.embedding <=> %(v)s)) AS qs FROM housing_queries q
   GROUP BY q.chunk_id
)
SELECT c.id, c.topic, c.audience, c.title, c.text, c.legal_basis, c.source_ids,
       c.evidence_level, c.time_sensitivity, c.note,
       %(bw)s * b.bs + (1 - %(bw)s) * coalesce(qm.qs, b.bs) AS s
FROM b JOIN housing_chunks c ON c.id=b.id LEFT JOIN qm ON qm.chunk_id=b.id
ORDER BY s DESC LIMIT %(k)s"""

_SRC_SQL = "SELECT id, title, publisher, urls, fetch_status FROM housing_sources WHERE id = ANY(%s)"


def _caveat(level: str, time_sensitivity: str) -> str | None:
    notes = []
    if level == "C":
        notes.append("本則依一般所知整理,未逐字核對官方條文,引用時請提醒使用者自行查證。")
    if time_sensitivity == "check_latest":
        notes.append("本則內容會隨公告修正(版本、日期、電話或資格),請提醒使用者核對最新公告。")
    return " ".join(notes) or None


def search_housing_kb(
    query: str,
    topic: str | None = None,
    audience: str | list[str] | None = None,
    k: int = 5,
) -> dict:
    # ---- 驗證輸入(先驗證,不通過就不碰模型與資料庫)----
    if not query or not query.strip():
        return {"error": "query 不可為空。"}
    if topic is not None and topic not in TOPICS:
        return {"error": f"無效的 topic:{topic!r},可用:{list(TOPICS)}"}
    if isinstance(audience, str):
        audience = [audience]
    if audience is not None:
        bad = set(audience) - AUDIENCES
        if bad:
            return {"error": f"無效的 audience:{sorted(bad)},可用:{sorted(AUDIENCES)}"}
        audience = list(audience)
    k = max(1, min(int(k), _MAX_K))

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        return {"error": "缺少環境變數 DATABASE_URL(stdio 子行程不一定會繼承父行程環境,請在 MCP 啟動設定中明確傳入)。"}

    # ---- 查詢 ----
    try:
        vec = embed([query.strip()])[0]
        conn = psycopg2.connect(dsn)
    except Exception as e:
        return {"error": f"無法準備查詢(模型或資料庫連線):{e}"}
    try:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.execute(_SQL, {"v": vec, "t": topic, "a": audience, "k": k, "bw": BODY_W})
            rows = cur.fetchall()
            src_ids = sorted({s for r in rows for s in (r[6] or [])})
            sources = {}
            if src_ids:
                cur.execute(_SRC_SQL, (src_ids,))
                sources = {
                    r[0]: {"id": r[0], "title": r[1], "publisher": r[2],
                           "urls": r[3] or [], "fetch_status": r[4]}
                    for r in cur.fetchall()
                }
    except psycopg2.Error as e:
        return {"error": f"資料庫查詢失敗(知識庫是否已匯入?請先執行 python -m housing.ingest):{e}"}
    finally:
        conn.close()

    results = [
        {
            "id": r[0],
            "topic": r[1],
            "audience": r[2],
            "title": r[3],
            "text": r[4],
            "legal_basis": r[5] or [],
            "evidence_level": r[7],
            "time_sensitivity": r[8],
            "caveat": _caveat(r[7], r[8]),
            "note": r[9],
            "score": round(float(r[10]), 3),
            "sources": [sources[s] for s in (r[6] or []) if s in sources],
        }
        for r in rows
    ]
    return {
        "query": query,
        "filters": {"topic": topic, "audience": audience},
        "count": len(results),
        "results": results,
    }


# ---- 工具描述(MCP server 與 agent 共用,避免兩邊說明不一致)----
SEARCH_HOUSING_KB_DESC = (
    "搜尋臺灣住宅(購屋/租屋)法規與專業知識庫(語意搜尋),回傳最相關的規則條目,"
    "每則含內文、法源、證據等級與來源(標題與網址)。"
    "知識庫只提供「規則與判斷標準」,不含任何單一物件的資料;物件的屋齡、地址等請先由 591 等工具取得。"
    "topic 可選:"
    + ";".join(f"{k}={v}" for k, v in TOPICS.items())
    + "。audience 可選:買方、承租人、出租人、屋主(租屋使用者請帶「承租人」,買房請帶「買方」;不帶則不過濾)。"
    "query 請寫成完整的口語問句並帶入具體條件,例如「民國85年完工的集合住宅,耐震設計適用哪個規範?」;"
    "查耐震或屋齡相關內容時,請先把屋齡換算成建築完成年份(民國/西元)再寫進問句。"
    "結果中的 caveat 欄位若有內容(未逐字核對、或內容需核對最新公告),回答時必須轉告使用者。"
    "內容為資訊整理,不構成法律或工程鑑定意見。"
)
