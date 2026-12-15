import json
import sys
from pathlib import Path

from scripts import ui_selfcheck as ui


def test_ui_selfcheck_blocks_overflow_and_clipped_badge(tmp_path, monkeypatch, capsys):
    def synthetic_page(source, directory, results):
        with ui.browser(tmp_path / "profile") as page:
            page.js(ui.PROBES + """
                document.body.innerHTML = `<main>
                  <header style="width:300px"><button style="white-space:nowrap">上下文已管理</button></header>
                  <div class="h-full overflow-y-auto" style="width:300px;height:200px;overflow:auto">
                    <div><div class="space-y-4">
                      <div>历史消息</div><div role="separator">上次读到这里</div><div>新消息</div>
                    </div></div>
                  </div></main>`;
            """)
            topic = {"summary": True}
            item = {"viewport": page.js("innerWidth+'x'+innerHeight"), "scene": "injected"}
            ui.check_geometry(page, topic, item)
            assert page.js("ui.count()") == item["samples"][0]["visibleRows"] == 2
            page.js("""ui.rows().style.width='700px';
                       ui.q('header button').style.cssText='white-space:nowrap;width:20px;overflow:hidden'""")
            ui.run_case(page, directory, item, lambda: ui.check_geometry(page, topic, item))
            results.append(item)

    monkeypatch.setattr(ui, "run", synthetic_page)
    monkeypatch.setattr(sys, "argv", ["ui_selfcheck", "--json", "--screenshot-dir", str(tmp_path)])
    assert ui.main() == 1
    result, = json.loads(capsys.readouterr().out)["results"]
    errors = " ".join(result["errors"])
    assert "message overflow" in errors and "header clipping" in errors
    shot = Path(result["screenshot"])
    assert shot.parent == tmp_path and shot.read_bytes().startswith(b"\x89PNG")
