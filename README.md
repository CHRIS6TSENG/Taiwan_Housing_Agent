# 台灣找房 AI 助理

以 Claude 為核心的 Agent：使用者提供地址與條件，系統用實價登錄推估屋齡，再依屋齡、樓層與氣候資料，從知識庫查出耐震、違建、看屋自我檢查與契約的相關規範與提醒。個人專案。

設計原則：每一句法律或專業說法都必須來自工具回傳或知識庫；查不到就說「不確定」。

> **關於 591 搜尋模組**：完整版含 591 租售物件搜尋，但 591 服務條款第三十條禁止未經授權的自動擷取，所以**公開版不含搜尋模組**，Agent 會自動進入「受限模式」：由使用者直接提供地址（與總樓層），其餘分析流程相同。見下方「受限模式」。

## 技術

Python、Claude API（claude-sonnet-5-5）、agent-framework、PostgreSQL + pgvector、bge-m3、Docker Compose、MCP（fastmcp）

## 結構

```
main.py                 Agent 進入點與系統指示
agent_tools.py          Agent 直接呼叫的工具（屋齡、氣候、知識庫）
show_tool_log.py        查看工具呼叫紀錄
MCP/
  mcp_591/              屋齡推估（building_age.py：實價登錄匯入與查詢）
  weather/              座標與氣候
  housing/              RAG 知識庫（語料、ingest、檢索、評估）
```

`mcp_591/` 這個資料夾名稱是沿用完整版的套件名稱，公開版裡只剩屋齡推估。

Agent 直接呼叫 `agent_tools.py`，不經過 MCP。`MCP/` 下的 server 是同一套核心的對外介面，供其他 MCP 用戶端使用。

## 受限模式

`agent_tools.py` 啟動時嘗試載入 591 搜尋模組；找不到就進入受限模式：

- 沒有 `search_sale`、`search_rent` 等 591 工具，Agent 不會搜尋、也不會編造物件清單。
- `get_building_age` 改為直接用實價登錄推估：使用者提供地址（含路名與門牌），可附總樓層。
- 屋齡之後的流程不變：依年代查耐震規範、屋齡劣化與氣候、違建、自我檢查、契約與糾紛。

範例：

```
幫我查台北市信義區中坡南路 10 號，總樓層 7 層的屋齡
```

## 環境需求

- Docker 與 Docker Compose（建議 Docker 磁碟上限 48 GB：模型快取約 4.5 GB，實價登錄資料另計）
- Anthropic API 金鑰：複製 `.env.example` 為 `.env` 並填入（`.env` 已在 `.gitignore`，不要 commit）：

```bash
cp .env.example .env
# 編輯 .env：ANTHROPIC_API_KEY=你的金鑰
```

## 使用

```bash
# 建置映像（程式碼是 COPY 進映像，改程式後要重建）
docker compose build agent

# 啟動 Agent
docker compose run --rm agent python main.py
```

啟動前請先完成下面兩個資料匯入：知識庫與屋齡資料庫。

### 匯入知識庫

知識庫語料在 `MCP/housing/corpus_slim.jsonl`，來源登記在 `MCP/housing/sources.json`。匯入會建立資料表（`schema.sql`）、用 bge-m3 算向量，條目與來源以 upsert 寫入，口語問法每次清空後重寫，可重複執行：

```bash
docker compose run --rm -e PYTHONPATH=/app/MCP agent python -m housing.ingest
```

`DATABASE_URL` 由 compose 提供。若更換嵌入模型，要同步修改 `schema.sql` 的 `vector(N)` 維度（bge-m3 為 1024）。

檢索工具 `search_housing_kb(query, topic, audience, k)` 的可用值：

- `topic`：earthquake、weather_aging、illegal_building、self_check、contract、post_contract
- `audience`：買方、承租人、出租人、屋主
- `k`：1–10，預設 5

### 建立屋齡資料庫

1. 建立 `data/lvr_csv/` 資料夾，到內政部不動產交易實價查詢服務網下載季度 CSV，解壓縮放進去。
2. 匯入 PostgreSQL（`lvr` 表，可重複執行）：

```bash
docker compose run --rm -e PYTHONPATH=/app/MCP agent \
  python -m mcp_591.building_age build /data/lvr_csv
```

3. 單獨查詢屋齡推估（`--floors` 為總樓層，用來縮小同路段範圍）：

```bash
docker compose run --rm -e PYTHONPATH=/app/MCP agent \
  python -m mcp_591.building_age query --city 台北市 --district 信義區 --address 中坡南路 --floors 7
```

屋齡查詢順序（公開版從實價登錄開始）：同門牌 → 區段門牌 → 座標半徑（需另匯入座標，目前未啟用）→ 同路段。同路段推估會依總樓層、再依建物型態縮小樣本，篩完不足 3 棟就不篩，並回報樣本組成；只有範圍時不給單一數字。

### 查看工具呼叫紀錄

每次工具呼叫寫入 `data/tool_log.jsonl`：

```bash
docker compose run --rm agent python show_tool_log.py age
```

## 作為 MCP server 使用

server 用 stdio 啟動。環境變數要由 MCP 用戶端明確傳入，子行程不會繼承 shell 的設定。

| server | 啟動指令（工作目錄為專案根目錄） | 工具 |
|---|---|---|
| weather | `python -m weather.mcp_server` | get_coordinates、get_weather |
| housing-kb | `python -m housing.mcp_server` | search_housing_kb |

必要的環境變數：

- `PYTHONPATH=<專案路徑>/MCP`
- `DATABASE_URL=<Postgres 連線字串>`（知識庫需要）

weather 與 housing-kb 使用相對匯入，必須用 `python -m` 啟動，不能直接指向檔案。

## 評估

知識庫檢索用留一法評估（493 句口語問法）：第 1 名命中率 75%，前 5 名 95%。問法是作者自行撰寫，權重只在這組問句上調整，真實使用者的問句還需另外收集。

## 限制

- 屋齡是依實價登錄推估，樣本只含曾有交易登記的建物，查詢的那一棟不一定在其中；沒有門牌號碼時多半只能給範圍。
- 知識庫為整理後的摘要，來源見 `MCP/housing/sources.json`；B、C 級條目（共 57 則）整理自新聞或宣導資料，回答須註明以主管機關現行公告為準。
- 本專案不構成法律或結構工程意見。

## 資料來源與授權

- 屋齡推估使用內政部不動產交易實價查詢服務網資料（政府資料開放授權條款－第 1 版）。
- 知識庫的法規來自全國法規資料庫等政府網站，其他來源見 `sources.json`。
- 本專案不包含、也不散布任何 591 資料或抓取程式；使用者若自行串接第三方網站，須自行遵守該網站的服務條款。

本專案授權見 [LICENSE](LICENSE)（MIT）。
