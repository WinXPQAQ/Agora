"""Collect local provider quota reports without exposing their raw output."""

import asyncio
import json
import logging
import math
import os
import signal
import time
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from .notifier import delivery_result, send_bridges
from .rhythm_engine import SHANGHAI

logger = logging.getLogger(__name__)
SOURCE_TIMEOUT = 12
CODEX_TIMEOUT = 8
PROXY_URL = "http://127.0.0.1:7890"

AGY_CARDS = (
    (
        "google-agy-gemini", "Google Antigravity · Gemini", "Neon / Carbon / Hydrogen", "Gemini Models",
        (("gemini-5h", "5 小时剩余"), ("gemini-weekly", "本周剩余")),
    ),
    (
        "google-agy-3p", "Google Antigravity · Claude / GPT", "Claude Opus 5.5 / Sonnet 5.5",
        "Claude and GPT models", (("3p-5h", "5 小时剩余"), ("3p-weekly", "本周剩余")),
    ),
)
HERMES_CARD = (
    "google-ultra-hermes", "google", "Google AI Ultra · Hermes 独立月度池",
    "Gemini 4 Neon（独立额度，不扣 Antigravity）",
)
CODEX_CARD = ("openai-codex", "gpt", "OpenAI GPT / Codex", "Plan: unknown")


def quota_env():
    env = os.environ.copy()
    local_bin = str(Path.home() / ".local" / "bin")
    env["PATH"] = os.pathsep.join((local_bin, env.get("PATH") or os.defpath))
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[key] = PROXY_URL
    return env


def card(card_id, provider, title, subtitle, *, status="ok", error="", buckets=()):
    return {
        "id": card_id, "provider": provider, "title": title, "subtitle": subtitle,
        "status": status, "error": error, "buckets": list(buckets),
    }


def limit_reached(entry):
    return bool(entry.get("rateLimitReachedType") or entry.get("rate_limit_reached_type"))


def bucket(bucket_id, label, *, remaining_pct=None, reset_at=None, detail="", reached=False):
    return {
        "id": bucket_id, "label": label, "remaining_pct": remaining_pct,
        "reset_at": reset_at, "detail": detail,
        **({"limit_reached": True} if reached else {}),
    }


def finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def timestamp_iso(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            pass
        else:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    number = finite_number(value)
    if number is None:
        return None
    try:
        return datetime.fromtimestamp(number, timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def named_entries(raw, fields):
    if isinstance(raw, dict):
        entries = raw.items()
    elif isinstance(raw, list):
        entries = ((None, item) for item in raw)
    else:
        return {}
    result = {}
    for key, item in entries:
        if isinstance(item, dict):
            for field in fields:
                value = item.get(field)
                if isinstance(value, str):
                    result[value.casefold()] = item
            if key is not None:
                result[key.casefold()] = item
    return result


def agy_error_cards(error):
    return [
        card(card_id, "google", title, subtitle, status="error", error=error)
        for card_id, title, subtitle, _, _ in AGY_CARDS
    ]


def agy_cards(document):
    groups = named_entries(document["command"]["data"]["groups"], ("name", "title", "label", "id"))
    results = []
    for card_id, title, subtitle, group_name, specs in AGY_CARDS:
        group = groups.get(group_name.casefold(), {})
        entries = named_entries(group.get("buckets"), ("id", "name", "key", "bucket_id"))
        windows = []
        for bucket_id, label in specs:
            if bucket_id not in entries:
                continue
            entry = entries[bucket_id]
            remaining = finite_number(entry.get("remaining_fraction"))
            percentage = finite_number(remaining * 100) if remaining is not None else None
            raw_reset = entry.get("reset_at") or entry.get("reset_time")
            windows.append(bucket(
                bucket_id, label, remaining_pct=percentage, reached=limit_reached(entry),
                reset_at=raw_reset if isinstance(raw_reset, str)
                else timestamp_iso(raw_reset),
                detail=str(entry.get("description") or ""),
            ))
        if windows:
            results.append(card(card_id, "google", title, subtitle, buckets=windows))
        else:
            results.append(card(card_id, "google", title, subtitle, status="error", error="未找到配额窗口"))
    return results


def hermes_card(status):
    if status.get("installed") is False:
        return card(*HERMES_CARD, status="error", error="Hermes 未安装")
    if not status.get("authenticated"):
        return card(*HERMES_CARD, status="unlinked", error="尚未完成 Google AI Ultra 授权")
    if status.get("google_plugin_enabled") is False:
        return card(*HERMES_CARD, status="error", error="Hermes Google 插件未启用")

    cooldown = finite_number(status.get("cooldown_until"))
    cooling_down = (cooldown is not None and cooldown > time.time()) or bool(status.get("allowance_unavailable"))
    grant_label = " · ".join(str(value) for value in (status.get("email"), status.get("grant_remaining")) if value)
    buckets = [
        bucket("hermes-google-grant", "7 天授权剩余", reset_at=timestamp_iso(status.get("grant_expires_at")),
               detail=grant_label),
        bucket("hermes-ultra-monthly", "月度额度", reset_at=timestamp_iso(cooldown),
               detail="额度暂不可用" if cooling_down else "Google 未公开实时余额"),
    ]
    usage = status.get("token_usage")
    if isinstance(usage, dict):
        fields = (
            ("sessions", "会话"), ("input_tokens", "输入"), ("output_tokens", "输出"),
            ("cache_read_tokens", "缓存读取"), ("cache_write_tokens", "缓存写入"),
        )
        detail = " · ".join(
            f"{label} {value:,}" for key, label in fields
            if isinstance(value := usage.get(key), int) and not isinstance(value, bool)
        )
        if detail:
            buckets.append(bucket("hermes-local-usage", "本地 Token 用量", detail=detail))
    return card(*HERMES_CARD, status="cooldown" if cooling_down else "ok", buckets=buckets)


def codex_card(limits):
    windows = []
    reached = limit_reached(limits)
    for window in ("primary", "secondary"):
        entry = limits.get(window)
        if not isinstance(entry, dict):
            continue
        raw_usage = entry.get("usedPercent", entry.get("used_percent"))
        used = finite_number(raw_usage)
        if used is None and not (reached or limit_reached(entry)):
            continue
        duration = finite_number(entry.get("windowDurationMins", entry.get("window_minutes")))
        minutes = int(duration) if duration is not None else 0
        if minutes <= 0:
            label = "主窗口剩余" if window == "primary" else "次窗口剩余"
        else:
            label = "7 天窗口剩余" if minutes >= 1440 else f"{minutes // 60} 小时窗口剩余"
        windows.append(bucket(
            window, label, remaining_pct=max(0.0, 100.0 - used) if used is not None else None,
            reset_at=timestamp_iso(entry.get("resetsAt", entry.get("resets_at"))),
            detail=f"已用 {raw_usage}%" if used is not None else "余额未知", reached=limit_reached(entry),
        ))
    if reached and not windows:
        windows.append(bucket("pool", "额度池", reset_at=timestamp_iso(limits.get("resetsAt") or limits.get("resets_at"))))
    if reached and not any(w.get("limit_reached") for w in windows):
        # An account-wide flag alone must not trigger a separate alert for each window.
        tightest = min(windows, key=lambda w: w["remaining_pct"] if w["remaining_pct"] is not None else 101)
        tightest["limit_reached"] = True
    if not windows:
        raise ValueError("Missing Codex rate limit windows")
    plan = limits.get("planType") or limits.get("plan_type") or "unknown"
    return card(*CODEX_CARD[:3], f"Plan: {plan}", buckets=windows)


async def stop_subprocess(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    # A pipe paused at its read limit must reach EOF before the process transport closes.
    if process.stdout is not None:
        await process.stdout.read()
    await process.wait()


async def read_agy_usage():
    process = await asyncio.create_subprocess_exec(
        os.environ.get("AGORA_AGY_BIN") or "agy", "usage", "--json", env=quota_env(),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        output, _ = await process.communicate()
        if process.returncode:
            raise RuntimeError("agy usage failed")
        return json.loads(output)
    finally:
        await stop_subprocess(process)


async def rpc_send(process, method, *, request_id=None, params=None):
    payload = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        payload["id"] = request_id
    if params is not None:
        payload["params"] = params
    process.stdin.write(json.dumps(payload).encode() + b"\n")
    await process.stdin.drain()
    if request_id is None:
        return None
    while line := await process.stdout.readline():
        try:
            message = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if isinstance(message, dict) and message.get("id") == request_id:
            if "result" not in message:
                raise RuntimeError(f"{method} failed")
            return message["result"]
    raise RuntimeError("Codex app-server closed its output")


async def read_codex_rate_limits():
    process = await asyncio.create_subprocess_exec(
        os.environ.get("AGORA_CODEX_BIN") or "codex", "app-server", "--listen", "stdio://",
        env=quota_env(), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
    )
    try:
        await rpc_send(process, "initialize", request_id=1, params={
            "clientInfo": {"name": "agora-quota-monitor", "version": "1.0"},
            "capabilities": {},
        })
        await rpc_send(process, "initialized")
        result = await rpc_send(process, "account/rateLimits/read", request_id=2)
        return result["rateLimits"]
    finally:
        process.stdin.close()
        await stop_subprocess(process)


def recent_lines(path, deadline):
    with path.open("rb") as stream:
        position = stream.seek(0, os.SEEK_END)
        lower_bound = max(0, position - 8 * 1024 * 1024)
        partial = b""
        while position > lower_bound and time.monotonic() < deadline:
            previous = max(lower_bound, position - 128 * 1024)
            stream.seek(previous)
            lines = (stream.read(position - previous) + partial).split(b"\n")
            partial = lines[0]
            yield from reversed(lines[1:])
            position = previous
        if position == 0 and partial:
            yield partial


def read_codex_session_limits():
    directory = Path(os.environ.get("AGORA_CODEX_SESSIONS_DIR") or Path.home() / ".codex" / "sessions")
    deadline = time.monotonic() + 3
    candidates = []
    for path in directory.rglob("*.jsonl"):
        if time.monotonic() >= deadline:
            break
        with suppress(OSError):
            candidates.append((path.stat().st_mtime_ns, path))
    for _, path in sorted(candidates, reverse=True)[:20]:
        if time.monotonic() >= deadline:
            break
        try:
            for line in recent_lines(path, deadline):
                if b'"rate_limits"' not in line and b'"rateLimits"' not in line:
                    continue
                try:
                    document = json.loads(line)
                    payload = document.get("payload") or document
                    limits = payload.get("rate_limits") or payload.get("rateLimits")
                    codex_card(limits)
                except (AttributeError, TypeError, ValueError):
                    continue
                return limits
        except OSError:
            continue
    raise ValueError("No cached Codex rate limits")


@contextmanager
def alert_state(db):
    # Serialize claims across monitors without holding a SQLite lock during delivery.
    with db.connect(write=True) as connection:
        row = connection.execute("SELECT value FROM settings WHERE key='quota_alert_state'").fetchone()
        previous = row["value"] if row else "{}"
        try:
            state = json.loads(previous)
            if not isinstance(state, dict):
                raise ValueError
        except ValueError:
            logger.warning("Invalid quota alert state, rebuilding from current readings")
            state = {}
        yield state
        updated = json.dumps(state, ensure_ascii=False)
        if updated != previous:
            connection.execute("""
                INSERT INTO settings (key, value) VALUES ('quota_alert_state', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (updated,))


def alert_line(pool, window, reset):
    pct = window["remaining_pct"]
    balance = f"{round(pct, 1):g}%" if pct is not None else "未知"
    when = (datetime.fromisoformat(reset).astimezone(SHANGHAI).strftime("%m-%d %H:%M（北京时间）")
            if reset else "未知")
    label = window["label"].removesuffix("剩余")
    reason = "（已触发限额）" if window.get("limit_reached") else ""
    return f"{pool['title']}{reason} · {label}剩余 {balance}，预计重置 {when}"


def claim_window(state, key, window, now, *, cached):
    pct = window["remaining_pct"]
    reached = window.get("limit_reached")
    low = reached or (pct is not None and pct <= 5)
    reset = timestamp_iso(window["reset_at"])
    prior = state.get(key)
    if cached:
        # A session log can predate the last live alert. Never use it as
        # evidence of recovery, or notify for a window that already ended.
        if not low or (reset and datetime.fromisoformat(reset).timestamp() <= now):
            return None
        if prior and prior["reset"] and reset and reset < prior["reset"]:
            return None

    # Missing reset data is not evidence of a new cycle.
    changed = prior and reset and prior["reset"] and reset != prior["reset"]
    if changed or (not reached and pct is not None and pct > 20):
        state.pop(key, None)
        prior = None
    if prior:
        prior["reset"] = reset or prior["reset"]
        if "pending_until" not in prior or prior["pending_until"] > now:
            return None
    if not low:
        return None
    # Recover an unfinished claim after a crash. Allow time for all three delivery attempts.
    state[key] = {"reset": reset, "pending_until": now + 60}
    return state[key]


def claim_alerts(db, cards):
    claims = {}
    lines = []
    now = time.time()
    with alert_state(db) as state:
        for pool in cards:
            cached = pool.get("cached")
            windows = pool["buckets"]
            # A flag-only report has no window. Once balances return, retire its
            # pool-wide marker only when the reported windows have all recovered.
            if not cached and windows and all(
                not w.get("limit_reached") and w["remaining_pct"] is not None and w["remaining_pct"] > 20
                for w in windows
            ):
                state.pop(f"{pool['id']}:额度池", None)
            for window in windows:
                key = f"{pool['id']}:{window['label']}"
                claim = claim_window(state, key, window, now, cached=cached)
                if claim:
                    claims[key] = claim
                    lines.append(alert_line(pool, window, claim["reset"]))
    return claims, lines


class QuotaMonitor:
    def __init__(self, db, hub, *, hermes=None, notifier=None):
        if hermes is None:
            from .hermes_manager import HermesManager

            hermes = HermesManager(db)
        self.db = db
        self.notifier = notifier
        self.hub = hub
        self.hermes = hermes
        try:
            self.interval_sec = max(1, int(os.getenv("AGORA_QUOTA_REFRESH_SEC", "300")))
        except ValueError:
            self.interval_sec = 300
        self._cards = []
        self._updated_at = None
        self._background_task = None
        self._refresh_task = None

    def start(self):
        if (
            self._background_task is None and os.getenv("AGORA_QUOTA_BG", "1") != "0"
            and os.getenv("AGORA_QUOTA_DISABLE_BG") != "1"
            and "PYTEST_CURRENT_TEST" not in os.environ and "AGORA_SANDBOX_STEP_MS" not in os.environ
        ):
            self._background_task = asyncio.create_task(self._loop())

    async def _loop(self):
        loop = asyncio.get_running_loop()
        while True:
            next_refresh = loop.time() + self.interval_sec
            await self.refresh()
            await asyncio.sleep(max(0, next_refresh - loop.time()))

    async def close(self):
        tasks = [task for task in (self._background_task, self._refresh_task) if task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._background_task = None
        self._refresh_task = None

    def snapshot(self):
        return {
            "updated_at": self._updated_at, "refresh_interval_sec": self.interval_sec,
            "refreshing": self._refresh_task is not None, "cards": self._cards,
        }

    async def get(self):
        if self._updated_at is None:
            return await self.refresh()
        return self.snapshot()

    async def refresh(self):
        if self._refresh_task is None:
            self._refresh_task = asyncio.create_task(self._refresh())
        return await asyncio.shield(self._refresh_task)

    async def collect_agy(self):
        return agy_cards(await read_agy_usage())

    async def collect_hermes(self):
        return hermes_card(await asyncio.to_thread(self.hermes.status))

    async def collect_codex(self):
        try:
            return codex_card(await asyncio.wait_for(read_codex_rate_limits(), timeout=CODEX_TIMEOUT))
        except (OSError, TimeoutError, ValueError, RuntimeError, TypeError, AttributeError, KeyError):
            return {**codex_card(await asyncio.to_thread(read_codex_session_limits)), "cached": True}

    @staticmethod
    async def collect(collector, error_card):
        try:
            return await asyncio.wait_for(collector(), timeout=SOURCE_TIMEOUT)
        except TimeoutError:
            return error_card("配额查询超时")
        except Exception:
            # Local CLI failures can include account details. Only broadcast a generic error.
            return error_card("无法读取配额")

    async def notify_low_quota(self, cards):
        claims, lines = claim_alerts(self.db, cards)
        if not claims:
            return
        title, body = "Agora 模型额度告警", "\n".join(lines)
        ok, _ = await send_bridges(self.notifier, title, body)
        if not ok:
            ok, _ = await delivery_result(self.notifier.send_incident_ntfy(title, body))
        if not ok:
            logger.warning("Quota alert delivery failed on all channels, retrying on next refresh")
        with alert_state(self.db) as state:
            for key, claim in claims.items():
                if state.get(key, {}).get("pending_until") == claim["pending_until"]:
                    if ok:
                        del state[key]["pending_until"]
                    else:
                        del state[key]

    async def _refresh(self):
        try:
            agy, hermes, codex = await asyncio.gather(
                self.collect(self.collect_agy, agy_error_cards),
                self.collect(self.collect_hermes, lambda error: card(*HERMES_CARD, status="error", error=error)),
                self.collect(self.collect_codex, lambda error: card(*CODEX_CARD, status="error", error=error)),
            )
            cards = [*agy, hermes, codex]
            if self.notifier is not None:
                try:
                    await self.notify_low_quota(cards)
                except Exception:
                    logger.exception("Could not process quota alerts")
            # Apply display rounding only after testing the exact alert and recovery thresholds.
            for pool in cards:
                for window in pool["buckets"]:
                    if window["remaining_pct"] is not None:
                        window["remaining_pct"] = round(window["remaining_pct"], 1)
            self._cards = cards
            self._updated_at = time.time()
        finally:
            self._refresh_task = None
        result = self.snapshot()
        self.hub.publish("quota.updated", result)
        return result
