"""Run the built frontend against the test database and a local Chromium."""
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend.app import create_app
from .test_api import PASSWORD, serve_test_app


@contextmanager
def mobile_workspace():
    pw = pytest.importorskip("playwright.sync_api")
    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("Build the frontend before running browser regressions")
    app = create_app(frontend_dist=dist)
    with serve_test_app(app) as base, pw.sync_playwright() as playwright:
        # The first quota GET still triggers a refresh with background polling disabled.
        app.state.quotas.refresh = AsyncMock(side_effect=app.state.quotas.snapshot)
        executable = os.environ.get("AGORA_TEST_CHROMIUM") or playwright.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Install Chromium or set AGORA_TEST_CHROMIUM to its executable")
        with playwright.chromium.launch(executable_path=executable) as browser:
            context = browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block")
            assert context.request.post(base + "/api/auth/setup", data={"username": "Master", "password": PASSWORD}).ok
            yield pw, context, base
