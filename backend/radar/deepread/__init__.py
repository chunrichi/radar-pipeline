"""Close reading (精读) agent: PydanticAI runtime + DeepSeek search + cache."""
from . import store  # noqa: F401
from .agent import DeepReadConfigError, model_name, stream_agent_events  # noqa: F401
from .prompts import PROMPT_VERSION  # noqa: F401
from .search import SearchError, get_search_client  # noqa: F401
from .service import (  # noqa: F401
    SearchRequestError,
    enabled,
    get_cached,
    render_visual,
    search_related,
    status,
    stream_deepread,
)
from .visual import (  # noqa: F401
    VisualError,
    VisualMissing,
    VisualNotWorthy,
    VisualRenderError,
    VisualUnavailable,
)

__all__ = [
    "DeepReadConfigError",
    "PROMPT_VERSION",
    "SearchError",
    "SearchRequestError",
    "VisualError",
    "VisualMissing",
    "VisualNotWorthy",
    "VisualRenderError",
    "VisualUnavailable",
    "enabled",
    "get_cached",
    "get_search_client",
    "model_name",
    "render_visual",
    "search_related",
    "status",
    "store",
    "stream_agent_events",
    "stream_deepread",
]
