"""
WorkPilot-Agent 命令行入口（CLI）：
支持直接对任意本机课题组项目/实验/论文目录执行多智能体任务，也可启动 Web 工作台。
示例：
  python cli.py serve --port 8000
  python cli.py run --dir ./sample_materials/01_多源跟踪横向交付项目 --mode delivery --query "核查交付物并生成批注版 Word 与 Excel 清单"
"""
import argparse
import asyncio
from pathlib import Path

from src.agent.graph import WorkPilotAgentEngine
from src.storage.store import WorkPilotStore
from src.workspace.manager import WorkspaceManager


async def _run_cli_task(target_dir: str, query: str, mode: str) -> None:
    store = WorkPilotStore()
    ws_mgr = WorkspaceManager(store)
    p = Path(target_dir).resolve()
    ws = ws_mgr.link_local_workspace(name=f"CLI_{p.name}", local_dir=str(p))
    engine = WorkPilotAgentEngine(store=store, enable_mcp=True, enable_scholar=(mode == "paper"))

    print(f"[WorkPilot CLI] 已只读挂载目录：{p} (模式: {mode})")
    async for ev in engine.run_stream(workspace_id=ws["workspace_id"], user_query=query, mode=mode):
        et = ev.get("type")
        if et == "mcp_ready":
            print(f"  [MCP 就绪] 已连接服务：{', '.join(ev.get('servers') or [])} ({ev.get('tool_count')} 个工具)")
        elif et == "skill_loaded":
            print(f"  [加载技能] {ev.get('skill')}")
        elif et == "tool_start":
            print(f"  [执行工具] {ev.get('tool')}")
        elif et == "artifact_created":
            art = ev.get("artifact") or {}
            print(f"  [生成产物] {art.get('name')} ({art.get('size_kb')} KB)")
        elif et == "done":
            print("\n" + "=" * 68 + "\n")
            print(ev.get("answer", ""))
            print("\n" + "=" * 68)
            print(
                f"完成耗时 {ev.get('elapsed_ms', 0) / 1000:.1f}s | Token {ev.get('tokens', 0):,} | "
                f"工具调用 {len(ev.get('steps') or [])} 次 | 产物 {len(ev.get('artifacts') or [])} 份"
            )
            _, arts_dir, _ = ws_mgr.get_workspace_dirs(ws["workspace_id"])
            print(f"产物保存目录：{arts_dir}")
        elif et == "error":
            print(f"[错误] {ev.get('message')}")


def main() -> None:
    parser = argparse.ArgumentParser(description="WorkPilot · 科研与课题组多智能体工作台")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_srv = sub.add_parser("serve", help="启动 Web 工作台服务")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8000)

    p_run = sub.add_parser("run", help="对本机目录运行一次完整多智能体任务")
    p_run.add_argument("--dir", required=True, help="待分析的本机项目/实验/论文文件夹路径")
    p_run.add_argument("--mode", default="delivery", choices=["delivery", "experiment", "paper", "chat"])
    p_run.add_argument("--query", required=True, help="任务描述")

    args = parser.parse_args()
    if args.cmd == "serve":
        import uvicorn

        uvicorn.run("src.api.app:app", host=args.host, port=args.port, reload=False)
    elif args.cmd == "run":
        asyncio.run(_run_cli_task(args.dir, args.query, args.mode))


if __name__ == "__main__":
    main()
