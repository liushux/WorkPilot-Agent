"""
多格式文档结构化解析器：
保留原始文档结构位置（Word 章节树 + 真实段落编号 + 表格、PDF 页码 + 目录、CSV/Excel 字段画像、源码/日志行号），
既供混合 RAG 切分溯源，也为 Word 原位批注提供精准段落定位。
"""
import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import docx
import fitz  # PyMuPDF
import openpyxl


@dataclass
class DocSegment:
    """保留精确原位坐标的文档语义单元。"""
    source: str
    locator: str
    section: str
    text: str
    order_idx: int


@dataclass
class ParsedDocument:
    rel_path: str
    doc_type: str
    title: str
    outline: List[Dict[str, Any]] = field(default_factory=list)
    segments: List[DocSegment] = field(default_factory=list)
    summary_meta: Dict[str, Any] = field(default_factory=dict)


def _read_text_smart(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _iter_docx_blocks(doc_obj: docx.Document):
    """严格按正文先后顺序遍历段落与表格（带全局段落序）。"""
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    p_counter = 0
    for child in doc_obj.element.body.iterchildren():
        if isinstance(child, CT_P):
            p_counter += 1
            yield "p", p_counter, Paragraph(child, doc_obj)
        elif isinstance(child, CT_Tbl):
            yield "tbl", p_counter, Table(child, doc_obj)


def _is_heading(para) -> Optional[int]:
    style_name = (para.style.name or "").strip().lower() if para.style else ""
    m = re.match(r"heading\s*(\d+)", style_name)
    if m:
        return int(m.group(1))
    m2 = re.match(r"标题\s*(\d+)", style_name)
    if m2:
        return int(m2.group(1))
    text = para.text.strip()
    if 2 <= len(text) <= 45:
        if re.match(r"^第[一二三四五六七八九十\d]+[章节部分]\s*", text):
            return 1
        if re.match(r"^[一二三四五六七八九十]+、", text):
            return 1
        if re.match(r"^\d+(\.\d+){1,2}\s+\S+", text):
            return text.split()[0].count(".") + 1
    return None


def parse_docx(path: Path, rel_path: str) -> ParsedDocument:
    doc = docx.Document(str(path))
    outline: List[Dict[str, Any]] = []
    segments: List[DocSegment] = []
    current_section = "正文起始"
    tbl_idx = 0
    order = 0

    for kind, p_num, obj in _iter_docx_blocks(doc):
        if kind == "p":
            txt = obj.text.strip()
            if not txt:
                continue
            lvl = _is_heading(obj)
            if lvl is not None:
                current_section = txt
                outline.append({"level": lvl, "title": txt, "locator": f"第 {p_num} 段"})
            order += 1
            segments.append(
                DocSegment(
                    source=rel_path,
                    locator=f"第 {p_num} 段",
                    section=current_section,
                    text=txt,
                    order_idx=order,
                )
            )
        else:
            tbl_idx += 1
            rows_md = []
            for r_i, row in enumerate(obj.rows):
                cells = [c.text.replace("\n", " ").strip() for c in row.cells]
                if any(cells):
                    rows_md.append("| " + " | ".join(cells) + " |")
                    if r_i == 0:
                        rows_md.append("| " + " | ".join(["---"] * len(cells)) + " |")
            if rows_md:
                order += 1
                segments.append(
                    DocSegment(
                        source=rel_path,
                        locator=f"表 {tbl_idx}",
                        section=current_section,
                        text="\n".join(rows_md),
                        order_idx=order,
                    )
                )

    return ParsedDocument(
        rel_path=rel_path,
        doc_type="docx",
        title=outline[0]["title"] if outline else path.stem,
        outline=outline,
        segments=segments,
        summary_meta={"paragraphs": len([s for s in segments if s.locator.startswith("第")]), "tables": tbl_idx},
    )


def parse_pdf(path: Path, rel_path: str) -> ParsedDocument:
    outline: List[Dict[str, Any]] = []
    segments: List[DocSegment] = []
    with fitz.open(str(path)) as pdf:
        for lvl, title, page_no in pdf.get_toc(simple=True):
            outline.append({"level": lvl, "title": title.strip(), "locator": f"第 {page_no} 页"})
        page_count = len(pdf)
        for i, page in enumerate(pdf, start=1):
            txt = (page.get_text("text") or "").strip()
            if not txt:
                continue
            first_line = next((ln.strip() for ln in txt.splitlines() if ln.strip()), f"第 {i} 页")
            segments.append(
                DocSegment(
                    source=rel_path,
                    locator=f"第 {i} 页",
                    section=first_line[:45],
                    text=txt,
                    order_idx=i,
                )
            )
    return ParsedDocument(
        rel_path=rel_path,
        doc_type="pdf",
        title=outline[0]["title"] if outline else path.stem,
        outline=outline,
        segments=segments,
        summary_meta={"pages": page_count},
    )


def profile_tabular(path: Path, rel_path: str) -> ParsedDocument:
    ext = path.suffix.lower()
    segments: List[DocSegment] = []
    outline: List[Dict[str, Any]] = []
    meta: Dict[str, Any] = {}

    if ext in (".csv", ".tsv"):
        txt = _read_text_smart(path)
        delim = "\t" if ext == ".tsv" else ","
        rows = list(csv.reader(io.StringIO(txt), delimiter=delim))
        headers = rows[0] if rows else []
        data_rows = rows[1:] if len(rows) > 1 else []
        sample_lines = [", ".join(headers)] + [", ".join(r) for r in data_rows[:8]]
        meta = {"rows": len(data_rows), "columns": headers}
        outline.append({"level": 1, "title": f"数据表（{len(data_rows)} 行 × {len(headers)} 列）", "locator": "表头与样例"})
        segments.append(
            DocSegment(
                source=rel_path,
                locator=f"共 {len(data_rows)} 行",
                section="CSV 结构画像",
                text=f"列名: {headers}\n总行数: {len(data_rows)}\n前 8 行样例:\n" + "\n".join(sample_lines),
                order_idx=1,
            )
        )
    else:
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        sheets_meta = {}
        for idx, name in enumerate(wb.sheetnames, start=1):
            ws = wb[name]
            rows = []
            total_rows = 0
            for r in ws.iter_rows(values_only=True):
                if any(v is not None and str(v).strip() != "" for v in r):
                    total_rows += 1
                    if len(rows) <= 8:
                        rows.append(["" if v is None else str(v) for v in r])
            headers = rows[0] if rows else []
            sheets_meta[name] = {"rows": max(0, total_rows - 1), "columns": headers}
            outline.append({"level": 1, "title": f"工作表 {name}（{max(0, total_rows - 1)} 行）", "locator": f"Sheet:{name}"})
            preview = "\n".join(" | ".join(r) for r in rows)
            segments.append(
                DocSegment(
                    source=rel_path,
                    locator=f"Sheet:{name}",
                    section=name,
                    text=f"工作表: {name}\n列名: {headers}\n数据行数: {max(0, total_rows - 1)}\n样例:\n{preview}",
                    order_idx=idx,
                )
            )
        wb.close()
        meta = {"sheets": sheets_meta}

    return ParsedDocument(
        rel_path=rel_path,
        doc_type=ext.lstrip("."),
        title=path.stem,
        outline=outline,
        segments=segments,
        summary_meta=meta,
    )


def parse_text_or_code(path: Path, rel_path: str) -> ParsedDocument:
    txt = _read_text_smart(path)
    lines = txt.splitlines()
    outline: List[Dict[str, Any]] = []
    segments: List[DocSegment] = []
    ext = path.suffix.lower()

    if ext == ".md":
        for i, ln in enumerate(lines, start=1):
            m = re.match(r"^(#{1,4})\s+(.+)", ln.strip())
            if m:
                outline.append({"level": len(m.group(1)), "title": m.group(2).strip(), "locator": f"L{i}"})
    elif ext in (".py", ".cpp", ".cc", ".c", ".h", ".hpp", ".js", ".ts"):
        for i, ln in enumerate(lines, start=1):
            m = re.match(r"^\s*(?:async\s+)?(?:def|class|struct|function|void|int|double|bool)\s+([A-Za-z_]\w*)", ln)
            if m:
                outline.append({"level": 1, "title": ln.strip()[:70], "locator": f"L{i}"})
    elif ext == ".tex":
        for i, ln in enumerate(lines, start=1):
            m = re.match(r"\\(sub)*section\*?\{([^}]+)\}", ln.strip())
            if m:
                outline.append({"level": 1, "title": m.group(2).strip(), "locator": f"L{i}"})

    # 每 36 行切一段，保留精确起止行号
    step = 36
    order = 0
    for start in range(0, max(1, len(lines)), step):
        chunk = lines[start : start + step]
        if not chunk:
            continue
        order += 1
        s_ln, e_ln = start + 1, start + len(chunk)
        numbered = "\n".join(f"{s_ln + off}: {content}" for off, content in enumerate(chunk))
        segments.append(
            DocSegment(
                source=rel_path,
                locator=f"L{s_ln}-L{e_ln}",
                section=path.name,
                text=numbered,
                order_idx=order,
            )
        )

    return ParsedDocument(
        rel_path=rel_path,
        doc_type=ext.lstrip(".") or "txt",
        title=path.name,
        outline=outline,
        segments=segments,
        summary_meta={"lines": len(lines)},
    )


def parse_file(path: Path, rel_path: str) -> ParsedDocument:
    ext = path.suffix.lower()
    if ext == ".docx":
        return parse_docx(path, rel_path)
    if ext == ".pdf":
        return parse_pdf(path, rel_path)
    if ext in (".csv", ".tsv", ".xlsx", ".xls"):
        return profile_tabular(path, rel_path)
    return parse_text_or_code(path, rel_path)
