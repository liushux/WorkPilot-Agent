---
name: paper-reading
title: 本地论文精读与 arXiv 联查
description: 深度研读工作区本地 PDF/Word 论文并做精确页码溯源，结合独立 scholar_mcp 服务实时检索 arXiv 最新相关文献，自动整理跨论文方法对比表、BibTeX 引文库与综述草稿。
triggers:
  - 论文精读
  - 文献调研
  - arXiv
  - BibTeX
  - 综述
  - 论文对比
---

## 执行方法论（本地深读 + 线上 arXiv 联查 + 精确页码溯源）

1. **本地论文结构化精读**：
   - 调用 `list_workspace_files()` 与 `get_document_outline()` 掌握工作区中所有本地论文 PDF/DOCX 的结构与页数。
   - 针对多篇长论文对比任务，使用 `delegate_subagent` 分别提炼单篇论文的核心动机、网络/模块结构、损失函数、数据集、关键指标（MOTA/IDF1/IDSW/FPS/准确率等）与局限性，**每条核心结论必须带精确页码（如 `第 3 页`）或原文段落定位**。

2. **arXiv 实时学术联查（经由独立 `scholar_mcp` 服务）**：
   - 当用户要求补充最新相关工作、查对比基线、或导出 BibTeX 引文时，调用 `search_arxiv_papers(query, max_results)` 在线检索相关英文学术论文（建议使用规范英文检索词，如 `RGB-T multi-object tracking`、`visible thermal tracking`、`LLM agent context engineering`）。
   - 若本机处于离线环境导致 arXiv 不可达，明确如实说明网络受限情况并基于本地论文完成高质量梳理，严禁编造不存在的论文或 arXiv 编号！

3. **输出可直接复用的科研文献产物（保存至 `ARTIFACTS_DIR`）**：
   - **① 跨论文对比表 Excel（`文献方法与指标对比表.xlsx`）**：包含论文标题、年份/出处、核心痛点、方法创新点、数据集与指标、优势与局限、与本研究的关联。
   - **② 标准引文库（`references.bib`）**：整理本次查到的真实 arXiv/本地论文的规范 BibTeX 条目，方便直接导入 Zotero / Overleaf。
   - **③ 精读与综述报告**：回复中分清「本地论文精读要点（带页码）」、「arXiv 相关前沿文献对比」、「可直接写入 Related Work 的衔接思路」三部分。
