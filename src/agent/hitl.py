"""
Human-in-the-Loop (HITL) 人工审批暂停与续跑管理器：
当多智能体执行命中敏感/涉密外发策略或高影响写入动作（如生成 Word 批注）时，
通过 asyncio.Event 挂起当前执行协程并向前端 SSE 推送结构化审批请求；
待具备权限的用户点击「放行继续」或「拒绝拦截」后，从精确断点恢复执行。
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class PendingApproval:
    approval_id: str
    workspace_id: str
    action: str
    risk_level: str
    reason: str
    details: Dict[str, Any]
    created_at: float = field(default_factory=time.time)
    event: asyncio.Event = field(default_factory=asyncio.Event)
    approved: Optional[bool] = None
    reviewer_role: str = ""
    reviewer_note: str = ""


class HITLApprovalManager:
    def __init__(self):
        self._pending: Dict[str, PendingApproval] = {}

    def create_request(
        self,
        workspace_id: str,
        action: str,
        reason: str,
        details: Optional[Dict[str, Any]] = None,
        risk_level: str = "high",
    ) -> PendingApproval:
        aid = f"hitl_{uuid.uuid4().hex[:10]}"
        req = PendingApproval(
            approval_id=aid,
            workspace_id=workspace_id,
            action=action,
            risk_level=risk_level,
            reason=reason,
            details=details or {},
        )
        self._pending[aid] = req
        return req

    async def wait_for_decision(self, approval_id: str, timeout_sec: float = 300.0) -> TupleResult:
        req = self._pending.get(approval_id)
        if not req:
            return TupleResult(approved=False, note="审批单不存在或已失效", role="")
        try:
            await asyncio.wait_for(req.event.wait(), timeout=timeout_sec)
            return TupleResult(
                approved=bool(req.approved),
                note=req.reviewer_note,
                role=req.reviewer_role,
            )
        except asyncio.TimeoutError:
            return TupleResult(approved=False, note="审批等待超时，已按安全策略自动拒绝", role="system")
        finally:
            self._pending.pop(approval_id, None)

    def resolve(self, approval_id: str, approved: bool, reviewer_role: str, note: str = "") -> Optional[PendingApproval]:
        req = self._pending.get(approval_id)
        if not req:
            return None
        req.approved = bool(approved)
        req.reviewer_role = reviewer_role
        req.reviewer_note = (note or "").strip()
        req.event.set()
        return req

    def list_pending(self) -> List[Dict[str, Any]]:
        return [
            {
                "approval_id": r.approval_id,
                "workspace_id": r.workspace_id,
                "action": r.action,
                "risk_level": r.risk_level,
                "reason": r.reason,
                "details": r.details,
            }
            for r in self._pending.values()
        ]


@dataclass
class TupleResult:
    approved: bool
    note: str
    role: str
