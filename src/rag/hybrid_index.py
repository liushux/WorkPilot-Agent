"""
工作区级 Agentic 混合检索引擎：
- 按文档结构切分（保留 DOCX 段落/表格号、PDF 页码、源码行号）
- 本地 BGE-small-zh + FAISS IndexFlatIP 语义召回 + BM25 词面精确召回 + RRF 倒数秩融合
- SHA-256 文件指纹增量缓存（未修改的工作区毫秒级热加载，新增/修改文件自动增量重建）
- 支持文档大纲查看、邻域原文回溯阅读、以及面向课题组代码仓的正则符号搜索
"""
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import faiss
import numpy as np
from rank_bm25 import BM25Okapi

from src.config import IGNORED_DIRS, SUPPORTED_EXTS
from src.rag.embedder import get_embedder
from src.workspace.parsers import parse_file


def _tokenize_zh_en(text: str) -> List[str]:
    text = (text or "").lower()
    tokens: List[str] = []
    for part in re.findall(r"[a-z0-9_.\-]+|[\u4e00-\u9fff]+", text):
        if re.match(r"^[\u4e00-\u9fff]+$", part):
            tokens.extend(list(part))
            for i in range(len(part) - 1):
                tokens.append(part[i : i + 2])
        else:
            tokens.append(part)
    return tokens or ["_"]


class WorkspaceHybridIndex:
    def __init__(self, files_dir: Path, index_dir: Path):
        self.files_dir = Path(files_dir).resolve()
        self.index_dir = Path(index_dir).resolve()
        self.index_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.index_dir / "manifest.json"
        self.faiss_path = self.index_dir / "vectors.faiss"

        self.chunks: List[Dict[str, Any]] = []
        self.outlines: Dict[str, Any] = {}
        self.faiss_index: Optional[faiss.IndexFlatIP] = None
        self.bm25: Optional[BM25Okapi] = None
        self._fingerprint: str = ""

    def _scan_files(self) -> List[Path]:
        found: List[Path] = []
        if not self.files_dir.exists():
            return found
        for p in sorted(self.files_dir.rglob("*")):
            if any(part in IGNORED_DIRS or part.startswith("~$") for part in p.relative_to(self.files_dir).parts):
                continue
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                found.append(p)
        return found

    def _compute_fingerprint(self, files: List[Path]) -> str:
        h = hashlib.sha256()
        for p in files:
            st = p.stat()
            rel = p.relative_to(self.files_dir).as_posix()
            h.update(f"{rel}|{st.st_size}|{st.st_mtime_ns}\n".encode("utf-8"))
        return h.hexdigest()

    def ensure_ready(self) -> Dict[str, Any]:
        files = self._scan_files()
        fp = self._compute_fingerprint(files)

        if self._fingerprint == fp and self.bm25 is not None:
            return {"mode": "memory_hit", "files": len(files), "chunks": len(self.chunks)}

        if self.meta_path.is_file() and self.faiss_path.is_file():
            try:
                manifest = json.loads(self.meta_path.read_text(encoding="utf-8"))
                if manifest.get("fingerprint") == fp:
                    self.chunks = manifest.get("chunks", [])
                    self.outlines = manifest.get("outlines", {})
                    self.faiss_index = faiss.read_index(str(self.faiss_path)) if self.chunks else None
                    self.bm25 = BM25Okapi([_tokenize_zh_en(c["text"]) for c in self.chunks]) if self.chunks else None
                    self._fingerprint = fp
                    return {"mode": "disk_cache_hit", "files": len(files), "chunks": len(self.chunks)}
            except Exception:
                pass

        # 重建索引并持久化（采用同章节语义合并分块，消除真实大 Word 数百条零碎短段落导致的性能与检索退化）
        chunks: List[Dict[str, Any]] = []
        outlines: Dict[str, Any] = {}
        for p in files:
            rel = p.relative_to(self.files_dir).as_posix()
            try:
                parsed = parse_file(p, rel)
            except Exception as e:
                outlines[rel] = {"doc_type": p.suffix.lstrip("."), "error": str(e), "outline": [], "meta": {}}
                continue

            outlines[rel] = {
                "doc_type": parsed.doc_type,
                "title": parsed.title,
                "outline": parsed.outline,
                "meta": parsed.summary_meta,
                "segment_count": len(parsed.segments),
            }

            if parsed.doc_type == "docx":
                # 同章节内合并连续短段落至 ~620 字，表格独立保留，定位保留首尾段号
                buf_texts: List[str] = []
                buf_sec = ""
                buf_first_loc = ""
                buf_last_loc = ""
                buf_order = 0
                buf_len = 0

                def _flush_docx_buf():
                    nonlocal buf_texts, buf_len
                    if not buf_texts:
                        return
                    loc = buf_first_loc if buf_first_loc == buf_last_loc else f"{buf_first_loc}–{buf_last_loc}"
                    chunks.append(
                        {
                            "id": len(chunks),
                            "source": rel,
                            "locator": loc,
                            "section": buf_sec,
                            "order_idx": buf_order,
                            "text": "\n".join(buf_texts),
                        }
                    )
                    buf_texts = []
                    buf_len = 0

                for seg in parsed.segments:
                    txt = seg.text.strip()
                    if not txt:
                        continue
                    is_table = seg.locator.startswith("表 ")
                    if is_table or len(txt) > 700:
                        _flush_docx_buf()
                        if len(txt) <= 950:
                            chunks.append(
                                {
                                    "id": len(chunks),
                                    "source": rel,
                                    "locator": seg.locator,
                                    "section": seg.section,
                                    "order_idx": seg.order_idx,
                                    "text": txt,
                                }
                            )
                        else:
                            for pos in range(0, len(txt), 660):
                                piece = txt[pos : pos + 780].strip()
                                if piece:
                                    chunks.append(
                                        {
                                            "id": len(chunks),
                                            "source": rel,
                                            "locator": seg.locator,
                                            "section": seg.section,
                                            "order_idx": seg.order_idx,
                                            "text": piece,
                                        }
                                    )
                                if pos + 780 >= len(txt):
                                    break
                        continue

                    if buf_texts and (seg.section != buf_sec or buf_len + len(txt) > 620):
                        _flush_docx_buf()
                    if not buf_texts:
                        buf_sec = seg.section
                        buf_first_loc = seg.locator
                        buf_order = seg.order_idx
                    buf_last_loc = seg.locator
                    buf_texts.append(f"[{seg.locator}] {txt}")
                    buf_len += len(txt)
                _flush_docx_buf()
            else:
                for seg in parsed.segments:
                    txt = seg.text.strip()
                    if not txt:
                        continue
                    if len(txt) <= 950:
                        chunks.append(
                            {
                                "id": len(chunks),
                                "source": rel,
                                "locator": seg.locator,
                                "section": seg.section,
                                "order_idx": seg.order_idx,
                                "text": txt,
                            }
                        )
                    else:
                        for pos in range(0, len(txt), 660):
                            piece = txt[pos : pos + 780].strip()
                            if not piece:
                                continue
                            chunks.append(
                                {
                                    "id": len(chunks),
                                    "source": rel,
                                    "locator": seg.locator,
                                    "section": seg.section,
                                    "order_idx": seg.order_idx,
                                    "text": piece,
                                }
                            )
                            if pos + 780 >= len(txt):
                                break

        self.chunks = chunks
        self.outlines = outlines
        self._fingerprint = fp

        if chunks:
            embedder = get_embedder()
            vecs = embedder.embed([f"[{c['source']} | {c['section']}] {c['text']}" for c in chunks])
            dim = vecs.shape[1]
            idx = faiss.IndexFlatIP(dim)
            idx.add(vecs)
            self.faiss_index = idx
            faiss.write_index(idx, str(self.faiss_path))
            self.bm25 = BM25Okapi([_tokenize_zh_en(c["text"]) for c in chunks])
        else:
            self.faiss_index = None
            self.bm25 = None
            if self.faiss_path.exists():
                self.faiss_path.unlink()

        self.meta_path.write_text(
            json.dumps({"fingerprint": fp, "chunks": chunks, "outlines": outlines}, ensure_ascii=False),
            encoding="utf-8",
        )
        return {"mode": "rebuilt", "files": len(files), "chunks": len(chunks)}

    def get_outline(self, file_path: str) -> Dict[str, Any]:
        self.ensure_ready()
        norm = (file_path or "").replace("\\", "/").lstrip("/")
        matched = norm if norm in self.outlines else next(
            (k for k in self.outlines if k.endswith("/" + norm) or Path(k).name == Path(norm).name),
            None,
        )
        if not matched:
            raise ValueError(f"未在工作区找到文档：{file_path}")
        raw = self.outlines[matched]
        full_outline = raw.get("outline") or []
        compact_lines = [f"H{o.get('level', 1)} | {o.get('title', '')} ({o.get('locator', '')})" for o in full_outline[:65]]
        return {
            "file": matched,
            "doc_type": raw.get("doc_type"),
            "title": raw.get("title"),
            "meta": raw.get("meta"),
            "total_headings": len(full_outline),
            "outline_preview": compact_lines,
        }

    def search(self, query: str, top_k: int = 8, file_filter: Optional[str] = None) -> List[Dict[str, Any]]:
        self.ensure_ready()
        if not self.chunks or self.faiss_index is None or self.bm25 is None:
            return []

        q = (query or "").strip()
        if not q:
            return []
        filt = (file_filter or "").replace("\\", "/").strip().lower()

        cand_n = min(len(self.chunks), max(top_k * 4, 24))
        q_vec = get_embedder().embed([q])
        scores_v, idxs_v = self.faiss_index.search(q_vec, cand_n)
        vec_ranks = {int(i): r for r, i in enumerate(idxs_v[0], start=1) if i >= 0}

        bm_scores = self.bm25.get_scores(_tokenize_zh_en(q))
        bm_order = np.argsort(-bm_scores)[:cand_n]
        bm_ranks = {int(i): r for r, i in enumerate(bm_order, start=1) if bm_scores[i] > 0}

        rrf_k = 50
        fused: List[tuple[float, int]] = []
        for cid in set(vec_ranks.keys()) | set(bm_ranks.keys()):
            c = self.chunks[cid]
            if filt and filt not in c["source"].lower():
                continue
            s = 0.0
            if cid in vec_ranks:
                s += 1.0 / (rrf_k + vec_ranks[cid])
            if cid in bm_ranks:
                s += 1.0 / (rrf_k + bm_ranks[cid])
            fused.append((s, cid))

        fused.sort(key=lambda x: x[0], reverse=True)
        out: List[Dict[str, Any]] = []
        for score, cid in fused[:top_k]:
            c = self.chunks[cid]
            out.append(
                {
                    "source": c["source"],
                    "locator": c["locator"],
                    "section": c["section"],
                    "order_idx": c["order_idx"],
                    "score": round(score, 5),
                    "text": c["text"],
                }
            )
        return out

    def read_range(self, file_path: str, start_unit: int = 1, end_unit: int = 12) -> str:
        """按文档自然序号（DOCX 段落序 / PDF 页码 / 源码段序）读取连续原文，支持完整上下文溯源。"""
        self.ensure_ready()
        norm = (file_path or "").replace("\\", "/").lstrip("/")
        matched_key = norm if norm in self.outlines else next(
            (k for k in self.outlines if k.endswith("/" + norm) or Path(k).name == Path(norm).name),
            None,
        )
        if not matched_key:
            raise ValueError(f"未在工作区找到文档：{file_path}")

        file_chunks = [c for c in self.chunks if c["source"] == matched_key]
        if not file_chunks:
            return f"[{matched_key}] 文档内容为空。"

        s = max(1, int(start_unit))
        e = max(s, int(end_unit))
        selected = [c for c in file_chunks if s <= c["order_idx"] <= e]
        if not selected:
            max_u = max(c["order_idx"] for c in file_chunks)
            return f"[{matched_key}] 序号范围 {s}-{e} 无内容（有效范围：1-{max_u}）。"

        lines = [f"=== {matched_key}（共 {max(c['order_idx'] for c in file_chunks)} 单元，当前展示 {s}-{e}）==="]
        for c in selected:
            lines.append(f"[{c['locator']} | {c['section']}]\n{c['text']}")
        return "\n\n".join(lines)

    def search_code_symbols(self, pattern: str, file_filter: Optional[str] = None, max_hits: int = 35) -> List[Dict[str, Any]]:
        """面向课题组 Python/C++/Qt 代码仓与日志文件的正则/关键词精确检索（返回精确行号）。"""
        files = self._scan_files()
        filt = (file_filter or "").replace("\\", "/").strip().lower()
        try:
            rx = re.compile(pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(pattern), re.IGNORECASE)

        hits: List[Dict[str, Any]] = []
        for p in files:
            if p.suffix.lower() in {".docx", ".pdf", ".xlsx", ".xls"}:
                continue
            rel = p.relative_to(self.files_dir).as_posix()
            if filt and filt not in rel.lower():
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            for ln_no, line in enumerate(text.splitlines(), start=1):
                if rx.search(line):
                    hits.append({"source": rel, "line": ln_no, "text": line.strip()[:220]})
                    if len(hits) >= max_hits:
                        return hits
        return hits
