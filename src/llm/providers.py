"""
多厂商 LLM 路由与在线连通性测试：
统一兼容所有 OpenAI Chat Completions 协议接口（DeepSeek / 通义千问 / 智谱 GLM / OpenAI / 本地 Ollama / 自定义）。
"""
import json
import time
import urllib.request
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse
from openai import OpenAI

VENDOR_PRESETS: Dict[str, Dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com",
        "models": ["deepseek-flash", "deepseek-chat", "deepseek-reasoner", "deepseek-v4-pro"],
        "requires_key": True,
    },
    "qwen": {
        "label": "通义千问 (DashScope)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "models": ["qwen-plus", "qwen-max", "qwen-turbo", "qwen2.5-coder-32b-instruct"],
        "requires_key": True,
    },
    "zhipu": {
        "label": "智谱 AI (GLM)",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "models": ["glm-4-plus", "glm-4-air", "glm-4-flash"],
        "requires_key": True,
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "models": ["gpt-4o-mini", "gpt-4o", "o3-mini"],
        "requires_key": True,
    },
    "ollama": {
        "label": "本地 Ollama (离线私有部署)",
        "base_url": "http://127.0.0.1:11434/v1",
        "models": ["qwen2.5:14b", "qwen3:8b"],
        "requires_key": False,
    },
    "custom": {
        "label": "自定义 OpenAI 兼容接口",
        "base_url": "https://api.example.com/v1",
        "models": ["custom-model"],
        "requires_key": True,
    },
}


def build_openai_client(provider: Dict[str, Any], timeout: float = 120.0) -> Tuple[OpenAI, str]:
    base_url = (provider.get("base_url") or "").strip()
    model = (provider.get("model") or "").strip()
    vendor = (provider.get("vendor") or "custom").strip().lower()
    api_key = (provider.get("api_key") or "").strip()
    if not api_key and vendor == "ollama":
        api_key = "ollama-local"
    if not base_url or not model:
        raise ValueError("当前模型配置缺少 Base URL 或模型 ID，请先在「模型设置」中完成配置。")
    if not api_key:
        raise ValueError("当前模型配置缺少 API Key，请在「模型设置」中填入有效密钥。")
    return OpenAI(api_key=api_key, base_url=base_url, timeout=timeout), model


def discover_upstream_models(base_url: str, api_key: str = "", vendor: str = "custom", timeout: float = 12.0) -> Dict[str, Any]:
    """
    自动从上游 OpenAI 兼容端点（GET /models）或 Ollama 原生端点（GET /api/tags）拉取可用模型 ID 列表，
    无需用户手动盲猜或背诵模型 ID。
    """
    t0 = time.perf_counter()
    url = (base_url or "").strip().rstrip("/")
    v = (vendor or "custom").strip().lower()
    key = (api_key or "").strip()
    if not url:
        return {"ok": False, "models": [], "latency_ms": 0, "error": "请先填写 API Base URL"}

    # 1) 优先调用标准 OpenAI 兼容 GET /models
    eff_key = key or ("ollama-local" if (v == "ollama" or "11434" in url or "127.0.0.1" in url or "localhost" in url) else "")
    first_err = ""
    if eff_key:
        try:
            client = OpenAI(api_key=eff_key, base_url=url, timeout=timeout)
            page = client.models.list()
            ids: List[str] = []
            for item in getattr(page, "data", []) or []:
                mid = str(getattr(item, "id", "") or "").strip()
                if mid and mid not in ids:
                    ids.append(mid)
            if ids:
                return {
                    "ok": True,
                    "models": sorted(ids),
                    "source": "openai_models_api",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                }
        except Exception as e:
            first_err = f"{type(e).__name__}: {e}"
    else:
        first_err = "该云端接口需要 API Key 才能查询上游模型列表"

    # 2) 若是 Ollama / 本地端点，自动回退查询 Ollama 原生 /api/tags
    if v == "ollama" or ":11434" in url:
        try:
            parsed = urlparse(url)
            tags_url = f"{parsed.scheme}://{parsed.netloc}/api/tags"
            with urllib.request.urlopen(tags_url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            ids = [str(m.get("name") or "").strip() for m in (data.get("models") or []) if m.get("name")]
            ids = list(dict.fromkeys(ids))
            if ids:
                return {
                    "ok": True,
                    "models": ids,
                    "source": "ollama_tags_api",
                    "latency_ms": int((time.perf_counter() - t0) * 1000),
                }
        except Exception as e2:
            first_err = first_err or f"{type(e2).__name__}: {e2}"

    return {
        "ok": False,
        "models": [],
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "error": first_err or "上游未返回可用模型列表",
    }


def test_provider_connection(base_url: str, api_key: str, model: str, vendor: str = "custom") -> Dict[str, Any]:
    t0 = time.perf_counter()
    try:
        client, model_name = build_openai_client(
            {"base_url": base_url, "api_key": api_key, "model": model, "vendor": vendor},
            timeout=25.0,
        )
        resp = client.chat.completions.create(
            model=model_name,
            messages=[{"role": "user", "content": "请仅回复 OK"}],
            max_tokens=12,
            temperature=0,
        )
        reply = (resp.choices[0].message.content or "").strip()
        return {
            "ok": True,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "reply": reply or "OK",
            "model": model_name,
        }
    except Exception as e:
        return {
            "ok": False,
            "latency_ms": int((time.perf_counter() - t0) * 1000),
            "error": f"{type(e).__name__}: {e}",
        }
