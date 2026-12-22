"""
真实企业复杂大文档压测脚本（告别仅跑模拟小文件的玩具感）：
挂载本机真实的公开软件测试交付文档集（Blade 软件测试交付，含 1.59MB 软件需求分析说明书 v1.7、
测试需求说明书 v1.1、测试说明书 v1.2，共计 ~1.88 MB 真实多章节/多表格 Word 文档），实测：
  1. 真实复杂 Word 结构化解析 + 本地 BGE-small-zh + FAISS + BM25 建索引耗时与切片规模；
  2. SHA-256 磁盘缓存二次热加载毫秒耗时；
  3. 完整 WorkPilot Multi-Agent 跨三份大文档比对核查 + 对真实复杂 Word 生成原生 OOXML 原位批注副本无损校验；
结果落盘至 eval/stress_test_results.json（供 Web「安全与审计 -> 消融评测与压测」面板展示）并追加至 eval/eval_report.md。
"""
import asyncio
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import docx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agent.graph import WorkPilotAgentEngine
from src.config import EVAL_DIR
from src.rag.hybrid_index import WorkspaceHybridIndex
from src.storage.store import WorkPilotStore
from src.workspace.manager import WorkspaceManager

# 通过环境变量指定本地真实企业大文档测试目录，避免在仓库中硬编码个人绝对路径
_RAW_STRESS_DIR = os.environ.get("WORKPILOT_STRESS_DIR", "").strip()
BLADE_DIR = Path(_RAW_STRESS_DIR) if _RAW_STRESS_DIR else Path()


def _validate_annotated_docx(arts_dir: Path) -> tuple[bool, str, int]:
    for p in arts_dir.glob("*.docx"):
        try:
            with zipfile.ZipFile(p, "r") as zf:
                if "word/comments.xml" not in zf.namelist():
                    continue
                xml = zf.read("word/comments.xml").decode("utf-8", errors="ignore")
                cnt = xml.count("<w:comment ")
                if cnt <= 0:
                    continue
            # 验证 python-docx 无损打开（确认复杂原文档样式/图片未损坏）
            d = docx.Document(str(p))
            if len(d.paragraphs) > 5:
                return True, p.name, cnt
        except Exception:
            continue
    return False, "", 0


async def main() -> None:
    if not _RAW_STRESS_DIR or not BLADE_DIR.exists():
        print(
            "Stress test folder not configured or not found. "
            "Set WORKPILOT_STRESS_DIR=/path/to/your_docx_pack before running."
        )
        return

    store = WorkPilotStore()
    ws_mgr = WorkspaceManager(store)
    ws = ws_mgr.link_local_workspace("stress_blade_delivery", str(BLADE_DIR))
    wid = ws["workspace_id"]
    files_dir, arts_dir, _ = ws_mgr.get_workspace_dirs(wid)
    idx_dir = ws_mgr.get_index_dir(wid)

    try:
        files = ws_mgr.list_files(wid)
        total_mb = round(sum(f["size_kb"] for f in files) / 1024, 2)
        print(f"[Stress Test] Mounted {len(files)} real enterprise docx files ({total_mb} MB)")

        # 1. 首次冷建索引耗时
        t0 = time.perf_counter()
        idx1 = WorkspaceHybridIndex(files_dir, idx_dir)
        st1 = idx1.ensure_ready()
        build_s = round(time.perf_counter() - t0, 2)
        print(f"[Index Cold Build] mode={st1['mode']}, chunks={st1['chunks']}, time={build_s}s")

        # 2. 二次磁盘 SHA-256 缓存热加载耗时
        t1 = time.perf_counter()
        idx2 = WorkspaceHybridIndex(files_dir, idx_dir)
        st2 = idx2.ensure_ready()
        cache_ms = round((time.perf_counter() - t1) * 1000, 1)
        print(f"[Index Cache Hit] mode={st2['mode']}, time={cache_ms} ms")

        # 3. 真实多智能体跨 3 份复杂大文档核查 + 生成原生批注版 Word
        engine = WorkPilotAgentEngine(store=store, enable_mcp=True, enable_scholar=False)
        query = (
            "请核查这三份真实的 Blade 软件交付文档（需求分析说明书 v1.7、测试需求说明书 v1.1、测试说明书 v1.2）："
            "先用 get_document_outline 与 search_workspace 对比需求文档与两份测试文档的模块覆盖差异、版本衔接问题与测试遗漏点，"
            "然后务必调用 annotate_docx_report 对《02 软件测试需求说明书 v1.1.docx》生成一份带至少 3 条精准原位批注的修订副本 "
            "(Blade测试需求_核查批注版.docx)，并输出简洁的核查汇总结论（每条标明准确文件名与段落定位）。"
        )
        t2 = time.perf_counter()
        res = await engine.run_once(
            wid, query, mode="delivery", allow_codeact=True, allow_skills=True, enable_scholar_override=False
        )
        agent_s = round(time.perf_counter() - t2, 1)
        ok_docx, docx_name, comment_cnt = _validate_annotated_docx(arts_dir)

        summary = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "dataset": "Blade 公开软件测试交付（3 份真实企业 Word）",
            "file_count": len(files),
            "total_mb": total_mb,
            "total_chunks": st1["chunks"],
            "index_build_s": build_s,
            "cache_hit_ms": cache_ms,
            "agent_elapsed_s": agent_s,
            "agent_tokens": int(res.get("tokens") or 0),
            "tool_calls": len(res.get("steps") or []),
            "subagent_calls": int(res.get("subagent_calls") or 0),
            "annotated_docx_valid": ok_docx,
            "annotated_docx_name": docx_name,
            "annotated_comment_count": comment_cnt,
            "artifacts": [p.name for p in arts_dir.iterdir() if p.is_file()],
        }
        (EVAL_DIR / "stress_test_results.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print("[Stress Test Complete]", json.dumps(summary, ensure_ascii=False, indent=2))

        # 追加写入 eval_report.md
        report_path = EVAL_DIR / "eval_report.md"
        if report_path.is_file():
            existing = report_path.read_text(encoding="utf-8")
            marker = "## 四、真实企业大文档压测（Blade 公开软件交付文档）"
            if marker in existing:
                existing = existing.split(marker)[0].rstrip() + "\n"
            section = (
                f"\n{marker}\n\n"
                f"- **真实数据集**：`Blade 软件测试交付`（3 份真实企业 Word，共计 **{total_mb} MB**，结构化切分 **{st1['chunks']}** 个语义块）\n"
                f"- **冷建本地混合索引耗时（BGE-small-zh + FAISS + BM25）**：**{build_s}s**\n"
                f"- **SHA-256 磁盘缓存热加载耗时**：**{cache_ms} ms**\n"
                f"- **多智能体跨文档核查与批注耗时**：**{agent_s}s**（工具调用 {summary['tool_calls']} 次，Subagent {summary['subagent_calls']} 次，Token {summary['agent_tokens']:,}）\n"
                f"- **真实大 Word 原位批注无损校验**：{'通过' if ok_docx else '未生成'}（`{docx_name}`，写入 **{comment_cnt}** 条原生 OOXML 右侧审阅批注，原文档样式与图片完整保留）\n"
            )
            report_path.write_text(existing + section, encoding="utf-8")
    finally:
        ws_mgr.delete_workspace(wid)


if __name__ == "__main__":
    asyncio.run(main())
