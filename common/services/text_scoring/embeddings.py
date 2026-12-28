"""The embedding model: one multilingual model for every language, run in
this process on the CPU.

Its files are downloaded once, pinned to a revision so scores can't change
by themselves, to GRADING_MODEL_DIR (`scripts.py grading:download` does it
ahead of time). Loading happens in a thread, begun when the API or the worker
starts (`preload`) or by the first caller, and callers wait only so long:
grading falls back to a person rather than hold up a respondent.
"""

import threading
import time
from functools import lru_cache
from typing import Optional

from loguru import logger

from config import GradingEnv

from .normalise import normalise

MODEL_REPO = "Xenova/paraphrase-multilingual-MiniLM-L12-v2"
MODEL_REVISION = "2c4055b12046f11709e9df2c122e59ffbdc2f900"
MODEL_FILE = "onnx/model_quantized.onnx"
MODEL_NAME = "cx-multilingual-minilm-int8"
MODEL_DIM = 384
_FILES = [MODEL_FILE, "config.json", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"]


class ModelUnavailable(Exception):
    """The model can't be used right now; the answer needs a person."""


_lock = threading.Lock()
_model = None
_loader: Optional[threading.Thread] = None
_started_at = 0.0
_asked_at: Optional[float] = None  # when an answer first needed the model that is loading
_failed_at: Optional[float] = None


def download(*, local_only: bool = False) -> str:
    """The folder with the model's files, downloaded when they aren't there."""
    from huggingface_hub import snapshot_download

    return snapshot_download(
        MODEL_REPO, revision=MODEL_REVISION, allow_patterns=_FILES,
        cache_dir=GradingEnv.GRADING_MODEL_DIR, local_files_only=local_only,
    )


def _build():
    from fastembed import TextEmbedding
    from fastembed.common.model_description import ModelSource, PoolingType

    path = download()  # makes no download when every file is there
    if MODEL_NAME not in {m["model"] for m in TextEmbedding.list_supported_models()}:
        TextEmbedding.add_custom_model(
            model=MODEL_NAME, pooling=PoolingType.MEAN, normalization=True, dim=MODEL_DIM,
            sources=ModelSource(hf=MODEL_REPO), model_file=MODEL_FILE,
        )
    return TextEmbedding(MODEL_NAME, specific_model_path=path, threads=GradingEnv.GRADING_MODEL_THREADS)


def _load() -> None:
    global _model, _failed_at
    started = time.monotonic()
    try:
        _model = _build()
        logger.info("grading model ready in {:.1f}s", time.monotonic() - started)
    except Exception as e:
        _failed_at = time.monotonic()
        logger.error("grading model failed to load: {}", e)


def _start() -> Optional[threading.Thread]:
    """The thread that loads the model, started if there is none. Raises
    ModelUnavailable soon after a failure."""
    global _loader, _started_at, _asked_at, _failed_at
    with _lock:
        if _failed_at is not None and time.monotonic() - _failed_at < GradingEnv.GRADING_MODEL_RETRY_SECONDS:
            raise ModelUnavailable("failed to load a moment ago")
        if _model is None and (_loader is None or not _loader.is_alive()):
            _failed_at = None
            _started_at, _asked_at = time.monotonic(), None
            _loader = threading.Thread(target=_load, name="grading-model", daemon=True)
            _loader.start()
        return _loader


def preload() -> None:
    """Loads the model in the background, for a process that has just started:
    the first written answer after a restart would wait for it in vain. Returns
    at once. A little later, so that the request a new instance was started for
    (Vercel) comes first: loading keeps a CPU busy."""
    delay = GradingEnv.GRADING_MODEL_PRELOAD_DELAY_SECONDS
    if not GradingEnv.GRADING_MODEL_ENABLED or delay < 0:
        return

    def later() -> None:
        try:
            if _model is None:
                _start()
        except ModelUnavailable:
            pass  # an answer asked for it meanwhile, and it failed: logged

    timer = threading.Timer(delay, later)
    timer.daemon = True
    timer.start()


def state() -> str:
    """off, ready, loading, stuck (loading far too long), failed or not_loaded:
    for the health page."""
    if not GradingEnv.GRADING_MODEL_ENABLED:
        return "off"
    if _model is not None:
        return "ready"
    if _loader is not None and _loader.is_alive():
        return "loading" if time.monotonic() - _started_at < 300 else "stuck"
    return "failed" if _failed_at is not None else "not_loaded"


def _get():
    global _asked_at
    if _model is not None:
        return _model
    if not GradingEnv.GRADING_MODEL_ENABLED:
        raise ModelUnavailable("switched off")
    loader = _start()
    # counted from the first answer that needed it, so a form with many
    # written answers waits once, not once for each
    if _asked_at is None:
        _asked_at = time.monotonic()
    left = _asked_at + GradingEnv.GRADING_MODEL_WAIT_SECONDS - time.monotonic()
    if loader is not None and left > 0:
        loader.join(left)
    if _model is None:
        raise ModelUnavailable("not loaded in time")
    return _model


def _vector(text: str):
    """Unit vector of already normalised text."""
    vector = next(iter(_get().embed([text])))
    norm = float((vector @ vector) ** 0.5)
    return vector / norm if norm else vector


@lru_cache(maxsize=512)
def _reference_vector(text: str):
    # references repeat: every answer to a question, every regrade
    return _vector(text)


def similarity(answer: str, reference: str) -> float:
    """0.0-1.0 cosine similarity of what the two texts mean (negative is 0).
    Raises ModelUnavailable."""
    answer, reference = normalise(answer).strip(), normalise(reference).strip()
    if not answer or not reference:
        return 0.0
    try:
        return min(1.0, max(0.0, float(_vector(answer) @ _reference_vector(reference))))
    except ModelUnavailable:
        raise
    except Exception as e:
        logger.exception("the grading model failed on an answer")
        raise ModelUnavailable(str(e)) from e
