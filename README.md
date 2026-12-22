# WorkPilot-Agent

> **面向涉密 / 内网课题组与工程团队的混合路由多智能体交付核查工作台**  
> **Hybrid LangGraph Router · Deterministic Verify Guardrail · Air-Gap Intranet Guard · HITL Approval · RBAC & Audit Logs · Dual MCP 2.x · CodeAct AST Sandbox · Native Word OOXML Annotation**

**WorkPilot-Agent** 面向高校课题组、科研院所与企业高敏工程文档交付场景，聚焦真实痛点：**涉密与私有材料不能上传公网对话框、大模型心算多工况工程数据易幻觉、纯 ReAct 循环在本地 14B 开源模型上慢且容易漏项、无法原位交付带审阅批注的 Word 与结构化复核台账**。

挂载一个包含 **技术任务书 / 协议（DOCX/PDF）、硬件与仿真配置源码（PY/JSON/YAML）、多工况实测记录（CSV/XLSX/LOG）、交付验收报告初稿（DOCX）与评审纪要（TXT/MD）** 的本地目录后，系统可在 **纯内网单张 RTX 3090（Ollama `qwen2.5:14b`）** 环境下 **28–53 秒内** 完成全量跨文档合规体检，自动输出：

1. **红绿灯达标矩阵（Traffic-Light Compliance Matrix）**：全工况 × 全指标确定性 Python 精确复算，标注 `[达标]` / `[超标]` 裕量并按需生成对比图；
2. **原生 Word 审阅批注副本（`*_核查批注版.docx`）**：直写 OOXML `word/comments.xml`，100% 保留复杂原排版、表格与图片，WPS / Microsoft Word 无损审阅；
3. **精排双页签 Excel 核查台账（`项目交付核查清单.xlsx`）**：含红绿灯指标矩阵 Sheet 与整改问题清单 Sheet；
4. **可追问工作区自由问答**：支持混合检索（本地 `BAAI/bge-small-zh-v1.5` + FAISS + BM25 + RRF）、隔离 Subagent 调研与 CodeAct AST Python 沙箱现场画图/算表。

---

## 一、系统架构（Hybrid LangGraph + 双轨安全治理）

针对开源 14B 本地模型在纯 ReAct 循环中常见的 **长工具链漂移、20 页长任务书截断、JSON 泄漏与高 Token 消耗** 问题，WorkPilot 采用 **Hybrid LangGraph 双轨路由架构**：

```mermaid
flowchart TD
    U["Web 极简工作台 (FastAPI + SSE · 2 模式: 项目交付体检 / 项目自由问答)"] --> SEC["安全治理中间件 (Air-Gap 内网硬隔离 · 涉密实体扫描 · 3 角色 RBAC · SQLite 审计日志)"]
    SEC --> HITL{"高危/涉密命中?"}
    HITL -- 是 --> WAIT["HITL 审批挂起 (asyncio.Event 人工放行/拒绝)"]
    HITL -- 否 --> ROUTER["LangGraph StateGraph 入口路由 (_route_entry)"]
    WAIT -- 放行 --> ROUTER

    ROUTER -- "交付/实验体检 (工作区含有效材料)" --> H1["Stage 1 · 确定性全量摄取与高信号长文提取\n(长 DOCX 保留 100% 标题/表格/量化约束 + Pandas 全工况真值画像)"]
    H1 --> H2["Stage 2 · 结构化 JSON 跨文件合规审计\n(协议 vs 代码配置 vs 实测 CSV vs 报告初稿 vs 评审纪要)"]
    H2 -- "JSON 解析降级兜底" --> REACT
    H2 --> H3["Stage 3 · 自适应交付物生成\n(红绿灯达标矩阵 · 精排双页签 Excel · OOXML 原位 Word 批注 · 按需画图)"]

    ROUTER -- "自由追问 / 定制脚本 / 巨型多 MB 压测" --> REACT["Agent 核心节点 (Progressive Skills + Context 摘要压缩 + 本地模型 Fallback Tool Parser)"]
    REACT --> TOOLS["Dual MCP 2.x (workspace_mcp 混合 RAG + 隔离 Subagent) / CodeAct AST 沙箱"]
    TOOLS --> REACT
    REACT --> VERIFY["6 项确定性 Verify 护栏节点\n(防空回复 / 防 0 次成功代码编数 / 防幽灵产物 / 防未读先审 / 防非 booktabs)"]
    VERIFY -- "未通过(≤2次重跑)" --> REACT
    VERIFY -- "通过" --> OUT["流式交付渲染 + 右侧产物一键下载"]
    H3 --> OUT
```

### 核心工程亮点

| 模块 | 解决的真实痛点 | 实现细节 |
|---|---|---|
| **Hybrid LangGraph 双轨引擎** (`src/agent/graph.py`, `src/agent/hybrid_workflows.py`) | 纯 ReAct 在本地 14B 上耗时 250s+、消耗 14 万 Token 且易漏项 | 确定性全量摄取 + 高信号长文提取（20 页任务书零截断丢失关键约束）+ Pandas 确定性多工况复算 + 结构化交叉审计，失败自动降级回 ReAct 闭环 |
| **6 项确定性 Verify 护栏** (`src/agent/graph.py`) | 开源小模型易编造未算数字、声称生成了不存在的文件、空内容跳过校验 | 强制路由校验：拦截 0 成功 `run_python` 编造、幽灵产物文件、未读文件直接出结论、非 `booktabs` LaTeX，超重试次数自动附加确定性审计脚注 |
| **本地小模型工具调用容错** (`src/agent/graph.py`, `src/sandbox/codeact.py`) | `qwen2.5` / `qwen3` 偶发 JSON 写进 `content`、双转义 `\n`、覆盖辅助函数或忘写 `print()` | Fallback Tool-Call Parser + AST 辅助函数保护 + Jupyter 风格末行表达式自动打印 + Pandas 2.x 报错定向提示 |
| **AST 安全沙箱与 OOXML 批注** (`src/sandbox/codeact.py`, `src/workspace/docx_annotator.py`) | 直接 `exec` 存在任意命令执行与密钥泄露风险；`python-docx` 重写破坏复杂排版 | AST 静态白名单审计 + 剥离环境变量密钥的隔离子进程；直写 `word/comments.xml` 与 `commentRangeStart/End` 注入原生 Word 右侧批注 |
| **内网隐私隔离与零残留 GPU 守护** (`src/security/guard.py`, `launch_workpilot.py`) | 涉密资料严禁外发公网；课题组多人共用 GPU 服务器，平台关窗易残留孤儿进程占卡 | Air-Gap 代码级拦截公网端点；一键启动器自动扫描 `nvidia-smi` 避开他人进程锁定空闲 RTX 3090，并通过 **Windows 内核 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)** + 远端 SSH `trap` 实现强关窗口 3 秒内显存归零（`12,026 MiB → 1 MiB`） |

---

## 二、真机实测基准与跨领域盲测结果

### 1. 纯内网单卡 RTX 3090（Ollama `qwen2.5:14b`）架构演进与三领域跨行业实测

全部测试在 **完全断绝公网 LLM、零代码修改（跨领域盲测）** 条件下完成，数据集内置于 [`sample_materials/`](sample_materials/) 可直接复现：

| 测试项目（所属行业 / 特点） | 架构版本 | 端到端耗时 | Token 消耗 | 核心核查与交付结果 |
|---|---|---:|---:|---|
| **03 · 高校光电跟踪显控与半实物仿真**（协议 + Python 驱动 + 6 工况 CSV + 报告 + 纪要） | 纯 ReAct 循环（优化前） | 249.7s | 146,831 | 存在参数漏查、JSON 源码片段泄漏 |
| **03 · 高校光电跟踪显控与半实物仿真**（同套数据） | **Hybrid LangGraph v1.0** | **33.2s** | **5,547** | **提速 7.5× / 省 96.2% Token**；精准定位波特率/急停/超标工况 + 红绿灯矩阵 + Word 批注 + Excel |
| **04 · 水下潜航器回收仿真软件**（**19 页 A4 排版技术任务书** + 物理/声呐配置 + 6 海况 CSV） | **Hybrid LangGraph v1.0** | **53.4s** | **15,469** | 零截断捕获 `20ms` 步长、`-15N` 负浮力、`450kHz/128 波束` 声呐降配、`2100t/100kN` 母船笔误 + `C05/C06` 全量精确矩阵 |
| **05 · 航空叶片视觉检测与打磨工作站**（**跨领域盲测**：零代码改动、JSON 配置、`mm/μm/N/MPa/s` 新单位、离散不合格批次 `B04/B06`） | **Hybrid LangGraph v1.0** | **28.2s** | **6,107** | **捕获 5/6 预设缺陷**；**30/30 格红绿灯矩阵 100% 精确**（准确锁定 `B04`/`B06` 各 4 项超标）+ 双页签着色 Excel + 3 条精准 Word 批注 |

### 2. 三阶段真机消融评测（15 项客观真值检查，详见 [`eval/eval_report.md`](eval/eval_report.md)）

| 实验配置 | 客观检查通过率 | 自动产出真实可交付文件 | 总耗时 | 总 Token |
|---|---:|---|---:|---:|
| **Baseline A · Bare LLM（无工具 / 无沙箱）** | **6/15 (40.0%)** | 0 份 | 59.6s | 13,227 |
| **Baseline B · 单 Agent 仅检索（无 CodeAct / 无技能）** | **10/15 (66.7%)** | 0 份 | 83.7s | 66,769 |
| **Full WorkPilot（完整多智能体 + MCP + Skills + CodeAct + Word 批注）** | **15/15 (100.0%)** | **7 份**（2 份批注 Word + 2 份 Excel + LaTeX 三线表 + 2 张高清图） | 156.3s | 288,547 |

### 3. 真实企业大文档压测（Blade 公开软件交付文档：3 份 Word 共 1.79 MB）

针对真实多章节复杂表格企业文档，实施 **同章节语义合并分块 + 大纲精简 + 状态机预算预警** 优化前后对比：

| 指标 | 优化前 | 优化后 | 提升 |
|---|---:|---:|---|
| 语义切片数量 | 648 块 | **262 块** | 碎片减少 **59.6%** |
| 本地 BGE+FAISS+BM25 冷建索引 | 79.39s | **27.73s** | 提速 **2.86×** |
| SHA-256 磁盘缓存热加载 | 153.5 ms | **82.3 ms** | 提速 **1.87×** |
| 真实大文档原生 Word 批注输出 | 预算熔断失败 | **成功输出 10 条原生审阅批注（OOXML 无损校验通过）** | 完整闭环 |

---

## 三、项目目录结构

```text
WorkPilot-Agent/
├── cli.py                        # 统一命令行入口（serve / init-samples）
├── launch_workpilot.py           # Windows 一键启动器（SSH 自动挑空卡 + 内核 Job Object 关窗秒释显存）
├── src/
│   ├── agent/
│   │   ├── graph.py              # LangGraph StateGraph 编排、入口双轨路由、6 项 Verify 护栏、Fallback Tool Parser
│   │   ├── hybrid_workflows.py   # 确定性摄取、高信号长文压缩、Pandas 多工况矩阵、着色 Excel 与按需图表引擎
│   │   ├── context.py            # tiktoken 上下文预算管理、阶段摘要压缩与超长输出落盘卸载
│   │   └── hitl.py               # 基于 asyncio.Event 的高危操作暂停-审批-续跑状态机
│   ├── api/                      # FastAPI SSE 后端与极简双模式 Web UI（支持模型编辑、上游模型发现、产物抽屉）
│   ├── llm/providers.py          # OpenAI 兼容多模型路由与上游模型自动发现（DeepSeek / Ollama / vLLM / Qwen）
│   ├── mcp_server/               # Dual MCP 2.x（workspace_mcp 本地工作区检索 + scholar_mcp 内网自动关闭）
│   ├── rag/                      # 本地 BGE-small-zh-v1.5 向量化 + FAISS + BM25 + RRF + SHA-256 增量热缓存
│   ├── sandbox/codeact.py        # AST 静态安全审计 + 无密钥隔离子进程 Python 执行沙箱
│   ├── security/guard.py         # Air-Gap 内网硬隔离校验、涉密/敏感实体扫描与三角色 RBAC
│   ├── skills/registry.py        # Progressive Skills（SKILL.md 按需加载）
│   ├── storage/store.py          # SQLite 工作区、对话、模型配置、项目记忆与审计日志持久化
│   └── workspace/                # 多格式文档解析与原生 OOXML Word 审阅批注引擎
├── skills/                       # 领域技能卡（lab-delivery / experiment-audit / paper-reading）
├── sample_materials/             # 5 套开箱即用的跨行业交付与实验评测样例包
├── eval/                         # 三阶段消融评测脚本、大文档压测脚本与实测报告
└── tests/test_core.py            # 16 项核心自动化单元测试
```

---

## 四、快速启动与内网离线部署

### 1. 本地安装与测试

```bash
pip install -r requirements.txt
cp .env.example .env

# 运行全部 16 项自动化单元测试（含混合工作流、红绿灯矩阵、内网隔离、RBAC、HITL、AST 沙箱、OOXML 批注）
pytest tests/test_core.py -v

# 启动 Web 工作台（默认监听 http://127.0.0.1:8000）
python cli.py serve --port 8000
```

### 2. 涉密 / 课题组内网 GPU 服务器离线部署

1. **内网 GPU 服务器**：安装非 root 用户态 **Ollama**（或 vLLM OpenAI 兼容服务），拉取推荐量化模型：
   - 24 GB 显存（如 RTX 3090 / 4090）：推荐 `qwen2.5:14b`（结构化 JSON 稳定、28–53s 全量体检）
   - 11–12 GB 显存（如 RTX 2080 Ti / 3060）：推荐 `qwen3:8b`
2. **模型热切换与上游模型发现**：打开 Web 工作台右上角 **模型设置** → 点击 **获取上游模型列表**，支持对每个模型配置进行编辑与一键热切换。
3. **开启内网隔离（Air-Gap）**：在 **安全与审计** 面板开启 **内网隔离模式**，后端代码级硬拦截任何公网 LLM 地址并关闭外联检索，Embedding 全程本地运行，确保核心工程数据零出网。
4. **共享 GPU 服务器一键启停（Windows）**：在本地 `~/.ssh/config` 配好免密登录别名（默认 `myserver`，可用 `WORKPILOT_SSH_HOST` 覆盖）后，运行 `python launch_workpilot.py` 即可自动锁定空闲显卡、建立加密隧道、启动工作台并在关闭窗口后 3 秒内自动释放服务器显存。

> 真实企业大文档压测脚本运行方式：`WORKPILOT_STRESS_DIR=/path/to/your_docx_pack python eval/run_real_doc_stress_test.py`
