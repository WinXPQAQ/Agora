"""HQ-specific inspection policy, shared by turn startup and the idle watchdog."""
import logging
import os

_LIMIT = "AI_CORP_MAX_CODEX_COMPACTIONS"


def codex_compaction_limit() -> int:
    """Drop invalid overrides before the shared guard's import-time int() conversion."""
    value = os.getenv(_LIMIT)
    if value is not None:
        try:
            if (limit := int(value)) > 0:
                return limit
        except ValueError:
            pass
        os.environ.pop(_LIMIT, None)
        logging.getLogger(__name__).warning("Invalid %s ignored, HQ defaults to 3", _LIMIT)
    return 3


def inspect_native_session(guard, provider, session_id, *, state_home=""):
    options = {"state_home": state_home} if state_home else {}
    if provider == "codex":
        # Override only HQ's calls. Other consumers of the shared guard retain its default.
        options["max_codex_compactions"] = codex_compaction_limit()
    return guard.inspect_native_session(provider, session_id, **options)
