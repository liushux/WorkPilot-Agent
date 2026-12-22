"""
WorkPilot-Agent 核心多智能体编排引擎（LangGraph StateGraph + MemorySaver）：
- 统一底层驱动「项目核查 / 实验复核 / 论文研读 / 科研助手」全部场景，零业务硬编码规则
- Multi-Agent 架构：Supervisor 规划编排 + delegate_subagent 隔离上下文子智能体（防 Context Poisoning）
- Multi-MCP 协议解耦：并发挂载 workspace_mcp（本地文档/代码混合 RAG）+ scholar_mcp（arXiv 实时学术检索）
- CodeAct 安全沙箱：AST 静态审计 + 无密钥子进程 + 自动捕获图表/Excel/LaTeX 产物 + Traceback 自修复
- 原生 Word 原位批注工具（annotate_docx_report）：为课题组报告生成带审阅批注的修订副本，原件零篡改
- Context Engineering：三层记忆（窗口压缩 + 超长输出落盘卸载 + SQLite 长期项目记忆）+ JSONL 全链路 Trace
"""
import asyncio
import contextvars
import json
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, TypedDict

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, StateGraph

from src.agent.context import (
    compact_messages_if_needed,
    format_project_memories,
    offload_if_large,
)
from src.agent.hitl import HITLApprovalManager
from src.agent.hybrid_workflows import (
    _parse_json_relaxed,
    build_deterministic_compliance_matrix,
    build_structured_audit_messages,
    export_styled_audit_excel,
    format_adaptive_markdown,
    ingest_workspace_digest,
    render_booktabs_tex,
    render_hybrid_chart,
    should_use_hybrid_workflow,
    user_explicitly_wants_chart,
)
from src.config import LIMITS, TRACES_DIR
from src.llm.providers import build_openai_client
from src.mcp_server.client import MultiMCPBridge
from src.rag.hybrid_index import WorkspaceHybridIndex
from src.sandbox.codeact import run_codeact_python
from src.security.guard import (
    enforce_airgap_endpoint,
    is_local_or_private_endpoint,
    scan_sensitive_content,
)
from src.skills.registry import SkillRegistry
from src.storage.store import WorkPilotStore
from src.workspace.docx_annotator import annotate_docx
from src.workspace.manager import WorkspaceManager


class AgentState(TypedDict):
    messages: List[Dict[str, Any]]
    plan: List[Dict[str, Any]]
    steps: List[Dict[str, Any]]
    artifacts: List[Dict[str, Any]]
    loaded_skills: List[str]
    step_count: int
    total_tokens: int
    subagent_calls: int
    codeact_calls: int
    verify_retries: int
    final_answer: str
    stop_reason: str


@dataclass
class _RuntimeCtx:
    workspace_id: str
    files_dir: Path
    artifacts_dir: Path
    client: Any
    model: str
    mcp_bridge: Optional[MultiMCPBridge]
    local_index: WorkspaceHybridIndex
    store: WorkPilotStore
    ws_mgr: WorkspaceManager
    skills: SkillRegistry
    event_queue: asyncio.Queue
    trace_events: List[Dict[str, Any]] = field(default_factory=list)
    mode: str = "chat"
    allow_codeact: bool = True
    allow_skills: bool = True
    actor_role: str = "admin"
    approval_mgr: Optional[HITLApprovalManager] = None
    hitl_on_annotate: bool = False
    workspace_name: str = ""
    user_query: str = ""
    history_len: int = 0
    memories_text: str = ""


_CTX_VAR: contextvars.ContextVar[Optional[_RuntimeCtx]] = contextvars.ContextVar("workpilot_runtime_ctx", default=None)


MODE_HINTS: Dict[str, str] = {
    "delivery": "当前用户从【项目核查】视图发起任务（课题组横向项目报告与交付核查）。请优先调用 `load_skill('lab-delivery')`，务必核对协议、多版报告与原始记录，用 Python 独立复算数据，并为被核查的 Word 技术报告生成原位批注修订副本与 Excel 清单。",
    "experiment": "当前用户从【实验复核】视图发起任务（科研实验数据复算、消融分析与论文图表/LaTeX 生成）。请优先调用 `load_skill('experiment-audit')`，务必用 Python 独立复算指标，生成高清论文配图、LaTeX 三线表文件与复核表，若含 Word 初稿且有偏差则输出原位批注版。",
    "paper": "当前用户从【论文研读】视图发起任务（本地 PDF 论文精读与 arXiv 联查）。请优先调用 `load_skill('paper-reading')`，精确标出本地论文页码，按需通过 `search_arxiv_papers` 检索相关最新文献并生成对比表与 BibTeX。",
    "chat": "当前用户从【科研助手】自由对话视图发起任务。若只是日常问候或纯概念交流，请直接简洁作答，勿无故调用工具；若涉及工作区文件、代码仓、论文或实验数据，请先按需加载匹配技能再展开调查与执行。",
}


def _native_tool_schemas(allow_codeact: bool = True, allow_skills: bool = True) -> List[Dict[str, Any]]:
    tools: List[Dict[str, Any]] = [
        {
            "type": "function",
            "function": {
                "name": "update_plan",
                "description": "创建或更新当前复杂任务的执行规划清单（包含每步内容与状态 pending/in_progress/done）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "step": {"type": "string"},
                                    "status": {"type": "string", "enum": ["pending", "in_progress", "done"]},
                                },
                                "required": ["step", "status"],
                            },
                        }
                    },
                    "required": ["steps"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "delegate_subagent",
                "description": "委派独立的隔离上下文子智能体完成长文档精读、多文件条款提取或代码模块梳理，仅返回高密度带溯源的证据摘要，防止主对话上下文膨胀污染。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "subtask": {"type": "string", "description": "明确的子调研任务及期望返回格式"},
                        "focus_files": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：重点关注的文件相对路径列表",
                        },
                    },
                    "required": ["subtask"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "save_project_memory",
                "description": "将本工作区已核实的关键口径、项目共识或研究结论持久化保存至跨会话长期记忆，方便后续轮次自动沿用。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "content": {"type": "string", "description": "简洁明确的可复用事实或口径结论"},
                        "category": {"type": "string", "description": "分类，如 metric / decision / paper / risk"},
                        "source": {"type": "string", "description": "出处文件名与页码/段号"},
                    },
                    "required": ["content"],
                },
            },
        },
    ]

    if allow_skills:
        tools.insert(
            0,
            {
                "type": "function",
                "function": {
                    "name": "load_skill",
                    "description": "按需加载指定专业技能（SKILL.md）的完整执行规范与交付标准（Progressive Skills）。",
                    "parameters": {
                        "type": "object",
                        "properties": {"skill_name": {"type": "string"}},
                        "required": ["skill_name"],
                    },
                },
            },
        )

    if allow_codeact:
        tools.extend(
            [
                {
                    "type": "function",
                    "function": {
                        "name": "run_python",
                        "description": (
                            "在受控 AST 安全沙箱中运行 Python（CodeAct），用于复算 CSV/Excel/Log 实验指标、"
                            "排查批次混用、绘制高清中文论文/报告图表（保存到 ARTIFACTS_DIR）、导出 Excel 清单与 LaTeX 三线表。"
                            "注意：每次调用为独立无状态进程（不保留上次变量），请在同一脚本内完成读取、计算、画图与导出！"
                            "已全局预置（直接调用，严禁 import workpilot/utils）：WORKSPACE_DIR、ARTIFACTS_DIR、pd、np、plt、ACADEMIC_COLORS、"
                            "read_csv_smart、save_csv_bom、save_latex_table、df_to_booktabs_latex(df, caption, label, filename)。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "purpose": {"type": "string", "description": "一句话说明本段代码的计算或生成目的"},
                                "code": {"type": "string", "description": "完整可执行的 Python 代码"},
                            },
                            "required": ["purpose", "code"],
                        },
                    },
                },
                {
                    "type": "function",
                    "function": {
                        "name": "annotate_docx_report",
                        "description": (
                            "为工作区内的 Word 文档（.docx）生成带原生右侧审阅批注的修订副本（保存到 ARTIFACTS_DIR，绝不修改原文件）。"
                            "每条批注通过原文片段 quote 精准定位段落，并在 Word/WPS 中无损展示。"
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "source_file": {"type": "string", "description": "工作区中源 .docx 文件的相对路径"},
                                "output_name": {"type": "string", "description": "输出批注版文件名，如 技术报告_v2_核查批注版.docx"},
                                "annotations": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "quote": {"type": "string", "description": "报告中需要批注的原文句子或关键词"},
                                            "comment": {"type": "string", "description": "清晰专业的核查发现、复算真值与修改建议"},
                                            "p_idx": {"type": "integer", "description": "可选：目标正文段落编号（1-based）"},
                                        },
                                        "required": ["quote", "comment"],
                                    },
                                },
                            },
                            "required": ["source_file", "output_name", "annotations"],
                        },
                    },
                },
            ]
        )
    return tools


def _fallback_workspace_tool_schemas() -> List[Dict[str, Any]]:
    """当 MCP 未启用或降级时的本地只读工具定义（保持相同名称与语义）。"""
    return [
        {
            "type": "function",
            "function": {
                "name": "list_workspace_files",
                "description": "列出当前工作区内所有文件。",
                "parameters": {"type": "object", "properties": {}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "get_document_outline",
                "description": "获取文档大纲、页数或数据表列名。",
                "parameters": {
                    "type": "object",
                    "properties": {"file_path": {"type": "string"}},
                    "required": ["file_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_workspace",
                "description": "混合检索工作区文档与代码（BGE + BM25 + RRF）。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "top_k": {"type": "integer"},
                        "file_filter": {"type": "string"},
                    },
                    "required": ["query"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_document_range",
                "description": "按自然段/页码范围读取连续原文。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "file_path": {"type": "string"},
                        "start_unit": {"type": "integer"},
                        "end_unit": {"type": "integer"},
                    },
                    "required": ["file_path"],
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_code_symbols",
                "description": "按正则检索代码仓或日志文件行号。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "pattern": {"type": "string"},
                        "file_filter": {"type": "string"},
                        "max_hits": {"type": "integer"},
                    },
                    "required": ["pattern"],
                },
            },
        },
    ]


async def _call_workspace_or_mcp(ctx: _RuntimeCtx, name: str, args: Dict[str, Any]) -> tuple[str, bool, str]:
    """统一调度 MCP 工具或在离线/单测模式下自动回退本地索引。返回 (结果文本, 是否经由MCP, 服务名)。"""
    if ctx.mcp_bridge is not None and ctx.mcp_bridge.has_tool(name):
        srv = ctx.mcp_bridge.server_of(name)
        res = await ctx.mcp_bridge.call_tool(name, args)
        return res, True, srv

    # 本地回退
    if name == "list_workspace_files":
        files = ctx.ws_mgr.list_files(ctx.workspace_id)
        return json.dumps({"count": len(files), "files": files}, ensure_ascii=False, indent=2), False, "local"
    if name == "get_document_outline":
        info = ctx.local_index.get_outline(args.get("file_path", ""))
        return json.dumps(info, ensure_ascii=False, indent=2), False, "local"
    if name == "search_workspace":
        hits = ctx.local_index.search(
            query=args.get("query", ""),
            top_k=int(args.get("top_k") or 8),
            file_filter=args.get("file_filter") or None,
        )
        return json.dumps({"query": args.get("query", ""), "hits": hits}, ensure_ascii=False, indent=2), False, "local"
    if name == "read_document_range":
        txt = ctx.local_index.read_range(
            file_path=args.get("file_path", ""),
            start_unit=int(args.get("start_unit") or 1),
            end_unit=int(args.get("end_unit") or 12),
        )
        return txt, False, "local"
    if name == "search_code_symbols":
        hits = ctx.local_index.search_code_symbols(
            pattern=args.get("pattern", ""),
            file_filter=args.get("file_filter") or None,
            max_hits=int(args.get("max_hits") or 30),
        )
        return json.dumps({"count": len(hits), "hits": hits}, ensure_ascii=False, indent=2), False, "local"
    raise ValueError(f"未知只读工具：{name}")


async def _run_isolated_subagent(ctx: _RuntimeCtx, subtask: str, focus_files: Optional[List[str]] = None) -> tuple[str, int, List[str]]:
    """
    隔离上下文子智能体（Subagent）：
    仅携带只读检索工具与干净的独立上下文窗口，避免主 Agent 被长文档原文淹没，
    返回精炼且带文件名/段号/页码溯源的证据摘录。
    """
    ro_tools = (
        list(ctx.mcp_bridge.openai_tools)
        if (ctx.mcp_bridge is not None and ctx.mcp_bridge.openai_tools)
        else _fallback_workspace_tool_schemas()
    )
    focus_hint = f"\n重点关注文件：{', '.join(focus_files)}" if focus_files else ""
    sub_msgs: List[Dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "你是 WorkPilot 的隔离上下文调研子智能体（Research Subagent）。"
                "你的职责是高效地通过只读工具查阅文档、论文或代码，并将查证到的事实浓缩为结构化证据摘要返回给主智能体。\n"
                "硬性规范：\n"
                "1. 每条事实、指标、条款或引文必须标明准确文件名与页码/段落/行号；\n"
                "2. 不要粘贴整篇大段原文，保留最关键的原句摘录与精确数字即可；\n"
                "3. 信息足够时立刻结束调用并输出精简摘要。"
            ),
        },
        {"role": "user", "content": f"子调研任务：{subtask}{focus_hint}"},
    ]

    sub_tokens = 0
    sub_trace: List[str] = []

    for step_i in range(1, LIMITS.subagent_max_steps + 1):
        resp = await asyncio.to_thread(
            ctx.client.chat.completions.create,
            model=ctx.model,
            messages=sub_msgs,
            tools=ro_tools,
            temperature=0.1,
        )
        if getattr(resp, "usage", None):
            sub_tokens += int(resp.usage.total_tokens or 0)

        msg = resp.choices[0].message
        tool_calls = getattr(msg, "tool_calls", None) or []
        asst_dict: Dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        rc = getattr(msg, "reasoning_content", None)
        if rc is not None:
            asst_dict["reasoning_content"] = rc

        if not tool_calls:
            return (msg.content or "").strip() or "子智能体未返回文本摘要。", sub_tokens, sub_trace

        asst_dict["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"},
            }
            for tc in tool_calls
        ]
        sub_msgs.append(asst_dict)

        for tc in tool_calls:
            tname = tc.function.name
            try:
                targs = json.loads(tc.function.arguments or "{}")
            except Exception:
                targs = {}
            sub_trace.append(f"Step {step_i}: {tname}({json.dumps(targs, ensure_ascii=False)[:90]})")
            try:
                out_txt, _, _ = await _call_workspace_or_mcp(ctx, tname, targs)
            except Exception as e:
                out_txt = f"[子智能体工具异常] {type(e).__name__}: {e}"
            sub_msgs.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": offload_if_large(f"sub_{tname}", out_txt, max_chars=4500),
                }
            )

    # 达到最大步数时做一次收口汇总
    sub_msgs.append({"role": "user", "content": "请立即停止工具调用，直接基于已查到的全部证据输出结构化摘要（务必带文件名与段落/页码）。"})
    resp = await asyncio.to_thread(
        ctx.client.chat.completions.create,
        model=ctx.model,
        messages=sub_msgs,
        temperature=0.1,
    )
    if getattr(resp, "usage", None):
        sub_tokens += int(resp.usage.total_tokens or 0)
    return (resp.choices[0].message.content or "").strip(), sub_tokens, sub_trace


async def _emit(ctx: _RuntimeCtx, payload: Dict[str, Any]) -> None:
    ctx.trace_events.append({"ts": round(time.time(), 3), **payload})
    await ctx.event_queue.put(payload)


def _artifact_by_name(ctx: _RuntimeCtx, name: str) -> Optional[Dict[str, Any]]:
    for a in ctx.ws_mgr.list_artifacts(ctx.workspace_id):
        if a["name"] == name:
            return a
    return None


def _extract_fallback_tool_calls(content: str, valid_names: set[str]) -> List[Dict[str, Any]]:
    """
    本地开源模型工具调用协议兼容层（OpenAI-Compatible Fallback Tool-Call Parser）：
    部分本地部署模型（如 Ollama 上的 Qwen2.5-Coder / DeepSeek-R1 等）偶尔不走原生 tool_calls 字段，
    而是把 `{"name": "...", "arguments": {...}}` 或 `<tool_call>...</tool_call>` 输出在文本 content 中。
    本解析器仅在原生 tool_calls 为空且命中已注册工具名时安全兜底解析为标准 tool_calls 结构。
    """
    import re

    text = (content or "").strip()
    if not text or not valid_names:
        return []

    candidates: List[str] = []
    # 1) <tool_call>...</tool_call>
    candidates.extend(re.findall(r"<tool_call>\s*(\{[\s\S]*?\})\s*</tool_call>", text))
    # 2) ```json ... ```
    candidates.extend(re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", text))
    # 3) 整段回复本身就是 JSON 对象或列表
    if not candidates and (text.startswith("{") or text.startswith("[")):
        candidates.append(text)

    parsed_calls: List[Dict[str, Any]] = []
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        items = obj if isinstance(obj, list) else [obj]
        for item in items:
            if not isinstance(item, dict):
                continue
            fn_name = item.get("name") or (item.get("function") or {}).get("name")
            if not isinstance(fn_name, str) or fn_name not in valid_names:
                # 兜底识别本地模型直接把 {"code": "..."} 裸 JSON 输出在正文的情况
                if "run_python" in valid_names and isinstance(item.get("code"), str) and item["code"].strip():
                    parsed_calls.append(
                        {
                            "id": f"call_fb_{uuid.uuid4().hex[:10]}",
                            "type": "function",
                            "function": {
                                "name": "run_python",
                                "arguments": json.dumps(
                                    {"purpose": str(item.get("purpose") or "Python 复算与绘图"), "code": item["code"]},
                                    ensure_ascii=False,
                                ),
                            },
                        }
                    )
                continue
            fn_args = item.get("arguments")
            if fn_args is None and isinstance(item.get("function"), dict):
                fn_args = item["function"].get("arguments")
            if fn_args is None:
                fn_args = {}
            args_str = fn_args if isinstance(fn_args, str) else json.dumps(fn_args, ensure_ascii=False)
            parsed_calls.append(
                {
                    "id": f"call_fb_{uuid.uuid4().hex[:10]}",
                    "type": "function",
                    "function": {"name": fn_name, "arguments": args_str},
                }
            )
    return parsed_calls


async def _agent_node(state: AgentState) -> Dict[str, Any]:
    ctx = _CTX_VAR.get()
    assert ctx is not None

    if state["step_count"] >= LIMITS.max_steps:
        return {"stop_reason": "max_steps"}
    if state["total_tokens"] >= LIMITS.token_budget:
        return {"stop_reason": "token_budget"}

    # Context Engineering：协议安全上下文摘要压缩
    msgs, did_compact, before_tok, after_tok = await asyncio.to_thread(
        compact_messages_if_needed, state["messages"], ctx.client, ctx.model
    )
    if did_compact:
        await _emit(
            ctx,
            {
                "type": "context_compacted",
                "before_tokens": before_tok,
                "after_tokens": after_tok,
            },
        )

    # 预算预警信号：当接近步数或 Token 上限时提前提醒先完成批注/图表/Excel 等关键交付动作
    near_limit = (state["step_count"] >= LIMITS.max_steps - 4) or (state["total_tokens"] >= int(LIMITS.token_budget * 0.72))
    already_warned = any(
        m.get("role") == "user" and "[系统预算预警]" in str(m.get("content") or "")
        for m in msgs[-4:]
    )
    if near_limit and not already_warned and state["step_count"] >= 3:
        msgs = list(msgs) + [
            {
                "role": "user",
                "content": "[系统预算预警] 本轮剩余步数与 Token 预算有限，请停止继续大范围通读文档，立即基于已查证证据执行关键交付工具（如 annotate_docx_report / run_python 导出图表或清单）并在下一步完成汇总汇报。",
            }
        ]

    mcp_tools = (
        ctx.mcp_bridge.openai_tools
        if (ctx.mcp_bridge is not None and ctx.mcp_bridge.openai_tools)
        else _fallback_workspace_tool_schemas()
    )
    all_tools = mcp_tools + _native_tool_schemas(
        allow_codeact=ctx.allow_codeact,
        allow_skills=ctx.allow_skills,
    )

    resp = await asyncio.to_thread(
        ctx.client.chat.completions.create,
        model=ctx.model,
        messages=msgs,
        tools=all_tools,
        temperature=0.15,
    )

    used = int(resp.usage.total_tokens or 0) if getattr(resp, "usage", None) else 0
    msg = resp.choices[0].message
    tool_calls = getattr(msg, "tool_calls", None) or []

    asst_dict: Dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    rc = getattr(msg, "reasoning_content", None)
    if rc is not None:
        asst_dict["reasoning_content"] = rc

    if tool_calls:
        asst_dict["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"},
            }
            for tc in tool_calls
        ]
        return {
            "messages": msgs + [asst_dict],
            "step_count": state["step_count"] + 1,
            "total_tokens": state["total_tokens"] + used,
        }

    # 本地开源模型工具调用协议兜底解析（兼容 Qwen2.5-Coder 等把 tool_call JSON 写在正文里的模型）
    valid_tool_names = {t["function"]["name"] for t in all_tools if isinstance(t.get("function"), dict)}
    fallback_calls = _extract_fallback_tool_calls(msg.content or "", valid_tool_names)
    if fallback_calls:
        asst_dict["content"] = ""
        asst_dict["tool_calls"] = fallback_calls
        return {
            "messages": msgs + [asst_dict],
            "step_count": state["step_count"] + 1,
            "total_tokens": state["total_tokens"] + used,
        }

    answer = (msg.content or "").strip()
    return {
        "messages": msgs + [asst_dict],
        "step_count": state["step_count"] + 1,
        "total_tokens": state["total_tokens"] + used,
        "final_answer": answer,
        "stop_reason": "completed",
    }


async def _tools_node(state: AgentState) -> Dict[str, Any]:
    ctx = _CTX_VAR.get()
    assert ctx is not None

    last_msg = state["messages"][-1]
    tool_calls = last_msg.get("tool_calls") or []
    new_msgs = list(state["messages"])
    new_plan = list(state["plan"])
    new_steps = list(state["steps"])
    new_arts = list(state["artifacts"])
    known_art_names = {a["name"] for a in new_arts}
    new_skills = list(state["loaded_skills"])
    extra_tokens = 0
    sub_calls = state["subagent_calls"]
    code_calls = state["codeact_calls"]

    for tc in tool_calls:
        tc_id = tc["id"]
        name = tc["function"]["name"]
        raw_args = tc["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw_args)
        except Exception:
            args = {}

        await _emit(ctx, {"type": "tool_start", "tool": name, "args": args})
        t0 = time.perf_counter()
        ok = True
        via_mcp = False
        mcp_server = ""
        code_text = ""
        stdout_text = ""
        stderr_text = ""
        purpose = str(args.get("purpose") or "")
        sub_trace: List[str] = []

        try:
            if name == "load_skill":
                sname = str(args.get("skill_name") or "").strip()
                result_text = ctx.skills.get_skill_body(sname)
                if sname not in new_skills:
                    new_skills.append(sname)
                await _emit(ctx, {"type": "skill_loaded", "skill": sname})

            elif name == "update_plan":
                steps_arg = args.get("steps") or []
                new_plan = [
                    {"step": str(s.get("step") or ""), "status": str(s.get("status") or "pending")}
                    for s in steps_arg
                    if isinstance(s, dict) and s.get("step")
                ]
                await _emit(ctx, {"type": "plan_update", "plan": new_plan})
                result_text = f"规划已更新，共 {len(new_plan)} 项。"

            elif name == "delegate_subagent":
                sub_calls += 1
                subtask = str(args.get("subtask") or "")
                focus = args.get("focus_files") if isinstance(args.get("focus_files"), list) else None
                purpose = subtask[:80]
                summary, s_tok, sub_trace = await _run_isolated_subagent(ctx, subtask, focus_files=focus)
                extra_tokens += s_tok
                result_text = f"[Subagent 隔离调研摘要 · 消耗 {s_tok} tokens]\n{summary}"

            elif name == "save_project_memory":
                mid = ctx.store.add_memory(
                    workspace_id=ctx.workspace_id,
                    content=str(args.get("content") or ""),
                    category=str(args.get("category") or "fact"),
                    source=str(args.get("source") or ""),
                )
                result_text = f"已写入工作区长期记忆 (id={mid})，后续会话将自动沿用。"

            elif name == "run_python":
                code_calls += 1
                code_text = str(args.get("code") or "")
                if not code_text.strip():
                    for k, v in args.items():
                        if ("code" in k.lower() or "script" in k.lower()) and isinstance(v, str) and v.strip():
                            code_text = v
                            break
                res = await asyncio.to_thread(
                    run_codeact_python, code_text, ctx.files_dir, ctx.artifacts_dir
                )
                ok = bool(res["ok"])
                if res.get("blocked"):
                    ctx.store.append_audit_log(
                        actor_role=ctx.actor_role,
                        action="CODEACT_BLOCKED",
                        workspace_id=ctx.workspace_id,
                        target="run_python",
                        outcome="deny",
                        detail=res.get("stderr", "")[:220],
                    )
                stdout_text = res.get("stdout", "")
                stderr_text = res.get("stderr", "")
                created_names = res.get("created_artifacts") or []
                for aname in created_names:
                    art = _artifact_by_name(ctx, aname)
                    if art and aname not in known_art_names:
                        known_art_names.add(aname)
                        new_arts.append(art)
                        await _emit(ctx, {"type": "artifact_created", "artifact": art})
                parts = []
                if stdout_text:
                    parts.append(f"[STDOUT]\n{stdout_text}")
                if stderr_text:
                    parts.append(f"[STDERR]\n{stderr_text}")
                if created_names:
                    parts.append(f"[已生成产物] {', '.join(created_names)}")
                # 重复无进展代码调用熔断提示
                prev_same = any(
                    s.get("tool") == "run_python" and s.get("code") == code_text
                    for s in new_steps
                )
                if prev_same and not created_names:
                    parts.append("[系统提示] 你重复执行了与前一步完全相同的代码且未产生新产物，请修改代码逻辑（不要重复提交相同脚本）。")
                result_text = "\n\n".join(parts) if parts else ("执行成功（无标准输出，请用 print() 打印计算结果）。" if ok else "执行失败。")

            elif name == "annotate_docx_report":
                src_rel = str(args.get("source_file") or "")
                out_name = Path(str(args.get("output_name") or "技术报告_核查批注版.docx")).name
                if not out_name.lower().endswith(".docx"):
                    out_name += ".docx"
                ann_list = args.get("annotations") or []
                purpose = f"原位批注 {src_rel} -> {out_name}"

                approved_write = True
                reject_note = ""
                if ctx.hitl_on_annotate and ctx.approval_mgr is not None:
                    req = ctx.approval_mgr.create_request(
                        workspace_id=ctx.workspace_id,
                        action="annotate_docx_report",
                        reason=f"即将为 {src_rel} 生成含 {len(ann_list)} 条原生批注的 Word 修订副本（{out_name}），请人工确认后写入。",
                        details={
                            "source_file": src_rel,
                            "output_name": out_name,
                            "annotation_count": len(ann_list),
                            "previews": [str(x.get("comment") or "")[:60] for x in ann_list[:4]],
                        },
                        risk_level="medium",
                    )
                    await _emit(
                        ctx,
                        {
                            "type": "hitl_required",
                            "approval_id": req.approval_id,
                            "action": req.action,
                            "risk_level": req.risk_level,
                            "reason": req.reason,
                            "details": req.details,
                        },
                    )
                    dec = await ctx.approval_mgr.wait_for_decision(req.approval_id)
                    approved_write = dec.approved
                    reject_note = dec.note
                    ctx.store.append_audit_log(
                        actor_role=dec.role or ctx.actor_role,
                        action="HITL_APPROVED" if dec.approved else "HITL_REJECTED",
                        workspace_id=ctx.workspace_id,
                        target=out_name,
                        outcome="allow" if dec.approved else "deny",
                        detail=dec.note or req.reason,
                    )
                    await _emit(
                        ctx,
                        {
                            "type": "hitl_resolved",
                            "approval_id": req.approval_id,
                            "approved": dec.approved,
                            "note": dec.note,
                        },
                    )

                if not approved_write:
                    ok = False
                    result_text = f"人工审批拒绝了本次 Word 批注写入（备注：{reject_note or '无'}）。请直接文字汇报结论，不再重复尝试写入该文件。"
                else:
                    src_abs = ctx.ws_mgr.resolve_workspace_file(ctx.workspace_id, src_rel)
                    out_abs = (ctx.artifacts_dir / out_name).resolve()
                    res = await asyncio.to_thread(annotate_docx, src_abs, out_abs, ann_list)
                    art = _artifact_by_name(ctx, out_abs.name)
                    if art and out_abs.name not in known_art_names:
                        known_art_names.add(out_abs.name)
                        new_arts.append(art)
                        await _emit(ctx, {"type": "artifact_created", "artifact": art})
                    details = res.get("details") or []
                    if details and all(d.get("match_mode") == "fallback_top" for d in details):
                        res["warning"] = (
                            "全部批注的 quote 均未在原文中精确命中（已回退到文首）。"
                            "请先用 read_document_range 读取该 Word 文档真实段落后，传入真实原文 quote 重新生成批注版。"
                        )
                    result_text = json.dumps(res, ensure_ascii=False, indent=2)

            else:
                result_text, via_mcp, mcp_server = await _call_workspace_or_mcp(ctx, name, args)

        except Exception as e:
            ok = False
            stderr_text = f"{type(e).__name__}: {e}"
            result_text = f"[工具执行异常] {stderr_text}。请根据报错修正参数或切换排查策略。"

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        record = {
            "tool": name,
            "via_mcp": via_mcp,
            "mcp_server": mcp_server,
            "ok": ok,
            "ms": elapsed_ms,
            "purpose": purpose,
            "args": {k: (v if k != "code" else f"<{len(str(v))} chars>") for k, v in args.items()},
            "code": code_text,
            "stdout": stdout_text[:2000],
            "stderr": stderr_text[:1000],
            "sub_trace": sub_trace,
            "preview": result_text[:450] if not code_text else "",
        }
        new_steps.append(record)
        await _emit(ctx, {"type": "tool_end", "record": record})

        new_msgs.append(
            {
                "role": "tool",
                "tool_call_id": tc_id,
                "content": offload_if_large(name, result_text),
            }
        )

    return {
        "messages": new_msgs,
        "plan": new_plan,
        "steps": new_steps,
        "artifacts": new_arts,
        "loaded_skills": new_skills,
        "total_tokens": state["total_tokens"] + extra_tokens,
        "subagent_calls": sub_calls,
        "codeact_calls": code_calls,
    }


async def _finalize_node(state: AgentState) -> Dict[str, Any]:
    """当触发步数或 Token 预算熔断时，强制输出一次完整、带证据溯源的收尾汇报。"""
    ctx = _CTX_VAR.get()
    assert ctx is not None
    if state.get("final_answer"):
        return {}

    msgs = list(state["messages"])
    msgs.append(
        {
            "role": "user",
            "content": "已达到本轮步数或 Token 预算上限，请立即停止调用工具，严格基于已核实的检索证据、Python 复算输出和已生成产物，给出结构清晰的最终专业结论与待确认项。",
        }
    )
    resp = await asyncio.to_thread(
        ctx.client.chat.completions.create,
        model=ctx.model,
        messages=msgs,
        temperature=0.1,
    )
    used = int(resp.usage.total_tokens or 0) if getattr(resp, "usage", None) else 0
    ans = (resp.choices[0].message.content or "").strip()
    return {
        "final_answer": ans,
        "total_tokens": state["total_tokens"] + used,
    }


def _route_after_agent(state: AgentState) -> str:
    if state.get("stop_reason") in ("max_steps", "token_budget"):
        return "finalize"
    last = state["messages"][-1] if state["messages"] else {}
    if last.get("tool_calls"):
        return "tools"
    # 无论 final_answer 是否为空，只要未触达硬预算上限且未发 tool_calls，均必须进入 verify 节点把关
    return "verify"


async def _verify_node(state: AgentState) -> Dict[str, Any]:
    """
    确定性防幻觉校验节点（Production Verification Guardrail）：
    在最终输出前做五项硬检查，专门根治小参数本地模型（如 7B/8B/14B）报错不改、编造数据、虚构文件或格式不合规的问题：
      1. CodeAct 失败未修复校验：若本轮尝试过 run_python 但全部报错（0 次成功），直接打回强制修正代码重跑；
      2. 幽灵产物拦截校验：若回复中声称已生成某 .png/.tex/.xlsx/.docx 文件，但 ARTIFACTS_DIR 中实际不存在，直接打回；
      3. 数据表未复算拦截：工作区含 CSV/Excel 且用户明确要求复算/画图却一次未跑 Python，打回强制复算；
      4. 学术 LaTeX 三线表规范校验：若用户要求三线表，拦截普通 \\hline 竖线表并引导调用 df_to_booktabs_latex；
      5. 明确交付产物落盘校验：若用户明确要求生成图表或 LaTeX 文件但本轮未落盘对应 .png / .tex，打回补齐。
    """
    import re

    ctx = _CTX_VAR.get()
    if ctx is None or not ctx.allow_codeact:
        return {"stop_reason": "verified"}
    if state.get("verify_retries", 0) >= 2:
        ans = state.get("final_answer") or ""
        actual_arts = {a["name"] for a in (state.get("artifacts") or [])}
        actual_arts |= {p.name for p in ctx.artifacts_dir.iterdir() if p.is_file()} if ctx.artifacts_dir.exists() else set()
        ws_filenames = {Path(f["path"]).name for f in ctx.ws_mgr.list_files(ctx.workspace_id)}
        claimed = re.findall(r"[\w\u4e00-\u9fff\-]+\.(?:png|tex|xlsx|docx)", ans)
        phantom = [fn for fn in dict.fromkeys(claimed) if fn not in actual_arts and fn not in ws_filenames]
        if phantom:
            actual_desc = "、".join(sorted(actual_arts)) if actual_arts else "无"
            warn = (
                f"\n\n> **系统确定性核验提示**：经检查工作区产物目录，回复中提及的 `{'`, `'.join(phantom[:4])}` 尚未实际落盘；"
                f"当前已验证落盘的真实产物为：`{actual_desc}`。"
            )
            return {"final_answer": ans + warn, "stop_reason": "verified_with_warning"}
        return {"stop_reason": "verified"}

    steps = state.get("steps") or []
    ans = state.get("final_answer") or ""
    created_in_run = {a["name"] for a in (state.get("artifacts") or [])}
    actual_arts = set(created_in_run)
    actual_arts |= {p.name for p in ctx.artifacts_dir.iterdir() if p.is_file()} if ctx.artifacts_dir.exists() else set()

    py_steps = [s for s in steps if s.get("tool") == "run_python"]
    py_ok = [s for s in py_steps if s.get("ok") is True]

    issues: List[str] = []

    # 检查 0：思考型本地模型返回空正文且未发工具调用
    if not ans.strip():
        issues.append(
            "你上一轮既没有调用工具也没有输出最终正文。请立即继续调用工具完成未尽的计算/文档读取/产物保存，或基于已验证数据输出完整结论！"
        )

    # 检查 1：Python 全部报错却跳过重试直接作答
    if py_steps and not py_ok:
        last_err = (py_steps[-1].get("stderr") or "代码执行报错")[-350:]
        issues.append(
            f"你刚才运行的 {len(py_steps)} 次 `run_python` 全部报错（最后一次报错：{last_err}），没有任何一次成功执行！"
            "严禁编造或猜测实验数字，请立刻修正 Python 代码并确保成功运行输出真实计算结果！"
        )

    # 检查 2：声称生成了不存在的幽灵产物文件
    claimed_files = re.findall(r"[\w\u4e00-\u9fff\-]+\.(?:png|tex|xlsx|docx)", ans)
    ws_filenames = {Path(f["path"]).name for f in ctx.ws_mgr.list_files(ctx.workspace_id)}
    phantom = [
        fn for fn in dict.fromkeys(claimed_files)
        if fn not in actual_arts and fn not in ws_filenames
    ]
    if phantom:
        issues.append(
            f"你在回复中提到了产物文件名 {', '.join(phantom[:4])}，但 `ARTIFACTS_DIR` 中根本没有生成这些文件！"
            "请务必调用 `run_python`（保存到 `ARTIFACTS_DIR`）或 `annotate_docx_report` 真正生成文件，严禁口头虚构文件！"
        )

    # 检查 3：存在数据文件且用户明确要求复算/制图却一次未调用 Python
    user_q = next((str(m.get("content") or "") for m in state.get("messages", []) if m.get("role") == "user"), "")
    has_data = any(f["category"] == "data" for f in ctx.ws_mgr.list_files(ctx.workspace_id))
    asks_calc = any(k in user_q for k in ("复算", "计算", "画图", "柱状图", "LaTeX", "对比图", "Excel", "Python"))
    if has_data and asks_calc and not py_steps:
        issues.append("工作区包含原始数据表且用户明确要求复算/制图，但你尚未调用 `run_python` 真实计算。请立即用 Python 读取真实文件计算。")

    # 检查 4：学术 LaTeX 三线表规范校验
    asks_latex = any(k in user_q for k in ("三线表", "booktabs", "LaTeX", "latex"))
    if asks_latex and "\\begin{tabular}" in ans and ("\\toprule" not in ans or "\\hline" in ans):
        issues.append(
            "你输出的 LaTeX 表格使用了普通 `\\hline` 或缺少 `\\toprule / \\midrule / \\bottomrule`，不符合学术三线表规范！"
            "请在 `run_python` 中直接调用预置函数 `df_to_booktabs_latex(summary_df, caption='...', label='tab:ablation', filename='ablation_table.tex')` 生成规范三线表并打印输出。"
        )

    # 检查 5：用户明确要求画图或导出三线表但本轮尚未落盘产物
    asks_chart = any(k in user_q for k in ("柱状图", "折线图", "对比图", "画图", "图表"))
    if asks_chart and not any(n.lower().endswith(".png") for n in created_in_run):
        issues.append(
            "用户明确要求生成对比图，但本轮尚未在 `ARTIFACTS_DIR` 中落盘任何 `.png` 图片！"
            "请调用 `run_python` 用 matplotlib 绘图并执行 `plt.savefig(ARTIFACTS_DIR / 'ablation_comparison.png', dpi=180, bbox_inches='tight')`。"
        )
    if asks_latex and not any(n.lower().endswith(".tex") for n in created_in_run):
        issues.append(
            "用户明确要求生成 LaTeX 三线表，但本轮尚未保存 `.tex` 文件到 `ARTIFACTS_DIR`！"
            "请在 `run_python` 中调用 `df_to_booktabs_latex(df, caption='...', label='tab:ablation', filename='ablation_table.tex')` 将 `.tex` 落盘。"
        )

    # 检查 6：文档核对/批注前未真实读取文档原文拦截
    ws_files = ctx.ws_mgr.list_files(ctx.workspace_id)
    has_doc_or_log = any(f["category"] in ("document", "code") for f in ws_files)
    asks_audit_doc = any(k in user_q for k in ("初稿", "论文", "报告", "核对", "批注", "合同", "日志"))
    read_tools = {"read_document_range", "search_workspace", "get_document_outline", "delegate_subagent"}
    did_read_doc = any(s.get("tool") in read_tools and s.get("ok") for s in steps)
    if has_doc_or_log and asks_audit_doc and not did_read_doc:
        issues.append(
            "工作区包含文档/日志且用户要求核对原文或添加批注，但你尚未调用 `read_document_range` / `search_workspace` 读取文档与日志原文！"
            "严禁凭猜测批注或评价原文，请立即调用 `read_document_range` 读取目标文档与日志后再做核对与批注。"
        )

    if not issues:
        await _emit(ctx, {"type": "verify_passed", "retries": state.get("verify_retries", 0)})
        return {"stop_reason": "verified"}

    attempt = state.get("verify_retries", 0) + 1
    await _emit(ctx, {"type": "verify_rejected", "attempt": attempt, "issues": issues})
    feedback = (
        f"[系统确定性校验驳回 · 第 {attempt} 次 — 请修正后重新提交]\n"
        + "\n".join(f"- {x}" for x in issues)
        + "\n提示：请严格使用系统提示中已给出的工作区真实文件名和 CSV 列名；画图使用 `plt.savefig(ARTIFACTS_DIR / 'ablation_comparison.png', bbox_inches='tight')`；"
        "生成三线表直接调用已预置函数 `df_to_booktabs_latex(df, caption, label, filename='ablation_table.tex')`。"
    )
    return {
        "messages": list(state["messages"]) + [{"role": "user", "content": feedback}],
        "final_answer": "",
        "stop_reason": "retry_verify",
        "verify_retries": attempt,
    }


def _route_after_verify(state: AgentState) -> str:
    if state.get("stop_reason") == "retry_verify":
        return "agent"
    return END


def _route_entry(state: AgentState) -> str:
    """LangGraph 入口智能路由：交付/实验综合体检走高速确定性混合流水线，其余开放追问/巨型文档走 ReAct + RAG + Subagent。"""
    ctx = _CTX_VAR.get()
    if ctx is None:
        return "agent"
    ws_files = ctx.ws_mgr.list_files(ctx.workspace_id)
    if should_use_hybrid_workflow(
        mode=ctx.mode,
        user_query=ctx.user_query,
        ws_files=ws_files,
        files_dir=ctx.files_dir,
        allow_codeact=ctx.allow_codeact,
        history_len=ctx.history_len,
    ):
        return "hybrid_audit"
    return "agent"


async def _hybrid_audit_node(state: AgentState) -> Dict[str, Any]:
    """
    生产级三阶段混合流水线节点（Deterministic Ingest -> Structured Cross-Audit -> Deterministic Deliverable Renderer）：
    解决本地 14B 模型在纯 ReAct 循环中慢（250s）、多轮易丢项、偶发吐出裸 JSON/代码的问题；
    若结构化解析异常，则自动无缝回退到开放 ReAct 节点继续执行。
    """
    ctx = _CTX_VAR.get()
    assert ctx is not None

    plan = [
        {"step": "全量解析工作区文档、代码与 CSV 原始表并自动预复算", "status": "in_progress"},
        {"step": "跨文件语义交叉核查（协议 vs 代码 vs 仿真/实验 vs 初稿）", "status": "pending"},
        {"step": "确定性渲染对比图、整改台账 Excel / LaTeX 与 Word 原位批注", "status": "pending"},
    ]
    await _emit(ctx, {"type": "plan_update", "plan": plan})

    steps: List[Dict[str, Any]] = []
    arts: List[Dict[str, Any]] = []
    known_art_names: set[str] = set()
    loaded_skills = ["lab-delivery" if ctx.mode == "delivery" else "experiment-audit"]
    await _emit(ctx, {"type": "skill_loaded", "skill": loaded_skills[0]})

    # Stage 1: 确定性全量解析与 Pandas 预复算
    await _emit(ctx, {"type": "tool_start", "tool": "ingest_workspace", "args": {"purpose": "全量解析文档、代码并确定性复算 CSV"}})
    t1 = time.perf_counter()
    ws_files = ctx.ws_mgr.list_files(ctx.workspace_id)
    digest, meta = await asyncio.to_thread(ingest_workspace_digest, ctx.files_dir, ws_files)
    rec1 = {
        "tool": "ingest_workspace",
        "via_mcp": False,
        "mcp_server": "",
        "ok": True,
        "ms": int((time.perf_counter() - t1) * 1000),
        "purpose": f"全量解析 {meta['parsed_count']} 份文件并完成 Pandas 精确预复算",
        "args": {"files": meta["parsed_count"], "csv": len(meta["csv_files"]), "docx": len(meta["docx_files"]), "code": len(meta["code_files"])},
        "code": "",
        "stdout": "",
        "stderr": "",
        "sub_trace": [],
        "preview": digest[:420],
    }
    steps.append(rec1)
    await _emit(ctx, {"type": "tool_end", "record": rec1})

    plan[0]["status"] = "done"
    plan[1]["status"] = "in_progress"
    await _emit(ctx, {"type": "plan_update", "plan": plan})

    # Stage 2: 聚焦高召回结构化语义交叉审计
    await _emit(ctx, {"type": "tool_start", "tool": "structured_audit", "args": {"purpose": "跨文件逐项参数对账（任务书/代码/实测/初稿）"}})
    t2 = time.perf_counter()
    want_chart = user_explicitly_wants_chart(ctx.user_query, ctx.mode)
    audit_msgs = build_structured_audit_messages(
        mode=ctx.mode,
        workspace_name=ctx.workspace_name,
        user_query=ctx.user_query,
        digest=digest,
        meta=meta,
        memories_text=ctx.memories_text,
        want_chart=want_chart,
    )
    used_tokens = 0
    raw_json_str = ""
    try:
        try:
            resp = await asyncio.to_thread(
                ctx.client.chat.completions.create,
                model=ctx.model,
                messages=audit_msgs,
                temperature=0.1,
                response_format={"type": "json_object"},
            )
        except Exception:
            resp = await asyncio.to_thread(
                ctx.client.chat.completions.create,
                model=ctx.model,
                messages=audit_msgs,
                temperature=0.1,
            )
        if getattr(resp, "usage", None):
            used_tokens = int(resp.usage.total_tokens or 0)
        raw_json_str = (resp.choices[0].message.content or "").strip()
    except Exception:
        return {"stop_reason": "fallback_react", "total_tokens": state["total_tokens"] + used_tokens}

    audit_data = _parse_json_relaxed(raw_json_str)
    if not audit_data or not (audit_data.get("findings") or audit_data.get("executive_summary")):
        # 自动回退到完整 ReAct 路径，保障零失败
        return {"stop_reason": "fallback_react", "total_tokens": state["total_tokens"] + used_tokens}

    rec2 = {
        "tool": "structured_audit",
        "via_mcp": False,
        "mcp_server": "",
        "ok": True,
        "ms": int((time.perf_counter() - t2) * 1000),
        "purpose": f"交叉审计完成，识别 {len(audit_data.get('findings') or [])} 项核查发现",
        "args": {"findings": len(audit_data.get("findings") or [])},
        "code": "",
        "stdout": "",
        "stderr": "",
        "sub_trace": [],
        "preview": str(audit_data.get("executive_summary") or "")[:360],
    }
    steps.append(rec2)
    await _emit(ctx, {"type": "tool_end", "record": rec2})

    plan[1]["status"] = "done"
    plan[2]["status"] = "in_progress"
    await _emit(ctx, {"type": "plan_update", "plan": plan})

    # Stage 3: 自适应渲染交付件（确定性红绿灯矩阵 + 按需绘图 + 精排多Sheet Excel + 按需 LaTeX + Word 原位批注）
    generated_names: List[str] = []
    tex_code: Optional[str] = None
    docx_res: Optional[Dict[str, Any]] = None

    # 3a) 确定性红绿灯达标矩阵（有多工况/多指标 CSV 时自动构建，100% 精确计算零幻觉）
    matrix_spec = audit_data.get("compliance_matrix_spec") or {}
    matrix_result: Optional[Dict[str, Any]] = None
    if matrix_spec.get("enabled") and meta["csv_files"]:
        matrix_result = await asyncio.to_thread(build_deterministic_compliance_matrix, matrix_spec, ctx.files_dir)

    # 3b) 仅在用户明确要求画图（或实验模式）时才按需渲染 PNG 图，绝不强行塞入拥挤多柱图
    chart_spec = audit_data.get("chart_spec") or {}
    if want_chart and chart_spec.get("enabled") and meta["csv_files"]:
        await _emit(ctx, {"type": "tool_start", "tool": "render_chart", "args": {"purpose": "按需生成高清对比图 PNG"}})
        tc = time.perf_counter()
        chart_path = await asyncio.to_thread(render_hybrid_chart, chart_spec, ctx.files_dir, ctx.artifacts_dir)
        ok_c = chart_path is not None
        if ok_c:
            generated_names.append(chart_path.name)
            art = _artifact_by_name(ctx, chart_path.name)
            if art and chart_path.name not in known_art_names:
                known_art_names.add(chart_path.name)
                arts.append(art)
                await _emit(ctx, {"type": "artifact_created", "artifact": art})
        rec_c = {
            "tool": "render_chart",
            "via_mcp": False,
            "mcp_server": "",
            "ok": ok_c,
            "ms": int((time.perf_counter() - tc) * 1000),
            "purpose": f"渲染高清对比图：{chart_path.name}" if ok_c else "跳过绘图",
            "args": {"csv_file": chart_spec.get("csv_file", "")},
            "code": "",
            "stdout": "",
            "stderr": "",
            "sub_trace": [],
            "preview": f"已落盘 {chart_path.name}" if ok_c else "",
        }
        steps.append(rec_c)
        await _emit(ctx, {"type": "tool_end", "record": rec_c})

    # 3c) 精排多 Sheet Excel 台账（Sheet 1 问题整改清单 + Sheet 2 彩色红绿灯矩阵）
    findings = audit_data.get("findings") or []
    if findings or matrix_result:
        await _emit(ctx, {"type": "tool_start", "tool": "export_audit_excel", "args": {"purpose": "导出精排整改清单与达标矩阵 Excel"}})
        te = time.perf_counter()
        xlsx_name = "实验复核汇总表.xlsx" if ctx.mode == "experiment" else "项目交付核查清单.xlsx"
        xlsx_path = await asyncio.to_thread(export_styled_audit_excel, findings, matrix_result, ctx.artifacts_dir, xlsx_name)
        ok_e = xlsx_path is not None
        if ok_e:
            generated_names.append(xlsx_path.name)
            art = _artifact_by_name(ctx, xlsx_path.name)
            if art and xlsx_path.name not in known_art_names:
                known_art_names.add(xlsx_path.name)
                arts.append(art)
                await _emit(ctx, {"type": "artifact_created", "artifact": art})
        rec_e = {
            "tool": "export_audit_excel",
            "via_mcp": False,
            "mcp_server": "",
            "ok": ok_e,
            "ms": int((time.perf_counter() - te) * 1000),
            "purpose": f"导出精排台账：{xlsx_name}（含 {len(findings)} 条核查发现）",
            "args": {"rows": len(findings)},
            "code": "",
            "stdout": "",
            "stderr": "",
            "sub_trace": [],
            "preview": f"已落盘 {xlsx_name}",
        }
        steps.append(rec_e)
        await _emit(ctx, {"type": "tool_end", "record": rec_e})

    # 3c) 学术 booktabs LaTeX 三线表（实验复核模式或模型显式启用时）
    latex_spec = audit_data.get("latex_spec") or {}
    if ctx.mode == "experiment" and not latex_spec.get("enabled") and meta["csv_files"]:
        latex_spec = {
            "enabled": True,
            "filename": "ablation_table.tex",
            "csv_file": meta["csv_files"][0],
            "filter_col": chart_spec.get("filter_col", ""),
            "filter_val": chart_spec.get("filter_val", ""),
            "group_col": chart_spec.get("x_col", ""),
            "metric_cols": [m["col"] for m in (chart_spec.get("metrics") or []) if isinstance(m, dict) and m.get("col")],
            "caption": "消融实验正式测试集指标对比",
            "label": "tab:ablation",
        }
    if latex_spec.get("enabled") and meta["csv_files"]:
        await _emit(ctx, {"type": "tool_start", "tool": "render_latex_table", "args": {"purpose": "生成 booktabs 规范 LaTeX 三线表"}})
        tl = time.perf_counter()
        tex_pair = await asyncio.to_thread(render_booktabs_tex, latex_spec, ctx.files_dir, ctx.artifacts_dir)
        ok_l = tex_pair is not None
        if ok_l:
            tex_path, tex_code = tex_pair
            generated_names.append(tex_path.name)
            art = _artifact_by_name(ctx, tex_path.name)
            if art and tex_path.name not in known_art_names:
                known_art_names.add(tex_path.name)
                arts.append(art)
                await _emit(ctx, {"type": "artifact_created", "artifact": art})
        rec_l = {
            "tool": "render_latex_table",
            "via_mcp": False,
            "mcp_server": "",
            "ok": ok_l,
            "ms": int((time.perf_counter() - tl) * 1000),
            "purpose": f"生成 booktabs 三线表：{tex_pair[0].name}" if ok_l else "跳过三线表",
            "args": {},
            "code": "",
            "stdout": "",
            "stderr": "",
            "sub_trace": [],
            "preview": (tex_code or "")[:300],
        }
        steps.append(rec_l)
        await _emit(ctx, {"type": "tool_end", "record": rec_l})

    # 3d) Word 原位批注修订版（尊重 HITL 审批策略）
    doc_ann = audit_data.get("docx_annotations") or {}
    ann_items = doc_ann.get("items") or []
    src_rel = str(doc_ann.get("target_file") or "").strip()
    if doc_ann.get("enabled", True) and src_rel and ann_items and src_rel in meta["docx_files"]:
        out_name = Path(str(doc_ann.get("output_name") or f"{Path(src_rel).stem}_交付体检批注版.docx")).name
        if not out_name.lower().endswith(".docx"):
            out_name += ".docx"
        await _emit(ctx, {"type": "tool_start", "tool": "annotate_docx_report", "args": {"source_file": src_rel, "output_name": out_name}})
        td = time.perf_counter()
        approved_write = True
        if ctx.hitl_on_annotate and ctx.approval_mgr is not None:
            req = ctx.approval_mgr.create_request(
                workspace_id=ctx.workspace_id,
                action="annotate_docx_report",
                reason=f"即将为 {src_rel} 生成含 {len(ann_items)} 条原生批注的 Word 修订副本（{out_name}），请人工确认后写入。",
                details={"source_file": src_rel, "output_name": out_name, "annotation_count": len(ann_items)},
                risk_level="medium",
            )
            await _emit(ctx, {"type": "hitl_required", "approval_id": req.approval_id, "action": req.action, "risk_level": req.risk_level, "reason": req.reason, "details": req.details})
            dec = await ctx.approval_mgr.wait_for_decision(req.approval_id)
            approved_write = dec.approved
            ctx.store.append_audit_log(
                actor_role=dec.role or ctx.actor_role,
                action="HITL_APPROVED" if dec.approved else "HITL_REJECTED",
                workspace_id=ctx.workspace_id,
                target=out_name,
                outcome="allow" if dec.approved else "deny",
                detail=dec.note or req.reason,
            )
            await _emit(ctx, {"type": "hitl_resolved", "approval_id": req.approval_id, "approved": dec.approved, "note": dec.note})

        ok_d = False
        if approved_write:
            src_abs = ctx.ws_mgr.resolve_workspace_file(ctx.workspace_id, src_rel)
            out_abs = (ctx.artifacts_dir / out_name).resolve()
            docx_res = await asyncio.to_thread(annotate_docx, src_abs, out_abs, ann_items)
            ok_d = True
            generated_names.append(out_abs.name)
            art = _artifact_by_name(ctx, out_abs.name)
            if art and out_abs.name not in known_art_names:
                known_art_names.add(out_abs.name)
                arts.append(art)
                await _emit(ctx, {"type": "artifact_created", "artifact": art})
        rec_d = {
            "tool": "annotate_docx_report",
            "via_mcp": False,
            "mcp_server": "",
            "ok": ok_d,
            "ms": int((time.perf_counter() - td) * 1000),
            "purpose": f"原位批注 {src_rel} -> {out_name}（{len(ann_items)} 条审阅批注）",
            "args": {"source_file": src_rel, "output_name": out_name},
            "code": "",
            "stdout": "",
            "stderr": "",
            "sub_trace": [],
            "preview": json.dumps(docx_res, ensure_ascii=False)[:350] if docx_res else "已由人工拒绝写入",
        }
        steps.append(rec_d)
        await _emit(ctx, {"type": "tool_end", "record": rec_d})

    plan[2]["status"] = "done"
    await _emit(ctx, {"type": "plan_update", "plan": plan})

    final_md = format_adaptive_markdown(
        audit_data=audit_data,
        matrix_result=matrix_result,
        generated_files=generated_names,
        tex_code=tex_code,
        docx_res=docx_res,
    )
    return {
        "plan": plan,
        "steps": steps,
        "artifacts": arts,
        "loaded_skills": loaded_skills,
        "step_count": 1,
        "total_tokens": state["total_tokens"] + used_tokens,
        "codeact_calls": 1,
        "final_answer": final_md,
        "stop_reason": "hybrid_completed",
    }


def _route_after_hybrid(state: AgentState) -> str:
    if state.get("stop_reason") == "fallback_react":
        return "agent"
    return END


def _build_compiled_graph():
    builder = StateGraph(AgentState)
    builder.add_node("hybrid_audit", _hybrid_audit_node)
    builder.add_node("agent", _agent_node)
    builder.add_node("tools", _tools_node)
    builder.add_node("verify", _verify_node)
    builder.add_node("finalize", _finalize_node)
    builder.set_conditional_entry_point(_route_entry, {"hybrid_audit": "hybrid_audit", "agent": "agent"})
    builder.add_conditional_edges("hybrid_audit", _route_after_hybrid, {"agent": "agent", END: END})
    builder.add_conditional_edges("agent", _route_after_agent, {"tools": "tools", "verify": "verify", "finalize": "finalize"})
    builder.add_edge("tools", "agent")
    builder.add_conditional_edges("verify", _route_after_verify, {"agent": "agent", END: END})
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=MemorySaver())


class WorkPilotAgentEngine:
    def __init__(
        self,
        store: WorkPilotStore,
        enable_mcp: bool = True,
        enable_scholar: bool = True,
        approval_mgr: Optional[HITLApprovalManager] = None,
    ):
        self.store = store
        self.ws_mgr = WorkspaceManager(store)
        self.skills = SkillRegistry()
        self.enable_mcp = enable_mcp
        self.enable_scholar = enable_scholar
        self.approval_mgr = approval_mgr
        self._graph = _build_compiled_graph()

    def _build_workspace_grounding(self, workspace_id: str) -> str:
        """
        工作区文件与表头 Schema 预注入（Context Grounding）：
        在第 0 步直接将工作区真实文件名及 CSV/Excel 精确列名提供给模型，
        从根源杜绝小参数本地模型（7B/8B/14B）盲猜文件名与列名导致的代码报错与幻觉。
        """
        files = self.ws_mgr.list_files(workspace_id)
        if not files:
            return "（当前工作区暂无文件）"
        lines: List[str] = []
        files_dir, _, _ = self.ws_mgr.get_workspace_dirs(workspace_id)
        for f in files[:25]:
            rel = f["path"]
            if f["category"] == "data":
                col_hint = ""
                try:
                    import csv as _csv
                    p = (files_dir / rel).resolve()
                    if p.suffix.lower() in {".csv", ".tsv"}:
                        raw = p.read_bytes()[:4096]
                        txt = ""
                        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
                            try:
                                txt = raw.decode(enc)
                                break
                            except UnicodeDecodeError:
                                continue
                        rows = list(_csv.reader(txt.splitlines()[:3]))
                        if rows:
                            col_hint = f" | 精确列名: {rows[0]}" + (f" | 首行样例: {rows[1]}" if len(rows) > 1 else "")
                except Exception:
                    pass
                lines.append(f"- [数据] `{rel}` ({f['size_kb']} KB){col_hint}")
            else:
                lines.append(f"- [{f['category']}] `{rel}` ({f['size_kb']} KB)")
        return "\n".join(lines)

    def _build_system_prompt(self, workspace_id: str, workspace_name: str, ws_mode: str, mode: str, memories: List[Dict[str, Any]], allow_skills: bool) -> str:
        mode_guidance = MODE_HINTS.get(mode, MODE_HINTS["chat"])
        skill_block = self.skills.render_index_for_prompt() if allow_skills else "（技能系统已关闭）"
        mem_block = format_project_memories(memories)
        ws_grounding = self._build_workspace_grounding(workspace_id)
        return (
            f"你是 WorkPilot，一款专为科研人员与课题组工程团队打造的本地工作区多智能体系统。\n"
            f"当前工作区：{workspace_name}（模式：{'只读挂载本机目录，原文件受保护' if ws_mode == 'linked' else '托管项目工作区'}）。\n\n"
            f"【当前工作区真实文件与数据表 Schema（严禁编造不存在的文件名或列名）】\n{ws_grounding}\n\n"
            f"【场景指引】\n{mode_guidance}\n\n"
            f"【核心工程纪律】\n"
            f"1. **证据至上，严禁编造**：所有指标、条款、页码、代码行号与论文结论必须来自真实工具读取或 Python 计算，每条关键结论标明具体文件名与段落/页码。\n"
            f"2. **数值必须用 CodeAct Python 复算**：只要工作区有 CSV/Excel/Log 原始记录，必须调用 `run_python` 用 `read_csv_smart('精确相对路径')` 独立复算并打印全部结果；若 `run_python` 报错，必须阅读 STDERR 修正后重跑直至成功，绝不允许跳过报错编造数字！\n"
            f"3. **真实产物必须落盘到 `ARTIFACTS_DIR`**：画图必须 `plt.savefig(ARTIFACTS_DIR / '图名.png', dpi=180, bbox_inches='tight')`；LaTeX 三线表请**直接调用已预置全局函数** `df_to_booktabs_latex(summary_df.reset_index(), '表标题', 'tab:ablation', 'ablation_table.tex')`（严禁自己重写 `def df_to_booktabs_latex` 或手拼多行三引号 LaTeX 字符串！）；Word 报告批注先调用 `read_document_range` 读原文再调用 `annotate_docx_report`。\n"
            f"4. **复杂多文档善用隔离 Subagent**：面对多份长篇 Word/PDF 或大型代码仓，使用 `delegate_subagent` 分摊调研，保持主上下文清晰。\n"
            f"5. **克制表达**：语言冷静、专业、简明，无空话套话；若发现未签字/口头变更或信息不足，明确标为「需人工确认」。\n\n"
            f"【可用渐进技能（按需调用 load_skill 加载正文）】\n{skill_block}\n\n"
            f"【当前工作区长期记忆】\n{mem_block}"
        )

    async def run_stream(
        self,
        workspace_id: str,
        user_query: str,
        history: Optional[List[Dict[str, str]]] = None,
        thread_id: Optional[str] = None,
        mode: str = "chat",
        allow_codeact: bool = True,
        allow_skills: bool = True,
        enable_scholar_override: Optional[bool] = None,
        actor_role: str = "admin",
        enforce_security: bool = True,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        t0 = time.perf_counter()
        trace_id = f"tr_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        files_dir, artifacts_dir, ws = self.ws_mgr.get_workspace_dirs(workspace_id)
        provider = self.store.get_active_provider()
        if not provider:
            raise ValueError("尚未配置可用的大模型 API，请先点击左侧「模型设置」填入 Key 并启用。")

        sec = self.store.get_security_settings()
        base_url = provider.get("base_url", "")
        if enforce_security:
            # 1) 内网隔离硬熔断
            ok_ag, ag_reason = enforce_airgap_endpoint(base_url, sec["airgap_mode"])
            if not ok_ag:
                self.store.append_audit_log(
                    actor_role=actor_role,
                    action="AIRGAP_BLOCKED",
                    workspace_id=workspace_id,
                    target=ws["name"],
                    endpoint=base_url,
                    outcome="deny",
                    detail=ag_reason,
                )
                yield {"type": "error", "code": "AIRGAP_BLOCKED", "message": ag_reason}
                return

            # 2) 云端外发前的涉密/敏感词扫描与 HITL 人工审批断点
            is_local, _ = is_local_or_private_endpoint(base_url)
            if sec["hitl_on_sensitive"] and not is_local and self.approval_mgr is not None:
                ws_files_text = " ".join(f["path"] for f in self.ws_mgr.list_files(workspace_id)[:40])
                hits = scan_sensitive_content(f"{user_query}\n{ws_files_text}", keywords=sec["sensitive_keywords"])
                if hits:
                    hit_desc = "、".join(f"{h['type']}:{h['match']}" for h in hits[:6])
                    self.store.append_audit_log(
                        actor_role=actor_role,
                        action="SENSITIVE_HIT",
                        workspace_id=workspace_id,
                        target=ws["name"],
                        endpoint=base_url,
                        outcome="pending_hitl",
                        detail=f"命中敏感规则：{hit_desc}",
                    )
                    req = self.approval_mgr.create_request(
                        workspace_id=workspace_id,
                        action="cloud_egress",
                        reason=f"检测到疑似涉密或敏感特征（{hit_desc}），当前模型为外部云端接口（{base_url}），已暂停等待人工审批。",
                        details={"endpoint": base_url, "model": provider.get("model", ""), "matches": hits},
                        risk_level="high",
                    )
                    yield {
                        "type": "hitl_required",
                        "approval_id": req.approval_id,
                        "action": req.action,
                        "risk_level": req.risk_level,
                        "reason": req.reason,
                        "details": req.details,
                    }
                    dec = await self.approval_mgr.wait_for_decision(req.approval_id)
                    self.store.append_audit_log(
                        actor_role=dec.role or actor_role,
                        action="HITL_APPROVED" if dec.approved else "HITL_REJECTED",
                        workspace_id=workspace_id,
                        target=ws["name"],
                        endpoint=base_url,
                        outcome="allow" if dec.approved else "deny",
                        detail=dec.note or f"命中规则：{hit_desc}",
                    )
                    yield {
                        "type": "hitl_resolved",
                        "approval_id": req.approval_id,
                        "approved": dec.approved,
                        "note": dec.note,
                    }
                    if not dec.approved:
                        yield {
                            "type": "error",
                            "code": "HITL_REJECTED",
                            "message": f"人工审批已拒绝向外部模型外发数据（备注：{dec.note or '已安全拦截'}）。建议切至本地 Ollama/内网 vLLM 后重试。",
                        }
                        return

        client, model_name = build_openai_client(provider)

        memories = self.store.list_memories(workspace_id, limit=10)
        sys_prompt = self._build_system_prompt(workspace_id, ws["name"], ws["mode"], mode, memories, allow_skills=allow_skills)
        messages: List[Dict[str, Any]] = [{"role": "system", "content": sys_prompt}]
        for h in (history or [])[-8:]:
            if h.get("role") in ("user", "assistant") and h.get("content"):
                messages.append({"role": h["role"], "content": str(h["content"])[:2500]})
        messages.append({"role": "user", "content": user_query})

        local_index = WorkspaceHybridIndex(files_dir=files_dir, index_dir=self.ws_mgr.get_index_dir(workspace_id))
        event_queue: asyncio.Queue = asyncio.Queue()

        use_scholar = self.enable_scholar if enable_scholar_override is None else enable_scholar_override
        if sec["airgap_mode"]:
            use_scholar = False
        mcp_bridge: Optional[MultiMCPBridge] = (
            MultiMCPBridge(workspace_id=workspace_id, enable_scholar=use_scholar) if self.enable_mcp else None
        )

        final_state: Optional[AgentState] = None

        async def _execute() -> None:
            nonlocal final_state
            try:
                if mcp_bridge is not None:
                    async with mcp_bridge as bridge:
                        ctx = _RuntimeCtx(
                            workspace_id=workspace_id,
                            files_dir=files_dir,
                            artifacts_dir=artifacts_dir,
                            client=client,
                            model=model_name,
                            mcp_bridge=bridge,
                            local_index=local_index,
                            store=self.store,
                            ws_mgr=self.ws_mgr,
                            skills=self.skills,
                            event_queue=event_queue,
                            mode=mode,
                            allow_codeact=allow_codeact,
                            allow_skills=allow_skills,
                            actor_role=actor_role,
                            approval_mgr=self.approval_mgr if enforce_security else None,
                            hitl_on_annotate=bool(sec["hitl_on_annotate"]) if enforce_security else False,
                            workspace_name=ws["name"],
                            user_query=user_query,
                            history_len=len(history or []),
                            memories_text=format_project_memories(memories),
                        )
                        tok = _CTX_VAR.set(ctx)
                        try:
                            await _emit(
                                ctx,
                                {
                                    "type": "mcp_ready",
                                    "servers": bridge.connected_servers,
                                    "tool_count": len(bridge.openai_tools),
                                },
                            )
                            init_state: AgentState = {
                                "messages": messages,
                                "plan": [],
                                "steps": [],
                                "artifacts": [],
                                "loaded_skills": [],
                                "step_count": 0,
                                "total_tokens": 0,
                                "subagent_calls": 0,
                                "codeact_calls": 0,
                                "verify_retries": 0,
                                "final_answer": "",
                                "stop_reason": "",
                            }
                            final_state = await self._graph.ainvoke(
                                init_state,
                                config={"configurable": {"thread_id": f"{thread_id or 'default'}_{trace_id}"}},
                            )
                            self._persist_trace(trace_id, workspace_id, thread_id, mode, model_name, user_query, final_state, ctx, t0)
                            self.store.append_audit_log(
                                actor_role=actor_role,
                                action="AGENT_RUN",
                                workspace_id=workspace_id,
                                target=ws["name"],
                                endpoint=base_url,
                                outcome="allow",
                                detail=f"mode={mode}, tools={len(final_state.get('steps') or [])}, artifacts={len(final_state.get('artifacts') or [])}, tokens={final_state.get('total_tokens', 0)}",
                            )
                        finally:
                            _CTX_VAR.reset(tok)
                else:
                    ctx = _RuntimeCtx(
                        workspace_id=workspace_id,
                        files_dir=files_dir,
                        artifacts_dir=artifacts_dir,
                        client=client,
                        model=model_name,
                        mcp_bridge=None,
                        local_index=local_index,
                        store=self.store,
                        ws_mgr=self.ws_mgr,
                        skills=self.skills,
                        event_queue=event_queue,
                        mode=mode,
                        allow_codeact=allow_codeact,
                        allow_skills=allow_skills,
                        actor_role=actor_role,
                        approval_mgr=self.approval_mgr if enforce_security else None,
                        hitl_on_annotate=bool(sec["hitl_on_annotate"]) if enforce_security else False,
                        workspace_name=ws["name"],
                        user_query=user_query,
                        history_len=len(history or []),
                        memories_text=format_project_memories(memories),
                    )
                    tok = _CTX_VAR.set(ctx)
                    try:
                        init_state = {
                            "messages": messages,
                            "plan": [],
                            "steps": [],
                            "artifacts": [],
                            "loaded_skills": [],
                            "step_count": 0,
                            "total_tokens": 0,
                            "subagent_calls": 0,
                            "codeact_calls": 0,
                            "verify_retries": 0,
                            "final_answer": "",
                            "stop_reason": "",
                        }
                        final_state = await self._graph.ainvoke(
                            init_state,
                            config={"configurable": {"thread_id": f"{thread_id or 'default'}_{trace_id}"}},
                        )
                        self._persist_trace(trace_id, workspace_id, thread_id, mode, model_name, user_query, final_state, ctx, t0)
                    finally:
                        _CTX_VAR.reset(tok)
            except Exception as e:
                await event_queue.put({"type": "error", "message": f"{type(e).__name__}: {e}"})
            finally:
                await event_queue.put({"type": "_sentinel"})

        runner = asyncio.create_task(_execute())

        while True:
            ev = await event_queue.get()
            if ev.get("type") == "_sentinel":
                break
            yield ev

        await runner

        if final_state is not None:
            ans = final_state.get("final_answer") or "已完成处理，但未生成文本结论。"
            # 按自然分片流式推送最终正文，保证前端流畅阅读体验
            chunk_size = 48
            for i in range(0, len(ans), chunk_size):
                yield {"type": "token", "content": ans[i : i + chunk_size]}
                await asyncio.sleep(0.008)

            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            yield {
                "type": "done",
                "trace_id": trace_id,
                "answer": ans,
                "plan": final_state.get("plan") or [],
                "steps": final_state.get("steps") or [],
                "artifacts": final_state.get("artifacts") or [],
                "skills": final_state.get("loaded_skills") or [],
                "subagent_calls": int(final_state.get("subagent_calls") or 0),
                "codeact_calls": int(final_state.get("codeact_calls") or 0),
                "tokens": int(final_state.get("total_tokens") or 0),
                "elapsed_ms": elapsed_ms,
                "model": model_name,
            }

    def _persist_trace(
        self,
        trace_id: str,
        workspace_id: str,
        session_id: Optional[str],
        mode: str,
        model: str,
        query: str,
        state: AgentState,
        ctx: _RuntimeCtx,
        t0: float,
    ) -> None:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        trace_file = TRACES_DIR / f"{trace_id}.jsonl"
        try:
            with trace_file.open("w", encoding="utf-8") as f:
                for row in ctx.trace_events:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            pass
        try:
            self.store.record_trace(
                trace_id=trace_id,
                workspace_id=workspace_id,
                session_id=session_id,
                mode=mode,
                model=model,
                query_preview=query,
                skills=state.get("loaded_skills") or [],
                tool_calls=len(state.get("steps") or []),
                subagent_calls=int(state.get("subagent_calls") or 0),
                codeact_calls=int(state.get("codeact_calls") or 0),
                artifact_count=len(state.get("artifacts") or []),
                tokens=int(state.get("total_tokens") or 0),
                elapsed_ms=elapsed_ms,
                status=state.get("stop_reason") or "completed",
                trace_file=trace_file.name,
            )
        except Exception:
            pass

    async def run_once(
        self,
        workspace_id: str,
        user_query: str,
        mode: str = "chat",
        allow_codeact: bool = True,
        allow_skills: bool = True,
        enable_scholar_override: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """供 CLI 与离线消融评测调用的同步聚合接口。"""
        result: Dict[str, Any] = {}
        async for ev in self.run_stream(
            workspace_id=workspace_id,
            user_query=user_query,
            mode=mode,
            allow_codeact=allow_codeact,
            allow_skills=allow_skills,
            enable_scholar_override=enable_scholar_override,
        ):
            if ev.get("type") == "done":
                result = ev
            elif ev.get("type") == "error":
                result["error"] = ev.get("message")
        return result
