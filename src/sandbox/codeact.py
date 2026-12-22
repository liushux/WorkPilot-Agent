"""
CodeAct 安全 Python 执行沙箱：
1. 第一道防线：AST 静态语法树审计（拦截系统命令、网络外联、动态求值、破坏性删除等高危操作）
2. 第二道防线：无密钥隔离子进程（剥离所有 API Key/Token 环境变量，保留 Conda/Windows 科学计算库路径）
3. 科研与工程辅助预置：自动配置中文字体与论文级青绿/学术色板，提供 WORKSPACE_DIR / ARTIFACTS_DIR /
   read_csv_smart / save_csv_bom / save_latex_table 便捷函数，自动捕获生成的 PNG/XLSX/CSV/TEX/DOCX 产物。
"""
import ast
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.config import LIMITS

BLOCKED_MODULES = {
    "subprocess", "socket", "http", "urllib", "requests", "httpx", "aiohttp",
    "ftplib", "smtplib", "telnetlib", "ctypes", "shutil", "multiprocessing",
    "webbrowser", "winreg", "pty", "fcntl", "signal", "importlib",
}
BLOCKED_CALLS = {"eval", "exec", "compile", "__import__", "input", "breakpoint"}
BLOCKED_OS_ATTRS = {
    "system", "popen", "spawnl", "spawnv", "execv", "execl", "fork",
    "kill", "remove", "unlink", "rmdir", "removedirs", "chmod", "chown",
    "environ", "putenv", "getenv",
}
BLOCKED_PATH_ATTRS = {"unlink", "rmdir"}
PREINJECTED_HELPERS = {"read_csv_smart", "save_csv_bom", "save_latex_table", "df_to_booktabs_latex"}


def audit_python_code(code: str) -> Tuple[bool, str]:
    """AST 静态安全审计，返回 (是否安全, 拦截原因)。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return False, f"Python 语法错误（第 {e.lineno} 行）：{e.msg}"

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in PREINJECTED_HELPERS:
            return (
                False,
                f"禁止重新定义或覆盖沙箱已预置函数 '{node.name}()'（不要写 def {node.name}(...): ...），请直接调用它！",
            )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in BLOCKED_MODULES:
                    return False, f"安全拦截：沙箱禁止导入高危模块 '{alias.name}'"
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".")[0]
            if root_mod in BLOCKED_MODULES:
                return False, f"安全拦截：沙箱禁止从高危模块导入 '{node.module}'"
            if root_mod in {"workpilot", "utils", "sandbox", "codeact"}:
                return (
                    False,
                    f"无需导入不存在的模块 '{node.module}'：read_csv_smart、df_to_booktabs_latex、save_latex_table、ARTIFACTS_DIR、ACADEMIC_COLORS 均已在全局预置，请删除该 import 语句并直接调用！",
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BLOCKED_CALLS:
                return False, f"安全拦截：沙箱禁止调用危险内建函数 '{node.func.id}()'"
            if isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                if isinstance(node.func.value, ast.Name) and node.func.value.id == "os" and attr in BLOCKED_OS_ATTRS:
                    return False, f"安全拦截：沙箱禁止调用 'os.{attr}()'"
                if attr in BLOCKED_PATH_ATTRS:
                    return False, f"安全拦截：沙箱禁止执行文件删除操作 '.{attr}()'"
        elif isinstance(node, ast.Attribute):
            if isinstance(node.value, ast.Name) and node.value.id == "os" and node.attr == "environ":
                return False, "安全拦截：沙箱禁止读取宿主进程环境变量 (os.environ)"

    return True, ""


def _build_safe_env() -> Dict[str, str]:
    """构建无密钥子进程环境（兼容 Windows Conda + 用户 site-packages，彻底剔除所有 API Key）。"""
    keep_keys = {
        "PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP",
        "USERPROFILE", "HOME", "HOMEDRIVE", "HOMEPATH",
        "APPDATA", "LOCALAPPDATA", "CONDA_PREFIX", "PYTHONPATH",
        "MPLBACKEND", "PYTHONIOENCODING", "LANG", "LC_ALL",
    }
    env: Dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(bad in ku for bad in ("KEY", "SECRET", "TOKEN", "PASS", "AUTH")):
            continue
        if ku in keep_keys:
            env[k] = v
    env["MPLBACKEND"] = "Agg"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _build_preamble(workspace_dir: Path, artifacts_dir: Path) -> str:
    paths_block = (
        f'WORKSPACE_DIR = Path(r"{str(workspace_dir.resolve())}")\n'
        f'ARTIFACTS_DIR = Path(r"{str(artifacts_dir.resolve())}")\n'
        'ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)\n'
    )
    static_head = textwrap.dedent(
        r'''
        import os, re, json, math, csv, warnings
        warnings.filterwarnings("ignore")
        from pathlib import Path
        import numpy as np
        import pandas as pd
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        # 配置中文高清论文/报告制图风格（克制青绿学术配色 + 无多余上右框线）
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "Arial Unicode MS", "DejaVu Sans"]
        plt.rcParams["axes.unicode_minus"] = False
        plt.rcParams["figure.dpi"] = 180
        plt.rcParams["savefig.dpi"] = 180
        plt.rcParams["axes.spines.top"] = False
        plt.rcParams["axes.spines.right"] = False
        plt.rcParams["axes.grid"] = True
        plt.rcParams["grid.alpha"] = 0.25
        plt.rcParams["grid.linestyle"] = "--"

        class _AcademicPalette(list):
            def __init__(self, colors):
                super().__init__(colors)
                self._key_map = {}
            def __getitem__(self, key):
                if isinstance(key, (int, slice)):
                    return super().__getitem__(key)
                if key not in self._key_map:
                    self._key_map[key] = super().__getitem__(len(self._key_map) % len(self))
                return self._key_map[key]

        ACADEMIC_COLORS = _AcademicPalette(["#087961", "#335c67", "#d97706", "#b9382c", "#52796f", "#64748b"])
        '''
    ).lstrip()
    static_helpers = textwrap.dedent(
        r'''
        def read_csv_smart(rel_path, **kwargs):
            p = Path(rel_path)
            if not p.is_absolute():
                p = (WORKSPACE_DIR / rel_path).resolve()
            for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
                try:
                    return pd.read_csv(p, encoding=enc, **kwargs)
                except UnicodeDecodeError:
                    continue
            return pd.read_csv(p, encoding="utf-8", encoding_errors="replace", **kwargs)

        def save_csv_bom(df, filename):
            out = ARTIFACTS_DIR / Path(filename).name
            df.to_csv(out, index=False, encoding="utf-8-sig")
            print(f"[Saved CSV] {out.name} ({len(df)} rows)")
            return out

        def save_latex_table(tex_content, filename="ablation_table.tex"):
            out = ARTIFACTS_DIR / Path(filename).name
            out.write_text(tex_content.strip() + "\n", encoding="utf-8")
            print(f"[Saved LaTeX] {out.name}")
            return out

        def df_to_booktabs_latex(df, caption="实验结果对比", label="tab:results", filename="ablation_table.tex"):
            cols = list(df.columns)
            col_fmt = "l" + "c" * (len(cols) - 1)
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
            for _, row in df.iterrows():
                vals = [f"{v:.2f}" if isinstance(v, float) else str(v) for v in row.tolist()]
                lines.append(" & ".join(v.replace("_", "\\_").replace("%", "\\%") for v in vals) + r" \\")
            lines.extend([r"\bottomrule", r"\end{tabular}", r"\end{table}"])
            tex = "\n".join(lines)
            save_latex_table(tex, filename)
            return tex
        '''
    ).lstrip()
    return static_head + "\n" + paths_block + "\n" + static_helpers


def _clean_llm_code(code: str) -> str:
    """清理小参数本地模型偶发包裹的 Markdown 代码围栏或双转义换行符。"""
    s = (code or "").strip()
    if s.startswith("```"):
        lines = s.splitlines()
        if lines and lines[0].lstrip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        s = "\n".join(lines).strip()
    if "\n" not in s and "\\n" in s:
        try:
            ast.parse(s)
        except SyntaxError:
            cand = s.replace("\\n", "\n").replace("\\t", "\t")
            try:
                ast.parse(cand)
                s = cand
            except SyntaxError:
                pass
    return s


def _auto_display_last_expr(code: str) -> str:
    """
    Jupyter 风格末行表达式自动打印（AST 改写）：
    若脚本最后一条语句是裸表达式（例如 `metrics_mean` 或 `data_integrity, metrics_mean, metric_changes`），
    自动捕获并打印输出，避免本地模型按 Notebook 习惯省略 print() 导致 stdout 为空进而产生幻觉。
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code
    if not tree.body or not isinstance(tree.body[-1], ast.Expr):
        return code
    last_val = tree.body[-1].value
    # 若已经是 print(...) 或绘图保存等副作用调用，不重复打印 None
    if isinstance(last_val, ast.Call):
        fn = last_val.func
        if isinstance(fn, ast.Name) and fn.id in {"print", "save_csv_bom", "save_latex_table"}:
            return code
        if isinstance(fn, ast.Attribute) and fn.attr in {"savefig", "tight_layout", "close", "show", "to_csv", "to_excel"}:
            return code
    lines = code.splitlines()
    start_ln = tree.body[-1].lineno - 1
    end_ln = getattr(tree.body[-1], "end_lineno", tree.body[-1].lineno)
    expr_src = "\n".join(lines[start_ln:end_ln]).strip()
    if not expr_src:
        return code
    prefix = "\n".join(lines[:start_ln])
    wrapped = (
        f"__wp_last_val__ = ({expr_src})\n"
        "if __wp_last_val__ is not None:\n"
        "    if isinstance(__wp_last_val__, tuple):\n"
        "        for __wp_i__, __wp_item__ in enumerate(__wp_last_val__, 1):\n"
        "            print(f'--- Output {__wp_i__} ---')\n"
        "            print(__wp_item__)\n"
        "    else:\n"
        "        print(__wp_last_val__)\n"
    )
    return (prefix + "\n" + wrapped).lstrip("\n")


def run_codeact_python(
    code: str,
    workspace_dir: Path,
    artifacts_dir: Path,
    timeout_sec: Optional[int] = None,
) -> Dict[str, Any]:
    """在受控沙箱中执行 Python 代码，返回 stdout/stderr 与本次新生成的交付产物清单。"""
    workspace_dir = Path(workspace_dir).resolve()
    artifacts_dir = Path(artifacts_dir).resolve()
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    code = _clean_llm_code(code)
    if not code:
        return {
            "ok": False,
            "blocked": False,
            "stdout": "",
            "stderr": "参数错误：未提供可执行的 Python 代码（`code` 参数为空）。请使用正确的参数名 `code` 传入完整 Python 脚本并打印关键结果。",
            "created_artifacts": [],
        }

    ok, reason = audit_python_code(code)
    if not ok:
        return {
            "ok": False,
            "blocked": True,
            "stdout": "",
            "stderr": reason,
            "created_artifacts": [],
        }

    exec_code = _auto_display_last_expr(code)

    # 记录执行前产物快照（按文件名+mtime）
    before = {p.name: p.stat().st_mtime_ns for p in artifacts_dir.iterdir() if p.is_file()}

    full_script = _build_preamble(workspace_dir, artifacts_dir) + "\n# --- Agent CodeAct Script ---\n" + exec_code + "\n"
    with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
        tf.write(full_script)
        script_path = Path(tf.name)

    try:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(workspace_dir),
            env=_build_safe_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec or LIMITS.codeact_timeout_sec,
        )
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        success = proc.returncode == 0
        if not success and "agg function failed" in stderr and "groupby" in stderr:
            stderr += "\n[Pandas 2.x 提示] groupby().mean() 在 Pandas 2.x 中要求显式选择数值列或传入 numeric_only=True（例如 df.groupby('config')[['MOTA','IDF1','IDSW','FPS']].mean()）。"
    except subprocess.TimeoutExpired:
        stdout = ""
        stderr = f"沙箱超时：代码运行超过 {timeout_sec or LIMITS.codeact_timeout_sec} 秒被强制终止，请优化循环或缩小数据范围。"
        success = False
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except Exception:
            pass

    created: List[str] = []
    for p in sorted(artifacts_dir.iterdir()):
        if not p.is_file() or p.name.startswith("."):
            continue
        if p.name not in before or p.stat().st_mtime_ns != before[p.name]:
            created.append(p.name)

    return {
        "ok": success,
        "blocked": False,
        "stdout": stdout[:8000],
        "stderr": stderr[-3500:] if len(stderr) > 3500 else stderr,
        "created_artifacts": created,
    }
