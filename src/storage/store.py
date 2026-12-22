"""
SQLite 统一持久化层：
1. llm_providers    —— 多厂商模型配置与激活状态（返回前端自动脱敏 API Key）
2. workspaces       —— 多工作区（托管上传目录 / 只读挂载本机目录）
3. sessions         —— 多会话历史（记录所属工作区与发起场景：delivery / experiment / paper / chat）
4. messages         —— 完整对话轮次（计划、工具与 Subagent 轨迹、交付产物、技能、Token、耗时）
5. project_memories —— 跨会话长期项目记忆（Context Engineering 三层记忆的持久化底座）
6. run_traces       —— 轻量级可观测指标记录（供「运行观测」面板实时展示）
"""
import json
import sqlite3
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import (
    DB_PATH,
    DEFAULT_ENV_API_KEY,
    DEFAULT_ENV_BASE_URL,
    DEFAULT_ENV_MODEL,
)


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def mask_api_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "*" * len(k)
    return f"{k[:4]}****{k[-4:]}"


class WorkPilotStore:
    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = Path(db_path or DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        self._seed_default_provider()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS llm_providers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    vendor TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    model TEXT NOT NULL,
                    api_key TEXT NOT NULL DEFAULT '',
                    is_active INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS workspaces (
                    workspace_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    root_path TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'chat',
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (workspace_id) REFERENCES workspaces(workspace_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    plan_json TEXT,
                    steps_json TEXT,
                    artifacts_json TEXT,
                    skills_json TEXT,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES sessions(session_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS project_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'fact',
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (workspace_id) REFERENCES workspaces(workspace_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS run_traces (
                    trace_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    session_id TEXT,
                    mode TEXT NOT NULL DEFAULT 'chat',
                    model TEXT NOT NULL DEFAULT '',
                    query_preview TEXT NOT NULL,
                    skills_json TEXT,
                    tool_calls INTEGER NOT NULL DEFAULT 0,
                    subagent_calls INTEGER NOT NULL DEFAULT 0,
                    codeact_calls INTEGER NOT NULL DEFAULT 0,
                    artifact_count INTEGER NOT NULL DEFAULT 0,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    elapsed_ms INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'ok',
                    trace_file TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS security_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    airgap_mode INTEGER NOT NULL DEFAULT 0,
                    hitl_on_sensitive INTEGER NOT NULL DEFAULT 1,
                    hitl_on_annotate INTEGER NOT NULL DEFAULT 0,
                    sensitive_keywords_json TEXT NOT NULL DEFAULT '[]',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    actor_role TEXT NOT NULL,
                    action TEXT NOT NULL,
                    workspace_id TEXT NOT NULL DEFAULT '',
                    target TEXT NOT NULL DEFAULT '',
                    endpoint TEXT NOT NULL DEFAULT '',
                    outcome TEXT NOT NULL DEFAULT 'allow',
                    detail TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                """
            )
            sec_exists = conn.execute("SELECT COUNT(*) FROM security_settings WHERE id = 1").fetchone()[0]
            if sec_exists == 0:
                from src.security.guard import DEFAULT_SENSITIVE_KEYWORDS

                conn.execute(
                    """
                    INSERT INTO security_settings (id, airgap_mode, hitl_on_sensitive, hitl_on_annotate, sensitive_keywords_json, updated_at)
                    VALUES (1, 0, 1, 0, ?, ?)
                    """,
                    (json.dumps(DEFAULT_SENSITIVE_KEYWORDS, ensure_ascii=False), _now()),
                )

    def _seed_default_provider(self) -> None:
        with self._connect() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM llm_providers").fetchone()[0]
            if cnt == 0 and DEFAULT_ENV_API_KEY:
                conn.execute(
                    """
                    INSERT INTO llm_providers (id, name, vendor, base_url, model, api_key, is_active, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (
                        "prov_default",
                        f"DeepSeek ({DEFAULT_ENV_MODEL})",
                        "deepseek",
                        DEFAULT_ENV_BASE_URL,
                        DEFAULT_ENV_MODEL,
                        DEFAULT_ENV_API_KEY,
                        _now(),
                    ),
                )

    # ---------- 多厂商模型管理 ----------
    def list_providers(self, include_secret: bool = False) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_providers ORDER BY is_active DESC, updated_at DESC"
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_active"] = bool(d["is_active"])
            d["api_key_masked"] = mask_api_key(d["api_key"])
            d["has_key"] = bool(d["api_key"].strip())
            if not include_secret:
                d.pop("api_key", None)
            out.append(d)
        return out

    def get_provider(self, provider_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM llm_providers WHERE id = ?", (provider_id,)
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_active"] = bool(d["is_active"])
        return d

    def get_active_provider(self) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM llm_providers WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            if not row:
                row = conn.execute(
                    "SELECT * FROM llm_providers ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_active"] = bool(d["is_active"])
        return d

    def upsert_provider(
        self,
        name: str,
        vendor: str,
        base_url: str,
        model: str,
        api_key: str,
        provider_id: Optional[str] = None,
        activate: bool = True,
    ) -> Dict[str, Any]:
        pid = provider_id or f"prov_{uuid.uuid4().hex[:8]}"
        now = _now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT api_key FROM llm_providers WHERE id = ?", (pid,)
            ).fetchone()
            final_key = api_key.strip() if api_key.strip() else (existing["api_key"] if existing else "")
            if activate:
                conn.execute("UPDATE llm_providers SET is_active = 0")
            conn.execute(
                """
                INSERT INTO llm_providers (id, name, vendor, base_url, model, api_key, is_active, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    vendor = excluded.vendor,
                    base_url = excluded.base_url,
                    model = excluded.model,
                    api_key = excluded.api_key,
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                (pid, name.strip(), vendor.strip(), base_url.strip(), model.strip(), final_key, 1 if activate else 0, now),
            )
        p = self.get_provider(pid)
        assert p is not None
        p["api_key_masked"] = mask_api_key(p.pop("api_key", ""))
        return p

    def activate_provider(self, provider_id: str) -> bool:
        with self._connect() as conn:
            exists = conn.execute("SELECT 1 FROM llm_providers WHERE id = ?", (provider_id,)).fetchone()
            if not exists:
                return False
            conn.execute("UPDATE llm_providers SET is_active = 0")
            conn.execute("UPDATE llm_providers SET is_active = 1, updated_at = ? WHERE id = ?", (_now(), provider_id))
        return True

    def delete_provider(self, provider_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM llm_providers WHERE id = ?", (provider_id,))
            if cur.rowcount == 0:
                return False
            active = conn.execute("SELECT 1 FROM llm_providers WHERE is_active = 1").fetchone()
            if not active:
                first = conn.execute("SELECT id FROM llm_providers ORDER BY updated_at DESC LIMIT 1").fetchone()
                if first:
                    conn.execute("UPDATE llm_providers SET is_active = 1 WHERE id = ?", (first["id"],))
        return True

    # ---------- 工作区管理 ----------
    def list_workspaces(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM workspaces ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def get_workspace(self, workspace_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM workspaces WHERE workspace_id = ?", (workspace_id,)).fetchone()
        return dict(row) if row else None

    def create_workspace(self, name: str, mode: str, root_path: str, workspace_id: Optional[str] = None) -> Dict[str, Any]:
        wid = workspace_id or f"ws_{uuid.uuid4().hex[:8]}"
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO workspaces (workspace_id, name, mode, root_path, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (wid, name.strip(), mode, root_path, now, now),
            )
        return self.get_workspace(wid)  # type: ignore[return-value]

    def touch_workspace(self, workspace_id: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE workspaces SET updated_at = ? WHERE workspace_id = ?", (_now(), workspace_id))

    def delete_workspace(self, workspace_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM workspaces WHERE workspace_id = ?", (workspace_id,))
        return cur.rowcount > 0

    # ---------- 多会话与消息持久化 ----------
    def ensure_session(self, session_id: Optional[str], workspace_id: str, first_message: str, mode: str = "chat") -> Dict[str, Any]:
        if session_id:
            existing = self.get_session(session_id)
            if existing:
                return existing
        sid = session_id or f"sess_{uuid.uuid4().hex[:10]}"
        clean = " ".join((first_message or "").strip().split())
        title = (clean[:26] + "…") if len(clean) > 26 else (clean or "新研究任务")
        now = _now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sessions (session_id, workspace_id, mode, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (sid, workspace_id, mode, title, now, now),
            )
        return self.get_session(sid)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def list_sessions(self, workspace_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            if workspace_id:
                rows = conn.execute(
                    """
                    SELECT s.*, (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.session_id) AS message_count
                    FROM sessions s WHERE s.workspace_id = ?
                    ORDER BY s.updated_at DESC LIMIT ?
                    """,
                    (workspace_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT s.*, w.name AS workspace_name,
                           (SELECT COUNT(*) FROM messages m WHERE m.session_id = s.session_id) AS message_count
                    FROM sessions s LEFT JOIN workspaces w ON s.workspace_id = w.workspace_id
                    ORDER BY s.updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def delete_session(self, session_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        return cur.rowcount > 0

    def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        plan: Optional[List[Dict[str, Any]]] = None,
        steps: Optional[List[Dict[str, Any]]] = None,
        artifacts: Optional[List[Dict[str, Any]]] = None,
        skills: Optional[List[str]] = None,
        tokens: int = 0,
        elapsed_ms: int = 0,
    ) -> int:
        now = _now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO messages (
                    session_id, role, content, plan_json, steps_json,
                    artifacts_json, skills_json, tokens, elapsed_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    role,
                    content,
                    json.dumps(plan, ensure_ascii=False) if plan is not None else None,
                    json.dumps(steps, ensure_ascii=False) if steps is not None else None,
                    json.dumps(artifacts, ensure_ascii=False) if artifacts is not None else None,
                    json.dumps(skills, ensure_ascii=False) if skills is not None else None,
                    int(tokens),
                    int(elapsed_ms),
                    now,
                ),
            )
            conn.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (now, session_id))
            return int(cur.lastrowid)

    def get_messages(self, session_id: str) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY id ASC", (session_id,)).fetchall()
        out = []
        for r in rows:
            out.append(
                {
                    "id": r["id"],
                    "session_id": r["session_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "plan": json.loads(r["plan_json"]) if r["plan_json"] else [],
                    "steps": json.loads(r["steps_json"]) if r["steps_json"] else [],
                    "artifacts": json.loads(r["artifacts_json"]) if r["artifacts_json"] else [],
                    "skills": json.loads(r["skills_json"]) if r["skills_json"] else [],
                    "tokens": r["tokens"],
                    "elapsed_ms": r["elapsed_ms"],
                    "created_at": r["created_at"],
                }
            )
        return out

    def get_llm_history(self, session_id: str, limit: int = 10) -> List[Dict[str, str]]:
        msgs = self.get_messages(session_id)
        trimmed = msgs[-limit:] if len(msgs) > limit else msgs
        return [{"role": m["role"], "content": m["content"]} for m in trimmed if m["role"] in ("user", "assistant")]

    # ---------- 跨会话长期项目记忆（三层记忆底座） ----------
    def add_memory(self, workspace_id: str, content: str, category: str = "fact", source: str = "") -> int:
        clean = content.strip()
        if not clean:
            return 0
        with self._connect() as conn:
            dup = conn.execute(
                "SELECT id FROM project_memories WHERE workspace_id = ? AND content = ?",
                (workspace_id, clean),
            ).fetchone()
            if dup:
                return int(dup["id"])
            cur = conn.execute(
                """
                INSERT INTO project_memories (workspace_id, category, content, source, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (workspace_id, category.strip() or "fact", clean, source.strip(), _now()),
            )
            return int(cur.lastrowid)

    def list_memories(self, workspace_id: str, limit: int = 12) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM project_memories WHERE workspace_id = ? ORDER BY id DESC LIMIT ?",
                (workspace_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_memory(self, memory_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM project_memories WHERE id = ?", (memory_id,))
        return cur.rowcount > 0

    # ---------- 轻量级可观测 Trace 统计 ----------
    def record_trace(
        self,
        trace_id: str,
        workspace_id: str,
        session_id: Optional[str],
        mode: str,
        model: str,
        query_preview: str,
        skills: List[str],
        tool_calls: int,
        subagent_calls: int,
        codeact_calls: int,
        artifact_count: int,
        tokens: int,
        elapsed_ms: int,
        status: str,
        trace_file: str,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO run_traces (
                    trace_id, workspace_id, session_id, mode, model, query_preview,
                    skills_json, tool_calls, subagent_calls, codeact_calls,
                    artifact_count, tokens, elapsed_ms, status, trace_file, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trace_id,
                    workspace_id,
                    session_id or "",
                    mode,
                    model,
                    query_preview[:120],
                    json.dumps(skills, ensure_ascii=False),
                    int(tool_calls),
                    int(subagent_calls),
                    int(codeact_calls),
                    int(artifact_count),
                    int(tokens),
                    int(elapsed_ms),
                    status,
                    trace_file,
                    _now(),
                ),
            )

    def list_traces(self, limit: int = 25) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_traces ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["skills"] = json.loads(d.pop("skills_json") or "[]")
            out.append(d)
        return out

    # ---------- 企业安全策略与不可篡改审计日志 ----------
    def get_security_settings(self) -> Dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM security_settings WHERE id = 1").fetchone()
        if not row:
            from src.security.guard import DEFAULT_SENSITIVE_KEYWORDS

            return {
                "airgap_mode": False,
                "hitl_on_sensitive": True,
                "hitl_on_annotate": False,
                "sensitive_keywords": list(DEFAULT_SENSITIVE_KEYWORDS),
                "updated_at": _now(),
            }
        return {
            "airgap_mode": bool(row["airgap_mode"]),
            "hitl_on_sensitive": bool(row["hitl_on_sensitive"]),
            "hitl_on_annotate": bool(row["hitl_on_annotate"]),
            "sensitive_keywords": json.loads(row["sensitive_keywords_json"] or "[]"),
            "updated_at": row["updated_at"],
        }

    def update_security_settings(
        self,
        airgap_mode: Optional[bool] = None,
        hitl_on_sensitive: Optional[bool] = None,
        hitl_on_annotate: Optional[bool] = None,
        sensitive_keywords: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        cur = self.get_security_settings()
        new_airgap = cur["airgap_mode"] if airgap_mode is None else bool(airgap_mode)
        new_hitl_sens = cur["hitl_on_sensitive"] if hitl_on_sensitive is None else bool(hitl_on_sensitive)
        new_hitl_ann = cur["hitl_on_annotate"] if hitl_on_annotate is None else bool(hitl_on_annotate)
        new_kws = cur["sensitive_keywords"] if sensitive_keywords is None else [k.strip() for k in sensitive_keywords if k.strip()]
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE security_settings
                SET airgap_mode = ?, hitl_on_sensitive = ?, hitl_on_annotate = ?, sensitive_keywords_json = ?, updated_at = ?
                WHERE id = 1
                """,
                (
                    1 if new_airgap else 0,
                    1 if new_hitl_sens else 0,
                    1 if new_hitl_ann else 0,
                    json.dumps(new_kws, ensure_ascii=False),
                    _now(),
                ),
            )
        return self.get_security_settings()

    def append_audit_log(
        self,
        actor_role: str,
        action: str,
        workspace_id: str = "",
        target: str = "",
        endpoint: str = "",
        outcome: str = "allow",
        detail: str = "",
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (actor_role, action, workspace_id, target, endpoint, outcome, detail, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (actor_role or "reviewer").strip(),
                    action.strip(),
                    workspace_id.strip(),
                    target[:160],
                    endpoint[:160],
                    outcome.strip(),
                    detail[:300],
                    _now(),
                ),
            )
            return int(cur.lastrowid)

    def list_audit_logs(self, limit: int = 60) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
