"""Sentence embeddings, for semantic memory search.

Models run locally on CPU: no API call, nothing leaves the machine. They're downloaded on first use.

- EmbeddingGemma 2 (default): Google's multimodal embedding model, of which only the text part (270M parameters) is
  loaded, as ONNX (8-bit, ~315 MB, in ~/.cache/huggingface). Multilingual, 768 dimensions. Better at finding a memory
  that shares no word with the message ("road exam" → "failed their driving test").
- Any fastembed model, e.g. paraphrase-multilingual-MiniLM-L12-v2 (~220 MB, 384 dimensions), the previous default.

Similarities aren't comparable from one model to another: each embedder carries thresholds calibrated for it.
"""

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Protocol

import numpy as np
import numpy.typing as npt

if TYPE_CHECKING:
    from fastembed import TextEmbedding

Vector = npt.NDArray[np.float32]
Role = Literal["query", "document"]
"""Searches embed what they look for as a query, and memories as documents: some models encode them differently."""

GEMMA_MODEL = "google/embeddinggemma-2"
MINILM_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
DEFAULT_MODEL = GEMMA_MODEL


class Embedder(Protocol):
    name: str
    """Identifies the vector space: stored embeddings are recomputed when it changes."""
    relevance_threshold: float
    """Similarity above which a memory is relevant to a message (calibrated for this model)."""
    duplicate_threshold: float
    """Similarity above which an existing memory may say the same thing as a new one (calibrated for this model)."""

    async def embed(self, texts: Sequence[str], role: Role = "document") -> list[Vector]:
        """One unit-length vector per text, so that a dot product is a cosine similarity."""
        ...


def make_embedder(model_name: str = DEFAULT_MODEL) -> Embedder:
    if model_name.rstrip("/").split("/")[-1].lower() in ("embeddinggemma-2", "embeddinggemma-2-onnx"):
        return GemmaEmbedder()
    return FastEmbedder(model_name)


class FastEmbedder:
    """A fastembed model. Roles are ignored: these models encode queries and documents alike."""

    relevance_threshold = 0.28
    duplicate_threshold = 0.35  # both calibrated on paraphrase-multilingual-MiniLM-L12-v2

    def __init__(self, model_name: str = MINILM_MODEL, cache_dir: Path | None = None) -> None:
        self.name = model_name
        self._cache_dir = cache_dir or Path.home() / ".cache" / "fastembed"
        self._model: TextEmbedding | None = None
        self._lock = asyncio.Lock()  # one model load, and one inference at a time

    async def embed(self, texts: Sequence[str], role: Role = "document") -> list[Vector]:
        if not texts:
            return []
        async with self._lock:
            return await asyncio.to_thread(self._embed, list(texts))

    def _embed(self, texts: list[str]) -> list[Vector]:
        if self._model is None:
            from fastembed import TextEmbedding  # slow import: only when actually needed

            self._model = TextEmbedding(self.name, cache_dir=str(self._cache_dir))
        return [normalize(np.asarray(vector, dtype=np.float32)) for vector in self._model.embed(texts)]


# Everyday sentences about nothing in particular. EmbeddingGemma 2 puts all texts in a narrow cone (any two score
# ~0.6), which leaves little room between related and unrelated. Subtracting the mean of these sentences removes
# that shared direction and spreads similarities out (unrelated ≈ 0.1 to 0.25, related ≈ 0.3 to 0.7).
_GENERIC_SENTENCES = """\
The meeting was moved to the afternoon.|Il pleut depuis ce matin.|The train arrives at platform 4.
She bought bread at the bakery.|The report is due on Friday.|Les enfants jouent dans le parc.|He forgot his umbrella.
The museum opens at nine.|We watched a movie last night.|The coffee machine is broken.|Le chat dort sur le canapé.
They are painting the kitchen.|The bus was late again.|I need to call the bank.|The garden needs watering.
Prices went up this year.|The concert was sold out.|He runs every morning.|La réunion est annulée.
The printer is out of paper.|Our team won the match.|She is learning the piano.|The soup is too salty.
The flight was delayed by an hour.|We moved the sofa to the other room.|Le magasin ferme à 19h.
The phone battery died.|He likes spicy food.|The library is closed on Sundays.|It snowed in the mountains.""".replace(
    "\n", "|"
).split("|")


class GemmaEmbedder:
    """EmbeddingGemma 2's text model, run with ONNX Runtime (the vision and audio encoders are never downloaded)."""

    name = GEMMA_MODEL
    relevance_threshold = 0.26
    duplicate_threshold = 0.33  # both calibrated with the centring below and the q8 weights

    _REPO = "onnx-community/embeddinggemma-2-ONNX"
    _PREFIXES: ClassVar[dict[Role, str]] = {
        "query": "task: search result | query: ",
        "document": "title: none | text: ",
    }
    _MAX_TOKENS = 1024

    def __init__(self, dtype: str = "quantized") -> None:
        self._model_file = f"onnx/model_{dtype}.onnx" if dtype != "fp32" else "onnx/model.onnx"
        self._session: Any = None
        self._tokenizer: Any = None
        self._means: dict[Role, Vector] = {}
        self._lock = asyncio.Lock()

    async def embed(self, texts: Sequence[str], role: Role = "document") -> list[Vector]:
        if not texts:
            return []
        async with self._lock:
            return await asyncio.to_thread(self._embed, list(texts), role)

    def _embed(self, texts: list[str], role: Role) -> list[Vector]:
        if self._session is None:
            self._load()
        vectors = self._raw([self._PREFIXES[role] + text for text in texts]) - self._means[role]
        return [normalize(vector) for vector in vectors.astype(np.float32)]

    def _load(self) -> None:
        import onnxruntime as ort  # type: ignore[import-untyped]  # slow imports: only when actually needed
        from huggingface_hub import hf_hub_download
        from tokenizers import Tokenizer

        model_path = hf_hub_download(self._REPO, self._model_file)
        hf_hub_download(self._REPO, f"{self._model_file}_data")  # the weights, next to the graph
        tokenizer = Tokenizer.from_file(hf_hub_download(self._REPO, "tokenizer.json"))
        tokenizer.enable_padding(pad_id=tokenizer.token_to_id("<pad>"), pad_token="<pad>")
        tokenizer.enable_truncation(self._MAX_TOKENS)
        self._tokenizer = tokenizer
        self._session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
        self._means = {
            role: self._raw([prefix + sentence for sentence in _GENERIC_SENTENCES]).mean(axis=0)
            for role, prefix in self._PREFIXES.items()
        }

    def _raw(self, texts: list[str]) -> npt.NDArray[np.float32]:
        encodings = self._tokenizer.encode_batch(texts)
        no_media = np.zeros((0, 512), dtype=np.float32)  # text only: the media inputs are empty
        feed = {
            "input_ids": np.array([e.ids for e in encodings], dtype=np.int64),
            "attention_mask": np.array([e.attention_mask for e in encodings], dtype=np.int64),
            "image_features": no_media,
            "video_features": no_media,
            "audio_features": no_media,
        }
        [embeddings] = self._session.run(["sentence_embedding"], feed)
        return np.asarray(embeddings, dtype=np.float32)


def normalize(vector: Vector) -> Vector:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def to_blob(vector: Vector) -> bytes:
    return np.asarray(vector, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> Vector:
    return np.frombuffer(blob, dtype=np.float32)
