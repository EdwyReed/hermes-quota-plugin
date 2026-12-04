"""Profile-local configuration discovery only; never inference or account guesses.

Groq documents org/project limits in Console and response headers. No public
read-only account remaining-quota endpoint has been verified. This adapter does
not claim to collect dispatches or personal remaining from published plan tables.
"""
from urllib.parse import urlsplit
from .base import QuotaResult, QuotaWindow, WindowEvidence, build_unavailable
from .registry import register


@register("groq")
def fetch_groq() -> QuotaResult:
    try:
        from hermes_cli.config import load_config_readonly
        from hermes_cli.runtime_provider_custom import _get_named_custom_provider
        entry = _get_named_custom_provider("custom:groq", config=load_config_readonly(),
                                           resolve_credentials=False)
        if not entry:
            return build_unavailable("Groq", "no-credentials", ["No custom:groq endpoint configured in this profile."])
        url = urlsplit(str(entry.get("base_url") or ""))
        if (url.scheme != "https" or url.hostname != "api.groq.com"
                or url.port not in (None, 443) or url.username or url.password
                or url.path.rstrip("/") != "/openai/v1" or url.query or url.fragment):
            return build_unavailable("Groq", "config-invalid", ["custom:groq does not point to the official Groq endpoint."])
        return QuotaResult(label="Groq", windows=[QuotaWindow(label="Quota unknown",
            evidence=WindowEvidence(source="custom:groq · profile-local config",
                unknown_reason="No read-only account quota endpoint verified; response headers not observed"))],
            details=["Remaining quota unknown; no read-only account quota endpoint verified.",
                     "Source: custom:groq in this profile. No dispatch collector installed; local usage unknown.",
                     "Personal limits: https://console.groq.com/settings/limits",
                     "Reference: https://console.groq.com/docs/rate-limits"])
    except Exception:
        return build_unavailable("Groq", "config-unavailable", ["Profile-local Groq configuration could not be read."])
