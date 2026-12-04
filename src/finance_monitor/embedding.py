"""新聞標題的文字向量，事件聚類用（spec「LLM 事件抽取」：聚類不用 LLM）。

用 fastembed 在本機 CPU 跑 BAAI/bge-small-en-v1.5（384 維，約 70MB，第一次使用時下載到
data/models/）。新聞是英文，用英文模型；向量正規化成單位長度，內積就是餘弦相似度。
資料庫存 float32 位元組（articles.embedding）。換模型時舊向量不能和新向量比較，要全部重算。
"""

import os

import numpy as np

from finance_monitor.config import ROOT
from finance_monitor.ingest.news import strip_site_suffix

MODEL_NAME = "BAAI/bge-small-en-v1.5"
DIM = 384
CACHE_DIR = ROOT / "data" / "models"


def embedding_text(title: str) -> str:
    """去掉標題尾端的站名：同一則通訊社稿在不同網站的標題只差在站名。"""
    return strip_site_suffix(title)


def to_bytes(vector: np.ndarray) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def from_bytes(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype=np.float32)


def normalize(matrix: np.ndarray) -> np.ndarray:
    matrix = np.asarray(matrix, dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=-1, keepdims=True)
    return matrix / np.where(norms == 0, 1, norms)


class Embedder:
    """模型在第一次 embed 時才載入（載入約需數秒）。"""

    def __init__(self, model_name: str = MODEL_NAME) -> None:
        self.model_name = model_name
        self._model = None

    def embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.zeros((0, DIM), dtype=np.float32)
        if self._model is None:
            # Windows 沒開開發人員模式時 huggingface_hub 不能建 symlink，會改用複製並發警告
            os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
            from fastembed import TextEmbedding

            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            # 關掉 onnxruntime 的 CPU 記憶體池：標題長度不一，每遇到新的輸入形狀記憶體池就再長，
            # 回補幾十萬則時會長到 10 GB 以上（2026-12-04 實測）；關掉後速度差不多
            self._model = TextEmbedding(
                self.model_name, cache_dir=str(CACHE_DIR), enable_cpu_mem_arena=False
            )
        return normalize(np.array(list(self._model.embed(texts))))
