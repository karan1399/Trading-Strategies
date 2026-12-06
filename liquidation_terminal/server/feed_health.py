"""Coverage of requested upstream feeds, not a claim that zero events occurred."""
from typing import Any, Dict, Mapping, Optional


def summarize_feed_health(sources: Mapping[str, Optional[str]], *, usable: Optional[bool] = None) -> Dict[str, Any]:
    """None means a validated response, including a legitimately empty event list.

    ``usable`` can require a matched trade/book venue rather than unrelated
    successes. A transport success or old archive alone is not live coverage.
    """
    healthy = sum(error is None for error in sources.values())
    available = healthy > 0 if usable is None else healthy > 0 and usable
    degraded = not available or healthy < len(sources)
    result: Dict[str, Any] = {
        "available": available,
        "degraded": degraded,
        "sourceHealth": {name: {"available": error is None, **({"error": str(error)[:240]} if error else {})}
                         for name, error in sources.items()},
    }
    if degraded:
        result["reason"] = ("Partial upstream coverage" if available else "Market feed unavailable") + \
            f" ({healthy}/{len(sources)} requested sources responding)"
    return result
