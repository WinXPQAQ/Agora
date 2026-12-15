"""Plain-text rendering for the QQ and WeChat bridges."""
import re


def strip_markdown(text: str) -> str:
    """Make Markdown replies crisp and clean in chat bubbles."""
    s = text.strip()
    # Turn markdown links [label](url) into readable label (url) unless file://
    s = re.sub(r"\[([^\]]+)\]\(file://[^)]+\)", r"\1", s)
    s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"\1 (\2)", s)
    # Remove heading hashes and excessive bold markers
    s = re.sub(r"^#{1,6}\s+", "", s, flags=re.MULTILINE)
    s = s.replace("**", "")
    return s.strip()


def split_chunks(text: str, limit: int = 1600) -> list[str]:
    """Prefer line breaks, but bound even a long line following a short one."""
    chunks = []
    start = 0
    while start < len(text):
        end = start + limit
        if end < len(text):
            newline = text.rfind("\n", start + 1, end + 1)
            # Do not send a bare title when the next paragraph spans multiple chunks.
            if newline - start >= limit // 2 and newline > start:
                end = newline
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        start = end
    return chunks
