"""
WorkPilot-Agent 全局配置中心：
集中管理路径、模型默认值、上下文压缩阈值、CodeAct 沙箱限制与支持的文件类型。
"""
import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# 国内网络环境下加速本地 BGE-small-zh ONNX 模型下载
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

DATA_DIR = PROJECT_ROOT / "data"
WORKSPACES_DIR = DATA_DIR / "workspaces"
DB_PATH = DATA_DIR / "workpilot.db"
SKILLS_DIR = PROJECT_ROOT / "skills"
LOGS_DIR = PROJECT_ROOT / "logs"
TRACES_DIR = LOGS_DIR / "traces"
EVAL_DIR = PROJECT_ROOT / "eval"

for _d in (DATA_DIR, WORKSPACES_DIR, LOGS_DIR, TRACES_DIR, EVAL_DIR):
    _d.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class AgentLimits:
    max_steps: int = 18
    subagent_max_steps: int = 7
    token_budget: int = 185000
    compress_threshold_tokens: int = 20000
    offload_char_threshold: int = 6000
    codeact_timeout_sec: int = 40
    mcp_call_timeout_sec: int = 35
    max_upload_file_mb: int = 96


LIMITS = AgentLimits()

# 允许解析与索引的工作区文件扩展名
DOC_EXTS = {".docx", ".pdf", ".md", ".txt", ".tex", ".bib", ".log", ".json", ".yaml", ".yml"}
DATA_EXTS = {".csv", ".xlsx", ".xls", ".tsv"}
CODE_EXTS = {".py", ".cpp", ".cc", ".cxx", ".c", ".h", ".hpp", ".js", ".ts", ".sql", ".sh", ".cmake"}
SUPPORTED_EXTS = DOC_EXTS | DATA_EXTS | CODE_EXTS

IGNORED_DIRS = {
    ".git", ".svn", ".idea", ".vscode", "__pycache__", "node_modules",
    ".venv", "venv", ".pytest_cache", ".workpilot_index", "build", "dist",
}

DEFAULT_EMBED_MODEL = os.environ.get("WORKPILOT_EMBED_MODEL", "BAAI/bge-small-zh-v1.5")
DEFAULT_ENV_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
DEFAULT_ENV_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
DEFAULT_ENV_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-flash").strip()
