"""
工作区文件与交付产物管理器：
- 支持两种工作区模式：
  1. managed：上传单文件或整个项目文件夹（完整保留目录树）
  2. linked ：只读挂载本机已有目录（不复制、绝不修改用户原文件）
- 严格路径越权校验（防止 ../ 目录穿越）
- 自动分类扫描工作区产物（批注版 Word、Excel/CSV 表格、LaTeX 文件、高清图表 PNG/SVG）
"""
import shutil
from pathlib import Path
from typing import Any, Dict, List, Tuple
from urllib.parse import quote

from src.config import (
    CODE_EXTS,
    DATA_EXTS,
    IGNORED_DIRS,
    SUPPORTED_EXTS,
    WORKSPACES_DIR,
)
from src.storage.store import WorkPilotStore


def _classify_artifact(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp", ".svg"}:
        return "image"
    if ext == ".docx":
        return "docx"
    if ext in {".xlsx", ".xls", ".csv"}:
        return "table"
    if ext in {".tex", ".bib"}:
        return "latex"
    return "file"


class WorkspaceManager:
    def __init__(self, store: WorkPilotStore):
        self.store = store

    def create_managed_workspace(self, name: str) -> Dict[str, Any]:
        ws = self.store.create_workspace(name=name, mode="managed", root_path="")
        wid = ws["workspace_id"]
        ws_dir = (WORKSPACES_DIR / wid).resolve()
        (ws_dir / "files").mkdir(parents=True, exist_ok=True)
        (ws_dir / "artifacts").mkdir(parents=True, exist_ok=True)
        (ws_dir / "index").mkdir(parents=True, exist_ok=True)
        with self.store._connect() as conn:
            conn.execute(
                "UPDATE workspaces SET root_path = ? WHERE workspace_id = ?",
                (str(ws_dir / "files"), wid),
            )
        return self.store.get_workspace(wid)  # type: ignore[return-value]

    def link_local_workspace(self, name: str, local_dir: str) -> Dict[str, Any]:
        target = Path(local_dir).expanduser().resolve()
        if not target.exists() or not target.is_dir():
            raise ValueError(f"本机目录不存在或不可访问：{local_dir}")
        ws = self.store.create_workspace(name=name, mode="linked", root_path=str(target))
        wid = ws["workspace_id"]
        ws_meta = (WORKSPACES_DIR / wid).resolve()
        (ws_meta / "artifacts").mkdir(parents=True, exist_ok=True)
        (ws_meta / "index").mkdir(parents=True, exist_ok=True)
        return ws

    def delete_workspace(self, workspace_id: str) -> bool:
        ws = self.store.get_workspace(workspace_id)
        if not ws:
            return False
        ok = self.store.delete_workspace(workspace_id)
        meta_dir = (WORKSPACES_DIR / workspace_id).resolve()
        if meta_dir.exists() and meta_dir.parent == WORKSPACES_DIR.resolve():
            shutil.rmtree(meta_dir, ignore_errors=True)
        return ok

    def get_workspace_dirs(self, workspace_id: str) -> Tuple[Path, Path, Dict[str, Any]]:
        ws = self.store.get_workspace(workspace_id)
        if not ws:
            raise ValueError(f"工作区不存在：{workspace_id}")
        files_dir = Path(ws["root_path"]).resolve()
        meta_dir = (WORKSPACES_DIR / workspace_id).resolve()
        arts_dir = (meta_dir / "artifacts").resolve()
        arts_dir.mkdir(parents=True, exist_ok=True)
        if ws["mode"] == "managed":
            files_dir.mkdir(parents=True, exist_ok=True)
        elif not files_dir.exists():
            raise ValueError(f"已挂载的本机目录已移动或不可访问：{files_dir}")
        return files_dir, arts_dir, ws

    def get_index_dir(self, workspace_id: str) -> Path:
        idx_dir = (WORKSPACES_DIR / workspace_id / "index").resolve()
        idx_dir.mkdir(parents=True, exist_ok=True)
        return idx_dir

    def resolve_workspace_file(self, workspace_id: str, rel_path: str) -> Path:
        files_dir, _, _ = self.get_workspace_dirs(workspace_id)
        clean = (rel_path or "").replace("\\", "/").lstrip("/")
        target = (files_dir / clean).resolve()
        try:
            target.relative_to(files_dir)
        except ValueError:
            raise ValueError(f"安全拦截：禁止越权访问工作区之外的路径 ({rel_path})")
        if not target.is_file():
            raise ValueError(f"文件不存在：{rel_path}")
        return target

    def save_uploaded_file(self, workspace_id: str, rel_path: str, data: bytes) -> Dict[str, Any]:
        files_dir, _, ws = self.get_workspace_dirs(workspace_id)
        if ws["mode"] != "managed":
            raise ValueError("当前工作区为只读挂载本机目录，不支持网页上传覆盖原文件。")
        clean = (rel_path or "").replace("\\", "/").lstrip("/")
        if not clean or ".." in Path(clean).parts:
            raise ValueError(f"非法文件路径：{rel_path}")
        ext = Path(clean).suffix.lower()
        if ext not in SUPPORTED_EXTS:
            raise ValueError(f"暂不支持的文件类型：{ext or '无后缀'}")
        target = (files_dir / clean).resolve()
        target.relative_to(files_dir)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.store.touch_workspace(workspace_id)
        return {
            "path": clean,
            "name": target.name,
            "size_kb": round(len(data) / 1024, 1),
        }

    def delete_file(self, workspace_id: str, rel_path: str) -> bool:
        files_dir, _, ws = self.get_workspace_dirs(workspace_id)
        if ws["mode"] != "managed":
            raise ValueError("只读挂载目录禁止删除本机原文件。")
        target = self.resolve_workspace_file(workspace_id, rel_path)
        target.unlink()
        self.store.touch_workspace(workspace_id)
        return True

    def list_files(self, workspace_id: str) -> List[Dict[str, Any]]:
        files_dir, _, _ = self.get_workspace_dirs(workspace_id)
        results: List[Dict[str, Any]] = []
        for p in sorted(files_dir.rglob("*")):
            if any(part in IGNORED_DIRS or part.startswith("~$") for part in p.relative_to(files_dir).parts):
                continue
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            if ext not in SUPPORTED_EXTS:
                continue
            rel = p.relative_to(files_dir).as_posix()
            if ext in DATA_EXTS:
                cat = "data"
            elif ext in CODE_EXTS:
                cat = "code"
            else:
                cat = "document"
            results.append(
                {
                    "path": rel,
                    "name": p.name,
                    "ext": ext,
                    "category": cat,
                    "size_kb": round(p.stat().st_size / 1024, 1),
                }
            )
        return results

    def list_artifacts(self, workspace_id: str) -> List[Dict[str, Any]]:
        _, arts_dir, _ = self.get_workspace_dirs(workspace_id)
        out: List[Dict[str, Any]] = []
        for p in sorted(arts_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_file() or p.name.startswith("."):
                continue
            kind = _classify_artifact(p)
            out.append(
                {
                    "name": p.name,
                    "kind": kind,
                    "is_image": kind == "image",
                    "size_kb": round(p.stat().st_size / 1024, 1),
                    "url": f"/api/workspaces/{workspace_id}/artifacts/{quote(p.name)}",
                    "download_url": f"/api/workspaces/{workspace_id}/artifacts/{quote(p.name)}?download=1",
                }
            )
        return out
