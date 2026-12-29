"""Export a self-contained HTML viewer; no server or network is required."""
from __future__ import annotations

import json
from pathlib import Path
import re

from .data import DashboardData


def export_snapshot(data: DashboardData, output: Path) -> dict:
    static = Path(__file__).parent / "static"
    index = data.runs()
    payload = {"/api/runs": index}
    for meta in index["runs"]:
        run_id = meta["id"]
        run = data.run(run_id)
        payload[f"/api/runs/{run_id}"] = run
        for case in run["cases"]:
            audit_id = case["audit_id"]
            base = f"/api/runs/{run_id}/cases/{audit_id}"
            detail = data.case(run_id, audit_id)
            payload[base] = detail
            payload[base + "/trace"] = data.trace(run_id, audit_id)
            payload[base + "/events"] = data.events(run_id, audit_id)
            for experiment in detail["experiments"]:
                if experiment["step_count"]:
                    experiment_id = experiment["experiment_id"]
                    payload[base + "/trace?experiment=" + experiment_id] = data.trace(run_id, audit_id, experiment_id)
    # Escaping '<' also prevents an untrusted '</script>' from ending this tag.
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    html = static.joinpath("index.html").read_text()
    html = re.sub(r'<link rel="icon"[^>]+>', '', html)
    html = html.replace('<link rel="stylesheet" href="/styles.css">', '<style>' + static.joinpath("styles.css").read_text() + '</style>')
    html = html.replace('<script src="/app.js" defer></script>', '')
    html = html.replace('class="brand" href="/"', 'class="brand" href="?run=latest"')
    html = html.replace('</body>', '<script>window.AUDIT_SNAPSHOT=' + serialized + ';</script>\n<script>' + static.joinpath("app.js").read_text() + '</script>\n</body>')
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(html, encoding="utf-8")
    temporary.replace(output)
    return {"output": str(output), "runs": len(index["runs"]), "bytes": output.stat().st_size,
            "created_at": index["refreshed_at"]}
