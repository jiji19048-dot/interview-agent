"""Keep the unit suite independent of downloaded embedding weights."""
import pytest


@pytest.fixture(autouse=True)
def no_implicit_embedding_downloads(monkeypatch):
    # Semantic retrieval tests inject explicit embedding providers. Other tests
    # exercise the supported BM25 fallback instead of downloading real weights.
    def unavailable(*args, **kwargs):
        raise RuntimeError('Unit tests do not download external embedding models')

    monkeypatch.setattr('app.search.embeddings._load_model', unavailable)
