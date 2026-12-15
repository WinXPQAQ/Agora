import json
import os
import re
import time
from collections import deque
from itertools import islice

from .agent_names import agent_display_name
from .db import OK_REACTION, REACTION_FIELDS, REPLY_FIELDS, REPLY_JOIN
from .decision_authority import decision_authority, decision_guidance
from .presence import PEER_SELECT, available_for_handoff


MAX_AGENT_HOPS = 10
PEER_COLLABORATION = (
    f"员工间私聊会自动唤醒对方。普通频道通过 @真实名字 提及交接。同一链最多自动交接 {MAX_AGENT_HOPS} 轮。"
    "满额仍有分歧时先交总管 Agora 裁决，包括 Agora 自己参与的讨论。总管账号缺失或禁用时才直接转 Master 拍板台。"
    f"若已达成一致、验收通过或只需确认收到且无需继续交接，请用 hq-cli react --message-id <对方消息编号> --emoji {OK_REACTION} "
    "安静收尾（无需再发文字；若本轮仍有实质交付正文或 @同事 移交，正常输出正文即可，系统会完整保留并触发唤醒）。消息上已有自己的这个表态时，无需重复操作。"
)


def agent_instructions(db, agent_id):
    with db.connect() as connection:
        guidance = decision_guidance(decision_authority(connection, agent_id))
        colleagues = connection.execute(
            f"{PEER_SELECT} WHERE id != ? ORDER BY rowid", (agent_id,)
        ).fetchall()
    mentions, unavailable = [], []
    for row in colleagues:
        name = agent_display_name(row["name"], row["id"])
        if available_for_handoff(row):
            mentions.append(f"@{name}")
        else:
            unavailable.append(name)
    roster_hint = (
        f"\n同事间请直接用真实名字称呼与 @ 提及交接（{'、'.join(mentions)}）。"
        if mentions else ""
    )
    if unavailable:
        roster_hint += f"\n当前已下线/不可用（勿派活或 @ 唤醒）：{'、'.join(unavailable)}。"
    return f"{PEER_COLLABORATION}{roster_hint}\n{guidance}"


SENTENCE_BREAK = re.compile(r"\n+|(?<=[。！？；])\s*|(?<=[.!?;])\s+")
DECISION = re.compile(
    r"\b(?:decid(?:e|ed)|decision|approved|rejected|agreed|fixed|blocked|commit|merged|todo|verified)\b"
    r"|决定|结论|批准|拒绝|通过|修复|阻塞|提交|合并|待办|验证",
    re.IGNORECASE,
)
REFERENCE = re.compile(
    r"`[^`\n]{1,100}`"
    r"|(?<![\w./])(?:[~.]?/)?[\w.-]+(?:/[\w.-]+)+(?::\d+)?"
    r"|\b[\w-]+\.[a-z][a-z0-9]{0,7}\b(?::\d+)?"
    r"|\b[0-9a-f]{7,40}\b",
    re.IGNORECASE,
)


def env_limit(name, default, *, minimum=1):
    try:
        return max(minimum, int(os.environ.get(name, default)))
    except ValueError:
        return default


def clip(text, limit):
    if len(text) <= limit:
        return text
    if limit == 0:
        return ""
    return text[:limit - 1].rstrip() + "…"


def attachment_names(row):
    return [item["name"] for item in json.loads(row["attachments_json"]) if item.get("name")]


def reaction_labels(row):
    return "、".join(
        f"{agent_display_name(item['name'])} {item['emoji']}"
        for item in json.loads(row["reactions_json"])
    )


def render_message(row):
    attachments = ", ".join(attachment_names(row))
    suffix = f" [附件：{attachments}]" if attachments else ""
    reply_sender = agent_display_name(row["reply_sender"]) if row["reply_sender"] is not None else None
    quote = f"[回复 {reply_sender}: {row['reply_snippet']}] " if reply_sender is not None else ""
    labels = reaction_labels(row)
    feedback = f" [表态 {labels}]" if labels else ""
    sender = agent_display_name(row["sender_name"])
    return f"[#{row['id']}] {sender}{feedback}: {quote}{row['content_md']}{suffix}"


def render_recent(rows, max_chars, render=render_message):
    """Keep a contiguous suffix, sharing the budget if the newest two overflow it."""
    newest = [render(row) for row in rows[:2]]
    if len(newest) == 2 and len(newest[0]) + len(newest[1]) + 2 > max_chars:
        space = max_chars - 2
        newest_limit = max(space // 2, space - len(newest[1]))
        older_limit = max(space - newest_limit, space - len(newest[0]))
        newest = [clip(newest[0], newest_limit), clip(newest[1], older_limit)]
    elif len(newest) == 1:
        newest[0] = clip(newest[0], max_chars)

    used = sum(map(len, newest)) + 2 * max(0, len(newest) - 1)
    for row in rows[2:]:
        rendered = render(row)
        if used + len(rendered) + 2 > max_chars:
            break
        newest.append(rendered)
        used += len(rendered) + 2
    return "\n\n".join(reversed(newest)), len(newest)


def references(text):
    seen = set()
    for match in REFERENCE.finditer(text):
        reference = match[0]
        if reference not in seen:
            seen.add(reference)
            yield reference


def summarize_message(row, max_chars):
    sender = clip(" ".join(agent_display_name(row["sender_name"]).split()), 60)
    prefix = f"- {sender}: "
    body_limit = max(0, min(260, max_chars) - len(prefix))
    content = row["content_md"]
    sentences = [" ".join(part.split()) for part in SENTENCE_BREAK.split(content)]
    sentences = [part for part in sentences if part and not part.startswith("```")]
    opening = sentences[0] if sentences else ""
    decision = next((part for part in reversed(sentences[1:]) if DECISION.search(part)), "")
    important_refs = ", ".join(islice(references(content), 5))
    attachments = ", ".join(" ".join(name.split()) for name in attachment_names(row)[:3])
    details = "；".join(part for part in (important_refs, f"附件：{attachments}" if attachments else "") if part)
    if not opening and not details:
        opening = "（空消息）"
    if details:
        details = clip(details, body_limit // 2 if opening else body_limit)
    text_limit = max(0, body_limit - len(details) - (3 if details and opening else 0))
    if decision and text_limit >= 8:
        opening_limit = min(len(opening), (text_limit - 1) // 2)
        opening = f"{clip(opening, opening_limit)} {clip(decision, text_limit - opening_limit - 1)}"
    else:
        opening = clip(opening, text_limit)
    body = " | ".join(part for part in (opening, details) if part)
    return clip(prefix + body, max_chars)


class Summary:
    def __init__(self, max_chars, text=""):
        self.lines = deque()
        self.length = 0
        self.max_chars = max_chars
        for line in text.splitlines():
            self.append(line)

    def append(self, line):
        line = clip(line, self.max_chars)
        self.length += len(line) + bool(self.lines)
        self.lines.append(line)
        while self.length > self.max_chars:
            self.length -= len(self.lines.popleft()) + 1

    def render(self):
        return "\n".join(self.lines)


def fold_messages(connection, summary, topic_id, after_id, before_id):
    rows = connection.execute("""
        SELECT id, sender_name, content_md, attachments_json FROM messages
        WHERE topic_id = ? AND status = 'done' AND id > ? AND id < ? ORDER BY id
    """, (topic_id, after_id, before_id))
    through = after_id
    for row in rows:
        summary.append(summarize_message(row, summary.max_chars))
        through = row["id"]
    return through


def build_topic_context(db, topic_id, before_message_id=None) -> dict:
    return build_prompt_history(db, topic_id, before_message_id)


def render_change(row):
    if row["include_body"]:
        return render_message(row)
    return f"[#{row['id']}] 当前表态：{reaction_labels(row) or '无'}"


def delta_history(connection, topic_id, seen_id, revision, last_id, last_output, max_chars, summary_max):
    # IDs find newly arrived messages. The change cursor also catches older
    # streaming placeholders that finished late and reactions on already seen IDs.
    rows = connection.execute(f"""
        WITH candidates(id, body, reactions) AS (
            SELECT id, 1, 0 FROM messages
            WHERE topic_id = :topic AND id > :seen AND id <= :last AND status = 'done'
            UNION ALL
            SELECT message_id, field = 'body', field = 'reactions' FROM context_message_changes
            WHERE topic_id = :topic AND revision > :revision AND message_id <= :last
        ), changes AS (
            SELECT id, max(body) AND id IS NOT :own AS include_body, max(reactions) AS reactions_changed
            FROM candidates GROUP BY id
        )
        SELECT m.id, m.sender_name, changes.include_body,
               CASE WHEN changes.include_body THEN substr(m.content_md, 1, :max_chars) ELSE '' END AS content_md,
               m.attachments_json, {REPLY_FIELDS}, {REACTION_FIELDS}
        FROM changes JOIN messages m ON m.id = changes.id {REPLY_JOIN}
        WHERE m.status = 'done' AND (changes.include_body OR changes.reactions_changed OR EXISTS (
            SELECT 1 FROM message_reactions r WHERE r.message_id = m.id
        ))
        ORDER BY m.id
    """, {"topic": topic_id, "seen": seen_id, "last": last_id, "revision": revision,
          "own": last_output, "max_chars": max_chars + 1})

    # Keep short updates verbatim, even when there are more than a full prompt's
    # recent-message limit. Only compact this delta if it outgrows its character budget.
    recent, size, total = deque(), 0, 0
    summary = Summary(summary_max)
    for row in rows:
        total += 1
        length = len(render_change(row))
        size += length + (2 if recent else 0)
        recent.append((row, length))
        while size > max_chars and len(recent) > 2:
            old, old_length = recent.popleft()
            size -= old_length + 2
            if old["include_body"]:
                labels = reaction_labels(old)
                feedback = f" [表态 {labels}]" if labels else ""
                summary.append(f"[#{old['id']}]{feedback} {summarize_message(old, summary_max)}")
            else:
                summary.append(render_change(old))
    text, count = render_recent([row for row, _ in reversed(recent)], max_chars, render_change)
    return {"summary": summary.render(), "recent_text": text, "recent_count": count,
            "total_count": total, "compressed_count": total - count}


def build_prompt_history(db, topic_id, before_message_id=None, *, last_seen_msg_id=None, last_revision=None,
                         last_output_msg_id=None) -> dict:
    """Read a full or incremental history together with the cursors for that exact snapshot."""
    recent_limit = env_limit("AGORA_CONTEXT_RECENT_LIMIT", 14, minimum=2)
    max_chars = env_limit("AGORA_CONTEXT_MAX_CHARS", 14000, minimum=4)
    summary_max = env_limit("AGORA_CONTEXT_SUMMARY_MAX_CHARS", 3200)
    cutoff = "" if before_message_id is None else "AND m.id < ?"
    params = (topic_id,) if before_message_id is None else (topic_id, before_message_id)
    result = {"summary": "", "compressed_count": 0, "recent_text": "", "recent_count": 0, "total_count": 0}
    update = None
    with db.connect() as connection:
        connection.execute("BEGIN")
        topic = connection.execute("""
            SELECT context_summary, summary_through_msg_id FROM topics WHERE id = ?
        """, (topic_id,)).fetchone()
        if topic is None:
            raise ValueError(f"Topic {topic_id} not found")
        last_id = connection.execute(f"""
            SELECT coalesce(max(m.id), 0) FROM messages m WHERE m.topic_id = ? {cutoff}
        """, params).fetchone()[0]
        revision = connection.execute("""
            SELECT coalesce((SELECT seq FROM sqlite_sequence WHERE name = 'context_message_changes'), 0)
        """).fetchone()[0]
        result.update(last_seen_msg_id=last_id, last_revision=revision)
        if last_seen_msg_id is not None and last_revision is not None:
            result.update(delta_history(connection, topic_id, last_seen_msg_id, last_revision, last_id,
                                        last_output_msg_id, max_chars, summary_max))
            return result
        total = connection.execute(f"""
            SELECT count(*) FROM messages m WHERE m.topic_id = ? AND m.status = 'done' {cutoff}
        """, params).fetchone()[0]
        rows = connection.execute(f"""
            SELECT m.id, m.sender_name, substr(m.content_md, 1, ?) AS content_md,
                   m.attachments_json, {REPLY_FIELDS}, {REACTION_FIELDS}
            FROM messages m {REPLY_JOIN}
            WHERE m.topic_id = ? AND m.status = 'done' {cutoff}
            ORDER BY m.id DESC LIMIT ?
        """, (max_chars + 1, *params, recent_limit)).fetchall()
        recent_text, recent_count = render_recent(rows, max_chars)
        result.update(total_count=total, recent_text=recent_text, recent_count=recent_count,
                      compressed_count=total - recent_count)
        if total == recent_count:
            return result

        oldest_recent_id = rows[recent_count - 1]["id"]
        stored_through = topic["summary_through_msg_id"]
        if stored_through >= oldest_recent_id:
            # An earlier cutoff or wider verbatim window can overlap the stored summary.
            summary = Summary(summary_max)
            fold_messages(connection, summary, topic_id, 0, oldest_recent_id)
        else:
            summary = Summary(summary_max, topic["context_summary"])
            pending = connection.execute("""
                SELECT id FROM messages WHERE topic_id = ? AND status = 'streaming'
                AND id > ? AND id < ? ORDER BY id LIMIT 1
            """, (topic_id, stored_through, oldest_recent_id)).fetchone()
            # A streaming turn may complete after newer rows. Keep its place in the summary.
            durable_boundary = pending["id"] if pending is not None else oldest_recent_id
            through = fold_messages(connection, summary, topic_id, stored_through, durable_boundary)
            if through > stored_through:
                update = (summary.render(), through, "summary_through_msg_id < ?", (through,))
            elif len(topic["context_summary"]) > summary_max:
                update = (summary.render(), through, "summary_through_msg_id = ? AND context_summary = ?",
                          (through, topic["context_summary"]))
            if pending is not None:
                fold_messages(connection, summary, topic_id, through, oldest_recent_id)
        result["summary"] = summary.render()

    if update is not None:
        summary_text, through, condition, expected = update
        with db.connect(write=True) as connection:
            connection.execute(f"""
                UPDATE topics SET context_summary = ?, summary_through_msg_id = ?, summary_updated_at = ?
                WHERE id = ? AND {condition}
            """, (summary_text, through, time.time(), topic_id, *expected))
    return result
