"""
本地向量化引擎：单例加载 BAAI/bge-small-zh-v1.5 (ONNX FastEmbed)，
纯 CPU 离线运行，无需远程 Embedding API 费用，兼顾中英文科研术语与中文文档语义检索。
"""
import threading
from typing import List, Optional
import numpy as np

from src.config import DEFAULT_EMBED_MODEL

_LOCK = threading.Lock()
_EMBEDDER_INSTANCE: Optional["LocalEmbedder"] = None


class LocalEmbedder:
    def __init__(self, model_name: str = DEFAULT_EMBED_MODEL):
        from fastembed import TextEmbedding

        self.model_name = model_name
        self._model = TextEmbedding(model_name=model_name)

    def embed(self, texts: List[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, 512), dtype=np.float32)
        vecs = list(self._model.embed(texts))
        arr = np.asarray(vecs, dtype=np.float32)
        norms = np.linalg.norm(arr, axis=1, keepdims=True)
        norms = np.where(norms == 0, 1.0, norms)
        return arr / norms


def get_embedder() -> LocalEmbedder:
    global _EMBEDDER_INSTANCE
    if _EMBEDDER_INSTANCE is None:
        with _LOCK:
            if _EMBEDDER_INSTANCE is None:
                _EMBEDDER_INSTANCE = LocalEmbedder()
    return _EMBEDDER_INSTANCE
