"""No network or credential access: read the native profile-local ledger only."""
from .base import LocalRequests, QuotaResult, build_unavailable
from .registry import register


@register("nvidia")
def fetch_nvidia() -> QuotaResult:
    try:
        from agent.http_attempts import Ledger
    except ImportError:
        return build_unavailable("NVIDIA · local HTTP", "native-observer-not-installed")
    try:
        facts = Ledger().snapshot()
        return QuotaResult(label="NVIDIA · local HTTP", local_requests=LocalRequests(**facts))
    except Exception:
        return build_unavailable("NVIDIA · local HTTP", "ledger-read-error",
                                 ["Local recording unavailable; counts unknown. No provider quota is inferred."])
