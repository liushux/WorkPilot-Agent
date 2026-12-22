"""
企业/涉密内网安全治理核心模块：
1. 内网隔离硬熔断（Air-Gap Guard）：开启后从代码层强制拦截一切非本机/非私有内网 IP 的模型外联，并自动禁用外部联网 MCP（如 arXiv）。
2. 涉密/敏感实体扫描器（Sensitive & PII Scanner）：识别涉密关键词、身份证号、手机号、API 密钥等，触发 HITL 人工审批或脱敏阻断。
3. 轻量级 RBAC 权限矩阵（admin / reviewer / viewer）：控制模型配置、安全策略、工作区增删、任务执行与 HITL 审批权限。
"""
import ipaddress
import re
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

DEFAULT_SENSITIVE_KEYWORDS: List[str] = [
    "绝密", "机密", "秘密", "涉密", "内部资料", "禁止外传", "内部绝密", "军工", "保密协议",
]

ROLE_PERMISSIONS: Dict[str, Dict[str, Any]] = {
    "admin": {
        "label": "安全管理员",
        "description": "拥有全部权限：可管理模型与内网隔离策略、挂载/删除工作区、执行任务、审批 HITL 及导出审计日志。",
        "caps": {
            "view", "download", "run_agent", "upload", "create_workspace",
            "delete_workspace", "approve_hitl", "manage_providers", "manage_security", "export_audit",
        },
    },
    "reviewer": {
        "label": "课题审查员",
        "description": "日常工作角色：可上传/挂载工作区、运行多智能体核查、审批 HITL 并下载产物；禁止修改全局内网安全策略或删除模型配置。",
        "caps": {
            "view", "download", "run_agent", "upload", "create_workspace", "approve_hitl",
        },
    },
    "viewer": {
        "label": "只读访客",
        "description": "仅可查阅历史报告、下载已有产物与查看观测日志；禁止发起新任务、上传/删除文件、审批 HITL 或修改配置。",
        "caps": {
            "view", "download",
        },
    },
}

_REGEX_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("API密钥", re.compile(r"\bsk-[A-Za-z0-9_\-]{12,}\b")),
    ("身份证号", re.compile(r"\b[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx]\b")),
    ("手机号", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
]


def is_local_or_private_endpoint(base_url: str) -> Tuple[bool, str]:
    """判定模型接口 Base URL 是否属于本机或 RFC1918 私有局域网地址。"""
    raw = (base_url or "").strip()
    if not raw:
        return False, "空的接口地址"
    parsed = urlparse(raw)
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, f"无法解析主机名：{raw}"

    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local") or host.endswith(".internal") or host.endswith(".lan"):
        return True, host

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True, host
        return False, host
    except ValueError:
        # 域名且非 .local/.internal/.lan，默认视为公网地址
        return False, host


def enforce_airgap_endpoint(base_url: str, airgap_mode: bool) -> Tuple[bool, str]:
    """当内网隔离模式开启时，强制阻断一切公网 LLM 端点。"""
    if not airgap_mode:
        return True, ""
    is_priv, host = is_local_or_private_endpoint(base_url)
    if is_priv:
        return True, ""
    return (
        False,
        f"内网隔离模式已开启：安全策略强制阻断向公网地址 ({host}) 发送任何数据。"
        f"请在「模型设置」中切换至本地 Ollama (http://127.0.0.1:11434/v1) 或单位内网 vLLM 地址，或由管理员关闭内网隔离模式。",
    )


def scan_sensitive_content(text: str, keywords: List[str] | None = None) -> List[Dict[str, str]]:
    """扫描文本中的涉密关键词与敏感实体，返回脱敏后的命中清单（绝不在日志中回显明文敏感值）。"""
    content = text or ""
    if not content.strip():
        return []
    hits: List[Dict[str, str]] = []
    seen = set()

    for kw in (keywords if keywords is not None else DEFAULT_SENSITIVE_KEYWORDS):
        k = (kw or "").strip()
        if k and k in content and ("kw", k) not in seen:
            seen.add(("kw", k))
            hits.append({"type": "涉密词", "match": k})

    for label, pat in _REGEX_PATTERNS:
        m = pat.search(content)
        if m and ("re", label) not in seen:
            seen.add(("re", label))
            val = m.group(0)
            masked = f"{val[:3]}****{val[-2:]}" if len(val) >= 6 else "****"
            hits.append({"type": label, "match": masked})

    return hits


def check_role_permission(role: str, capability: str) -> Tuple[bool, str]:
    """校验当前角色是否具备指定操作权限。"""
    r = (role or "reviewer").strip().lower()
    info = ROLE_PERMISSIONS.get(r)
    if not info:
        return False, f"未知角色：{role}"
    if capability in info["caps"]:
        return True, ""
    return False, f"权限拦截：当前角色「{info['label']} ({r})」无权执行 [{capability}] 操作，请切换至具备相应权限的角色。"
