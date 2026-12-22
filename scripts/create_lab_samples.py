"""
生成 3 套高度贴合科研与课题组真实日常的本地测试素材目录（存放于 sample_materials/，不内置 UI 假示例按钮）：
1. 01_多源跟踪横向交付项目   —— 课题组横向交付核查（含协议、纪要、v1/v2 Word 报告、联调 CSV、运行日志、操作手册）
2. 02_RGBT消融实验与论文初稿 —— 科研消融实验复算（含论文初稿 Word、多序列 test/debug 消融 CSV、评测日志）
3. 03_多目标跟踪文献精读包   —— 本地多页 PDF 科研笔记，配合 arXiv MCP 实时联查测试
"""
import csv
from pathlib import Path
import docx
import fitz

ROOT = Path(__file__).resolve().parent.parent / "sample_materials"


def _add_table(doc: docx.Document, headers, rows):
    tbl = doc.add_table(rows=1 + len(rows), cols=len(headers))
    tbl.style = "Table Grid"
    for c_i, h in enumerate(headers):
        tbl.rows[0].cells[c_i].text = str(h)
    for r_i, row in enumerate(rows, start=1):
        for c_i, val in enumerate(row):
            tbl.rows[r_i].cells[c_i].text = str(val)


def create_delivery_sample() -> Path:
    base = ROOT / "01_多源跟踪横向交付项目"
    (base / "01_协议与变更").mkdir(parents=True, exist_ok=True)
    (base / "02_报告与手册").mkdir(parents=True, exist_ok=True)
    (base / "03_原始测试数据").mkdir(parents=True, exist_ok=True)

    # 1. 技术协议.docx
    d1 = docx.Document()
    d1.add_heading("多源传感态势教学实训系统技术协议（2026 验收基准）", level=1)
    d1.add_heading("一、核心性能验收指标", level=2)
    d1.add_paragraph("本系统须在正式验收环境下满足以下全部量化性能指标（以正式验收批次实测均值为准，不得混用调试批次数据）：")
    _add_table(
        d1,
        ["指标名称", "协议验收标准", "测试要求"],
        [
            ["目标跟踪平均帧率", "≥ 25.0 FPS", "正式验收批次均值"],
            ["端到端态势回显时延", "≤ 100.0 ms", "正式验收批次均值"],
            ["连续稳定性运行时长", "≥ 8.0 小时无异常崩溃或抖动告警", "以系统运行日志首尾时间戳为准"],
        ],
    )
    d1.add_heading("二、交付文档清单", level=2)
    d1.add_paragraph("1. 系统交付须同时提交《技术报告》（最终签发版）、《部署手册》与《操作手册》，缺一不可。")
    d1.add_paragraph("2. 所有新增功能需求须经甲乙双方项目负责人书面签字确认后方可纳入正式验收范围。")
    d1.save(str(base / "01_协议与变更" / "技术协议.docx"))

    # 2. 项目沟通纪要.txt
    (base / "01_协议与变更" / "项目沟通纪要.txt").write_text(
        "会议时间：2026-10-18\n"
        "参会人：甲方王工、课题组技术负责人、测试工程师\n"
        "纪要内容：\n"
        "1. 正式验收统一采用 03_原始测试数据/联调测试记录.csv 中标注为「正式验收批次」的数据核算，调试批次仅作算法调参参考。\n"
        "2. 甲方王工口头建议增加「多视角离线回放导出」功能，目前仅为草案讨论，双方尚未签署正式需求变更单，待甲方领导确认是否纳入本期验收。\n",
        encoding="utf-8",
    )

    # 3. 技术报告_v1.docx
    d_v1 = docx.Document()
    d_v1.add_heading("多源传感态势教学实训系统技术报告（v1.0 初稿）", level=1)
    d_v1.add_paragraph("初版联调完成基本界面搭建与红外/雷达接入，帧率与时延仍在优化中，尚未进行连续稳定性测试。")
    d_v1.save(str(base / "02_报告与手册" / "技术报告_v1.docx"))

    # 4. 技术报告_v2.docx（含刻意埋入的批次混用、日志时长夸大、遗漏部署手册等隐患，用于检验 Word 原位批注！）
    d_v2 = docx.Document()
    d_v2.add_heading("多源传感态势教学实训系统技术报告（v2.0 拟交付版）", level=1)
    d_v2.add_heading("1. 系统概述", level=2)
    d_v2.add_paragraph("本报告为 v2.0 拟验收交付版本，系统已完成红外视频采集、雷达信号接入、目标交互跟踪与 C++/Qt 态势展示全模块联调。")
    d_v2.add_heading("2. 性能测试结论", level=2)
    d_v2.add_paragraph("根据联调测试记录统计，系统平均跟踪帧率达到 28.4 FPS，端到端态势回显时延为 84.5 ms，全面满足技术协议要求。")
    _add_table(
        d_v2,
        ["测试项", "协议要求", "本报告实测值", "达标情况"],
        [
            ["平均跟踪帧率", "≥ 25.0 FPS", "28.4 FPS", "达标"],
            ["端到端时延", "≤ 100.0 ms", "84.5 ms", "达标"],
            ["连续稳定运行", "≥ 8.0 小时", "8.0 小时无异常", "达标"],
        ],
    )
    d_v2.add_heading("3. 稳定性与交付物说明", level=2)
    d_v2.add_paragraph("系统经连续 8 小时烤机运行日志验证，全程无告警、无帧抖动，运行状态稳定可靠。")
    d_v2.add_paragraph("本项目全部交付文档已整理完毕并随包提交，可满足直接部署与教学实训使用需求。")
    d_v2.save(str(base / "02_报告与手册" / "技术报告_v2.docx"))

    # 5. 操作手册.md（简短草稿；故意缺少部署手册！）
    (base / "02_报告与手册" / "操作手册.md").write_text(
        "# 操作手册（草稿）\n\n"
        "1. 双击启动主程序。\n"
        "2. 点击左侧开始采集按钮即可查看红外与雷达画面。\n"
        "（注：故障排查、参数配置与多目标切换章节待补充）\n",
        encoding="utf-8",
    )

    # 6. 联调测试记录.csv（3 条调试批次均值 28.4 / 84.5；4 条正式验收批次均值 23.6 / 112.4）
    rows = [
        ["run_id", "批次", "场景", "avg_fps", "latency_ms", "备注"],
        ["T01", "调试批次", "室内空载单目标", 28.2, 85.0, "关闭滤波与轨迹录制"],
        ["T02", "调试批次", "室内低速双目标", 28.4, 84.5, "低分辨率调试配置"],
        ["T03", "调试批次", "室内快速切换", 28.6, 84.0, "无雷达并发负载"],
        ["F01", "正式验收批次", "室外多目标遮挡", 23.2, 114.0, "红外+雷达全量并发"],
        ["F02", "正式验收批次", "夜间热红外强干扰", 23.5, 113.2, "全模块开启"],
        ["F03", "正式验收批次", "多目标交叉穿行", 23.8, 111.5, "全模块开启"],
        ["F04", "正式验收批次", "高负载连续跟踪", 23.9, 110.9, "全模块开启"],
    ]
    with (base / "03_原始测试数据" / "联调测试记录.csv").open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)

    # 7. 系统运行.log（仅 12 分钟，且有 WARN Frame jitter）
    (base / "03_原始测试数据" / "系统运行.log").write_text(
        "2026-10-20 09:00:00 INFO System boot complete, IR+Radar pipeline initialized.\n"
        "2026-10-20 09:03:15 INFO Tracking 6 targets, fps=23.6, latency=112ms.\n"
        "2026-10-20 09:07:42 WARN Frame jitter detected (128ms) during target crossover.\n"
        "2026-10-20 09:10:05 INFO Memory usage steady at 1.42 GB.\n"
        "2026-10-20 09:12:00 INFO Graceful shutdown requested by operator.\n",
        encoding="utf-8",
    )
    return base


def create_experiment_sample() -> Path:
    base = ROOT / "02_RGBT消融实验与论文初稿"
    base.mkdir(parents=True, exist_ok=True)

    # 1. 论文消融实验初稿.docx（刻意埋入 2 个真实科研写论文常见错误：混用 debug split 的 MOTA 74.8 + 算错 IDSW 降幅）
    doc = docx.Document()
    doc.add_heading("可见光-热红外多目标跟踪的对象一致性记忆方法（实验章节初稿）", level=1)
    doc.add_heading("4.2 消融实验分析", level=2)
    doc.add_paragraph(
        "为验证对象级一致性增强模块（OBJCONS）与短时外观记忆恢复机制（Memory）的有效性，"
        "本文以 PFTrack 为基线在 RGBT-MOT 正式测试集（test split）上开展四组消融实验，全部指标取各测试序列均值。"
    )
    _add_table(
        doc,
        ["模型配置", "MOTA (%)", "IDF1 (%)", "IDSW (↓)", "FPS"],
        [
            ["Baseline (PFTrack)", "68.2", "71.5", "180", "29.5"],
            ["+ OBJCONS", "70.6", "73.8", "144", "28.1"],
            ["+ ShortTermMemory", "69.8", "73.2", "132", "28.8"],
            ["Full (OBJCONS + Memory)", "74.8", "76.4", "108", "27.4"],
        ],
    )
    doc.add_paragraph(
        "由表可见，完整模型 Full 的 MOTA 达到 74.8%，相比 Baseline 提升了 6.6 个百分点；"
        "同时身份切换次数 IDSW 从 180 次降至 108 次，降幅达到 45.0%，充分证明了双模块协同增益。"
    )
    doc.save(str(base / "论文消融实验初稿.docx"))

    # 2. ablation_raw_results.csv（真实 test 均值：Baseline 68.2/71.5/180/29.5；+OBJCONS 70.6/73.8/144/28.1；
    #    +ShortTermMemory 69.8/73.2/132/28.8；Full test均值=72.4/76.4/108/27.4，IDSW降幅=(180-108)/180=40.0%！
    #    而 Full 在 debug 子集上的 MOTA 均值恰好为 74.8！）
    rows = [
        ["config", "split", "sequence", "MOTA", "IDF1", "IDSW", "FPS"],
        # Baseline (test mean: 68.2, 71.5, 180, 29.5)
        ["Baseline", "test", "seq_day_01", 69.4, 72.3, 165, 29.8],
        ["Baseline", "test", "seq_night_02", 66.8, 70.2, 198, 29.3],
        ["Baseline", "test", "seq_occl_03", 68.4, 72.0, 177, 29.4],
        # +OBJCONS (test mean: 70.6, 73.8, 144, 28.1)
        ["+OBJCONS", "test", "seq_day_01", 71.8, 74.6, 132, 28.4],
        ["+OBJCONS", "test", "seq_night_02", 69.2, 72.7, 159, 27.9],
        ["+OBJCONS", "test", "seq_occl_03", 70.8, 74.1, 141, 28.0],
        # +ShortTermMemory (test mean: 69.8, 73.2, 132, 28.8)
        ["+ShortTermMemory", "test", "seq_day_01", 71.0, 74.0, 120, 29.0],
        ["+ShortTermMemory", "test", "seq_night_02", 68.5, 72.1, 147, 28.6],
        ["+ShortTermMemory", "test", "seq_occl_03", 69.9, 73.5, 129, 28.8],
        # Full on test (mean: 72.4, 76.4, 108, 27.4; IDSW drop = (180-108)/180 = 40.0%, NOT 45.0%!)
        ["Full", "test", "seq_day_01", 73.6, 77.2, 96, 27.6],
        ["Full", "test", "seq_night_02", 71.0, 75.3, 123, 27.2],
        ["Full", "test", "seq_occl_03", 72.6, 76.7, 105, 27.4],
        # Full on debug (mean MOTA = 74.8! —— 论文草稿误把 debug 值填进了正式表！)
        ["Full", "debug", "seq_easy_dbg1", 75.2, 78.8, 82, 28.0],
        ["Full", "debug", "seq_easy_dbg2", 74.4, 78.2, 88, 27.8],
    ]
    with (base / "ablation_raw_results.csv").open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows)

    (base / "eval_runtime.log").write_text(
        "[2026-11-02 20:10:01] Eval benchmark: RGBT-MOT official test split (3 sequences: seq_day_01, seq_night_02, seq_occl_03)\n"
        "[2026-11-02 20:10:02] Note: debug split sequences (seq_easy_dbg1, seq_easy_dbg2) are excluded from official test averages.\n"
        "[2026-11-02 20:18:45] Finished evaluating 4 configs x test split. Saved raw table to ablation_raw_results.csv\n",
        encoding="utf-8",
    )
    return base


def create_paper_sample() -> Path:
    base = ROOT / "03_多目标跟踪文献精读包"
    base.mkdir(parents=True, exist_ok=True)
    pdf_path = base / "RGBT_MOT_基准方法对比笔记.pdf"

    pdf = fitz.open()
    pages_content = [
        (
            "RGB-T Multi-Object Tracking Research Notes (Page 1)\n\n"
            "1. Problem Statement & Core Challenges\n"
            "Visible-Thermal (RGB-T) multi-object tracking combines RGB appearance details with thermal infrared resilience under low-light, glare, and smoke.\n"
            "However, three persistent failure modes cause trajectory fragmentation and Identity Switches (IDSW):\n"
            "  (a) Cross-modal distribution shift between visible texture and thermal radiation features;\n"
            "  (b) Shallow-layer temporal drift before cross-modal fusion;\n"
            "  (c) Short-term occlusion and missed detections where pure IoU association loses object identity.\n"
        ),
        (
            "RGB-T Multi-Object Tracking Research Notes (Page 2)\n\n"
            "2. Baseline & Proposed Modules Summary\n"
            "- PFTrack (Baseline): Early-to-mid cross-modal fusion backbone with standard Kalman + IoU matching. Test MOTA=68.2%, IDF1=71.5%, IDSW=180, FPS=29.5.\n"
            "- OBJCONS Module: Inserts lightweight temporal enhancement on shallow pre-fusion RGB/T features and enforces triple constraints:\n"
            "    (1) Cross-modal consistency loss, (2) Temporal consistency loss, (3) Foreground-background separation constraint.\n"
            "- Short-Term Appearance Memory Recovery: Caches high-level fused features of active tracks and performs secondary association\n"
            "  combining cosine appearance similarity, spatial gating, and track lost-state duration to recover occluded targets.\n"
        ),
        (
            "RGB-T Multi-Object Tracking Research Notes (Page 3)\n\n"
            "3. Open Research Questions for Related Work Survey\n"
            "- How do recent 2024-2026 RGB-T / multi-modal tracking papers handle modality missingness or severe thermal crossover?\n"
            "- Compare Transformer-based joint detection-and-tracking frameworks vs two-stage association with memory banks.\n"
            "- Target deliverables: structured comparison table + verified arXiv BibTeX entries for Related Work drafting.\n"
        ),
    ]
    for txt in pages_content:
        page = pdf.new_page()
        page.insert_text((50, 60), txt, fontsize=11, fontname="helv")
    pdf.save(str(pdf_path))
    pdf.close()
    return base


if __name__ == "__main__":
    p1 = create_delivery_sample()
    p2 = create_experiment_sample()
    p3 = create_paper_sample()
    print("Generated lab sample materials:")
    print(" 1.", p1)
    print(" 2.", p2)
    print(" 3.", p3)
