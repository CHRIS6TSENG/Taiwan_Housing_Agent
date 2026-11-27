"""住宅法規知識庫 MCP server:提供 search_housing_kb 一個工具。

啟動:python -m housing.mcp_server
注意:stdio 模式下 stdout 是 MCP 的通訊管道,這個檔案和 core.py 都不可以 print()。
"""

import threading
from typing import Annotated

from dotenv import load_dotenv
from fastmcp import FastMCP
from pydantic import Field

from . import core

load_dotenv()

mcp = FastMCP("housing-kb")


@mcp.tool(name="search_housing_kb", description=core.SEARCH_HOUSING_KB_DESC)
def search_housing_kb(
    query: Annotated[str, Field(description="完整的口語問句,含具體條件,例如:民國85年完工的集合住宅,耐震設計適用哪個規範?")],
    topic: Annotated[core.TopicName | None, Field(description="主題過濾;不帶則搜尋全部主題")] = None,
    audience: Annotated[core.AudienceName | None, Field(description="對象過濾:買方/承租人/出租人/屋主;不帶則不過濾")] = None,
    k: Annotated[int, Field(description="回傳筆數,1~10", ge=1, le=10)] = 5,
) -> dict:
    return core.search_housing_kb(query, topic, audience, k)


def main() -> None:
    # 背景載入模型:MCP 握手馬上完成,第一次查詢若模型還沒好會自動等待
    threading.Thread(target=core.preload, daemon=True).start()
    mcp.run()  # 預設 stdio


if __name__ == "__main__":
    main()
