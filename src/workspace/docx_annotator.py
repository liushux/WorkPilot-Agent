"""
Word 原位批注引擎（OOXML Native Comments）：
直接基于原始 .docx ZIP 包修改 word/document.xml 与 word/comments.xml，
100% 保留原文档的样式、斜角标题栏、图片、公式、页眉页脚与表格排版，
在 Microsoft Word 与 WPS Office 中均以原生右侧审阅批注形式无损打开。
"""
import copy
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from lxml import etree

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W = f"{{{W_NS}}}"
XML_NS = "http://www.w3.org/XML/1998/namespace"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
COMMENTS_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/comments"
COMMENTS_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip()).lower()


def _extract_tokens(text: str) -> List[str]:
    return re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9_.\-]{2,}", (text or "").lower())


def _para_full_text(p_elem) -> str:
    return "".join(t.text for t in p_elem.iter(W + "t") if t.text)


def _find_best_paragraph(
    paragraphs: List[Tuple[int, Any, str]],
    quote: str,
    p_idx: Optional[int] = None,
) -> Tuple[Any, str, str]:
    """
    三级匹配策略定位目标段落：
    1. 精确段号（若传入 p_idx 且文本吻合或未传 quote）
    2. 规范化子串包含（跨 XML run 自动无缝匹配）
    3. 关键词/数值最高重合度模糊匹配（兜底选首个非空段落，绝不丢批注）
    """
    non_empty = [(idx, p, txt) for idx, p, txt in paragraphs if txt.strip()]
    if not non_empty:
        return paragraphs[0][1], "", "fallback_empty"

    if p_idx is not None:
        for idx, p, txt in non_empty:
            if idx == p_idx:
                return p, txt[:80], "p_idx"

    q_norm = _norm(quote)
    if q_norm:
        # 1) 完整子串命中
        for _, p, txt in non_empty:
            if q_norm in _norm(txt):
                return p, txt[:80], "exact_substring"

        # 2) 短片断或词元最高重叠匹配
        q_tokens = set(_extract_tokens(quote))
        best_score = 0.0
        best_item = None
        for _, p, txt in non_empty:
            t_norm = _norm(txt)
            # 计算数值与中文词元重叠
            p_tokens = set(_extract_tokens(txt))
            if not p_tokens:
                continue
            overlap = len(q_tokens & p_tokens)
            # 给完全命中数字加权（防止指标段定位偏差）
            q_nums = set(re.findall(r"\d+(?:\.\d+)?", quote))
            p_nums = set(re.findall(r"\d+(?:\.\d+)?", txt))
            num_bonus = len(q_nums & p_nums) * 2.5
            score = overlap + num_bonus
            if q_norm[:12] and q_norm[:12] in t_norm:
                score += 4.0
            if score > best_score:
                best_score = score
                best_item = (p, txt)
        if best_item and best_score >= 1.5:
            return best_item[0], best_item[1][:80], "fuzzy_overlap"

    return non_empty[0][1], non_empty[0][2][:80], "fallback_top"


def _ensure_comments_content_type(ct_bytes: bytes) -> bytes:
    root = etree.fromstring(ct_bytes)
    for ov in root.findall(f"{{{CT_NS}}}Override"):
        if ov.attrib.get("PartName", "").lower() == "/word/comments.xml":
            return ct_bytes
    el = etree.SubElement(root, f"{{{CT_NS}}}Override")
    el.attrib["PartName"] = "/word/comments.xml"
    el.attrib["ContentType"] = COMMENTS_CONTENT_TYPE
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone="yes")


def _ensure_comments_rel(rels_bytes: bytes) -> bytes:
    root = etree.fromstring(rels_bytes)
    used_ids = set()
    for rel in root.findall(f"{{{REL_NS}}}Relationship"):
        used_ids.add(rel.attrib.get("Id", ""))
        if rel.attrib.get("Type") == COMMENTS_REL_TYPE:
            return rels_bytes
    n = 1
    while f"rId{n}" in used_ids:
        n += 1
    el = etree.SubElement(root, f"{{{REL_NS}}}Relationship")
    el.attrib["Id"] = f"rId{n}"
    el.attrib["Type"] = COMMENTS_REL_TYPE
    el.attrib["Target"] = "comments.xml"
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone="yes")


def annotate_docx(
    source_docx: Path,
    output_docx: Path,
    annotations: List[Dict[str, Any]],
    default_author: str = "WorkPilot 核查助手",
) -> Dict[str, Any]:
    """
    为 .docx 生成原位批注副本（绝不修改原文件）。
    annotations 每项支持：
      - quote: 原文定位片段（字符串）
      - comment: 批注正文（支持多行）
      - author: 可选作者名
      - p_idx: 可选正文段落序号（1-based）
    """
    source_docx = Path(source_docx).resolve()
    output_docx = Path(output_docx).resolve()
    if not source_docx.is_file() or source_docx.suffix.lower() != ".docx":
        raise ValueError(f"源文件不是有效的 .docx 文档：{source_docx}")
    if not annotations:
        raise ValueError("批注列表不能为空。")

    with zipfile.ZipFile(source_docx, "r") as zin:
        entries = {name: zin.read(name) for name in zin.namelist()}

    doc_root = etree.fromstring(entries["word/document.xml"])
    body = doc_root.find(W + "body")
    if body is None:
        raise ValueError("Word 文档缺少正文结构 (w:body)。")

    # 读取已有 comments.xml（兼容已带批注的文档）
    if "word/comments.xml" in entries:
        comments_root = etree.fromstring(entries["word/comments.xml"])
        existing_ids = [
            int(c.attrib[W + "id"])
            for c in comments_root.findall(W + "comment")
            if (W + "id") in c.attrib and str(c.attrib[W + "id"]).isdigit()
        ]
        next_id = max(existing_ids, default=-1) + 1
    else:
        comments_root = etree.Element(W + "comments", nsmap={"w": W_NS})
        next_id = 0

    # 收集正文及表格内所有段落（同时记录顶层正文段序）
    all_paras: List[Tuple[int, Any, str]] = []
    top_p_idx = 0
    for child in body:
        if child.tag == W + "p":
            top_p_idx += 1
            all_paras.append((top_p_idx, child, _para_full_text(child)))
        elif child.tag == W + "tbl":
            for p_cell in child.iter(W + "p"):
                all_paras.append((-1, p_cell, _para_full_text(p_cell)))

    if not all_paras:
        raise ValueError("Word 文档中未找到可批注的段落。")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    report_items: List[Dict[str, Any]] = []

    for item in annotations:
        comment_text = str(item.get("comment") or "").strip()
        if not comment_text:
            continue
        quote = str(item.get("quote") or "").strip()
        author = str(item.get("author") or default_author).strip()
        p_idx = item.get("p_idx")
        if isinstance(p_idx, str) and p_idx.isdigit():
            p_idx = int(p_idx)
        elif not isinstance(p_idx, int):
            p_idx = None

        target_p, matched_preview, match_mode = _find_best_paragraph(all_paras, quote, p_idx=p_idx)
        cid = str(next_id)
        next_id += 1

        # 1) 在目标段落首尾写入原生批注锚点
        insert_pos = 1 if (len(target_p) > 0 and target_p[0].tag == W + "pPr") else 0
        c_start = etree.Element(W + "commentRangeStart")
        c_start.attrib[W + "id"] = cid
        target_p.insert(insert_pos, c_start)

        c_end = etree.SubElement(target_p, W + "commentRangeEnd")
        c_end.attrib[W + "id"] = cid

        c_ref_r = etree.SubElement(target_p, W + "r")
        c_ref_rpr = etree.SubElement(c_ref_r, W + "rPr")
        c_ref_style = etree.SubElement(c_ref_rpr, W + "rStyle")
        c_ref_style.attrib[W + "val"] = "CommentReference"
        c_ref = etree.SubElement(c_ref_r, W + "commentReference")
        c_ref.attrib[W + "id"] = cid

        # 2) 在 word/comments.xml 中追加批注正文（支持换行）
        c_el = etree.SubElement(comments_root, W + "comment")
        c_el.attrib[W + "id"] = cid
        c_el.attrib[W + "author"] = author
        c_el.attrib[W + "date"] = now_iso
        c_el.attrib[W + "initials"] = "WP"

        for line in comment_text.splitlines():
            cp = etree.SubElement(c_el, W + "p")
            cr = etree.SubElement(cp, W + "r")
            ct = etree.SubElement(cr, W + "t")
            ct.attrib[f"{{{XML_NS}}}space"] = "preserve"
            ct.text = line

        report_items.append(
            {
                "comment_id": cid,
                "match_mode": match_mode,
                "matched_preview": matched_preview,
                "comment_preview": comment_text[:80],
            }
        )

    entries["word/document.xml"] = etree.tostring(doc_root, xml_declaration=True, encoding="UTF-8", standalone="yes")
    entries["word/comments.xml"] = etree.tostring(comments_root, xml_declaration=True, encoding="UTF-8", standalone="yes")
    entries["[Content_Types].xml"] = _ensure_comments_content_type(entries["[Content_Types].xml"])
    entries["word/_rels/document.xml.rels"] = _ensure_comments_rel(entries["word/_rels/document.xml.rels"])

    output_docx.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(output_docx, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, raw in entries.items():
            zout.writestr(name, raw)

    return {
        "output_path": str(output_docx),
        "output_name": output_docx.name,
        "count": len(report_items),
        "details": report_items,
    }
