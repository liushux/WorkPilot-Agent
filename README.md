# WorkPilot-Agent

一个面向课题组 / 工程团队内网环境的项目交付核查工具。

做横向项目或者课题结题验收前，经常要把一堆材料摊开来来回人工对：几十页的技术任务书、代码里的驱动/仿真参数、跑出来的实测 CSV、验收报告初稿，还有甲方的评审纪要。每次改完一版参数，报告里漏改一两处数字、或者某组边缘工况其实超标了却没看出来，都是很头疼的事。

另外组里的材料大多不方便传到公网对话框里，所以干脆做了个能在本地和课题组 GPU 服务器上离线跑的 Agent 工作台：把项目文件夹只读挂进去，直接用内网的 `Ollama (qwen2.5:14b)` 跑一遍交叉核查，自动算完 CSV 里所有工况指标，输出核查明细 Excel 和带右侧审阅批注的 Word 副本，顺便支持针对这份项目继续自由追问。

![WorkPilot 工作台界面](docs/ui_home.png)

---

## 能做什么

- **跨文件核对**：把协议/任务书（`.docx`/`.pdf`）、配置或源码（`.py`/`.json`/`.yaml`）、实测表（`.csv`/`.xlsx`）、报告初稿和评审纪要放到一个目录下，自动比对参数不一致、指标超标、缺项和未签字的口头变更。
- **不靠大模型心算**：所有 CSV/Excel 工况数据交给 Python（Pandas）精确计算，对照任务书里的约束列出 `[达标]` / `[超标]` 矩阵；需要图表时在沙箱里直接出 PNG。
- **原位 Word 批注 & 核查台账**：直接往 `.docx` 的底层 OOXML（`word/comments.xml`）里写审阅批注，不会把原本复杂的排版、图表搞乱，WPS / Word 打开就能看到右侧批注；同时导出一份带颜色标记的双页签 Excel 台账。
- **纯内网离线可用**：支持一键切「内网隔离模式」，后端直接拦掉非内网 API 请求并关掉外联检索；本地向量检索走 `BAAI/bge-small-zh-v1.5`（CPU 即可跑），数据不出局域网。
- **共享 GPU 防占卡**：写了个 Windows 启动器（`launch_workpilot.py`），启动时自动用 `nvidia-smi` 避开同门正在跑训练的卡、挑空闲的 RTX 3090，关掉窗口后通过 Windows Job Object + 远端 SSH `trap` 在 3 秒内自动把模型从显存里卸载掉，不留僵尸进程。

---

## 为什么做成现在这个架构（开发里踩过的几个坑）

最开始也是照着常见思路写了一个标准 ReAct Agent（大模型自己循环调工具），结果挂到课题组本地 `qwen2.5:14b` 上一跑，问题全暴露出来了，后来一步步改成了现在的 **LangGraph 双路径结构**：

```mermaid
flowchart LR
    A[挂载项目目录] --> B[安全检查 / 内网隔离 / HITL 审批]
    B --> C{入口路由}
    C -->|常规项目体检| D[确定性解析 + 长文高信号提取 + Pandas 预计算]
    D --> E[LLM 结构化交叉核查]
    E -->|JSON 异常降级| F
    E --> G[生成达标矩阵 / Excel / 原位 Word 批注]
    C -->|自由追问 / 定制脚本| F[ReAct 循环 + 本地混合 RAG + CodeAct 沙箱]
    F --> H[Verify 确定性校验节点]
    H -->|不通过重试| F
    H --> I[流式输出与产物下载]
    G --> I
```

几个实际踩坑和对应的改法：

1. **纯 ReAct 在本地 14B 上太慢且爱漏项**  
   同样一套 5 个文件的光电跟踪项目，纯 ReAct 跑完要调 17 轮工具、耗时 4 分多钟、吃掉 14 万多 Token，还容易中途截断长文档。改成混合路由后，机械性的工作（读全量文件、抽 20 页 Word 的标题/表格/量化条款、用 Pandas 把各工况均值峰值算完）全部交给确定性 Python 节点，大模型只专注做语义比对和写批注；耗时压到了 30–50 秒，Token 省到 6k–15k。如果常规流解析失败，会自动回退到 ReAct 分支兜底。
2. **开源小模型经常“不跑代码直接编数”或者把工具调用写进正文**  
   在图尾部加了 `verify` 校验节点：如果代码沙箱一次都没跑成功却在回答里写了一堆“复算结果”，或者声称生成了某 `.png`/`.xlsx` 但产物目录里根本没有，直接打回重跑；同时补了针对 `qwen2.5` / `qwen3` 的工具 JSON 兜底解析和 Python 代码清洗。
3. **直接 `exec` 跑模型生成的代码不安全**  
   `src/sandbox/codeact.py` 里先过一遍 AST 静态白名单检查，再丢进剥离掉环境变量密钥的隔离子进程里执行，同时顺手处理了大模型常忘写 `print()`、覆盖内置函数之类的小毛病。
4. **长 Word 逐段切块导致本地建索引太慢**  
   拿 3 份公开的多表格 Word 文档（共 ~1.8 MB）实测过，一开始按段落硬切出了 648 块，CPU 跑 BGE 建索引要 79 秒；改成同章节语义合并后降到 262 块，首次建索引降到 27.7 秒，加了基于文件 SHA-256 的磁盘缓存后，二次打开约 82 ms 直接加载。

---

## 实测记录

### 1. 纯内网单卡 RTX 3090（Ollama `qwen2.5:14b`）

下面三套测试材料都放在 [`sample_materials/`](sample_materials/) 下，可以直接挂进去复现：

| 测试项目 | 架构方式 | 耗时 | Token | 实际结果 |
|---|---|---:|---:|---|
| 03 · 光电跟踪显控与半实物仿真 | 优化前（纯 ReAct） | 249.7s | 146,831 | 慢，存在参数漏查与工具 JSON 泄露 |
| 03 · 光电跟踪显控与半实物仿真 | 混合路由（当前版本） | 33.2s | 5,547 | 波特率/急停冲突与超标工况全部检出，正常出矩阵、Excel 和批注 Word |
| 04 · 水下潜航器回收仿真软件（19 页任务书） | 混合路由 | 53.4s | 15,469 | 19 页文档未丢关键约束，检出步长/负浮力/声呐降配/母船笔误与海况超标 |
| 05 · 航空叶片打磨工作站（未改代码跨场景测试） | 混合路由 | 28.2s | 6,107 | JSON 配置 + 新物理单位，预设 6 个问题检出 5 个，30 格工况矩阵全部算对 |

### 2. 加不加工具的消融对比

用 `deepseek-flash` 在 15 项客观核查点上做了三组对照（完整记录见 [`eval/eval_report.md`](eval/eval_report.md)）：

- 裸模型直接问：通过 **6 / 15（40.0%）**，无法产出文件
- 仅接检索工具（无代码沙箱、无技能卡）：通过 **10 / 15（66.7%）**，无法产出文件
- 完整版 WorkPilot：通过 **15 / 15（100.0%）**，产出 7 份带批注 Word / Excel / LaTeX / 图表文件

---

## 目录结构

```text
WorkPilot-Agent/
├── cli.py                        # 命令行入口（serve / init-samples）
├── launch_workpilot.py           # Windows 一键启动器（SSH 自动挑空卡 + 关窗释显存）
├── src/
│   ├── agent/
│   │   ├── graph.py              # LangGraph 状态图、入口路由、Verify 校验、本地模型工具容错
│   │   ├── hybrid_workflows.py   # 全量摄取、长文高信号抽取、Pandas 矩阵与 Excel 导出
│   │   ├── context.py            # 上下文 Token 预算与阶段摘要压缩
│   │   └── hitl.py               # 基于 asyncio.Event 的人工审批暂停/续跑
│   ├── api/                      # FastAPI SSE 后端与前端页面
│   ├── llm/providers.py          # 多模型配置与上游模型列表拉取（Ollama / vLLM / DeepSeek 等）
│   ├── mcp_server/               # workspace_mcp（本地工作区检索）与 scholar_mcp（内网自动关闭）
│   ├── rag/                      # 本地 BGE-small-zh + FAISS + BM25 + RRF + SHA-256 缓存
│   ├── sandbox/codeact.py        # AST 检查 + 无密钥隔离子进程 Python 沙箱
│   ├── security/guard.py         # 内网隔离校验、涉密词扫描与简易三角色 RBAC
│   ├── skills/registry.py        # SKILL.md 按需加载
│   ├── storage/store.py          # SQLite 会话、模型配置与审计日志存储
│   └── workspace/                # DOCX/PDF/CSV/代码解析 + 原生 OOXML Word 批注
├── skills/                       # 核查技能提示词
├── sample_materials/             # 5 套可直接挂载测试的样例材料
├── eval/                         # 消融评测与多文档索引测试脚本
└── tests/test_core.py            # 16 项单元测试
```

---

## 快速跑起来

```bash
pip install -r requirements.txt
cp .env.example .env

# 跑一下单元测试（16 项）
pytest tests/test_core.py -v

# 启动本地 Web 页面（http://127.0.0.1:8000）
python cli.py serve --port 8000
```

### 连课题组内网 GPU 服务器（Ollama）

1. 在服务器上装好非 root 版本的 Ollama，拉一个模型：
   - 24G 显存（RTX 3090 / 4090）推荐 `qwen2.5:14b`
   - 11G–12G 显存（RTX 2080 Ti 等）推荐 `qwen3:8b`
2. 启动后在页面左下角打开「模型设置」，填好内网地址或 SSH 转发地址（默认 `http://127.0.0.1:11434/v1`），点一下「获取上游模型」直接选就行。
3. 如果材料敏感，去「安全与审计」里把 **内网隔离模式** 打开，之后所有公网模型请求都会被直接拦住。
4. Windows 下如果想一键连服务器并自动释放显存，先在 `~/.ssh/config` 配好服务器别名（默认 `myserver`，可通过环境变量 `WORKPILOT_SSH_HOST` 改名），然后直接跑 `python launch_workpilot.py`。

---

## 目前的局限与后续打算

- 扫描版纯图片 PDF 还没接 OCR，目前只支持可选中文字的 PDF 和 Word。
- 14B 级别本地模型对特别隐蔽的语义矛盾偶尔还是会漏 1–2 处（比如航空叶片那套盲测里 6 个问题抓出 5 个），定位是“交付前辅助初检”，不能完全省掉最后的人工复核。
- 自动挑卡和关窗释显存脚本目前只针对 Windows + Linux SSH 服务器测过，macOS / Linux 本地直接用 `python cli.py serve` 启动即可。
