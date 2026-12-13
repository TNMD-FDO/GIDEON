"""Approximate word bounds for Legal's search windows."""

from decimal import ROUND_HALF_UP, Decimal
from typing import Final

# exempt: the corpus chunks' 10th percentile, used to estimate words in the refusal.
CHARACTERS_PER_TOKEN: Final = Decimal("3.3")
CHARACTERS_PER_TOKEN_REPOSITORY: Final = "Qwen/Qwen3-Embedding-8B"

# The served windows restated from models.lock, which the API image does not read: each row gives a
# repository's max-model-len in tokens and its tokenizer.json digest.
EMBEDDER_WINDOWS: Final = {
    CHARACTERS_PER_TOKEN_REPOSITORY: (
        8_192,
        "sha256:83cdf8c3a34f68862319cb1810ee7b1e2c0a44e0864ae930194ddb76bb7feb8d",
    ),
    "Qwen/Qwen3-Embedding-0.6B": (
        4_096,
        "sha256:def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a",
    ),
}
RERANKER_WINDOW: Final = (
    "Qwen/Qwen3-Reranker-4B",
    8_192,
    "sha256:aeb13307a71acd8fe81861d94ad54ab689df773318809eed3cbe794b4492dae4",
)
# The largest chunk any indexing pipeline writes, restated since the API image mounts no worker code.
CHUNK_MAXIMUM: Final = 1_024

# exempt: a token allowance for the instructed query wrapper and the appended end token.
EMBEDDER_ALLOWANCE: Final = 64
EMBEDDER_PROMPT_SHA256: Final = "40e244d147a850e4ba345704ec1a98ca7b5f2b88035851f287027741ac984aec"
# exempt: a token allowance for the rendered score prompt around the query and passage.
RERANKER_ALLOWANCE: Final = 128
RERANKER_PROMPT_SHA256: Final = "773a931bf0862e5d04fea946463fd59a1aed928e0da00c0e18b33e676b671970"

# exempt: an assumed average word length for the estimate in the refusal.
CHARACTERS_PER_WORD: Final = 6
# exempt: the display precision of the approximate word count.
ROUNDING_STEP: Final = 500


def calculate_bound(
    embedder_window: int, reranker_window: int | None, chunk_maximum: int
) -> int:
    """Convert the available message tokens to words, rounded half up."""

    tokens = embedder_window - EMBEDDER_ALLOWANCE
    if reranker_window is not None:
        tokens = min(tokens, reranker_window - chunk_maximum - RERANKER_ALLOWANCE)
    words = tokens * CHARACTERS_PER_TOKEN / CHARACTERS_PER_WORD
    steps = (words / ROUNDING_STEP).to_integral_value(rounding=ROUND_HALF_UP)
    bound = int(steps) * ROUNDING_STEP
    if bound < ROUNDING_STEP:
        raise ValueError(f"{bound} < {ROUNDING_STEP}")
    return bound


def message_bound(embed_repository: str, stage2: bool) -> int:
    """Return the word bound for a served embedder and the effective rerank switch."""

    try:
        embedder_window, _ = EMBEDDER_WINDOWS[embed_repository]
    except KeyError:
        raise ValueError(embed_repository) from None
    _, reranker_window, _ = RERANKER_WINDOW
    return calculate_bound(embedder_window, reranker_window if stage2 else None, CHUNK_MAXIMUM)
