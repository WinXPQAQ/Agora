import re

CORE_AGENT_IDS = frozenset({"master", "gpt-agora"})
CORE_AGENT_NAMES = frozenset({"Agora", "GPT_Agora"})
TRIPLE_NAME = re.compile(r"^([^\s_]+)_([^\s_]+)_([^\s_]+)$")


def agent_display_name(name: str, agent_id: str | None = None) -> str:
    """Return the user-facing chosen name for `{model}_{project}_{alias}` agents."""
    if not name:
        return ""
    if agent_id in CORE_AGENT_IDS or name in CORE_AGENT_NAMES:
        return name
    match = TRIPLE_NAME.fullmatch(name)
    return match.group(3) if match else name


def agent_mention_keys(agent_id: str, name: str) -> set[str]:
    """Return case-insensitive keys that identify an agent in `@mention` syntax."""
    keys = set()
    if agent_id:
        keys.add(agent_id.casefold())
    if name:
        keys.add(name.casefold())
        display = agent_display_name(name, agent_id)
        if display:
            keys.add(display.casefold())
    return keys
