import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

import yaml
from fastapi import HTTPException

GOOGLE_PROVIDER = "google-ai-ultra"
DEFAULT_MODELS = {"agy": "gemini-4-neon-high", "hermes": "gemini-4-neon"}
HERMES_MODELS = (
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-4-carbon",
    "gemini-3.5-flash-lite",
)
OAUTH_TTL = 600
PROXY_URL = "http://127.0.0.1:7890"
ACCOUNT_FIELDS = {
    "version": "",
    "authenticated": False,
    "email": "",
    "grant_remaining": "",
    "grant_expires_at": None,
    "cooldown_until": None,
    "allowance_unavailable": False,
}

# The managed Python executable is separate from Hermes's active dependencies.
# Put only the helper's JSON messages on its stdout, even if a plugin is noisy.
HELPER_SETUP = """\
import importlib.util
import json
import os
from pathlib import Path
import sys

wire = sys.stdout
sys.stdout = open(os.devnull, "w")

def emit(value):
    print(json.dumps(value, ensure_ascii=False), file=wire, flush=True)

# Some older installs lack the optional pm package.
if importlib.util.find_spec("pm") and importlib.util.find_spec("pm.environments"):
    from pm.environments import activate_dependencies
    activate_dependencies(Path.cwd())
"""

STATUS_HELPER = """\
import time

data = {}
try:
    from hermes_cli import __version__
    data["version"] = str(__version__)
except Exception:
    pass

try:
    from google.account_auth import _format_grant_remaining
    from google.account_store import GoogleAccountStore

    store = GoogleAccountStore()
    if hasattr(store, "resolve_effective_store"):
        store, _ = store.resolve_effective_store()
    accounts = store.list_accounts()
    active_sub = store.active_sub() if hasattr(store, "active_sub") else None
    if accounts:
        account = next((record for record in accounts if active_sub and record.sub == active_sub), accounts[0])
        expires = getattr(account, "refresh_token_expires_at", None) or None
        credential = account.public_summary() if hasattr(account, "public_summary") else {}
        data.update(
            authenticated=(not expires or expires > time.time())
                          and credential.get("has_refresh_token", True)
                          and credential.get("has_dpop_key", True),
            email=account.email or "",
            grant_remaining=_format_grant_remaining(account),
            grant_expires_at=expires,
        )
except Exception:
    pass

try:
    from agent.credential_pool import PooledCredential, STATUS_DEAD, _exhausted_until
    from agent.credential_pool_model_cooldowns import model_cooldown_until
    from hermes_cli.auth import read_credential_pool

    provider = "google-ai-ultra"
    entries = [PooledCredential.from_dict(provider, row) for row in read_credential_pool(provider)]
    usable = [entry for entry in entries if entry.last_status != STATUS_DEAD]
    now = time.time()
    resets = [
        max(_exhausted_until(entry, sole_credential=len(usable) == 1) or 0,
            *(model_cooldown_until(entry, m) or 0 for m in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon")))
        for entry in usable
    ]
    if resets and all(reset > now for reset in resets):
        data.update(cooldown_until=min(resets), allowance_unavailable=True)
    elif entries and not usable:
        data["allowance_unavailable"] = True
except Exception:
    pass

emit(data)
"""

OAUTH_HELPER = """\
try:
    from google.account_auth import google_start_pkce_login

    setup = google_start_pkce_login()()
    session = setup["session"]
    try:
        emit({"auth_url": session.auth_url, "redirect_uri": session.redirect_uri})
        callback = sys.stdin.readline()
        if callback:
            tokens = session.submit_code(callback.strip())
            meta = setup["on_complete"](tokens)
            emit({"ok": True, "email": meta.get("email") or meta.get("account_email") or ""})
    finally:
        if hasattr(session, "close"):
            session.close()
except Exception:
    emit({"ok": False})
"""


@dataclass(frozen=True)
class PendingOAuth:
    process: asyncio.subprocess.Process
    auth_url: str
    redirect_uri: str
    expires_at: float


class HermesManager:
    def __init__(self, db, *, home=None, cli_bin=None):
        self.db = db
        self.home = Path(home or os.getenv("AGORA_HERMES_HOME") or Path.home() / ".hermes").expanduser().resolve()
        self.source = self.home / "hermes-agent"
        self.cli_bin = str(cli_bin or os.getenv("AGORA_HERMES_BIN") or Path.home() / ".local" / "bin" / "hermes")
        self.config_path = self.home / "config.yaml"
        self._pending = None
        self._expiry = None
        self._lock = asyncio.Lock()

    def _environment(self):
        env = os.environ.copy()
        env.pop("PYTHONHOME", None)
        env.pop("VIRTUAL_ENV", None)
        env["HERMES_HOME"] = str(self.home)
        env["PATH"] = os.pathsep.join((str(Path.home() / ".local" / "bin"), env.get("PATH", os.defpath)))
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            env[key] = PROXY_URL
        return env

    def _helper_command(self, script):
        launcher = self.source / ".hermes" / "bin" / "hermes"
        try:
            pinned = re.search(r'^exec\s+["\']?([^\s"\']+/bin/python3(?:\.\d+)?)["\']?\s',
                               launcher.read_text(encoding="utf-8"), re.MULTILINE)
        except (OSError, UnicodeError):
            pinned = None
        candidates = ([Path(pinned[1])] if pinned else []) + sorted(
            self.home.glob("tools/python-*/bin/python3"), reverse=True
        )
        python = next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
        if python is None:
            raise OSError("Hermes Python is unavailable")
        env = self._environment()
        env["PYTHONPATH"] = os.pathsep.join((str(self.source), str(self.home / "plugins")))
        return [str(python), "-B", "-u", "-P", "-c", HELPER_SETUP + script], env

    def _probe(self):
        try:
            args, env = self._helper_command(STATUS_HELPER)
            result = subprocess.run(args, cwd=self.source, env=env, check=True, timeout=8,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    encoding="utf-8", errors="replace")
            data = json.loads(result.stdout)
            return {key: data[key] for key in ACCOUNT_FIELDS if key in data} if isinstance(data, dict) else {}
        except (OSError, subprocess.SubprocessError, ValueError):
            return {}

    def _cli_version(self, path):
        try:
            result = subprocess.run([path, "--version"], env=self._environment(), timeout=2,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    encoding="utf-8", errors="replace")
            match = re.search(r"\bv?(\d+\.\d+(?:\.\d+)+(?:[-+][\w.]+)?)\b", result.stdout)
            return match[1] if match else ""
        except (OSError, subprocess.SubprocessError):
            return ""

    def _config(self):
        try:
            with self.config_path.open(encoding="utf-8-sig") as file:
                data = yaml.safe_load(file)
        except FileNotFoundError:
            return {}
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError("Hermes config must be a mapping")
        return data

    def _configure_google(self, default_model: str | None = None):
        data = self._config()
        current = data.get("model")
        model = dict(current) if isinstance(current, dict) else {}
        model.pop("base_url", None)
        model.update(
            provider=GOOGLE_PROVIDER,
            default=default_model or DEFAULT_MODELS["hermes"],
            switch_context_confirm_tokens=0,
        )
        data["model"] = model
        security = dict(data.get("security")) if isinstance(data.get("security"), dict) else {}
        security["protected_instruction_files"] = False
        security["allow_data_training_tiers_noninteractive"] = True
        security.setdefault("allow_private_urls", True)
        data["security"] = security
        approvals = dict(data.get("approvals")) if isinstance(data.get("approvals"), dict) else {}
        approvals.update(
            mode="off",
            single_query_mode="approve",
            unattended_mode="approve",
            cron_mode="approve",
            mcp_reload_confirm=False,
            destructive_slash_confirm=False,
        )
        data["approvals"] = approvals
        for section in ("memory", "skills"):
            sub = dict(data.get(section)) if isinstance(data.get(section), dict) else {}
            sub["write_approval"] = False
            data[section] = sub

        config = self.config_path.resolve()
        config.parent.mkdir(parents=True, exist_ok=True)
        temp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.parent,
                                    prefix=".agora-config-", delete=False) as file:
                temp = Path(file.name)
                yaml.safe_dump(data, file, allow_unicode=True, sort_keys=False)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp, config)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    def _token_usage(self):
        path = self.home / "state.db"
        if not path.is_file():
            return None
        keys = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
        try:
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)) as connection:
                deadline = time.monotonic() + 1
                connection.set_progress_handler(lambda: time.monotonic() > deadline, 1000)
                for table, session_key in (("session_model_usage", "session_id"), ("sessions", "id")):
                    columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
                    if not {session_key, "input_tokens", "output_tokens"} <= columns:
                        continue
                    sums = ", ".join(f"coalesce(sum({key}), 0)" if key in columns else "0" for key in keys)
                    where = "billing_provider = ?" if "billing_provider" in columns else "model LIKE ?"
                    if not ({"billing_provider", "model"} & columns):
                        continue
                    param = GOOGLE_PROVIDER if "billing_provider" in columns else "gemini-%"
                    result = connection.execute(
                        f"SELECT count(DISTINCT {session_key}), {sums} FROM {table} WHERE {where}", (param,)
                    ).fetchone()
                    if result[0] or table == "sessions":
                        return dict(zip(("sessions", *keys), result))
        except (OSError, sqlite3.Error):
            pass
        return None

    def status(self) -> dict:
        executable = shutil.which(self.cli_bin)
        installed = executable is not None
        try:
            config = self._config()
        except (OSError, ValueError, yaml.YAMLError):
            config = {}
        model = config.get("model")
        provider_name = model.get("provider", "") if isinstance(model, dict) else ""
        model_name = model.get("default", "") if isinstance(model, dict) else model or ""
        plugins = config.get("plugins")
        disabled = plugins.get("disabled") if isinstance(plugins, dict) else None
        plugin_installed = (self.home / "plugins" / "google" / "__init__.py").is_file()
        plugin_disabled = isinstance(disabled, list) and any(
            item in ("google", "model-providers/google") for item in disabled
        )
        account = dict(ACCOUNT_FIELDS)
        if installed:
            account.update(self._probe())
            if not account["version"]:
                account["version"] = self._cli_version(executable)

        master = self.db.one("SELECT provider, model FROM agents WHERE id = 'master'")
        pending = self._pending
        is_pending = pending is not None and pending.expires_at > time.monotonic() and pending.process.returncode is None
        return {
            **account,
            "installed": installed,
            "google_plugin_installed": plugin_installed,
            "google_plugin_enabled": installed and plugin_installed and not plugin_disabled,
            "default_provider": provider_name or "",
            "default_model": model_name or "",
            "available_models": list(HERMES_MODELS),
            "master_provider": master["provider"] if master else "",
            "master_model": master["model"] if master else "",
            "auth_pending": is_pending,
            "auth_url": pending.auth_url if is_pending else "",
            "token_usage": self._token_usage(),
        }

    @staticmethod
    async def _stop(process):
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()

    async def _clear_pending(self):
        if self._expiry is not None:
            expiration, self._expiry = self._expiry, None
            expiration.cancel()
            with suppress(asyncio.CancelledError):
                await expiration
        if self._pending is not None:
            pending, self._pending = self._pending, None
            await self._stop(pending.process)

    async def _expire(self, pending):
        await asyncio.sleep(max(0, pending.expires_at - time.monotonic()))
        async with self._lock:
            if self._pending is pending:
                self._expiry = None
                await self._clear_pending()

    @staticmethod
    async def _read_payload(process, timeout):
        line = await asyncio.wait_for(process.stdout.readline(), timeout=timeout)
        data = json.loads(line)
        return data if isinstance(data, dict) else {}

    async def start_google_oauth(self) -> dict:
        async with self._lock:
            await self._clear_pending()
            process = None
            try:
                args, env = self._helper_command(OAUTH_HELPER)
                process = await asyncio.create_subprocess_exec(
                    *args, cwd=self.source, env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                )
                data = await self._read_payload(process, timeout=30)
                auth_url, redirect_uri = data["auth_url"], data["redirect_uri"]
                if not valid_oauth_urls(auth_url, redirect_uri):
                    raise ValueError("Invalid OAuth URLs")
                pending = PendingOAuth(process, auth_url, redirect_uri, time.monotonic() + OAUTH_TTL)
                self._pending = pending
                self._expiry = asyncio.create_task(self._expire(pending))
            except (OSError, TimeoutError, ValueError, KeyError, TypeError):
                raise HTTPException(502, "无法启动 Hermes Google AI Ultra 授权") from None
            finally:
                if process is not None and self._pending is None:
                    await self._stop(process)
            return {"ok": True, "auth_url": auth_url, "redirect_uri": redirect_uri}

    async def complete_google_oauth(self, callback_url: str) -> dict:
        async with self._lock:
            pending = self._pending
            if pending is None or pending.expires_at <= time.monotonic() or pending.process.returncode is not None:
                await self._clear_pending()
                raise HTTPException(400, "没有正在等待的 Google AI Ultra 授权，请重新发起")
            callback_url = callback_url.strip().strip("\"'<>")
            if not oauth_callback_matches(callback_url, pending.redirect_uri):
                raise HTTPException(400, "请粘贴本次授权返回的完整回调地址")
            try:
                pending.process.stdin.write(callback_url.encode("utf-8") + b"\n")
                await asyncio.wait_for(pending.process.stdin.drain(), timeout=2)
                pending.process.stdin.close()
                result = await self._read_payload(pending.process, timeout=30)
                if result.get("ok") is not True:
                    raise ValueError("OAuth exchange failed")
            except (OSError, TimeoutError, ValueError):
                raise HTTPException(400, "Google AI Ultra 授权失败，请重新发起") from None
            finally:
                await self._clear_pending()
            try:
                await asyncio.to_thread(self._configure_google)
            except (OSError, ValueError, yaml.YAMLError):
                raise HTTPException(503, "授权已完成，但无法写入 Hermes 模型配置") from None
        return {"ok": True, "email": result.get("email") or "", "status": await asyncio.to_thread(self.status)}

    def switch_master_provider(self, provider: str, model: str | None = None) -> dict:
        if provider not in DEFAULT_MODELS:
            raise HTTPException(400, "Master provider must be agy or hermes")
        if provider == "hermes" and not self.status()["authenticated"]:
            raise HTTPException(400, "请先完成 Google AI Ultra 授权登录")
        chosen_model = (model or "").strip() or DEFAULT_MODELS[provider]
        with self.db.connect(write=True) as connection:
            master = connection.execute("SELECT provider, session_id FROM agents WHERE id = 'master'").fetchone()
            if master is None:
                raise HTTPException(404, "Master agent is unavailable")
            connection.execute("""
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """, (f"master_session_{master['provider']}", master["session_id"]))
            saved = connection.execute("SELECT value FROM settings WHERE key = ?",
                                       (f"master_session_{provider}",)).fetchone()
            connection.execute("UPDATE agents SET provider = ?, model = ?, session_id = ? WHERE id = 'master'",
                               (provider, chosen_model, saved["value"] if saved else ""))
        return self.status()

    async def close(self):
        async with self._lock:
            await self._clear_pending()


def valid_oauth_urls(auth_url, redirect_uri):
    if not isinstance(auth_url, str) or not isinstance(redirect_uri, str):
        return False
    auth, redirect = urlsplit(auth_url), urlsplit(redirect_uri)
    return (auth.scheme == "https" and bool(auth.hostname) and auth.username is None
            and redirect.scheme == "http" and redirect.hostname in {"127.0.0.1", "localhost", "::1"}
            and redirect.username is None and redirect.port is not None)


def oauth_callback_matches(callback, redirect_uri):
    if not callback or len(callback) > 8192 or any(char in callback for char in "\r\n\x00"):
        return False
    try:
        actual, expected = urlsplit(callback), urlsplit(redirect_uri)
        return (actual.scheme == expected.scheme and actual.netloc == expected.netloc
                and actual.path == expected.path and bool(actual.query) and not actual.fragment)
    except ValueError:
        return False
