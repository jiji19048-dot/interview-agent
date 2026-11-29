from functools import lru_cache
from pathlib import Path

from fastembed import TextEmbedding


MODEL_NAME = "BAAI/bge-small-zh-v1.5"


@lru_cache(maxsize=2)
def _load_model(cache_dir: str, local_only: bool = False) -> TextEmbedding:
    return TextEmbedding(model_name=MODEL_NAME, cache_dir=cache_dir, threads=2,
                         local_files_only=local_only)


class LocalEmbeddings:
    model_id = MODEL_NAME

    def __init__(self, cache_dir: Path, local_only: bool = False):
        self.cache_dir = str(cache_dir)
        self.local_only = local_only

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in _load_model(self.cache_dir, self.local_only).embed(texts, batch_size=32)]
