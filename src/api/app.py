"""
WorkPilot-Agent FastAPI 异步后端服务：
- 统一工作区管理（上传目录树 / 只读挂载本机科研与涉密目录）
- 多厂商模型管理与测速（支持 DeepSeek / 通义千问 / 智谱 / OpenAI / 本地 Ollama / 内网 vLLM）
- 企业级安全治理：内网隔离硬熔断、涉密词扫描、HITL 暂停与审批续跑、三角色 RBAC 权限拦截、不可篡改审计日志与 CSV 导出
- SSE 实时流式推送与 RFC 5987 中文文件名无损下载
"""
import base64
from contextlib import asynccontextmanager
import csv
import io
import json
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote, urlparse
import urllib.request

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from src.agent.graph import WorkPilotAgentEngine
from src.agent.hitl import HITLApprovalManager
from src.config import EVAL_DIR, LIMITS
from src.llm.providers import VENDOR_PRESETS, discover_upstream_models, test_provider_connection
from src.security.guard import (
    ROLE_PERMISSIONS,
    check_role_permission,
    enforce_airgap_endpoint,
    is_local_or_private_endpoint,
)
from src.skills.registry import SkillRegistry
from src.storage.store import WorkPilotStore
from src.workspace.manager import WorkspaceManager


def _unload_local_ollama_models() -> None:
    """平台关闭时主动通知本地/隧道 Ollama 立即卸载显存（keep_alive=0），秒级归还课题组显卡。"""
    try:
        prov = _store.get_active_provider() or {}
        url = (prov.get("base_url") or "").strip()
        if not url or ("11434" not in url and prov.get("vendor") != "ollama"):
            return
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        with urllib.request.urlopen(f"{origin}/api/ps", timeout=2.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        for m in data.get("models") or []:
            name = m.get("name") or m.get("model")
            if not name:
                continue
            payload = json.dumps({"model": name, "prompt": "", "keep_alive": 0}).encode("utf-8")
            req = urllib.request.Request(
                f"{origin}/api/generate",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                urllib.request.urlopen(req, timeout=4.0).read()
            except Exception:
                pass
    except Exception:
        pass


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    yield
    _unload_local_ollama_models()


app = FastAPI(title="WorkPilot · 课题组内网项目交付工作台", version="2.2.0", lifespan=_lifespan)
STATIC_DIR = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

_store = WorkPilotStore()
_ws_mgr = WorkspaceManager(_store)
_skills = SkillRegistry()
_approvals = HITLApprovalManager()
_engine = WorkPilotAgentEngine(store=_store, enable_mcp=True, enable_scholar=True, approval_mgr=_approvals)


def _require_cap(role: Optional[str], cap: str, action: str, target: str = "", workspace_id: str = "") -> str:
    r = (role or "admin").strip().lower()
    ok, reason = check_role_permission(r, cap)
    if not ok:
        _store.append_audit_log(
            actor_role=r,
            action="RBAC_DENIED",
            workspace_id=workspace_id,
            target=target or action,
            outcome="deny",
            detail=reason,
        )
        raise HTTPException(status_code=403, detail=reason)
    return r


# ---------- Pydantic 请求模型 ----------
class CreateWorkspaceReq(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    local_dir: Optional[str] = Field(default=None)


class UploadItem(BaseModel):
    path: str = Field(min_length=1)
    content_base64: str = Field(min_length=1)


class BatchUploadReq(BaseModel):
    files: List[UploadItem] = Field(min_length=1)


class ProviderReq(BaseModel):
    id: Optional[str] = None
    name: str = Field(min_length=1, max_length=60)
    vendor: str = Field(default="deepseek")
    base_url: str = Field(min_length=1)
    model: str = Field(min_length=1)
    api_key: str = Field(default="")
    activate: bool = True


class TestProviderReq(BaseModel):
    vendor: str = "custom"
    base_url: str
    model: str
    api_key: str = ""
    provider_id: Optional[str] = None


class DiscoverModelsReq(BaseModel):
    vendor: str = "custom"
    base_url: str
    api_key: str = ""
    provider_id: Optional[str] = None


class SecurityUpdateReq(BaseModel):
    airgap_mode: Optional[bool] = None
    hitl_on_sensitive: Optional[bool] = None
    hitl_on_annotate: Optional[bool] = None
    sensitive_keywords: Optional[List[str]] = None


class ApprovalDecisionReq(BaseModel):
    approved: bool
    note: str = ""


class ChatReq(BaseModel):
    workspace_id: str = Field(min_length=1)
    message: str = Field(min_length=1)
    session_id: Optional[str] = None
    mode: str = Field(default="delivery")
    enable_scholar: Optional[bool] = None


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/bootstrap")
async def bootstrap():
    workspaces = _store.list_workspaces()
    if not workspaces:
        default_ws = _ws_mgr.create_managed_workspace("默认项目工作区")
        workspaces = [default_ws]
    active_prov = _store.get_active_provider()
    is_local, _ = is_local_or_private_endpoint((active_prov or {}).get("base_url", ""))
    return {
        "workspaces": workspaces,
        "providers": _store.list_providers(include_secret=False),
        "vendor_presets": VENDOR_PRESETS,
        "skills": _skills.reload(),
        "recent_sessions": _store.list_sessions(workspace_id=None, limit=30),
        "security": _store.get_security_settings(),
        "endpoint_is_local": is_local,
        "roles": {k: {"label": v["label"], "description": v["description"]} for k, v in ROLE_PERMISSIONS.items()},
    }


# ---------- 安全策略、HITL 审批与 RBAC 审计 ----------
@app.get("/api/security")
async def api_get_security():
    active_prov = _store.get_active_provider()
    is_local, host = is_local_or_private_endpoint((active_prov or {}).get("base_url", ""))
    return {
        "settings": _store.get_security_settings(),
        "endpoint_is_local": is_local,
        "endpoint_host": host,
        "roles": {k: {"label": v["label"], "description": v["description"]} for k, v in ROLE_PERMISSIONS.items()},
        "audit_logs": _store.list_audit_logs(limit=60),
        "pending_approvals": _approvals.list_pending(),
    }


@app.post("/api/security")
async def api_update_security(
    req: SecurityUpdateReq,
    x_workpilot_role: Optional[str] = Header(default="admin"),
):
    role = _require_cap(x_workpilot_role, "manage_security", "POLICY_UPDATED")
    updated = _store.update_security_settings(
        airgap_mode=req.airgap_mode,
        hitl_on_sensitive=req.hitl_on_sensitive,
        hitl_on_annotate=req.hitl_on_annotate,
        sensitive_keywords=req.sensitive_keywords,
    )
    _store.append_audit_log(
        actor_role=role,
        action="POLICY_UPDATED",
        target="security_settings",
        outcome="allow",
        detail=f"airgap={updated['airgap_mode']}, hitl_sensitive={updated['hitl_on_sensitive']}, hitl_annotate={updated['hitl_on_annotate']}",
    )
    return {"ok": True, "settings": updated}


@app.post("/api/approvals/{approval_id}")
async def api_resolve_approval(
    approval_id: str,
    req: ApprovalDecisionReq,
    x_workpilot_role: Optional[str] = Header(default="admin"),
):
    role = _require_cap(x_workpilot_role, "approve_hitl", "HITL_DECISION", target=approval_id)
    resolved = _approvals.resolve(approval_id, approved=req.approved, reviewer_role=role, note=req.note)
    if not resolved:
        raise HTTPException(status_code=404, detail="该审批单已处理或已超时")
    return {"ok": True, "approval_id": approval_id, "approved": req.approved, "role": role}


@app.get("/api/audit/export")
async def api_export_audit_csv(x_workpilot_role: Optional[str] = Header(default="admin")):
    _require_cap(x_workpilot_role, "export_audit", "EXPORT_AUDIT")
    logs = _store.list_audit_logs(limit=500)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "时间", "角色", "动作", "工作区", "目标", "端点", "结果", "说明"])
    for row in logs:
        writer.writerow([
            row["id"], row["created_at"], row["actor_role"], row["action"],
            row["workspace_id"], row["target"], row["endpoint"], row["outcome"], row["detail"],
        ])
    data = ("\ufeff" + buf.getvalue()).encode("utf-8")
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="workpilot_audit_logs.csv"'},
    )


# ---------- 多厂商模型管理 ----------
@app.get("/api/providers")
async def api_list_providers():
    return {"providers": _store.list_providers(include_secret=False), "vendor_presets": VENDOR_PRESETS}


@app.post("/api/providers")
async def api_save_provider(req: ProviderReq, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "manage_providers", "SAVE_PROVIDER", target=req.model)
    saved = _store.upsert_provider(
        name=req.name,
        vendor=req.vendor,
        base_url=req.base_url,
        model=req.model,
        api_key=req.api_key,
        provider_id=req.id,
        activate=req.activate,
    )
    _store.append_audit_log(
        actor_role=role,
        action="PROVIDER_SAVED",
        target=req.model,
        endpoint=req.base_url,
        outcome="allow",
        detail=f"vendor={req.vendor}, active={req.activate}",
    )
    return {"ok": True, "provider": saved, "providers": _store.list_providers(include_secret=False)}


@app.post("/api/providers/{provider_id}/activate")
async def api_activate_provider(provider_id: str, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "manage_providers", "ACTIVATE_PROVIDER", target=provider_id)
    if not _store.activate_provider(provider_id):
        raise HTTPException(status_code=404, detail="模型配置不存在")
    _store.append_audit_log(actor_role=role, action="PROVIDER_SWITCHED", target=provider_id, outcome="allow")
    return {"ok": True, "providers": _store.list_providers(include_secret=False)}


@app.delete("/api/providers/{provider_id}")
async def api_delete_provider(provider_id: str, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "manage_providers", "DELETE_PROVIDER", target=provider_id)
    if not _store.delete_provider(provider_id):
        raise HTTPException(status_code=404, detail="模型配置不存在")
    _store.append_audit_log(actor_role=role, action="PROVIDER_DELETED", target=provider_id, outcome="allow")
    return {"ok": True, "providers": _store.list_providers(include_secret=False)}


@app.post("/api/providers/test")
async def api_test_provider(req: TestProviderReq, x_workpilot_role: Optional[str] = Header(default="admin")):
    sec = _store.get_security_settings()
    ok_ag, reason = enforce_airgap_endpoint(req.base_url, sec["airgap_mode"])
    if not ok_ag:
        _store.append_audit_log(
            actor_role=x_workpilot_role or "admin",
            action="AIRGAP_BLOCKED",
            target=req.model,
            endpoint=req.base_url,
            outcome="deny",
            detail=reason,
        )
        return {"ok": False, "latency_ms": 0, "error": reason}

    key = req.api_key
    if not key and req.provider_id:
        existing = _store.get_provider(req.provider_id)
        if existing:
            key = existing.get("api_key", "")
    return test_provider_connection(req.base_url, key, req.model, req.vendor)


@app.post("/api/providers/models")
async def api_discover_models(req: DiscoverModelsReq, x_workpilot_role: Optional[str] = Header(default="admin")):
    """动态拉取上游 OpenAI 兼容或本地 Ollama / vLLM 的真实可用模型 ID 列表（遵守内网隔离硬熔断）。"""
    sec = _store.get_security_settings()
    ok_ag, reason = enforce_airgap_endpoint(req.base_url, sec["airgap_mode"])
    if not ok_ag:
        _store.append_audit_log(
            actor_role=x_workpilot_role or "admin",
            action="AIRGAP_BLOCKED",
            target="discover_models",
            endpoint=req.base_url,
            outcome="deny",
            detail=reason,
        )
        return {"ok": False, "models": [], "latency_ms": 0, "error": reason}

    key = req.api_key
    if not key and req.provider_id:
        existing = _store.get_provider(req.provider_id)
        if existing:
            key = existing.get("api_key", "")
    return discover_upstream_models(req.base_url, key, req.vendor)


# ---------- 工作区、文件、记忆与产物管理 ----------
@app.get("/api/workspaces")
async def api_list_workspaces():
    return {"workspaces": _store.list_workspaces()}


@app.post("/api/workspaces")
async def api_create_workspace(req: CreateWorkspaceReq, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "create_workspace", "CREATE_WORKSPACE", target=req.name)
    try:
        if req.local_dir and req.local_dir.strip():
            ws = _ws_mgr.link_local_workspace(req.name, req.local_dir.strip())
            _store.append_audit_log(
                actor_role=role,
                action="WORKSPACE_MOUNT",
                workspace_id=ws["workspace_id"],
                target=req.local_dir.strip(),
                outcome="allow",
                detail=f"name={req.name} (只读挂载)",
            )
        else:
            ws = _ws_mgr.create_managed_workspace(req.name)
            _store.append_audit_log(
                actor_role=role,
                action="WORKSPACE_CREATED",
                workspace_id=ws["workspace_id"],
                target=req.name,
                outcome="allow",
            )
        return {"ok": True, "workspace": ws}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/workspaces/{workspace_id}")
async def api_delete_workspace(workspace_id: str, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "delete_workspace", "DELETE_WORKSPACE", target=workspace_id, workspace_id=workspace_id)
    if not _ws_mgr.delete_workspace(workspace_id):
        raise HTTPException(status_code=404, detail="工作区不存在")
    _store.append_audit_log(actor_role=role, action="WORKSPACE_DELETED", workspace_id=workspace_id, outcome="allow")
    return {"ok": True}


@app.get("/api/workspaces/{workspace_id}/detail")
async def api_workspace_detail(workspace_id: str):
    try:
        _, _, ws = _ws_mgr.get_workspace_dirs(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "workspace": ws,
        "files": _ws_mgr.list_files(workspace_id),
        "artifacts": _ws_mgr.list_artifacts(workspace_id),
        "sessions": _store.list_sessions(workspace_id=workspace_id, limit=40),
        "memories": _store.list_memories(workspace_id=workspace_id, limit=15),
    }


@app.post("/api/workspaces/{workspace_id}/upload")
async def api_upload_files(
    workspace_id: str,
    req: BatchUploadReq,
    x_workpilot_role: Optional[str] = Header(default="admin"),
):
    role = _require_cap(x_workpilot_role, "upload", "FILE_UPLOAD", workspace_id=workspace_id)
    saved = []
    errors = []
    max_bytes = LIMITS.max_upload_file_mb * 1024 * 1024
    for item in req.files:
        try:
            raw = base64.b64decode(item.content_base64)
            if len(raw) > max_bytes:
                errors.append(f"{item.path}: 超过 {LIMITS.max_upload_file_mb}MB 单文件上限")
                continue
            saved.append(_ws_mgr.save_uploaded_file(workspace_id, item.path, raw))
        except Exception as e:
            errors.append(f"{item.path}: {e}")
    if saved:
        _store.append_audit_log(
            actor_role=role,
            action="FILE_UPLOAD",
            workspace_id=workspace_id,
            target=f"{len(saved)} 个文件",
            outcome="allow",
            detail=", ".join(s["path"] for s in saved[:4]),
        )
    return {
        "ok": len(saved) > 0,
        "saved": saved,
        "errors": errors,
        "files": _ws_mgr.list_files(workspace_id),
    }


@app.delete("/api/workspaces/{workspace_id}/files")
async def api_delete_file(
    workspace_id: str,
    path: str = Query(...),
    x_workpilot_role: Optional[str] = Header(default="admin"),
):
    role = _require_cap(x_workpilot_role, "upload", "FILE_DELETE", target=path, workspace_id=workspace_id)
    try:
        ok = _ws_mgr.delete_file(workspace_id, path)
        _store.append_audit_log(actor_role=role, action="FILE_DELETE", workspace_id=workspace_id, target=path, outcome="allow")
        return {"deleted": ok, "files": _ws_mgr.list_files(workspace_id)}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/memories/{memory_id}")
async def api_delete_memory(memory_id: int, x_workpilot_role: Optional[str] = Header(default="admin")):
    _require_cap(x_workpilot_role, "run_agent", "DELETE_MEMORY", target=str(memory_id))
    return {"deleted": _store.delete_memory(memory_id)}


@app.get("/api/workspaces/{workspace_id}/artifacts/{filename}")
async def api_download_artifact(workspace_id: str, filename: str, download: int = Query(default=0)):
    try:
        _, arts_dir, _ = _ws_mgr.get_workspace_dirs(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    safe = Path(filename).name
    target = (arts_dir / safe).resolve()
    if target.parent != arts_dir or not target.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")

    is_image = target.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".svg"}
    if is_image and not download:
        return FileResponse(target)
    ascii_fallback = f"artifact{target.suffix}"
    encoded = quote(safe)
    return FileResponse(
        target,
        headers={
            "Content-Disposition": f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}',
        },
    )


@app.get("/api/workspaces/{workspace_id}/artifacts/{filename}/text")
async def api_preview_artifact_text(workspace_id: str, filename: str):
    try:
        _, arts_dir, _ = _ws_mgr.get_workspace_dirs(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    safe = Path(filename).name
    target = (arts_dir / safe).resolve()
    if target.parent != arts_dir or not target.is_file():
        raise HTTPException(status_code=404, detail="产物文件不存在")
    if target.suffix.lower() not in {".tex", ".bib", ".csv", ".md", ".txt", ".json"}:
        raise HTTPException(status_code=400, detail="该文件类型为二进制格式，请直接下载查看")
    content = target.read_text(encoding="utf-8", errors="replace")[:40000]
    return {"name": safe, "ext": target.suffix.lower(), "content": content}


# ---------- 会话持久化与可观测面板 ----------
@app.get("/api/sessions")
async def api_list_all_sessions():
    return {"sessions": _store.list_sessions(workspace_id=None, limit=40)}


@app.get("/api/sessions/{session_id}")
async def api_get_session(session_id: str):
    sess = _store.get_session(session_id)
    if not sess:
        raise HTTPException(status_code=404, detail="历史记录不存在")
    return {"session": sess, "messages": _store.get_messages(session_id)}


@app.delete("/api/sessions/{session_id}")
async def api_delete_session(session_id: str, x_workpilot_role: Optional[str] = Header(default="admin")):
    _require_cap(x_workpilot_role, "run_agent", "DELETE_SESSION", target=session_id)
    return {"deleted": _store.delete_session(session_id)}


@app.get("/api/observability")
async def api_observability():
    traces = _store.list_traces(limit=25)
    eval_json_path = EVAL_DIR / "ablation_results.json"
    eval_summary = None
    if eval_json_path.is_file():
        try:
            eval_summary = json.loads(eval_json_path.read_text(encoding="utf-8"))
        except Exception:
            eval_summary = None
    stress_json_path = EVAL_DIR / "stress_test_results.json"
    stress_summary = None
    if stress_json_path.is_file():
        try:
            stress_summary = json.loads(stress_json_path.read_text(encoding="utf-8"))
        except Exception:
            stress_summary = None
    return {
        "traces": traces,
        "ablation": eval_summary,
        "stress_test": stress_summary,
        "audit_logs": _store.list_audit_logs(limit=40),
    }


# ---------- 核心流式执行接口 ----------
@app.post("/api/chat/stream")
async def api_chat_stream(req: ChatReq, x_workpilot_role: Optional[str] = Header(default="admin")):
    role = _require_cap(x_workpilot_role, "run_agent", "AGENT_RUN", workspace_id=req.workspace_id)
    try:
        _ws_mgr.get_workspace_dirs(req.workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    mode = req.mode if req.mode in ("delivery", "experiment", "paper", "chat") else "chat"
    sess = _store.ensure_session(req.session_id, req.workspace_id, req.message, mode=mode)
    sid = sess["session_id"]
    prior_hist = _store.get_llm_history(sid, limit=10)
    _store.append_message(sid, "user", req.message)

    async def event_gen():
        yield f"data: {json.dumps({'type': 'session_bound', 'session_id': sid, 'title': sess['title'], 'mode': sess['mode']}, ensure_ascii=False)}\n\n"
        try:
            async for ev in _engine.run_stream(
                workspace_id=req.workspace_id,
                user_query=req.message,
                history=prior_hist,
                thread_id=sid,
                mode=mode,
                enable_scholar_override=req.enable_scholar,
                actor_role=role,
                enforce_security=True,
            ):
                if ev.get("type") == "done":
                    mid = _store.append_message(
                        session_id=sid,
                        role="assistant",
                        content=ev.get("answer", ""),
                        plan=ev.get("plan"),
                        steps=ev.get("steps"),
                        artifacts=ev.get("artifacts"),
                        skills=ev.get("skills"),
                        tokens=int(ev.get("tokens") or 0),
                        elapsed_ms=int(ev.get("elapsed_ms") or 0),
                    )
                    ev["session_id"] = sid
                    ev["session_title"] = sess["title"]
                    ev["message_id"] = mid
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type': 'error', 'message': f'{type(e).__name__}: {e}'}, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
