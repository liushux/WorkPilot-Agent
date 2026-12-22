"""
Context Engineering（上下文工程）核心模块：
1. 精确 tiktoken Token 计量
2. 大工具输出自动落盘卸载（Offloading），防止单次检索/日志塞爆上下文窗口
3. 协议安全语义摘要压缩（Compaction）：保证 assistant(tool_calls) 与后续 tool 响应永远成对保留，杜绝 400 协议错乱
4. 跨会话长期项目记忆注入（Three-Tier Memory）
"""
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple
import tiktoken

from src.config import LIMITS, LOGS_DIR

OFFLOAD_DIR = LOGS_DIR / "offloaded"
OFFLOAD_DIR.mkdir(parents=True, exist_ok=True)

try:
    _ENC = tiktoken.get_encoding("cl100k_base")
except Exception:
    _ENC = None


def estimate_text_tokens(text: str) -> int:
    if not text:
        return 0
    if _ENC is not None:
        return len(_ENC.encode(text, disallowed_special=()))
    return max(1, len(text) // 2)


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        total += 6
        c = m.get("content")
        if isinstance(c, str):
            total += estimate_text_tokens(c)
        if m.get("tool_calls"):
            total += estimate_text_tokens(json.dumps(m["tool_calls"], ensure_ascii=False))
    return total


def offload_if_large(tool_name: str, text: str, max_chars: int = LIMITS.offload_char_threshold) -> str:
    """超长工具输出自动落盘至 logs/offloaded/，仅向模型返回精简首尾预览。"""
    if not text or len(text) <= max_chars:
        return text
    fname = f"{tool_name}_{int(time.time() * 1000)}.txt"
    out_path = OFFLOAD_DIR / fname
    out_path.write_text(text, encoding="utf-8")
    head = text[: int(max_chars * 0.65)]
    tail = text[-int(max_chars * 0.20) :]
    return (
        f"[输出较长，共 {len(text)} 字符，完整原文已落盘至 logs/offloaded/{fname}]\n"
        f"--- 前段预览 ---\n{head}\n\n...（中间省略 {len(text) - len(head) - len(tail)} 字符）...\n\n"
        f"--- 尾段预览 ---\n{tail}"
    )


def format_project_memories(memories: List[Dict[str, Any]]) -> str:
    if not memories:
        return "（当前工作区暂无已保存的长期记忆）"
    lines = []
    for m in memories[:10]:
        src = f" [来源: {m['source']}]" if m.get("source") else ""
        lines.append(f"- ({m.get('category', 'fact')}) {m['content']}{src}")
    return "\n".join(lines)


def _group_protocol_turns(messages: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """将消息列表按协议原子单元分组（assistant+tool_calls 与紧随的 tool 结果绑定在一起）。"""
    groups: List[List[Dict[str, Any]]] = []
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            grp = [m]
            i += 1
            while i < n and messages[i].get("role") == "tool":
                grp.append(messages[i])
                i += 1
            groups.append(grp)
        else:
            groups.append([m])
            i += 1
    return groups


def compact_messages_if_needed(
    messages: List[Dict[str, Any]],
    client: Any,
    model: str,
    threshold_tokens: int = LIMITS.compress_threshold_tokens,
) -> Tuple[List[Dict[str, Any]], bool, int, int]:
    """
    当上下文 Token 达到压缩阈值时，将中间历史轮次压缩为结构化阶段摘要，
    始终保留 system prompt、原始 user 目标以及最近 2 组完整协议轮次。
    """
    before = estimate_messages_tokens(messages)
    if before < threshold_tokens or len(messages) <= 6:
        return messages, False, before, before

    sys_msg = messages[0]
    rest = messages[1:]
    groups = _group_protocol_turns(rest)
    if len(groups) <= 4:
        return messages, False, before, before

    head_user = groups[0]
    tail_groups = groups[-2:]
    middle_groups = groups[1:-2]

    middle_text_parts: List[str] = []
    for grp in middle_groups:
        for m in grp:
            role = m.get("role", "")
            content = str(m.get("content") or "")[:900]
            if role == "assistant" and m.get("tool_calls"):
                calls = ", ".join(tc["function"]["name"] for tc in m["tool_calls"])
                middle_text_parts.append(f"[Assistant 调用工具] {calls}")
            elif content:
                middle_text_parts.append(f"[{role}] {content}")
    middle_blob = "\n".join(middle_text_parts)[:10000]

    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": "请将以下智能体中间执行记录压缩为简洁、高保真的事实摘要：必须保留已确认的关键数值、文件名、段落/页码定位、已发现的问题与已生成的产物名称，严禁编造或遗漏精确数字。",
                },
                {"role": "user", "content": middle_blob},
            ],
            temperature=0,
            max_tokens=700,
        )
        summary = (resp.choices[0].message.content or "").strip()
    except Exception:
        summary = middle_blob[:1800]

    compacted: List[Dict[str, Any]] = [sys_msg]
    compacted.extend(head_user)
    compacted.append(
        {
            "role": "user",
            "content": f"[系统自动压缩的阶段执行摘要，请基于以下已核实事实继续推进]\n{summary}",
        }
    )
    for grp in tail_groups:
        compacted.extend(grp)

    after = estimate_messages_tokens(compacted)
    return compacted, True, before, after
