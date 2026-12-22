"""
独立 MCP Server #1（官方 MCP 2.x 协议 · stdio 传输）：工作区文档、数据与代码仓只读服务。
将本地文件解析、结构大纲、混合 RAG（BGE + FAISS + BM25 + RRF）与代码符号检索与主 Agent 进程彻底解耦。
"""
import json
import sys
from pathlib import Path
from typing import Dict

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer

from src.rag.hybrid_index import WorkspaceHybridIndex
from src.storage.store import WorkPilotStore
from src.workspace.manager import WorkspaceManager

mcp = MCPServer("workpilot-workspace-mcp")
_store = WorkPilotStore()
_ws_mgr = WorkspaceManager(_store)
_INDEX_CACHE: Dict[str, WorkspaceHybridIndex] = {}


def _get_index(workspace_id: str) -> WorkspaceHybridIndex:
    files_dir, _, _ = _ws_mgr.get_workspace_dirs(workspace_id)
    idx_dir = _ws_mgr.get_index_dir(workspace_id)
    idx = _INDEX_CACHE.get(workspace_id)
    if idx is None or idx.files_dir != files_dir:
        idx = WorkspaceHybridIndex(files_dir=files_dir, index_dir=idx_dir)
        _INDEX_CACHE[workspace_id] = idx
    return idx


@mcp.tool()
def list_workspace_files(workspace_id: str) -> str:
    """列出工作区内所有可分析文档、表格与源码文件清单（含相对路径、分类与大小）。"""
    files = _ws_mgr.list_files(workspace_id)
    return json.dumps({"count": len(files), "files": files}, ensure_ascii=False, indent=2)


@mcp.tool()
def get_document_outline(workspace_id: str, file_path: str) -> str:
    """获取指定文档的目录大纲、页数/段落数或数据表列名画像。"""
    idx = _get_index(workspace_id)
    info = idx.get_outline(file_path)
    return json.dumps(info, ensure_ascii=False, indent=2)


@mcp.tool()
def search_workspace(workspace_id: str, query: str, top_k: int = 8, file_filter: str = "") -> str:
    """在工作区执行本地 BGE 向量 + BM25 + RRF 混合检索，返回带精确页码/段落号与章节定位的原文片段。"""
    idx = _get_index(workspace_id)
    hits = idx.search(query=query, top_k=max(1, min(int(top_k), 15)), file_filter=file_filter or None)
    return json.dumps({"query": query, "hits": hits}, ensure_ascii=False, indent=2)


@mcp.tool()
def read_document_range(workspace_id: str, file_path: str, start_unit: int = 1, end_unit: int = 12) -> str:
    """按文档自然序号（Word 段落序 / PDF 页码 / 源码段序）读取连续原文以进行精确上下游溯源。"""
    idx = _get_index(workspace_id)
    return idx.read_range(file_path=file_path, start_unit=int(start_unit), end_unit=int(end_unit))


@mcp.tool()
def search_code_symbols(workspace_id: str, pattern: str, file_filter: str = "", max_hits: int = 30) -> str:
    """面向课题组 Python/C++/Qt 代码仓或运行日志的正则/关键词检索，返回精确文件名与行号。"""
    idx = _get_index(workspace_id)
    hits = idx.search_code_symbols(
        pattern=pattern,
        file_filter=file_filter or None,
        max_hits=max(1, min(int(max_hits), 50)),
    )
    return json.dumps({"pattern": pattern, "count": len(hits), "hits": hits}, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run()
