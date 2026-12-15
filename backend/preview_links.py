import json
import re
from pathlib import Path

from pydantic import AnyHttpUrl

POLICY = json.loads(Path(__file__).with_name("preview_policy.json").read_text())
WORKSTATIONS = frozenset(POLICY["workstations"])
PREVIEW_PORTS = range(POLICY["min_port"], POLICY["max_port"] + 1)
HTTP_AUTHORITY = re.compile(r"http://([a-z0-9-]+):[0-9]+(?=[/?#]|\Z)", re.ASCII | re.IGNORECASE)


def preview_link(url: str) -> str:
    authority = HTTP_AUTHORITY.match(url)
    if not authority or authority[1].lower() not in WORKSTATIONS or re.search(r"[\\\x00-\x20\x7f]", url):
        return url
    try:
        # Resolve dot segments at the workstation root before adding the HQ route prefix.
        target = AnyHttpUrl(url)
    except ValueError:
        return url
    if target.port not in PREVIEW_PORTS:
        return url
    result = f"/api/preview/{target.host}/{target.port}{target.path or '/'}"
    if target.query is not None:
        result += "?" + target.query
    if target.fragment is not None:
        result += "#" + target.fragment
    return result
