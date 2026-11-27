"""看工具實際回傳了什麼（和 AI 顯示給你的對照用）。

    docker compose run --rm agent python show_tool_log.py            # 最後一次搜尋
    docker compose run --rm agent python show_tool_log.py age        # 最近的屋齡查詢結果
    docker compose run --rm agent python show_tool_log.py all        # 全部呼叫的摘要
"""
import json
import os
import sys
from pathlib import Path

path = Path(os.getenv("TOOL_LOG", "/data/tool_log.jsonl"))
if not path.exists():
    sys.exit(f"找不到 {path}；先用新版 main.py 跑一次對話。")
recs = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]
mode = sys.argv[1] if len(sys.argv) > 1 else "search"

if mode == "all":
    for r in recs:
        res = r["result"]
        n = len(res.get("listings", [])) if isinstance(res, dict) and "listings" in res else ""
        err = res.get("error") if isinstance(res, dict) else ""
        print(r["ts"], r["tool"], r["args"], f"筆數={n}" if n != "" else "", f"ERR={err}" if err else "")
elif mode == "age":
    for r in [x for x in recs if x["tool"] == "get_building_age"][-3:]:
        print(json.dumps(r, ensure_ascii=False, indent=1)[:1500])
else:
    rs = [r for r in recs if r["tool"] in ("search_rent", "search_sale")]
    if not rs:
        sys.exit("沒有搜尋紀錄")
    r = rs[-1]
    res = r["result"]
    print(r["ts"], r["tool"], r["args"])
    print({k: v for k, v in res.items() if k != "listings"})
    for i, x in enumerate(res.get("listings", []), 1):
        print(f"[{i:2d}] {x.get('post_id')}  {x.get('price')}  {x.get('area_name') or x.get('area_str')}  "
              f"{x.get('floor_name') or x.get('floor')}/{x.get('all_floor','')}  | {x.get('title')}")
