import hashlib
import math


class HashEmbedding:
    """Deterministic offline fallback; production can inject a BGE/API provider."""

    def __init__(self, dimensions: int = 32):
        self.dimensions = dimensions

    def embed(self, text: str) -> list[float]:
        values = [0.0] * self.dimensions
        tokens = [text[i:i + 2].casefold() for i in range(max(0, len(text) - 1))] or [text.casefold()]
        for token in tokens:
            digest = hashlib.sha256(token.encode('utf-8')).digest()
            index = int.from_bytes(digest[:2], 'big') % self.dimensions
            values[index] += 1.0
        norm = math.sqrt(sum(v * v for v in values)) or 1.0
        return [v / norm for v in values]


class AdaptiveEmbedding:
    """Use the configured embedding endpoint when available, with an offline fallback."""

    def __init__(self, model_getter, fallback=None):
        self.model_getter = model_getter
        self.fallback = fallback or HashEmbedding()

    def embed(self, text: str) -> list[float]:
        model = self.model_getter()
        embed = getattr(model, 'embed', None) if model is not None else None
        if callable(embed):
            try:
                from app.llm.metering import meter_external_call
                values = meter_external_call(len(text.encode('utf-8')), embed, text,
                                             model=getattr(model, 'embedding_model', 'embedding'))
                if isinstance(values, list) and values and all(isinstance(value, (int, float)) for value in values):
                    return [float(value) for value in values]
            except (RuntimeError, ValueError):
                pass
        return self.fallback.embed(text)


def cosine(left: list[float], right: list[float]) -> float:
    if not left or not right or len(left) != len(right):
        return 0.0
    denominator = math.sqrt(sum(a * a for a in left)) * math.sqrt(sum(b * b for b in right)) or 1
    return sum(a * b for a, b in zip(left, right)) / denominator
