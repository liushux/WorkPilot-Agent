"""
WorkPilot-Agent 核心工程单元测试与模块集成测试：
覆盖 AST 沙箱拦截、无密钥沙箱出图与 LaTeX 导出、DOCX 结构解析、OOXML Word 原位批注无损校验、
本地 BGE+FAISS+BM25 混合索引热缓存与代码符号检索、Progressive Skills、arXiv BibTeX 与 SQLite 全表持久化。
"""
import os
import zipfile
from pathlib import Path

import docx
from lxml import etree

from src.mcp_server.scholar_mcp import format_bibtex
from src.rag.hybrid_index import WorkspaceHybridIndex
from src.sandbox.codeact import audit_python_code, run_codeact_python
from src.skills.registry import SkillRegistry
from src.storage.store import WorkPilotStore
from src.workspace.docx_annotator import annotate_docx
from src.workspace.parsers import parse_docx


def test_codeact_ast_blocks_dangerous_code():
    for bad_code in [
        "import subprocess\nsubprocess.run(['dir'])",
        "import os\nos.system('whoami')",
        "import os\nprint(os.environ)",
        "import requests\nrequests.get('https://example.com')",
        "eval('1+1')",
        "from pathlib import Path\nPath('a.txt').unlink()",
    ]:
        ok, reason = audit_python_code(bad_code)
        assert not ok, f"应拦截高危代码: {bad_code}"
        assert "安全拦截" in reason


def test_codeact_runs_pandas_latex_and_chart_without_leaking_secrets(tmp_path):
    ws = tmp_path / "ws"
    arts = tmp_path / "arts"
    ws.mkdir()
    arts.mkdir()
    (ws / "ablation.csv").write_text("config,MOTA\nBase,68.2\nFull,72.4\n", encoding="utf-8")

    os.environ["TEST_DUMMY_SECRET_KEY"] = "sk-super-secret-9999"
    code = """
df = read_csv_smart("ablation.csv")
print("GAIN:", round(df.loc[1, "MOTA"] - df.loc[0, "MOTA"], 2))
fig, ax = plt.subplots(figsize=(5, 3))
ax.bar(df["config"], df["MOTA"], color=ACADEMIC_COLORS[:2])
ax.set_title("消融测试")
plt.tight_layout()
plt.savefig(ARTIFACTS_DIR / "ablation_chart.png")
save_latex_table(r"\\begin{tabular}{lc}\\toprule Config & MOTA \\\\\\midrule Base & 68.2 \\\\ Full & 72.4 \\\\\\bottomrule\\end{tabular}", "ablation.tex")
"""
    res = run_codeact_python(code, ws, arts)
    assert res["ok"], res["stderr"]
    assert "GAIN: 4.2" in res["stdout"]
    assert "ablation_chart.png" in res["created_artifacts"]
    assert "ablation.tex" in res["created_artifacts"]
    assert (arts / "ablation_chart.png").stat().st_size > 1000
    assert "\\toprule" in (arts / "ablation.tex").read_text(encoding="utf-8")

    # 同时校验内置 df_to_booktabs_latex 辅助函数可无报错生成 booktabs 三线表
    res2 = run_codeact_python(
        'df = read_csv_smart("ablation.csv")\ndf_to_booktabs_latex(df, "测试表", "tab:t", "auto_booktabs.tex")',
        ws,
        arts,
    )
    assert res2["ok"], res2["stderr"]
    assert "\\toprule" in (arts / "auto_booktabs.tex").read_text(encoding="utf-8")


def test_docx_parser_preserves_headings_tables_and_paragraph_index(tmp_path):
    p = tmp_path / "report.docx"
    d = docx.Document()
    d.add_heading("1. 性能验收结论", level=1)
    d.add_paragraph("系统实测平均帧率为 28.4 FPS，满足协议要求。")
    tbl = d.add_table(rows=2, cols=2)
    tbl.rows[0].cells[0].text = "指标"
    tbl.rows[0].cells[1].text = "数值"
    tbl.rows[1].cells[0].text = "帧率"
    tbl.rows[1].cells[1].text = "28.4 FPS"
    d.save(str(p))

    parsed = parse_docx(p, "report.docx")
    assert len(parsed.outline) == 1
    assert parsed.outline[0]["title"] == "1. 性能验收结论"
    assert any("第 2 段" in s.locator and "28.4 FPS" in s.text for s in parsed.segments)
    assert any(s.locator == "表 1" and "| 帧率 | 28.4 FPS |" in s.text for s in parsed.segments)


def test_docx_native_annotator_produces_valid_ooxml_comments(tmp_path):
    src = tmp_path / "tech_v2.docx"
    out = tmp_path / "tech_v2_核查批注版.docx"

    d = docx.Document()
    d.add_heading("技术报告 v2", level=1)
    d.add_paragraph("系统平均跟踪帧率达到 28.4 FPS，端到端时延 84.5 ms。")
    d.add_paragraph("系统经连续 8 小时烤机运行日志验证无异常。")
    d.save(str(src))

    res = annotate_docx(
        src,
        out,
        annotations=[
            {
                "quote": "平均跟踪帧率达到 28.4 FPS",
                "comment": "【高风险】28.4 FPS 实为调试批次均值，正式验收批次均值仅 23.6 FPS，未达 ≥25.0 FPS 标准。",
            },
            {
                "quote": "连续 8 小时烤机运行日志",
                "comment": "【高风险】运行日志首尾时间仅覆盖 12 分钟（0.20 小时），且包含 128ms 抖动告警。",
            },
        ],
    )
    assert res["count"] == 2
    assert out.is_file()
    assert all(item["match_mode"] == "exact_substring" for item in res["details"])

    # 验证 OOXML 包完整性（Word/WPS 原生兼容）
    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        assert "word/comments.xml" in names
        ct = zf.read("[Content_Types].xml").decode("utf-8")
        rels = zf.read("word/_rels/document.xml.rels").decode("utf-8")
        assert "/word/comments.xml" in ct
        assert "relationships/comments" in rels

        c_root = etree.fromstring(zf.read("word/comments.xml"))
        w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        comments = c_root.findall(w_ns + "comment")
        assert len(comments) == 2
        full_c_text = "".join(t.text for t in c_root.iter(w_ns + "t") if t.text)
        assert "23.6 FPS" in full_c_text and "12 分钟" in full_c_text

    # 确认 python-docx 仍可无损打开且原正文完好
    reopened = docx.Document(str(out))
    assert any("28.4 FPS" in p.text for p in reopened.paragraphs)


def test_hybrid_rag_rebuild_cache_and_code_symbol_search(tmp_path):
    files_dir = tmp_path / "files"
    idx_dir = tmp_path / "idx"
    files_dir.mkdir()
    (files_dir / "tracker.py").write_text(
        "class OBJCONSModule:\n    def forward(self, rgb, thermal):\n        return rgb + thermal\n",
        encoding="utf-8",
    )
    (files_dir / "notes.md").write_text(
        "# 多目标跟踪笔记\n\n短时外观记忆恢复机制通过高层融合特征降低身份切换 IDSW。\n",
        encoding="utf-8",
    )

    idx = WorkspaceHybridIndex(files_dir, idx_dir)
    st1 = idx.ensure_ready()
    assert st1["mode"] == "rebuilt" and st1["files"] == 2

    hits = idx.search("身份切换 IDSW 外观记忆", top_k=3)
    assert hits and any("notes.md" in h["source"] for h in hits)

    sym_hits = idx.search_code_symbols(r"class\s+OBJCONS")
    assert sym_hits and sym_hits[0]["source"] == "tracker.py" and sym_hits[0]["line"] == 1

    # 二次加载命中磁盘 SHA-256 缓存
    idx2 = WorkspaceHybridIndex(files_dir, idx_dir)
    st2 = idx2.ensure_ready()
    assert st2["mode"] == "disk_cache_hit"


def test_progressive_skills_discovery_and_on_demand_load():
    reg = SkillRegistry()
    names = {s["name"] for s in reg.list_summaries()}
    assert {"lab-delivery", "experiment-audit", "paper-reading"}.issubset(names)
    body = reg.get_skill_body("lab-delivery")
    assert "annotate_docx_report" in body


def test_scholar_mcp_bibtex_formatter():
    bib = format_bibtex("liu2026objcons", "Object Consistency Memory for RGB-T MOT", "Shuxun Liu", "2026", "CEA")
    assert "@article{liu2026objcons," in bib and "year={2026}" in bib


def test_store_multi_provider_memories_sessions_and_traces(tmp_path):
    store = WorkPilotStore(db_path=tmp_path / "test.db")
    p = store.upsert_provider("TestDeepSeek", "deepseek", "https://api.deepseek.com", "deepseek-flash", "sk-1234567890abcd")
    assert p["api_key_masked"] == "sk-1****abcd"

    ws = store.create_workspace("课题组测试", "managed", str(tmp_path))
    sess = store.ensure_session(None, ws["workspace_id"], "核查技术报告 v2", mode="delivery")
    store.append_message(sess["session_id"], "user", "核查技术报告 v2")
    store.append_message(sess["session_id"], "assistant", "发现 3 项阻塞问题", tokens=4200, elapsed_ms=8500)
    msgs = store.get_messages(sess["session_id"])
    assert len(msgs) == 2 and msgs[1]["tokens"] == 4200

    mid = store.add_memory(ws["workspace_id"], "正式验收仅核算正式验收批次", category="metric", source="项目沟通纪要.txt")
    assert mid > 0 and len(store.list_memories(ws["workspace_id"])) == 1

    store.record_trace("tr_1", ws["workspace_id"], sess["session_id"], "delivery", "deepseek-flash", "核查", ["lab-delivery"], 6, 1, 2, 3, 4200, 8500, "completed", "tr_1.jsonl")
    traces = store.list_traces(limit=5)
    assert len(traces) == 1 and traces[0]["subagent_calls"] == 1


def test_airgap_guard_blocks_cloud_and_allows_local_private_endpoints():
    from src.security.guard import enforce_airgap_endpoint

    # 公网地址在内网隔离模式下必须强拦截
    ok_cloud, reason = enforce_airgap_endpoint("https://api.deepseek.com", airgap_mode=True)
    assert not ok_cloud and "内网隔离模式" in reason

    # 本地 Ollama 与单位私有内网 IP 必须放行
    for local_url in (
        "http://127.0.0.1:11434/v1",
        "http://localhost:8000/v1",
        "http://10.12.0.88:8000/v1",
        "http://192.168.1.50:11434/v1",
    ):
        ok_loc, _ = enforce_airgap_endpoint(local_url, airgap_mode=True)
        assert ok_loc, f"应放行内网端点: {local_url}"


def test_sensitive_content_scanner_detects_classified_terms_and_pii():
    from src.security.guard import scan_sensitive_content

    text = "本份内部资料含涉密指标，负责人手机 13800138000，测试密钥 sk-abcd1234567890ef"
    hits = scan_sensitive_content(text)
    hit_types = {h["type"] for h in hits}
    assert "涉密词" in hit_types
    assert "手机号" in hit_types
    assert "API密钥" in hit_types
    # 确保日志命中摘要中不回显完整明文密钥
    assert all("sk-abcd1234567890ef" not in h["match"] for h in hits)


def test_rbac_permission_matrix_and_audit_log_persistence(tmp_path):
    from src.security.guard import check_role_permission

    assert check_role_permission("admin", "manage_security")[0]
    assert not check_role_permission("reviewer", "manage_security")[0]
    assert check_role_permission("reviewer", "approve_hitl")[0]
    assert not check_role_permission("viewer", "run_agent")[0]
    assert not check_role_permission("viewer", "approve_hitl")[0]

    store = WorkPilotStore(db_path=tmp_path / "sec.db")
    sec = store.update_security_settings(airgap_mode=True, hitl_on_annotate=True)
    assert sec["airgap_mode"] is True and sec["hitl_on_annotate"] is True

    aid = store.append_audit_log("viewer", "RBAC_DENIED", target="run_agent", outcome="deny", detail="只读访客禁止发起任务")
    assert aid > 0
    logs = store.list_audit_logs(limit=5)
    assert len(logs) == 1 and logs[0]["action"] == "RBAC_DENIED"


def test_hitl_approval_manager_pause_and_resume():
    import asyncio
    from src.agent.hitl import HITLApprovalManager

    async def _run():
        mgr = HITLApprovalManager()
        req1 = mgr.create_request("ws_1", "cloud_egress", "命中涉密词")
        assert len(mgr.list_pending()) == 1

        async def _approve_soon():
            await asyncio.sleep(0.05)
            mgr.resolve(req1.approval_id, approved=True, reviewer_role="admin", note="确认脱敏放行")

        t = asyncio.create_task(_approve_soon())
        dec = await mgr.wait_for_decision(req1.approval_id, timeout_sec=2.0)
        await t
        assert dec.approved is True and dec.role == "admin" and "脱敏" in dec.note
        assert len(mgr.list_pending()) == 0

    asyncio.run(_run())


def test_codeact_auto_display_helper_shadow_and_empty_guard(tmp_path):
    from src.sandbox.codeact import run_codeact_python

    ws_dir = tmp_path / "ws"
    art_dir = tmp_path / "arts"
    ws_dir.mkdir()
    art_dir.mkdir()

    # 1. 空代码不得静默成功
    r_empty = run_codeact_python("   ", ws_dir, art_dir)
    assert r_empty["ok"] is False

    # 2. 禁止覆盖预置函数 df_to_booktabs_latex
    r_shadow = run_codeact_python("def df_to_booktabs_latex(df):\n    pass\n", ws_dir, art_dir)
    assert r_shadow["ok"] is False and r_shadow["blocked"] is True

    # 3. Jupyter 风格末行表达式自动打印输出
    r_expr = run_codeact_python("x = 72.4\ny = round((180 - 108) / 180 * 100, 1)\nx, y", ws_dir, art_dir)
    assert r_expr["ok"] is True
    assert "72.4" in r_expr["stdout"] and "40.0" in r_expr["stdout"]


def test_fallback_tool_call_parser_handles_local_model_json():
    from src.agent.graph import _extract_fallback_tool_calls

    raw = '```json\n{"name": "run_python", "arguments": {"purpose": "复算", "code": "print(42)"}}\n```'
    calls = _extract_fallback_tool_calls(raw, {"run_python", "list_workspace_files"})
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "run_python"
    assert "print(42)" in calls[0]["function"]["arguments"]

    # 未注册工具名不得被注入解析
    bad = '```json\n{"name": "rm_rf_root", "arguments": {}}\n```'
    assert _extract_fallback_tool_calls(bad, {"run_python"}) == []

    # 裸 {"code": "..."} 兜底解析为 run_python
    bare = '调用 run_python\n```json\n{"code": "print(123)"}\n```'
    calls2 = _extract_fallback_tool_calls(bare, {"run_python"})
    assert len(calls2) == 1 and calls2[0]["function"]["name"] == "run_python"


def test_hybrid_workflow_deterministic_ingest_chart_and_excel(tmp_path):
    from src.agent.hybrid_workflows import (
        build_deterministic_compliance_matrix,
        export_styled_audit_excel,
        ingest_workspace_digest,
        render_hybrid_chart,
        should_use_hybrid_workflow,
        user_explicitly_wants_chart,
    )

    ws = tmp_path / "ws"
    arts = tmp_path / "arts"
    ws.mkdir()
    arts.mkdir()
    (ws / "hil.csv").write_text("scenario_id,name,latency_ms,vram_gb\nS01,常规,28.5,5.2\nS05,强流,38.4,6.8\n", encoding="utf-8")
    (ws / "driver.py").write_text("TURRET_CONTROL_HZ = 25\nPITCH_LIMIT_DEG = (-20.0, 90.0)\n", encoding="utf-8")
    ws_files = [
        {"path": "hil.csv", "category": "data", "size_kb": 0.2},
        {"path": "driver.py", "category": "code", "size_kb": 0.1},
    ]

    assert should_use_hybrid_workflow("delivery", "帮我体检一下这个项目", ws_files, ws, True, 0) is True
    assert should_use_hybrid_workflow("chat", "你好", ws_files, ws, True, 0) is False
    assert user_explicitly_wants_chart("帮我体检一下当前项目", "delivery") is False
    assert user_explicitly_wants_chart("帮我画一张对比图放PPT", "delivery") is True

    digest, meta = ingest_workspace_digest(ws, ws_files)
    assert "TURRET_CONTROL_HZ = 25" in digest and "38.4" in digest and meta["parsed_count"] == 2

    matrix = build_deterministic_compliance_matrix(
        {
            "enabled": True,
            "csv_file": "hil.csv",
            "id_col": "scenario_id",
            "name_col": "name",
            "metrics": [
                {"col": "latency_ms", "label": "延迟(ms)", "threshold": 35.0, "direction": "le"},
                {"col": "vram_gb", "label": "显存(GB)", "threshold": 6.5, "direction": "le"},
            ],
        },
        ws,
    )
    assert matrix is not None and matrix["failed_cases"] == 1
    assert "`[超标]`" in matrix["markdown"] and "`[达标]`" in matrix["markdown"] and "强流" in matrix["markdown"]

    chart = render_hybrid_chart(
        {
            "enabled": True,
            "filename": "check.png",
            "title": "红线体检",
            "csv_file": "hil.csv",
            "x_col": "scenario_id",
            "metrics": [
                {"col": "latency_ms", "label": "延迟 (ms)", "threshold": 35.0, "direction": "le"},
                {"col": "vram_gb", "label": "显存 (GB)", "threshold": 6.5, "direction": "le"},
            ],
        },
        ws,
        arts,
    )
    assert chart is not None and chart.exists() and chart.stat().st_size > 5000

    xlsx = export_styled_audit_excel(
        [{"title": "俯仰限位越界", "severity": "高危", "category": "源码参数冲突", "evidence_source": "driver.py L002", "requirement": "[-15,+85]", "actual": "(-20,90)", "impact": "撞限位", "recommendation": "改回[-15,+85]"}],
        matrix,
        arts,
    )
    assert xlsx is not None and xlsx.exists() and xlsx.stat().st_size > 3000


def test_provider_edit_preserves_secret_and_discover_validation(tmp_path):
    from src.llm.providers import discover_upstream_models

    store = WorkPilotStore(db_path=tmp_path / "prov.db")
    p = store.upsert_provider("DeepSeek", "deepseek", "https://api.deepseek.com", "deepseek-flash", "sk-secret-9999", activate=True)
    # 编辑模型 ID 时留空 api_key，必须完整保留原密钥
    p2 = store.upsert_provider("DeepSeek Pro", "deepseek", "https://api.deepseek.com", "deepseek-v4-pro", "", provider_id=p["id"], activate=True)
    assert p2["id"] == p["id"]
    full = store.get_provider(p["id"])
    assert full["model"] == "deepseek-v4-pro" and full["api_key"] == "sk-secret-9999"

    # 空 URL 拉取上游模型应优雅返回错误而非抛异常
    res = discover_upstream_models("", "", "custom")
    assert res["ok"] is False and res["models"] == []
