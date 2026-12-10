"""MaxAEO: query ChatGPT, Perplexity, Gemini, Google AI Mode, DeepSeek, Doubao, Kimi and
other AI platforms through their real web apps; get the answer and cited sources."""

__version__ = "0.1.0"

from .client import (  # noqa: E402
    APIConnectionError,
    AuthenticationError,
    InsufficientCreditsError,
    MaxAEO,
    MaxAEOError,
    PlatformUnavailableError,
    RateLimitError,
    TaskNotFoundError,
    mentions,
)

__all__ = [
    "MaxAEO", "mentions", "MaxAEOError", "AuthenticationError", "InsufficientCreditsError",
    "RateLimitError", "PlatformUnavailableError", "TaskNotFoundError", "APIConnectionError",
    "__version__",
]
