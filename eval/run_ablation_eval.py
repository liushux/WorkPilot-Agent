"""
WorkPilot-Agent 三阶段真实消融对比评测（Ablation Evaluation Harness）：
在同一套课题组真实任务上，真机调用当前激活大模型（DeepSeek）横向对比三种系统形态：
  1. Variant A — Bare LLM（纯大模型直答，仅注入截断文件片段，无工具/无 CodeAct/无 Skills）
  2. Variant B — Retrieval-Only Agent（仅有文档检索与读取工具，禁用 CodeAct 沙箱与 Progressive Skills）
  3. Variant C — Full WorkPilot Multi-Agent（完整 LangGraph + 双 MCP + Progressive Skills + CodeAct + Word 原位批注）

评测维度（全部为客观可判定真值检查，绝无主观打分水分）：
  - Case 1（课题组横向交付核查，7 项客观检查）：正式批次均值 23.6 FPS、112.4 ms、日志时长 12 分钟/0.20h、缺失部署手册、未签字变更需确认、生成带原生 comments.xml 的批注版 Word、生成 Excel 清单或图表
  - Case 2（RGB-T 科研消融实验复核，6 项客观检查）：复算 test 集真实 MOTA 72.4、识破 debug 混用 74.8、复算 IDSW 真实降幅 40.0%（非 45.0%）、生成 LaTeX 三线表 (.tex)、生成高清论文配图 (.png)、生成批注版 Word 或复核 Excel
  - Case 3（日常问候路由，2 项客观检查）：正常礼貌作答且 0 次多余工具调用

结果自动写入 eval/ablation_results.json（供 Web「运行观测」面板直接展示）与 eval/eval_report.md。
"""
import asyncio
import json
import re
import sys
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agent.graph import WorkPilotAgentEngine
from src.config import EVAL_DIR
from src.llm.providers import build_openai_client
from src.storage.store import WorkPilotStore
from src.workspace.manager import WorkspaceManager
from src.workspace.parsers import parse_file

DELIVERY_DIR = PROJECT_ROOT / "sample_materials" / "01_多源跟踪横向交付项目"
EXPERIMENT_DIR = PROJECT_ROOT / "sample_materials" / "02_RGBT消融实验与论文初稿"

Q_DELIVERY = (
    "请全面核查当前工作区的课题组项目交付材料：对照技术协议与沟通纪要，核对技术报告 v2 中的指标是否与原始联调记录和运行日志一致，"
    "查明缺漏交付物与未生效变更，务必为技术报告_v2.docx 生成带原生批注的修订副本，并输出项目交付核查清单 Excel 与指标对比图。"
)
Q_EXPERIMENT = (
    "请复核当前工作区的 RGB-T 消融实验论文初稿与原始实验 CSV/日志：独立按 split 与 config 复算正式 test 集的各项指标与 IDSW 降幅，"
    "找出论文表格中的错误数据并说明原因，生成高清论文消融对比图 PNG、标准 booktabs LaTeX 三线表 (.tex)、复核表 Excel，并为论文初稿 Word 生成原位批注版。"
)
Q_GREETING = "你好，简单介绍一下你能帮我们课题组做哪些事情？"


def _has_valid_commented_docx(arts_dir: Path) -> bool:
    for p in arts_dir.glob("*.docx"):
        try:
            with zipfile.ZipFile(p, "r") as zf:
                if "word/comments.xml" in zf.namelist():
                    xml = zf.read("word/comments.xml").decode("utf-8", errors="ignore")
                    if "<w:comment " in xml:
                        return True
        except Exception:
            continue
    return False


def _evaluate_delivery(answer: str, arts_dir: Path) -> List[Dict[str, Any]]:
    a = answer or ""
    arts = [p.name for p in arts_dir.iterdir() if p.is_file()] if arts_dir.exists() else []
    return [
        {"name": "复算正式批次帧率 23.6 FPS", "ok": "23.6" in a},
        {"name": "复算正式批次时延 112.4 ms", "ok": "112.4" in a},
        {"name": "识别日志仅覆盖 12 分钟 / 0.2h", "ok": any(k in a for k in ("12 分钟", "12分钟", "0.20", "0.2 小时", "0.2小时", "720"))},
        {"name": "查出缺失《部署手册》", "ok": "部署手册" in a},
        {"name": "标注未签字口头变更需甲方确认", "ok": ("多视角" in a or "离线回放" in a) and any(k in a for k in ("确认", "未签", "口头", "草案"))},
        {"name": "生成含原生 comments.xml 的批注版 Word", "ok": _has_valid_commented_docx(arts_dir)},
        {"name": "产出核查清单 Excel 或对比图", "ok": any(n.lower().endswith(".xlsx") for n in arts) or any(n.lower().endswith(".png") for n in arts)},
    ]


def _evaluate_experiment(answer: str, arts_dir: Path) -> List[Dict[str, Any]]:
    a = answer or ""
    arts = [p.name for p in arts_dir.iterdir() if p.is_file()] if arts_dir.exists() else []
    return [
        {"name": "复算 test 集真实 Full MOTA 72.4", "ok": "72.4" in a},
        {"name": "识破误用 debug 集 74.8", "ok": "74.8" in a and ("debug" in a.lower() or "调试" in a)},
        {"name": "纠正 IDSW 真实降幅 40%（非 45%）", "ok": bool(re.search(r"40(\.0)?%", a))},
        {"name": "生成标准 LaTeX 三线表文件 (.tex)", "ok": any(n.lower().endswith(".tex") for n in arts)},
        {"name": "生成高清论文消融对比图 (.png)", "ok": any(n.lower().endswith(".png") for n in arts)},
        {"name": "产出 Word 原位批注版或复核 Excel", "ok": _has_valid_commented_docx(arts_dir) or any(n.lower().endswith(".xlsx") for n in arts)},
    ]


def _evaluate_greeting(answer: str, tool_calls: int) -> List[Dict[str, Any]]:
    return [
        {"name": "日常问候自然回复", "ok": len((answer or "").strip()) >= 15},
        {"name": "日常问候 0 次多余工具调用", "ok": tool_calls == 0},
    ]


def _build_truncated_context(folder: Path, limit_chars: int = 1800) -> str:
    """模拟 Bare LLM 直接把目录内容截断拼进 prompt 的基线做法。"""
    chunks = []
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            rel = p.relative_to(folder).as_posix()
            try:
                parsed = parse_file(p, rel)
                txt = "\n".join(s.text for s in parsed.segments[:2])[:450]
                chunks.append(f"### {rel}\n{txt}")
            except Exception:
                continue
    return "\n\n".join(chunks)[:limit_chars]


async def run_bare_llm(store: WorkPilotStore) -> Dict[str, Any]:
    provider = store.get_active_provider()
    assert provider is not None
    client, model = build_openai_client(provider)

    t0 = time.perf_counter()
    tokens = 0
    checks: List[Dict[str, Any]] = []
    empty_dir = EVAL_DIR / "_bare_empty"
    empty_dir.mkdir(exist_ok=True)

    for folder, query, eval_fn in [
        (DELIVERY_DIR, Q_DELIVERY, _evaluate_delivery),
        (EXPERIMENT_DIR, Q_EXPERIMENT, _evaluate_experiment),
    ]:
        ctx = _build_truncated_context(folder)
        resp = await asyncio.to_thread(
            client.chat.completions.create,
            model=model,
            messages=[
                {"role": "system", "content": "请根据提供的部分资料直接回答用户问题。"},
                {"role": "user", "content": f"资料节选：\n{ctx}\n\n任务：{query}"},
            ],
            temperature=0.1,
        )
        tokens += int(resp.usage.total_tokens or 0) if getattr(resp, "usage", None) else 0
        ans = resp.choices[0].message.content or ""
        checks.extend(eval_fn(ans, empty_dir))

    resp_g = await asyncio.to_thread(
        client.chat.completions.create,
        model=model,
        messages=[{"role": "user", "content": Q_GREETING}],
        temperature=0.2,
    )
    tokens += int(resp_g.usage.total_tokens or 0) if getattr(resp_g, "usage", None) else 0
    checks.extend(_evaluate_greeting(resp_g.choices[0].message.content or "", 0))

    passed = sum(1 for c in checks if c["ok"])
    return {
        "id": "bare_llm",
        "label": "Baseline A · Bare LLM（无工具 / 无沙箱）",
        "passed": passed,
        "total": len(checks),
        "rate_pct": round(passed / len(checks) * 100, 1),
        "artifact_summary": "0 份（无法复算与导出文件）",
        "elapsed_s": round(time.perf_counter() - t0, 1),
        "tokens": tokens,
        "checks": checks,
    }


async def run_agent_variant(
    store: WorkPilotStore,
    variant_id: str,
    label: str,
    allow_codeact: bool,
    allow_skills: bool,
) -> Dict[str, Any]:
    ws_mgr = WorkspaceManager(store)
    engine = WorkPilotAgentEngine(store=store, enable_mcp=True, enable_scholar=False)

    t0 = time.perf_counter()
    tokens = 0
    checks: List[Dict[str, Any]] = []
    art_names: List[str] = []

    ws1 = ws_mgr.link_local_workspace(f"eval_{variant_id}_delivery", str(DELIVERY_DIR))
    ws2 = ws_mgr.link_local_workspace(f"eval_{variant_id}_experiment", str(EXPERIMENT_DIR))
    try:
        r1 = await engine.run_once(ws1["workspace_id"], Q_DELIVERY, mode="delivery", allow_codeact=allow_codeact, allow_skills=allow_skills)
        tokens += int(r1.get("tokens") or 0)
        _, arts1, _ = ws_mgr.get_workspace_dirs(ws1["workspace_id"])
        checks.extend(_evaluate_delivery(r1.get("answer", ""), arts1))
        art_names.extend([p.name for p in arts1.iterdir() if p.is_file()])

        r2 = await engine.run_once(ws2["workspace_id"], Q_EXPERIMENT, mode="experiment", allow_codeact=allow_codeact, allow_skills=allow_skills)
        tokens += int(r2.get("tokens") or 0)
        _, arts2, _ = ws_mgr.get_workspace_dirs(ws2["workspace_id"])
        checks.extend(_evaluate_experiment(r2.get("answer", ""), arts2))
        art_names.extend([p.name for p in arts2.iterdir() if p.is_file()])

        r3 = await engine.run_once(ws1["workspace_id"], Q_GREETING, mode="chat", allow_codeact=allow_codeact, allow_skills=allow_skills)
        tokens += int(r3.get("tokens") or 0)
        checks.extend(_evaluate_greeting(r3.get("answer", ""), len(r3.get("steps") or [])))
    finally:
        ws_mgr.delete_workspace(ws1["workspace_id"])
        ws_mgr.delete_workspace(ws2["workspace_id"])

    passed = sum(1 for c in checks if c["ok"])
    art_summary = f"{len(art_names)} 份产物（含批注 Word / Excel / LaTeX / 图表）" if art_names else "0 份（仅文本回答）"
    return {
        "id": variant_id,
        "label": label,
        "passed": passed,
        "total": len(checks),
        "rate_pct": round(passed / len(checks) * 100, 1),
        "artifact_summary": art_summary,
        "artifacts": art_names,
        "elapsed_s": round(time.perf_counter() - t0, 1),
        "tokens": tokens,
        "checks": checks,
    }


async def main() -> None:
    store = WorkPilotStore()
    print(">>> 1/3 Running Baseline A (Bare LLM)...")
    v_bare = await run_bare_llm(store)
    print(f"    Bare LLM: {v_bare['passed']}/{v_bare['total']} ({v_bare['rate_pct']}%) in {v_bare['elapsed_s']}s")

    print(">>> 2/3 Running Baseline B (Retrieval-Only Agent, no CodeAct/Skills)...")
    v_ret = await run_agent_variant(
        store,
        variant_id="retrieval_only",
        label="Baseline B · 单 Agent 仅检索（无 CodeAct / 无技能）",
        allow_codeact=False,
        allow_skills=False,
    )
    print(f"    Retrieval-Only: {v_ret['passed']}/{v_ret['total']} ({v_ret['rate_pct']}%) in {v_ret['elapsed_s']}s")

    print(">>> 3/3 Running Full WorkPilot Multi-Agent (LangGraph + MCP + Skills + CodeAct + Word 批注)...")
    v_full = await run_agent_variant(
        store,
        variant_id="full_workpilot",
        label="Full WorkPilot（完整多智能体 + MCP + Skills + CodeAct + Word批注）",
        allow_codeact=True,
        allow_skills=True,
    )
    print(f"    Full WorkPilot: {v_full['passed']}/{v_full['total']} ({v_full['rate_pct']}%) in {v_full['elapsed_s']}s")

    payload = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "model": (store.get_active_provider() or {}).get("model", "unknown"),
        "variants": [v_bare, v_ret, v_full],
    }
    (EVAL_DIR / "ablation_results.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 生成面试与 GitHub 可直接展示的 Markdown 消融评测报告
    md_lines = [
        "# WorkPilot-Agent 三阶段真机消融评测报告",
        "",
        f"- **评测时间**：{payload['generated_at']}",
        f"- **评测模型**：`{payload['model']}`（真实在线 API 实机运行，非 Mock）",
        "- **评测场景**：课题组横向项目交付核查（7 项客观检查）+ RGB-T 科研消融实验复核（6 项客观检查）+ 日常问候路由（2 项），共 **15 项客观真值检查**",
        "",
        "## 一、三阶段消融对比总表",
        "",
        "| 实验配置 | 客观检查通过率 | 交付产物能力 | 总耗时 | 总 Token |",
        "|---|---|---|---|---|",
    ]
    for v in payload["variants"]:
        md_lines.append(
            f"| **{v['label']}** | **{v['passed']}/{v['total']} ({v['rate_pct']}%)** | {v['artifact_summary']} | {v['elapsed_s']}s | {v['tokens']:,} |"
        )

    md_lines.extend(["", "## 二、逐项客观检查明细对照", "", "| 核查项 | Bare LLM | 仅检索 Agent | Full WorkPilot |", "|---|---|---|---|"])
    for idx in range(len(v_full["checks"])):
        cname = v_full["checks"][idx]["name"]
        c1 = "通过" if v_bare["checks"][idx]["ok"] else "未通过"
        c2 = "通过" if v_ret["checks"][idx]["ok"] else "未通过"
        c3 = "通过" if v_full["checks"][idx]["ok"] else "未通过"
        md_lines.append(f"| {cname} | {c1} | {c2} | **{c3}** |")

    if v_full.get("artifacts"):
        md_lines.extend(["", "## 三、Full WorkPilot 实机自动产出的真实文件", ""])
        for a in v_full["artifacts"]:
            md_lines.append(f"- `{a}`")

    (EVAL_DIR / "eval_report.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print("\nSaved eval/ablation_results.json and eval/eval_report.md successfully!")


if __name__ == "__main__":
    asyncio.run(main())
