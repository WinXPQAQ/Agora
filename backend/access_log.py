import logging
from copy import deepcopy
from urllib.parse import unquote_plus

from uvicorn.config import LOGGING_CONFIG


def redact_session_token(target: str) -> str:
    path, separator, query = target.partition("?")
    if not separator:
        return target
    fields = query.split("&")
    for index, field in enumerate(fields):
        key, equals, _ = field.partition("=")
        if equals and unquote_plus(key).lower() == "session_token":
            fields[index] = key + "=***"
    return path + "?" + "&".join(fields)


class SessionTokenFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple):
            return True
        if record.name == "uvicorn.access" and len(args) == 5:
            index = 2
        elif (record.name == "uvicorn.error" and len(args) >= 2
              and isinstance(record.msg, str) and record.msg.startswith('%s - "WebSocket %s"')):
            index = 1
        else:
            return True
        if isinstance(args[index], str):
            record.args = (*args[:index], redact_session_token(args[index]), *args[index + 1:])
        return True


def uvicorn_log_config() -> dict:
    config = deepcopy(LOGGING_CONFIG)
    config["filters"] = {"session_token": {"()": SessionTokenFilter}}
    for name in ("uvicorn.access", "uvicorn.error"):
        config["loggers"][name]["filters"] = ["session_token"]
    return config
