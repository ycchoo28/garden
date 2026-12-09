"""Apply the checked-in Garden dashboards and alert to an OpenObserve instance."""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DEFINITIONS = ROOT / "observability" / "openobserve"
DEFAULT_URL = "http://127.0.0.1:55086"
DEFAULT_USERNAME = "root@example.com"
TIMEOUT_SECONDS = 30


class OpenObserveClient:
    def __init__(self, base_url: str, org: str, username: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.org = org
        token = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        self.authorization = f"Basic {token}"

    def request(self, method: str, path: str, body: Mapping[str, object] | None = None) -> object:
        payload = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": self.authorization, "Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base_url + path, data=payload, headers=headers, method=method)
        try:
            with urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                content = response.read()
        except HTTPError as error:
            detail = error.read().decode("utf-8", errors="replace")
            raise RuntimeError(
                f"OpenObserve {method} {path} returned HTTP {error.code}: {detail}"
            ) from error
        except URLError as error:
            raise RuntimeError(
                f"Could not reach OpenObserve at {self.base_url}: {error.reason}"
            ) from error
        if not content:
            return {}
        return json.loads(content)

    def dashboards(self) -> list[dict[str, object]]:
        response = self.request("GET", f"/api/{self.org}/dashboards")
        return _items(response, "dashboards")

    def alerts(self) -> list[dict[str, object]]:
        response = self.request("GET", f"/api/v2/{self.org}/alerts")
        return _items(response, "list")


def latest_run_id(client: OpenObserveClient) -> str | None:
    """Return the run_id of the newest real trial, or None when nothing is ingested yet."""
    end = int(time.time() * 1_000_000)
    start = end - 30 * 24 * 3600 * 1_000_000
    sql = (
        'SELECT run_id FROM "garden_eval_trials" '
        "WHERE model <> 'reference' ORDER BY _timestamp DESC LIMIT 1"
    )
    body = {
        "query": {
            "sql": sql,
            "start_time": start,
            "end_time": end,
            "from": 0,
            "size": 1,
        }
    }
    try:
        response = client.request("POST", f"/api/{client.org}/_search?type=logs", body)
    except RuntimeError:
        return None
    hits = cast(dict[str, object], response).get("hits") if isinstance(response, dict) else None
    if isinstance(hits, list) and hits and isinstance(hits[0], dict):
        run_id = hits[0].get("run_id")
        if isinstance(run_id, str) and run_id:
            return run_id
    return None


def _default_run_variable(body: dict[str, object], run_id: str | None) -> None:
    """Preselect the newest run so the dashboard opens on the current round, not all runs."""
    if run_id is None:
        return
    variables = cast(dict[str, object], body.get("variables", {}))
    for variable in cast(list[dict[str, object]], variables.get("list", [])):
        if variable.get("name") == "run":
            variable["value"] = run_id


def _items(response: object, key: str) -> list[dict[str, object]]:
    if not isinstance(response, dict):
        raise RuntimeError(f"OpenObserve response did not contain a {key} list.")
    values = cast(dict[str, object], response).get(key)
    if not isinstance(values, list):
        raise RuntimeError(f"OpenObserve response did not contain a {key} list.")
    return [cast(dict[str, object], item) for item in values if isinstance(item, dict)]


def load_definitions(
    root: Path = DEFINITIONS,
) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    dashboards = _load_directory(root / "dashboards")
    alerts = _load_directory(root / "alerts")
    if not dashboards:
        raise RuntimeError(f"No dashboard definitions found in {root / 'dashboards'}.")
    return dashboards, alerts


def _load_directory(directory: Path) -> list[dict[str, object]]:
    definitions: list[dict[str, object]] = []
    for path in sorted(directory.glob("*.json")):
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            raise RuntimeError(f"Definition must be a JSON object: {path}")
        definitions.append(cast(dict[str, object], value))
    return definitions


def ensure_stream_schemas(client: OpenObserveClient) -> None:
    """Declare query fields without adding fake trials or changing existing field types."""
    schemas = cast(
        list[dict[str, object]],
        json.loads((DEFINITIONS / "streams.json").read_text(encoding="utf-8")),
    )
    for schema in schemas:
        stream_type = str(schema["type"])
        path = f"/api/{client.org}/streams/{schema['name']}"
        query = f"?type={stream_type}"
        streams = _items(client.request("GET", f"/api/{client.org}/streams{query}"), "list")
        fields = cast(list[dict[str, str]], schema["fields"])
        if not any(stream.get("name") == schema["name"] for stream in streams):
            client.request("POST", path + query, {"fields": fields, "settings": {}})
            continue
        existing = cast(dict[str, object], client.request("GET", path + "/schema" + query))
        names = {field["name"] for field in cast(list[dict[str, str]], existing["schema"])}
        missing = [
            {"name": field["name"], "data_type": field["type"]}
            for field in fields
            if field["name"] not in names
        ]
        if missing:
            client.request("PUT", path + "/update_fields" + query, {"fields": missing})


def task_catalog_tab(tasks: Sequence[dict[str, object]]) -> dict[str, object]:
    """Render source-controlled questions filtered by the selected Task variable."""
    markdown_blocks: list[str] = []
    html_cards: list[str] = []
    style_rules = [
        ".task-catalog { font-family: sans-serif; line-height: 1.5; padding: 8px; }",
        ".task-catalog-filter { margin: 0 0 12px 0; color: #57606a; font-size: 13px; }",
        (
            ".task-catalog-entry { display: none; border: 1px solid #d0d7de; "
            "border-radius: 6px; padding: 16px; margin: 0 0 16px 0; }"
        ),
        ".task-catalog-entry h3 { margin: 0 0 8px 0; font-size: 16px; }",
        ".task-catalog-entry h4 { margin: 12px 0 6px 0; font-size: 14px; }",
        (
            ".task-catalog-entry blockquote { margin: 8px 0; padding: 8px 12px; "
            "border-left: 3px solid #d0d7de; background: rgba(175, 184, 193, 0.12); }"
        ),
        '.task-catalog[data-selected*="_o2_all_"] .task-catalog-entry { display: block; }',
        '.task-catalog[data-selected="||"] .task-catalog-entry { display: block; }',
    ]
    for task in tasks:
        task_id = html.escape(str(task["id"]), quote=True)
        graders = cast(list[dict[str, object]], task["graders"])
        checks = "\n".join(
            f"- **{html.escape(str(grader['id']))}**: "
            f"{html.escape(str(grader['description']).strip())}"
            for grader in graders
        )
        html_checks = "".join(
            f"<li><strong>{html.escape(str(grader['id']))}</strong>: "
            f"{html.escape(str(grader['description']).strip())}</li>"
            for grader in graders
        )
        criteria = task.get("judge_criteria")
        html_criteria = ""
        if criteria:
            checks += "\n\n**Judge criteria:** " + html.escape(str(criteria))
            html_criteria = f"<p><strong>Judge criteria:</strong> {html.escape(str(criteria))}</p>"
        prompt = "\n".join("> " + html.escape(line) for line in str(task["prompt"]).splitlines())
        html_prompt = "<br>".join(html.escape(line) for line in str(task["prompt"]).splitlines())
        budgets = html.escape(
            ", ".join(
                f"{label}: {task[key] if task[key] is not None else 'runner default'}"
                for key, label in [
                    ("budget_tool_calls", "tool calls"),
                    ("budget_seconds", "seconds"),
                    ("budget_tokens", "tokens"),
                ]
            )
        )
        suite = html.escape(str(task["suite"]))
        area = html.escape(str(task["area"]))
        confirmation = html.escape(str(task["confirmation"]))
        embedding = "yes" if task.get("requires_embedding") else "no"
        markdown_blocks.append(
            f"## {task_id}\n\n"
            f"**Suite:** {suite} | **Area:** {area} | "
            f"**Confirmation:** {confirmation} | "
            f"**Embedding required:** {embedding}\n\n"
            f"### Question\n\n{prompt}\n\n### Automated checks\n\n{checks}\n\n"
            f"**Budgets:** {budgets}.\n\n"
            "Select this task ID in the Task dropdown or click a row in the Evals tab "
            "to filter to this task."
        )
        style_rules.append(
            f'.task-catalog[data-selected*="|{task_id}|"] '
            f'.task-catalog-entry[data-task="{task_id}"] {{ display: block; }}'
        )
        html_cards.append(
            f'<section class="task-catalog-entry" data-task="{task_id}">'
            f"<h3>{task_id}</h3>"
            f"<p><strong>Suite:</strong> {suite} | <strong>Area:</strong> {area} | "
            f"<strong>Confirmation:</strong> {confirmation} | "
            f"<strong>Embedding required:</strong> {embedding}</p>"
            f"<h4>Question</h4>"
            f"<blockquote>{html_prompt}</blockquote>"
            f"<h4>Automated checks</h4>"
            f"<ul>{html_checks}</ul>"
            f"{html_criteria}"
            f"<p><strong>Budgets:</strong> {budgets}.</p>"
            "</section>"
        )
    html_content = (
        "<style>\n"
        + "\n".join(style_rules)
        + "\n</style>\n"
        + '<div class="task-catalog" data-selected="|{{task:pipe}}|">\n'
        + '<p class="task-catalog-filter">Showing tasks matching Task filter '
        + "(choose All in the Task dropdown above to view all tasks).</p>\n"
        + "\n".join(html_cards)
        + "\n</div>"
    )
    panel = {
        "id": "task-catalog",
        "type": "html",
        "title": "Task catalog",
        "description": (
            "Registered eval task definitions from evals.catalogue.registry.TASKS, "
            "filtered by the Task dropdown."
        ),
        "htmlContent": html_content,
        "markdownContent": "\n\n---\n\n".join(markdown_blocks),
        "customChartContent": "",
        "queries": [],
        "queryType": "sql",
        "config": {"show_legends": False},
        "layout": {"x": 0, "y": 0, "w": 192, "h": max(36, len(tasks) * 16), "i": 1},
    }
    return {"tabId": "task-catalog", "name": "Task catalog", "panels": [panel]}


def load_task_catalog() -> list[dict[str, object]]:
    result = subprocess.run(
        ["uv", "run", "--directory", str(ROOT / "agent"), "python", "-m", "evals.catalogue.catalog"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    values = json.loads(result.stdout)
    if not isinstance(values, list):
        raise RuntimeError("The eval task catalog must be a list.")
    return cast(list[dict[str, object]], values)


def _find_by_name(
    values: Sequence[dict[str, object]], name: str, id_keys: tuple[str, ...]
) -> str | None:
    matches = [value for value in values if value.get("title", value.get("name")) == name]
    if not matches:
        return None
    for key in id_keys:
        value = matches[0].get(key)
        if isinstance(value, str) and value:
            return value
    raise RuntimeError(f"OpenObserve returned {name!r} without an id.")


def apply_definitions(
    client: OpenObserveClient,
    dashboards: Sequence[dict[str, object]],
    alerts: Sequence[dict[str, object]],
    alert_destination: str | None = None,
    task_catalog: Sequence[dict[str, object]] | None = None,
) -> tuple[int, int]:
    existing_dashboards = client.dashboards()
    for definition in dashboards:
        title = definition.get("title")
        if not isinstance(title, str):
            raise RuntimeError("Each dashboard definition must have a title.")
        existing_dashboard = next(
            (value for value in existing_dashboards if value.get("title") == title), None
        )
        dashboard_id = _find_by_name(
            existing_dashboards, title, ("dashboard_id", "dashboardId", "id")
        )
        path = f"/api/{client.org}/dashboards"
        method = "POST"
        body = json.loads(json.dumps(definition).replace("{{openobserve_url}}", client.base_url))
        if title == "Garden agent evals" and task_catalog is not None:
            body["tabs"].append(task_catalog_tab(task_catalog))
        if title == "Garden agent evals":
            _default_run_variable(body, latest_run_id(client))
        if dashboard_id is not None:
            dashboard_hash = existing_dashboard.get("hash") if existing_dashboard else None
            if not isinstance(dashboard_hash, str) or not dashboard_hash:
                raise RuntimeError(f"OpenObserve returned {title!r} without a dashboard hash.")
            method = "PUT"
            path += f"/{dashboard_id}?{urlencode({'hash': dashboard_hash})}"
            body["dashboardId"] = dashboard_id
        client.request(method, path, body)

    existing_alerts = client.alerts() if alerts else []
    for definition in alerts:
        if not definition.get("destinations") and not alert_destination:
            raise RuntimeError(
                "Set GARDEN_OPENOBSERVE_ALERT_DESTINATION to an existing alert destination."
            )
        name = definition.get("name")
        if not isinstance(name, str):
            raise RuntimeError("Each alert definition must have a name.")
        alert_id = _find_by_name(existing_alerts, name, ("alert_id", "id"))
        path = f"/api/v2/{client.org}/alerts"
        method = "POST"
        body = json.loads(json.dumps(definition).replace("{{openobserve_url}}", client.base_url))
        if alert_destination:
            body["destinations"] = [alert_destination]
        if alert_id is not None:
            method = "PUT"
            path += f"/{alert_id}"
        client.request(method, path, body)
    return len(dashboards), len(alerts)


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--url",
        default=os.environ.get("GARDEN_OPENOBSERVE_URL", DEFAULT_URL),
        help="OpenObserve base URL",
    )
    parser.add_argument("--org", default=os.environ.get("GARDEN_OPENOBSERVE_ORG", "default"))
    parser.add_argument(
        "--username",
        default=os.environ.get("GARDEN_OPENOBSERVE_USERNAME", DEFAULT_USERNAME),
    )
    parser.add_argument(
        "--alert-destination",
        default=os.environ.get("GARDEN_OPENOBSERVE_ALERT_DESTINATION"),
        help="Name of an existing OpenObserve alert destination",
    )
    parser.add_argument("--password", default=os.environ.get("GARDEN_OPENOBSERVE_PASSWORD"))
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    if not args.password:
        raise SystemExit(
            "Set GARDEN_OPENOBSERVE_PASSWORD or pass --password to apply the dashboards."
        )
    client = OpenObserveClient(args.url, args.org, args.username, args.password)
    dashboards, alerts = load_definitions()
    active_alerts = (
        alerts
        if args.alert_destination
        else [alert for alert in alerts if alert.get("destinations")]
    )
    try:
        ensure_stream_schemas(client)
        dashboard_count, alert_count = apply_definitions(
            client, dashboards, active_alerts, args.alert_destination, load_task_catalog()
        )
    except RuntimeError as error:
        raise SystemExit(str(error)) from None
    print(f"Applied {dashboard_count} dashboards and {alert_count} alerts to {args.url}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
