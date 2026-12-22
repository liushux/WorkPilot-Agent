---
name: experiment-audit
title: 科研实验复算与论文图表生成
description: 解析科研实验 CSV/Excel/训练评测 Log 与论文/周报初稿（DOCX/PDF），自动分组复算消融指标（如 MOTA/IDF1/IDSW/FPS/Accuracy）、排查错写与批次混用，导出论文级高清配图、可直接编译的 LaTeX 三线表、核对表 Excel 及 Word 原位批注稿。
triggers:
  - 实验复核
  - 消融实验
  - 指标复算
  - LaTeX
  - 三线表
  - 论文数据
---

## 执行方法论（科研级严谨复算与可直接进论文的产物）

1. **先盘点论文/周报草稿与原始实验记录**：
   - 调用 `list_workspace_files()` 识别论文/报告（`.docx` / `.pdf` / `.tex`）及全部原始实验结果文件（`.csv` / `.xlsx` / `.log` / `.json`）。
   - 用 `get_document_outline`、`search_workspace`、`read_document_range` 提取草稿中所有表格和正文的指标声称（含数据集名称、基线与改进模块、指标精度与提升幅度）。

2. **CodeAct Python 全量复算与一致性核查**：
   - 使用 `run_python` 读取原始实验记录，**严禁口算**：
     - 检查是否存在多随机种子（seed）、多场景/序列、正式测试集 vs 验证/调试集混用、缺失值或异常离群点；
     - 独立计算各配置（严格按原始表格实际配置名分组）的均值、标准差、相对基线的绝对增幅与百分比降幅（例如 IDSW 降低比例）；
     - 逐项比对论文草稿中的表格数值与复算真值，精确列出所有不一致项、舍入偏差或算错增幅之处；
     - 所有关键复算指标务必 `print(...)` 打印出来，画图保存至 `ARTIFACTS_DIR`，LaTeX 三线表直接调用预置函数 `df_to_booktabs_latex(df, caption, label, filename)`，切勿自己重写该函数。

3. **输出可直接用于论文投稿或组会汇报的交付物（保存至 `ARTIFACTS_DIR`）**：
   - **① 论文级高清图表 PNG**：采用干净学术配色（青绿/深灰/砖红等期刊友好色系，无冗余边框，清晰图例与数值标签，300 DPI），绘制消融对比柱状图或速度-精度权衡图。
   - **② 可直接粘贴进 Overleaf/TeX 的 LaTeX 三线表（`.tex` 文件）**：使用 `booktabs` (`\toprule`, `\midrule`, `\bottomrule`) 格式生成完整消融对比或对比实验三线表（最优值加粗 `\textbf{}`），同时在最终回复中贴出完整代码块方便一键复制。
   - **③ 实验复核明细表 Excel（`实验复核汇总表.xlsx`）**：保留原始分组明细、复算真值、草稿声称值与差值标记。
   - **④ 若原稿为 `.docx` 且存在数字/口径偏差**：调用 `annotate_docx_report` 在错写段落或表格原位插入精确批注，生成 `论文初稿_实验复核批注版.docx`。
