"""
独立 MCP Server #2（官方 MCP 2.x 协议 · stdio 传输）：arXiv 实时学术论文检索与 BibTeX 生成服务。
演示真实生产环境中 Multi-MCP Server 协议解耦：本地工作区工具与外部学术检索服务相互独立、按需挂载。
"""
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List
from xml.etree import ElementTree as ET

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from mcp.server.mcpserver import MCPServer

mcp = MCPServer("workpilot-scholar-mcp")
ATOM_NS = "{http://www.w3.org/2005/Atom}"


def _clean_ws(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip())


def _make_bib_key(first_author: str, year: str, title: str) -> str:
    last = re.sub(r"[^a-zA-Z]", "", (first_author.split()[-1] if first_author else "paper")).lower() or "paper"
    words = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", title or "") if w.lower() not in {"with", "from", "using", "based", "towards"}]
    kw = words[0] if words else "study"
    return f"{last}{year or '2026'}{kw}"


def _build_bibtex(key: str, title: str, authors: List[str], year: str, arxiv_id: str, url: str) -> str:
    author_str = " and ".join(authors) if authors else "Unknown"
    return (
        f"@article{{{key},\n"
        f"  title={{{title}}},\n"
        f"  author={{{author_str}}},\n"
        f"  journal={{arXiv preprint arXiv:{arxiv_id}}},\n"
        f"  year={{{year}}},\n"
        f"  url={{{url}}}\n"
        f"}}"
    )


def query_arxiv_live(query: str, max_results: int = 5) -> Dict[str, Any]:
    """查询官方 arXiv Atom API 并解析结构化论文信息与 BibTeX（网络受限时优雅降级）。"""
    q = _clean_ws(query)
    if not q:
        return {"ok": False, "error": "检索词不能为空", "papers": []}
    limit = max(1, min(int(max_results), 8))
    encoded = urllib.parse.quote(q)
    url = f"http://export.arxiv.org/api/query?search_query=all:{encoded}&start=0&max_results={limit}&sortBy=relevance&sortOrder=descending"
    req = urllib.request.Request(url, headers={"User-Agent": "WorkPilot-Agent/1.0 (Research Assistant)"})
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            xml_bytes = resp.read()
    except Exception as e:
        return {
            "ok": False,
            "offline_fallback": True,
            "error": f"arXiv 在线检索暂不可达（{type(e).__name__}: {e}），请基于本地论文完成分析，切勿编造文献。",
            "papers": [],
        }

    try:
        root = ET.fromstring(xml_bytes)
    except Exception as e:
        return {"ok": False, "error": f"arXiv XML 解析失败：{e}", "papers": []}

    papers: List[Dict[str, Any]] = []
    for entry in root.findall(f"{ATOM_NS}entry"):
        raw_id = _clean_ws(entry.findtext(f"{ATOM_NS}id", ""))
        arxiv_id = raw_id.rsplit("/abs/", 1)[-1] if "/abs/" in raw_id else raw_id.rsplit("/", 1)[-1]
        title = _clean_ws(entry.findtext(f"{ATOM_NS}title", ""))
        summary = _clean_ws(entry.findtext(f"{ATOM_NS}summary", ""))
        published = _clean_ws(entry.findtext(f"{ATOM_NS}published", ""))[:10]
        year = published[:4] if len(published) >= 4 else ""
        authors = [_clean_ws(a.findtext(f"{ATOM_NS}name", "")) for a in entry.findall(f"{ATOM_NS}author")]
        authors = [a for a in authors if a]
        pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf" if arxiv_id else raw_id
        bib_key = _make_bib_key(authors[0] if authors else "", year, title)
        papers.append(
            {
                "arxiv_id": arxiv_id,
                "title": title,
                "authors": authors[:6],
                "published": published,
                "summary": summary[:650],
                "url": raw_id,
                "pdf_url": pdf_url,
                "bibtex": _build_bibtex(bib_key, title, authors[:6], year, arxiv_id, raw_id),
            }
        )
    return {"ok": True, "query": q, "count": len(papers), "papers": papers}


@mcp.tool()
def search_arxiv_papers(query: str, max_results: int = 5) -> str:
    """实时检索 arXiv 学术论文，返回标题、作者、年份、摘要、PDF 链接与标准 BibTeX。建议使用英文科研关键词。"""
    return json.dumps(query_arxiv_live(query=query, max_results=max_results), ensure_ascii=False, indent=2)


@mcp.tool()
def format_bibtex(cite_key: str, title: str, authors: str, year: str, venue: str = "arXiv preprint", url: str = "") -> str:
    """将给定论文信息规范化为可直接导入 Overleaf/Zotero 的 BibTeX 条目。"""
    key = re.sub(r"[^a-zA-Z0-9_\-]", "", cite_key or "ref2026") or "ref2026"
    lines = [
        f"@article{{{key},",
        f"  title={{{_clean_ws(title)}}},",
        f"  author={{{_clean_ws(authors)}}},",
        f"  journal={{{_clean_ws(venue)}}},",
        f"  year={{{_clean_ws(year)}}},",
    ]
    if url.strip():
        lines.append(f"  url={{{url.strip()}}}")
    lines.append("}")
    return "\n".join(lines)


if __name__ == "__main__":
    mcp.run()
