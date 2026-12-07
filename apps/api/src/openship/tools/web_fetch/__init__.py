"""Format-agnostic public web-fetch capability."""

from src.openship.tools.web_fetch.contracts import (
    WebFetchArguments,
    WebFetchEnvelope,
    WebFetchObservation,
)
from src.openship.tools.web_fetch.tool import web_fetch

__all__ = [
    "WebFetchArguments",
    "WebFetchEnvelope",
    "WebFetchObservation",
    "web_fetch",
]
