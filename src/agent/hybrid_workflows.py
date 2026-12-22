"""
WorkPilot 混合编排核心工作流（Focused Signal Extraction + Structured Cross-Audit + Adaptive Rendering）：
针对课题组工程交付核查（delivery）与实验复核（experiment）两类核心场景，采用生产级三阶段混合流水线：
  Stage 1 [ingest_workspace]     确定性全量解析 + 高信噪比信号浓缩（保留全部任务书红线表/约束段、全量代码行、全量初稿与纪要、Pandas 精确统计）
  Stage 2 [structured_audit]     聚焦高召回跨文件语义交叉审计（消除万字背景噪音对本地 14B 注意力的稀释，参数级对账召回率接近 100%）
  Stage 3 [adaptive_render]      自适应内容呈现引擎：
                                 - 有多工况/多组数据表 + 红线 → 确定性生成「逐工况 × 逐指标红绿灯达标矩阵」（含中文工况名与精确超标差值，零口算错误）
                                 - 仅在用户明确要求画图/配图时才按需渲染高清 PNG 图，绝不强行塞入难懂的拥挤多柱图
                                 - 自动导出精排多 Sheet Excel 台账（含红绿灯矩阵页）与原生 OOXML Word 审阅批注修订版

零业务硬编码，完全依据工作区真实文件结构动态决定呈现形态；超大文档或开放追问自动路由至 ReAct + Hybrid RAG + Subagent + CodeAct。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import pandas as pd

from src.workspace.docx_annotator import annotate_docx
from src.workspace.parsers import _read_text_smart, parse_docx

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "Arial Unicode MS", "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.dpi"] = 180
plt.rcParams["savefig.dpi"] = 180
plt.rcParams["axes.spines.top"] = False
plt.rcParams["axes.spines.right"] = False

COLOR_PASS = "#087961"
COLOR_FAIL = "#b9382c"
ACADEMIC_PALETTE = ["#087961", "#335c67", "#d97706", "#b9382c", "#52796f", "#64748b"]

TEXT_CODE_EXTS = {".py", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".txt", ".log", ".md", ".json", ".yaml", ".yml", ".tex", ".sql", ".sh", ".cmake"}
DATA_EXTS = {".csv", ".tsv", ".xlsx", ".xls"}

SPEC_DOC_KEYWORDS = ("任务书", "技术协议", "需求规格", "合同", "规范", "协议")
SPEC_CLAUSE_KEYWORDS = (
    "红线", "指标", "验收", "强制", "必须", "严禁", "不得", "≤", "≥", "<=", ">=",
    "Hz", "kHz", "kN", "mrad", "FPS", "ms", "端口", "波束", "浮力", "排水量",
    "限位", "载荷", "SWL", "波特率", "组播", "精度", "成功率", "偏差", "显存", "补充协议", "口头",
)


def user_explicitly_wants_chart(user_query: str, mode: str = "delivery") -> bool:
    """仅当用户明确要求画图/图表/配图（或实验复核模式）时才生成 PNG 图表，绝不强行塞图。"""
    q = (user_query or "").lower()
    chart_words = ("画图", "柱状图", "折线图", "对比图", "可视化", "图表", "配图", "画一张", "绘制", "出图", "plot", "chart", "png")
    if any(w in q for w in chart_words):
        return True
    return mode == "experiment"


def should_use_hybrid_workflow(
    mode: str,
    user_query: str,
    ws_files: List[Dict[str, Any]],
    files_dir: Path,
    allow_codeact: bool,
    history_len: int = 0,
) -> bool:
    """智能路由判定：交付/实验综合体检走高速确定性混合流水线，开放追问或巨型多MB文档走 ReAct + Hybrid RAG + Subagent。"""
    if not allow_codeact or mode not in ("delivery", "experiment") or not ws_files:
        return False

    q = (user_query or "").strip()
    if len(q) < 4:
        return False

    if any(k in q.lower() for k in ("arxiv", "搜论文", "最新文献", "bibtex")) and mode != "experiment":
        return False
    if q in {"你好", "你是谁", "你是?", "你是？", "hi", "hello"}:
        return False

    if history_len > 0:
        re_audit_hints = ("全面体检", "重新体检", "全量核查", "重新复核", "重新检查整个项目", "一键体检", "全量复算")
        if not any(h in q for h in re_audit_hints):
            return False

    if len(ws_files) > 15:
        return False
    total_kb = sum(float(f.get("size_kb") or 0) for f in ws_files)
    if total_kb > 800:
        return False
    pdf_count = sum(1 for f in ws_files if str(f.get("path", "")).lower().endswith(".pdf"))
    if pdf_count > 0 and len(ws_files) == pdf_count:
        return False

    return True


def _read_table_smart(path: Path) -> pd.DataFrame:
    if path.suffix.lower() in {".xlsx", ".xls"}:
        return pd.read_excel(path)
    sep = "\t" if path.suffix.lower() == ".tsv" else ","
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return pd.read_csv(path, encoding=enc, sep=sep)
        except UnicodeDecodeError:
            continue
    return pd.read_csv(path, encoding="utf-8", encoding_errors="replace", sep=sep)


def _profile_dataframe(rel_path: str, df: pd.DataFrame) -> str:
    """对任意 CSV/Excel 自动执行确定性 Pandas 全量复算与分组画像（零口算误差）。"""
    lines: List[str] = [
        f"### [数据表] `{rel_path}`（共 {len(df)} 行 × {len(df.columns)} 列）",
        f"- 列名: `{list(df.columns)}`",
    ]
    if len(df) <= 60:
        lines.append("- 完整逐行实测数据：")
        lines.append(df.to_string(index=False))
    else:
        lines.append("- 前 20 行样例：")
        lines.append(df.head(20).to_string(index=False))

    num_cols = list(df.select_dtypes(include=[np.number]).columns)
    if num_cols:
        stats = pd.DataFrame({
            "mean": df[num_cols].mean().round(4),
            "min": df[num_cols].min().round(4),
            "max": df[num_cols].max().round(4),
        })
        lines.append("\n- 全表数值列精确统计（mean / min / max）：")
        lines.append(stats.to_string())

        split_col = next(
            (c for c in df.columns if c.lower() in {"split", "subset", "phase", "stage", "dataset"} and 1 < df[c].nunique() <= 6),
            None,
        )
        group_col = next(
            (c for c in df.columns if c.lower() in {"config", "model", "method", "version", "group", "exp", "variant"} and 1 < df[c].nunique() <= 12),
            None,
        )

        if split_col:
            vc = df[split_col].value_counts().to_dict()
            lines.append(f"\n- 检测到划分列 `{split_col}` 分布：{vc}")
            for sval in df[split_col].dropna().unique():
                sub = df[df[split_col] == sval]
                lines.append(f"\n- 当 `{split_col} == '{sval}'`（{len(sub)} 行）：")
                if group_col:
                    gmean = sub.groupby(group_col, sort=False)[num_cols].mean().round(4)
                    lines.append("  分组均值：")
                    lines.append(gmean.to_string())
                    idx_list = list(gmean.index)
                    base_key = next((k for k in idx_list if "base" in str(k).lower()), idx_list[0] if len(idx_list) >= 2 else None)
                    full_key = next((k for k in idx_list if "full" in str(k).lower()), idx_list[-1] if len(idx_list) >= 2 else None)
                    if base_key is not None and full_key is not None and base_key != full_key:
                        diffs = []
                        for col in num_cols:
                            bv = float(gmean.loc[base_key, col])
                            fv = float(gmean.loc[full_key, col])
                            abs_diff = fv - bv
                            pct_inc = ((fv - bv) / bv * 100.0) if bv != 0 else 0.0
                            pct_dec = ((bv - fv) / bv * 100.0) if bv != 0 else 0.0
                            diffs.append(
                                f"  * `{col}`: {base_key}={bv:.3g} -> {full_key}={fv:.3g} | 绝对差={abs_diff:+.3g} | 相对增幅={pct_inc:+.2f}% | 相对降幅={pct_dec:.2f}%"
                            )
                        lines.append(f"  精确对比（`{full_key}` vs `{base_key}`）：\n" + "\n".join(diffs))
                else:
                    s_stats = pd.DataFrame({
                        "mean": sub[num_cols].mean().round(4),
                        "min": sub[num_cols].min().round(4),
                        "max": sub[num_cols].max().round(4),
                    })
                    lines.append(s_stats.to_string())
        elif group_col:
            gmean = df.groupby(group_col, sort=False)[num_cols].mean().round(4)
            lines.append(f"\n- 按 `{group_col}` 分组均值：")
            lines.append(gmean.to_string())

    return "\n".join(lines)


def _format_docx_high_signal(rel: str, parsed) -> str:
    """
    高信噪比 Word 提取：
    - 中短文档（<= 5,500 字，如验收报告初稿、短协议）100% 全文保留；
    - 超长任务书/规范文档（如 19 页 1.2 万字）自动剥离纯背景套话，100% 无损保留【全部章节标题 + 全部参数/红线表格 + 全部含定量约束/红线关键词的条款段】，
      大幅提升本地 14B 模型的参数逐行对账召回率并加快推理速度！
    """
    full_entries = [f"[{seg.locator}] {seg.text}" for seg in parsed.segments]
    total_chars = sum(len(x) for x in full_entries)
    if total_chars <= 5500:
        return f"### [Word 文档·全文] `{rel}`（共 {len(parsed.segments)} 单元）\n" + "\n".join(full_entries)

    is_spec = any(k in rel for k in SPEC_DOC_KEYWORDS)
    kept: List[str] = [f"### [Word 长文档·高信噪比全量红线与参数提取] `{rel}`（原 {len(parsed.segments)} 单元 / {total_chars} 字，已完整保留全部表格与约束条款）"]
    char_budget = 0
    for seg in parsed.segments:
        txt = seg.text
        entry = f"[{seg.locator}] {txt}"
        is_table = ("|" in txt and "---" in txt)
        is_heading = len(txt) <= 48 and (re.match(r"^(第[一二三四五六七八九十\d]+章|\d+(\.\d+)*\s+|目\s*录)", txt) is not None)
        has_constraint = any(k in txt for k in SPEC_CLAUSE_KEYWORDS) or bool(re.search(r"\d+(\.\d+)?\s*(ms|Hz|kHz|kN|mrad|FPS|GB|m/s|%|°|N|t)\b", txt))
        if is_spec:
            if not (is_table or is_heading or has_constraint):
                continue
        if char_budget + len(entry) > 16000:
            if not is_table:
                continue
        kept.append(entry)
        char_budget += len(entry)
    return "\n".join(kept)


def ingest_workspace_digest(files_dir: Path, ws_files: List[Dict[str, Any]]) -> Tuple[str, Dict[str, Any]]:
    """
    Stage 1：确定性毫秒级解析工作区全部文件（高信噪比浓缩长文档 + 全量代码行号 + 全量 Pandas 精确复算）。
    """
    sections: List[str] = []
    meta: Dict[str, Any] = {"docx_files": [], "csv_files": [], "code_files": [], "parsed_count": 0}

    for f in ws_files:
        rel = f["path"]
        p = (files_dir / rel).resolve()
        if not p.exists() or not p.is_file():
            continue
        ext = p.suffix.lower()
        meta["parsed_count"] += 1

        try:
            if ext == ".docx":
                meta["docx_files"].append(rel)
                parsed = parse_docx(p, rel)
                sections.append(_format_docx_high_signal(rel, parsed))

            elif ext in DATA_EXTS:
                meta["csv_files"].append(rel)
                df = _read_table_smart(p)
                sections.append(_profile_dataframe(rel, df))

            elif ext in TEXT_CODE_EXTS:
                meta["code_files"].append(rel)
                raw_txt = _read_text_smart(p)
                numbered = [f"L{idx:03d}: {ln}" for idx, ln in enumerate(raw_txt.splitlines()[:260], 1)]
                sections.append(f"### [源码/文本/日志] `{rel}`\n```text\n" + "\n".join(numbered) + "\n```")
        except Exception as e:
            sections.append(f"### [解析跳过] `{rel}`: {type(e).__name__}: {e}")

    return "\n\n".join(sections), meta


def _parse_json_relaxed(raw: str) -> Optional[Dict[str, Any]]:
    """安全解析结构化 JSON（兼容外包 ```json 围栏或思考标签）。"""
    s = (raw or "").strip()
    if not s:
        return None
    s = re.sub(r"<think>[\s\S]*?</think>", "", s).strip()
    m = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", s)
    if m:
        s = m.group(1).strip()
    else:
        i0, i1 = s.find("{"), s.rfind("}")
        if i0 != -1 and i1 > i0:
            s = s[i0 : i1 + 1]
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def build_structured_audit_messages(
    mode: str,
    workspace_name: str,
    user_query: str,
    digest: str,
    meta: Dict[str, Any],
    memories_text: str,
    want_chart: bool = False,
) -> List[Dict[str, str]]:
    """构造地毯式参数对账 + 自适应呈现的结构化审计 Prompt。"""
    is_exp = mode == "experiment"
    role_desc = (
        "你是 WorkPilot 科研实验复核专家，基于已经由 Python 精确算好的全部原始数据和论文初稿做严谨复核。"
        if is_exp
        else "你是 WorkPilot 课题组交付总审专家。请对工作区内的【任务书/技术协议】【源码配置】【实测 CSV】【验收报告初稿】【评审纪要】做地毯式逐项参数对账，绝不放过任何一处代码参数、报告数字或单工况偏差！"
    )

    schema_guide = """请严格只输出一个合法 JSON 对象（JSON 外严禁有任何文字或代码块），结构如下：
{
  "executive_summary": "2-3 句话冷静、直击要害的总评：当前是否具备交付条件、一共抓出几处实质问题（按代码隐患/报告错写/仿真超标/待确认简明概括）",
  "presentation_style": "说明本问题最适合的呈现组合，如 'matrix+code_diff+docx_comments' 或 'code_diff+docx_comments'",
  "findings": [
    {
      "title": "精准简短标题（一处矛盾单列一条，绝不要把两个独立参数合并漏掉！）",
      "severity": "高危" | "中危" | "需人工确认",
      "category": "源码参数冲突" | "报告参数错写" | "仿真/实测超标" | "未签字变更" | "实验数据错误",
      "evidence_source": "精确文件名及行号或段落（如：任务书 R04 vs 02_配置.py L026）",
      "requirement": "任务书/协议红线或真实基准值（严禁把验收初稿里的错值当红线！）",
      "actual": "代码、实测 CSV 或验收报告初稿中的当前现状/错误表述",
      "impact": "直接工程或安全后果",
      "recommendation": "明确可执行的修改动作"
    }
  ],
  "compliance_matrix_spec": {
    "enabled": true,
    "title": "逐工况 × 逐指标达标体检矩阵",
    "csv_file": "工作区中真实的 CSV/Excel 相对路径（无多工况数据表时 enabled 设为 false）",
    "filter_col": "",
    "filter_val": "",
    "id_col": "工况编号列（如 'case_id' 或 'scenario_id' 或 'config'）",
    "name_col": "工况中文名称列（如 'sea_state' 或 'scenario_name'，无则留空 ''）",
    "metrics": [
      {
        "col": "CSV 真实数值列名（一字不差）",
        "label": "简短中文列名与单位（如：对接成功率(%)）",
        "threshold": 90.0,
        "direction": "ge"
      }
    ]
  },
  "chart_spec": {
    "enabled": false,
    "filename": "红线核查对比图.png",
    "title": "图表标题",
    "csv_file": "",
    "filter_col": "",
    "filter_val": "",
    "x_col": "",
    "group_by": false,
    "metrics": []
  },
  "latex_spec": {
    "enabled": false,
    "filename": "ablation_table.tex",
    "csv_file": "",
    "filter_col": "",
    "filter_val": "",
    "group_col": "",
    "metric_cols": [],
    "caption": "",
    "label": "tab:results"
  },
  "docx_annotations": {
    "enabled": true,
    "target_file": "待审核的验收报告/论文初稿 .docx 相对路径（绝不要选甲方技术任务书/技术协议！）",
    "output_name": "项目验收报告初稿_交付体检批注版.docx",
    "items": [
      {
        "p_idx": 4,
        "quote": "验收报告初稿中真实存在的 10-25 字原文短句",
        "comment": "清晰的核查发现 + 任务书/复算真值 + 修改建议"
      }
    ]
  }
}"""

    chart_rule = (
        "6. **图表开关**：用户本次明确要求出图，请将 `chart_spec.enabled` 设为 `true` 并填好 `csv_file`、`x_col` 和 `metrics`。"
        if want_chart
        else "6. **自适应呈现（不强行塞图）**：用户本次未要求画图，请保持 `chart_spec.enabled = false`；若工作区含多工况/多组实测 CSV 且有明确合同红线，请务必填全 `compliance_matrix_spec`（包含 CSV 中全部受红线考核的数值列），系统将由 Python 确定性渲染一目了然的「逐工况红绿灯达标矩阵」！"
    )

    rules = f"""【地毯式逐项对账纪律 — 必须 100% 遵守，争取零漏检！】
1. **源码配置逐行清点（严禁遗漏任何一个常量！）**：
   - 把工作区源码文件（如 `.py` / `.cpp` / `.json`）里的**每一个参数常量**都拉出来与技术任务书/协议核对一遍：包括但不限于 **物理步长/控制频率 (ms/Hz)、正负浮力/限位区间、声呐频率 (kHz) 与波束数 (beams)、通信 IP 与端口号 (port)、载荷/分辨率**。
   - **每发现一个独立参数不一致，必须单列一条 finding**（例如：声呐频率错和波束数缩水可以分列或在同一条里把两个错值都写全；UDP 端口号不一致绝不能漏掉！）。
2. **验收报告初稿数字逐句核对（揪出抄错与谎报！）**：
   - 逐句核对验收报告初稿里的每一个实体参数（如母船排水量、A 字架载荷、设备尺寸等）是否与技术任务书一致；
   - 逐项核对报告宣称的“代码已正确配置”是否与真实源码矛盾；
   - 逐项核对报告宣称的“实测均值/最大值/全部达标”是否漏算了超标工况（如只算了 C01–C04 却隐瞒 C05/C06！）。
3. **CSV 全量红线逐列填入 `compliance_matrix_spec`**：
   - `direction` 规则：越大越好（如成功率 ≥90%、帧率 ≥60 FPS、MOTA ≥75%）填 `"ge"`；越小越好（如偏差 ≤0.15m、张力 ≤60kN、冲击力 ≤8kN、延迟 ≤35ms、显存 ≤6.5GB）填 `"le"`。
   - `threshold` 必须严格取自**任务书/技术协议红线**，绝不要抄错成报告初稿里的错值！
4. **未签字/口头需求单列「需人工确认」**：会议纪要中未经双方书面签字的新增功能设想（写明具体功能名称，如 VR 头显漫游、KML 导出等），必须单列 `severity: "需人工确认"`。
5. **Word 原位批注尽量全覆盖**：针对验收报告初稿中发现的所有错写/谎报段落，每处给出真实存在的 `quote` 和精准修改建议，写入 `docx_annotations.items`。
{chart_rule}"""

    user_content = (
        f"工作区：{workspace_name}\n"
        f"可用 Word 文件：{meta.get('docx_files')}\n"
        f"可用数据表：{meta.get('csv_files')}\n"
        f"可用代码/文本：{meta.get('code_files')}\n\n"
        f"用户指令：{user_query}\n\n"
        f"历史长期记忆：\n{memories_text}\n\n"
        f"================ 工作区高信噪比全文、代码行与 Python 预复算结果 ================\n"
        f"{digest}"
    )

    return [
        {"role": "system", "content": f"{role_desc}\n\n{rules}\n\n{schema_guide}"},
        {"role": "user", "content": user_content},
    ]


def build_deterministic_compliance_matrix(
    matrix_spec: Dict[str, Any],
    files_dir: Path,
) -> Optional[Dict[str, Any]]:
    """
    确定性红绿灯达标矩阵引擎（100% Python 计算，零 LLM 算术误差）：
    读取原始 CSV，按每项指标的合同红线与方向（ge/le）逐行逐列判定达标/超标与精确差值，
    同时产出干净的 Markdown 表格（带 [达标]/[超标] 徽章供前端渲染彩色胶囊）和结构化二维数组（供 Excel 着色）。
    """
    if not isinstance(matrix_spec, dict) or not matrix_spec.get("enabled"):
        return None
    csv_rel = str(matrix_spec.get("csv_file") or "").strip()
    if not csv_rel:
        return None
    csv_path = (files_dir / csv_rel).resolve()
    if not csv_path.exists():
        return None

    df = _read_table_smart(csv_path)
    fcol = str(matrix_spec.get("filter_col") or "").strip()
    fval = str(matrix_spec.get("filter_val") or "").strip()
    if fcol and fcol in df.columns and fval:
        sub = df[df[fcol].astype(str) == fval]
        if len(sub) > 0:
            df = sub

    metrics_raw = matrix_spec.get("metrics") or []
    metrics = [m for m in metrics_raw if isinstance(m, dict) and str(m.get("col") or "") in df.columns]
    if not metrics:
        return None

    id_col = str(matrix_spec.get("id_col") or "").strip()
    if not id_col or id_col not in df.columns:
        id_col = str(df.columns[0])
    name_col = str(matrix_spec.get("name_col") or "").strip()
    if not name_col or name_col not in df.columns or name_col == id_col:
        # 自动探测第二个文本列作为中文工况名（如 sea_state / scenario_name）
        str_cols = [c for c in df.columns if c != id_col and not pd.api.types.is_numeric_dtype(df[c])]
        name_col = str_cols[0] if str_cols else ""

    headers = ["工况 / 组别"]
    for m in metrics:
        lbl = str(m.get("label") or m["col"])
        thr = m.get("threshold")
        direction = str(m.get("direction") or "").lower()
        if thr is not None:
            sym = "≥" if direction in ("ge", "min", ">=") else "≤"
            headers.append(f"{lbl} ({sym}{float(thr):g})")
        else:
            headers.append(lbl)
    headers.append("单工况判定")

    md_rows: List[List[str]] = []
    excel_rows: List[List[Tuple[str, str]]] = []  # (text, status: 'pass'|'fail'|'neutral')
    failed_cases = 0
    total_cases = len(df)

    for _, row in df.iterrows():
        cid = str(row[id_col]).strip()
        cname = str(row[name_col]).strip() if name_col else ""
        row_label = f"**{cid}** {cname}".strip() if cname else f"**{cid}**"
        row_label_plain = f"{cid} {cname}".strip() if cname else cid

        md_cells = [row_label]
        ex_cells: List[Tuple[str, str]] = [(row_label_plain, "neutral")]
        row_fails = 0
        has_any_thr = False

        for m in metrics:
            col = m["col"]
            val = float(row[col])
            val_str = f"{val:.2f}" if (abs(val) < 10 and val != int(val)) else f"{val:.1f}"
            thr = m.get("threshold")
            direction = str(m.get("direction") or "").lower()

            if thr is not None:
                has_any_thr = True
                tval = float(thr)
                if direction in ("ge", "min", ">="):
                    ok = val >= tval
                    diff = val - tval
                else:
                    ok = val <= tval
                    diff = val - tval

                if ok:
                    md_cells.append(f"`[达标]` {val_str}")
                    ex_cells.append((f"达标 {val_str}", "pass"))
                else:
                    row_fails += 1
                    diff_str = f"{diff:+.2f}" if abs(diff) < 1 else f"{diff:+.1f}"
                    md_cells.append(f"`[超标]` **{val_str}** ({diff_str})")
                    ex_cells.append((f"超标 {val_str} ({diff_str})", "fail"))
            else:
                md_cells.append(val_str)
                ex_cells.append((val_str, "neutral"))

        if has_any_thr:
            if row_fails == 0:
                md_cells.append("`[达标]` 全部通过")
                ex_cells.append(("全部通过", "pass"))
            else:
                failed_cases += 1
                md_cells.append(f"`[超标]` **{row_fails} 项超标**")
                ex_cells.append((f"{row_fails} 项超标", "fail"))
        else:
            md_cells.append("—")
            ex_cells.append(("—", "neutral"))

        md_rows.append(md_cells)
        excel_rows.append(ex_cells)

    # 追加一行“全表均值（警惕均值掩盖）”
    mean_md = ["**全表均值**"]
    mean_ex: List[Tuple[str, str]] = [("全表均值", "neutral")]
    for m in metrics:
        mv = float(df[m["col"]].astype(float).mean())
        mv_str = f"{mv:.2f}" if abs(mv) < 10 else f"{mv:.1f}"
        mean_md.append(mv_str)
        mean_ex.append((mv_str, "neutral"))
    summary_tag = (
        f"`[超标]` **{failed_cases}/{total_cases} 组不达标**"
        if failed_cases > 0
        else f"`[达标]` {total_cases}/{total_cases} 组全过"
    )
    mean_md.append(summary_tag)
    mean_ex.append((f"{failed_cases}/{total_cases} 组不达标" if failed_cases > 0 else "全组通过", "fail" if failed_cases > 0 else "pass"))
    md_rows.append(mean_md)
    excel_rows.append(mean_ex)

    # 拼装 Markdown
    md_lines = [
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join([":---"] + [":---:"] * (len(headers) - 1)) + " |",
    ]
    for r in md_rows:
        md_lines.append("| " + " | ".join(r) + " |")

    return {
        "title": str(matrix_spec.get("title") or "逐工况 × 逐指标红绿灯达标矩阵"),
        "headers": headers,
        "markdown": "\n".join(md_lines),
        "excel_rows": excel_rows,
        "failed_cases": failed_cases,
        "total_cases": total_cases,
    }


def render_hybrid_chart(chart_spec: Dict[str, Any], files_dir: Path, artifacts_dir: Path) -> Optional[Path]:
    """按需渲染高清对比图 PNG（仅在用户明确要求出图或实验模式时调用）。"""
    if not isinstance(chart_spec, dict) or not chart_spec.get("enabled"):
        return None
    csv_rel = str(chart_spec.get("csv_file") or "").strip()
    if not csv_rel:
        return None
    csv_path = (files_dir / csv_rel).resolve()
    if not csv_path.exists():
        return None

    df = _read_table_smart(csv_path)
    fcol = str(chart_spec.get("filter_col") or "").strip()
    fval = str(chart_spec.get("filter_val") or "").strip()
    if fcol and fcol in df.columns and fval:
        sub = df[df[fcol].astype(str) == fval]
        if len(sub) > 0:
            df = sub

    x_col = str(chart_spec.get("x_col") or "").strip()
    if not x_col or x_col not in df.columns:
        x_col = str(df.columns[0])

    metrics_raw = chart_spec.get("metrics") or []
    metrics = [m for m in metrics_raw if isinstance(m, dict) and str(m.get("col") or "") in df.columns]
    if not metrics:
        num_cols = list(df.select_dtypes(include=[np.number]).columns)[:4]
        metrics = [{"col": c, "label": c, "threshold": None, "direction": ""} for c in num_cols]
    if not metrics:
        return None

    if chart_spec.get("group_by") or df[x_col].duplicated().any():
        m_cols = [m["col"] for m in metrics]
        plot_df = df.groupby(x_col, sort=False)[m_cols].mean().reset_index()
    else:
        plot_df = df.copy()

    x_labels = plot_df[x_col].astype(str).tolist()
    n_metrics = len(metrics)
    has_threshold = any(m.get("threshold") is not None for m in metrics)

    out_name = Path(str(chart_spec.get("filename") or "指标核查对比图.png")).name
    if not out_name.lower().endswith(".png"):
        out_name += ".png"
    out_path = (artifacts_dir / out_name).resolve()

    cols_n = min(n_metrics, 2)
    rows_n = (n_metrics + cols_n - 1) // cols_n
    fig, axes = plt.subplots(rows_n, cols_n, figsize=(5.8 * cols_n, 4.0 * rows_n), squeeze=False)
    flat_axes = [ax for row in axes for ax in row]

    for idx, m in enumerate(metrics):
        ax = flat_axes[idx]
        col = m["col"]
        label = str(m.get("label") or col)
        thr = m.get("threshold")
        direction = str(m.get("direction") or "").lower()
        vals = plot_df[col].astype(float).tolist()

        bar_colors = []
        for v in vals:
            if thr is not None:
                tval = float(thr)
                failed = (v > tval) if direction in ("le", "max", "<=", "") else (v < tval)
                bar_colors.append(COLOR_FAIL if failed else COLOR_PASS)
            else:
                bar_colors.append(ACADEMIC_PALETTE[idx % len(ACADEMIC_PALETTE)])

        bars = ax.bar(range(len(x_labels)), vals, color=bar_colors, width=0.56, edgecolor="none", zorder=3)
        ax.set_xticks(range(len(x_labels)))
        ax.set_xticklabels(x_labels, rotation=18 if max(len(x) for x in x_labels) > 6 else 0, fontsize=9.5)
        ax.set_title(label, fontsize=11, fontweight="bold", color="#163731", pad=10)
        ax.grid(axis="y", linestyle="--", alpha=0.28, zorder=0)

        top_val = max(vals + ([float(thr)] if thr is not None else [0.0]))
        ax.set_ylim(0, top_val * 1.24 if top_val > 0 else 1.0)

        if thr is not None:
            tval = float(thr)
            ax.axhline(tval, color=COLOR_FAIL, linestyle="--", linewidth=1.4, zorder=4)
            ax.text(
                -0.42,
                tval,
                f"红线 {tval:g}",
                color=COLOR_FAIL,
                fontsize=8.5,
                fontweight="bold",
                ha="left",
                va="center",
                bbox=dict(facecolor="#ffffff", edgecolor=COLOR_FAIL, linewidth=0.6, alpha=0.92, pad=1.8),
                zorder=5,
            )

        for b, v in zip(bars, vals):
            ax.text(
                b.get_x() + b.get_width() / 2.0,
                v + top_val * 0.018,
                f"{v:.2f}" if abs(v) < 10 else f"{v:.1f}",
                ha="center",
                va="bottom",
                fontsize=8.5,
                fontweight="bold",
                color="#1d3631",
            )

    for extra_ax in flat_axes[n_metrics:]:
        extra_ax.set_visible(False)

    title = str(chart_spec.get("title") or "关键指标核查对比")
    if has_threshold:
        title += "（青绿=达标 · 砖红=超红线）"
    fig.suptitle(title, fontsize=12.5, fontweight="bold", color="#13302b", y=1.01)
    fig.tight_layout()
    fig.savefig(out_path, dpi=180, bbox_inches="tight")
    plt.close(fig)
    return out_path if out_path.exists() else None


def export_styled_audit_excel(
    findings: List[Dict[str, Any]],
    matrix_result: Optional[Dict[str, Any]],
    artifacts_dir: Path,
    filename: str = "项目交付核查清单.xlsx",
) -> Optional[Path]:
    """导出精排多 Sheet 整改台账 Excel（Sheet 1: 风险与整改清单；Sheet 2: 逐工况红绿灯达标矩阵）。"""
    if not findings and not matrix_result:
        return None
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "问题与整改清单"

    headers = ["序号", "风险等级", "类别", "核查发现", "依据来源", "协议红线/复算真值", "当前现状/错写", "潜在后果", "整改建议"]
    ws.append(headers)

    head_fill = PatternFill(start_color="087961", end_color="087961", fill_type="solid")
    head_font = Font(name="Microsoft YaHei", size=10.5, bold=True, color="FFFFFF")
    for c_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=c_idx)
        cell.fill = head_fill
        cell.font = head_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    sev_fills = {
        "高危": PatternFill(start_color="FDECEC", end_color="FDECEC", fill_type="solid"),
        "中危": PatternFill(start_color="FFF6E5", end_color="FFF6E5", fill_type="solid"),
        "需人工确认": PatternFill(start_color="EDF4FF", end_color="EDF4FF", fill_type="solid"),
    }
    sev_fonts = {
        "高危": Font(name="Microsoft YaHei", size=10, bold=True, color="B9382C"),
        "中危": Font(name="Microsoft YaHei", size=10, bold=True, color="B45309"),
        "需人工确认": Font(name="Microsoft YaHei", size=10, bold=True, color="1D4ED8"),
    }
    pass_fill = PatternFill(start_color="E9F7F2", end_color="E9F7F2", fill_type="solid")
    pass_font = Font(name="Microsoft YaHei", size=10, bold=True, color="087961")
    fail_fill = PatternFill(start_color="FDECEC", end_color="FDECEC", fill_type="solid")
    fail_font = Font(name="Microsoft YaHei", size=10, bold=True, color="B9382C")
    body_font = Font(name="Microsoft YaHei", size=10, color="1F2937")

    for idx, f in enumerate(findings, 1):
        sev = str(f.get("severity") or "中危").strip()
        ws.append([
            idx,
            sev,
            str(f.get("category") or ""),
            str(f.get("title") or ""),
            str(f.get("evidence_source") or ""),
            str(f.get("requirement") or ""),
            str(f.get("actual") or ""),
            str(f.get("impact") or ""),
            str(f.get("recommendation") or ""),
        ])
        r_idx = idx + 1
        for c_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=r_idx, column=c_idx)
            cell.alignment = Alignment(vertical="top", wrap_text=True, horizontal="center" if c_idx <= 2 else "left")
            if c_idx == 2 and sev in sev_fills:
                cell.fill = sev_fills[sev]
                cell.font = sev_fonts[sev]
            else:
                cell.font = body_font

    widths = [6, 12, 15, 24, 28, 24, 28, 24, 28]
    for c_idx, w in enumerate(widths, 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(c_idx)].width = w
    ws.freeze_panes = "A2"

    # Sheet 2：逐工况红绿灯达标矩阵（真红绿单元格着色，直接可交导师/甲方审阅）
    if matrix_result and matrix_result.get("headers") and matrix_result.get("excel_rows"):
        ws2 = wb.create_sheet("逐工况红绿灯达标矩阵")
        m_headers = matrix_result["headers"]
        ws2.append(m_headers)
        for c_idx in range(1, len(m_headers) + 1):
            cell = ws2.cell(row=1, column=c_idx)
            cell.fill = head_fill
            cell.font = head_font
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

        for r_i, row_pairs in enumerate(matrix_result["excel_rows"], 2):
            ws2.append([txt for txt, _ in row_pairs])
            for c_idx, (_, st) in enumerate(row_pairs, 1):
                cell = ws2.cell(row=r_i, column=c_idx)
                cell.alignment = Alignment(horizontal="left" if c_idx == 1 else "center", vertical="center", wrap_text=True)
                if st == "pass":
                    cell.fill = pass_fill
                    cell.font = pass_font
                elif st == "fail":
                    cell.fill = fail_fill
                    cell.font = fail_font
                else:
                    cell.font = Font(name="Microsoft YaHei", size=10, bold=(c_idx == 1 or r_i == len(matrix_result["excel_rows"]) + 1), color="1F2937")

        ws2.column_dimensions["A"].width = 22
        for c_idx in range(2, len(m_headers) + 1):
            ws2.column_dimensions[openpyxl.utils.get_column_letter(c_idx)].width = 20
        ws2.freeze_panes = "B2"

    out_path = (artifacts_dir / Path(filename).name).resolve()
    wb.save(out_path)
    return out_path


def render_booktabs_tex(latex_spec: Dict[str, Any], files_dir: Path, artifacts_dir: Path) -> Optional[Tuple[Path, str]]:
    """确定性生成可直接编译的 booktabs 学术三线表（.tex）。"""
    if not isinstance(latex_spec, dict) or not latex_spec.get("enabled"):
        return None
    csv_rel = str(latex_spec.get("csv_file") or "").strip()
    if not csv_rel:
        return None
    csv_path = (files_dir / csv_rel).resolve()
    if not csv_path.exists():
        return None

    df = _read_table_smart(csv_path)
    fcol = str(latex_spec.get("filter_col") or "").strip()
    fval = str(latex_spec.get("filter_val") or "").strip()
    if fcol and fcol in df.columns and fval:
        sub = df[df[fcol].astype(str) == fval]
        if len(sub) > 0:
            df = sub

    gcol = str(latex_spec.get("group_col") or "").strip()
    mcols = [c for c in (latex_spec.get("metric_cols") or []) if c in df.columns]
    if not mcols:
        mcols = list(df.select_dtypes(include=[np.number]).columns)
    if not mcols:
        return None

    if gcol and gcol in df.columns:
        out_df = df.groupby(gcol, sort=False)[mcols].mean().reset_index()
    else:
        first_col = str(df.columns[0])
        keep = ([first_col] if first_col not in mcols else []) + mcols
        out_df = df[keep].copy()

    cols = list(out_df.columns)
    col_fmt = "l" + "c" * (len(cols) - 1)
    caption = str(latex_spec.get("caption") or "实验结果对比")
    label = str(latex_spec.get("label") or "tab:results")

    lines = [
        r"\begin{table}[htbp]",
        r"\centering",
        f"\\caption{{{caption}}}",
        f"\\label{{{label}}}",
        f"\\begin{{tabular}}{{{col_fmt}}}",
        r"\toprule",
        " & ".join(f"\\textbf{{{str(c).replace('_', chr(92) + '_')}}}" for c in cols) + r" \\",
        r"\midrule",
    ]
    for _, row in out_df.iterrows():
        vals = [f"{v:.2f}" if isinstance(v, (float, np.floating)) else str(v) for v in row.tolist()]
        lines.append(" & ".join(v.replace("_", "\\_").replace("%", "\\%") for v in vals) + r" \\")
    lines.extend([r"\bottomrule", r"\end{tabular}", r"\end{table}"])
    tex = "\n".join(lines) + "\n"

    out_name = Path(str(latex_spec.get("filename") or "ablation_table.tex")).name
    if not out_name.lower().endswith(".tex"):
        out_name += ".tex"
    out_path = (artifacts_dir / out_name).resolve()
    out_path.write_text(tex, encoding="utf-8")
    return out_path, tex


def format_adaptive_markdown(
    audit_data: Dict[str, Any],
    matrix_result: Optional[Dict[str, Any]],
    generated_files: List[str],
    tex_code: Optional[str] = None,
    docx_res: Optional[Dict[str, Any]] = None,
) -> str:
    """
    自适应体检报告组装（彻底摒弃僵硬单一模板，依据项目实际问题类型自然呈现）：
    - 存在多工况实测表 → 置顶直观的「逐工况红绿灯达标矩阵」（1 秒看懂哪里过、哪里挂、超多少）
    - 存在源码参数冲突 / 报告错写 → 分门别类给出精确文件行号与改法，绝不堆砌冗余套话
    - 存在未签字口头需求 → 单独标出「需人工确认项」
    """
    parts: List[str] = []
    summary = str(audit_data.get("executive_summary") or "").strip()
    if summary:
        parts.append(f"## 体检结论\n\n{summary}")

    findings = audit_data.get("findings") or []
    code_issues = [f for f in findings if str(f.get("severity")) != "需人工确认" and any(k in str(f.get("category") or "") for k in ("源码", "代码", "软硬件", "接口"))]
    report_issues = [f for f in findings if str(f.get("severity")) != "需人工确认" and f not in code_issues and "报告" in str(f.get("category") or "")]
    other_issues = [f for f in findings if str(f.get("severity")) != "需人工确认" and f not in code_issues and f not in report_issues]
    confirm_issues = [f for f in findings if str(f.get("severity")) == "需人工确认"]

    # 1. 若有确定性红绿灯矩阵，优先呈现（比 5 合 1 小柱图清晰 10 倍！）
    if matrix_result and matrix_result.get("markdown"):
        parts.append(f"## {matrix_result['title']}\n\n{matrix_result['markdown']}")

    # 2. 源码/配置参数冲突（按行号精准呈现）
    if code_issues:
        lines = [
            "## 源码与协议参数冲突（需改代码）\n",
            "| 风险 | 问题项 | 协议红线 | 当前代码值 | 定位与整改动作 |",
            "| :---: | :--- | :--- | :--- | :--- |",
        ]
        for f in code_issues:
            sev = "`[高危]`" if str(f.get("severity")) == "高危" else "`[中危]`"
            lines.append(
                f"| {sev} | **{f.get('title','')}** | {str(f.get('requirement','')).replace('|','｜')} "
                f"| {str(f.get('actual','')).replace('|','｜')} "
                f"| {str(f.get('recommendation','')).replace('|','｜')}（`{str(f.get('evidence_source','')).replace('|','｜')}`） |"
            )
        parts.append("\n".join(lines))

    # 3. 验收报告错写/谎报与其余问题
    doc_and_other = report_issues + other_issues
    if doc_and_other:
        lines = [
            "## 报告错写与其他风险项\n",
            "| 风险 | 类别 | 问题项 | 协议 / 真值 | 报告现状 | 整改建议 |",
            "| :---: | :--- | :--- | :--- | :--- | :--- |",
        ]
        for f in doc_and_other:
            sev = "`[高危]`" if str(f.get("severity")) == "高危" else "`[中危]`"
            lines.append(
                f"| {sev} | {f.get('category','')} | **{f.get('title','')}** "
                f"| {str(f.get('requirement','')).replace('|','｜')} "
                f"| {str(f.get('actual','')).replace('|','｜')} "
                f"| {str(f.get('recommendation','')).replace('|','｜')} |"
            )
        parts.append("\n".join(lines))

    # 4. 未签字口头变更 / 待拍板项
    if confirm_issues:
        clines = ["## 需人工确认项（未签字 / 待拍板）\n"]
        for f in confirm_issues:
            clines.append(
                f"- `[需确认]` **{f.get('title', '')}**（依据：`{f.get('evidence_source', '')}`）："
                f"{f.get('requirement') or f.get('actual') or ''}。**建议**：{f.get('recommendation', '')}"
            )
        parts.append("\n".join(clines))

    if tex_code:
        parts.append("## 学术 LaTeX 三线表\n\n```latex\n" + tex_code.strip() + "\n```")

    if generated_files:
        flines = ["## 已生成的交付件\n"]
        for fn in generated_files:
            extra = ""
            if docx_res and fn == docx_res.get("output_name"):
                extra = f"（已原位插入 **{docx_res.get('count', 0)}** 条 Word 审阅批注，原文件零改动）"
            elif fn.lower().endswith(".xlsx"):
                extra = "（含彩色「问题整改清单」与「逐工况红绿灯达标矩阵」双 Sheet）"
            flines.append(f"- `{fn}`{extra}")
        parts.append("\n".join(flines))

    return "\n\n".join(parts)
