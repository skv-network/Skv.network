"""SKV v4.5 — Embeddings via FastEmbed (lightweight)"""
import os

_model = None
_MODEL_CACHE = "/data/skv/models"


def get_model():
    global _model
    if _model is None:
        if os.environ.get("SKV_NO_LOCAL_EMBEDDER", "").strip().lower() in ("1", "true", "yes", "on"):
            raise RuntimeError("SKV_NO_LOCAL_EMBEDDER=1: local bge model disabled")
        from fastembed import TextEmbedding
        os.makedirs(_MODEL_CACHE, exist_ok=True)
        threads = int(os.environ.get("SKV_EMBED_THREADS") or 2)
        _model = TextEmbedding(model_name="BAAI/bge-base-en-v1.5", cache_dir=_MODEL_CACHE, threads=threads)
    return _model


def get_embedding(text: str) -> list:
    model = get_model()
    return list(model.embed([text]))[0].tolist()


def get_embedding_cached(text: str) -> list:
    return get_embedding(text)
