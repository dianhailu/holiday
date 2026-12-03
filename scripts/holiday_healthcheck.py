#!/usr/bin/env python3
"""Health-check GitHub Actions holiday reminder workflows.

- Detect workflows disabled by inactivity
- Try to re-enable them via GitHub API
- Optionally alert Feishu when something is wrong
- Write a small status file for keepalive commits
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=7))
REPO_ROOT = Path(__file__).resolve().parents[1]
STATUS_PATH = REPO_ROOT / "data" / "healthcheck-status.json"

# Workflow filenames we must keep alive.
WATCH_PATHS = {
    ".github/workflows/id-holiday-reminders.yml",
    ".github/workflows/th-holiday-reminders.yml",
    ".github/workflows/holiday-healthcheck.yml",
}


def github_request(method: str, url: str, token: str, data: dict | None = None) -> dict | list | None:
    body = None if data is None else json.dumps(data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "holiday-healthcheck",
            **({"Content-Type": "application/json"} if body else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub HTTP {exc.code} {method} {url}: {detail}") from exc


def post_feishu(text: str, webhook_url: str) -> None:
    payload = {"msg_type": "text", "content": {"text": text}}
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    code = result.get("code", result.get("StatusCode"))
    if code not in (0, None):
        raise RuntimeError(f"Feishu API error: {result}")


def main() -> int:
    token = os.getenv("GITHUB_TOKEN", "").strip()
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()  # owner/name
    webhook = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    alert = os.getenv("ALERT_ON_ISSUE", "true").strip().lower() in {"1", "true", "yes", "on"}
    dry_run = os.getenv("DRY_RUN", "").strip().lower() in {"1", "true", "yes", "on"}

    if not token or not repo:
        print("GITHUB_TOKEN and GITHUB_REPOSITORY are required.", file=sys.stderr)
        return 2

    api = f"https://api.github.com/repos/{repo}"
    workflows = github_request("GET", f"{api}/actions/workflows?per_page=100", token)
    assert isinstance(workflows, dict)

    watched = []
    for wf in workflows.get("workflows", []):
        if wf.get("path") in WATCH_PATHS:
            watched.append(wf)

    if not watched:
        print("No watched workflows found.", file=sys.stderr)
        return 1

    now = datetime.now(TZ)
    problems: list[str] = []
    fixed: list[str] = []
    ok_names: list[str] = []

    for wf in watched:
        name = wf["name"]
        state = wf.get("state", "unknown")
        path = wf.get("path")
        wf_id = wf["id"]
        print(f"check: {name} | state={state} | path={path}")

        if state == "active":
            ok_names.append(name)
            continue

        problems.append(f"{name} 状态异常: {state}")
        if dry_run:
            print(f"dry-run: would enable workflow id={wf_id}")
            continue

        try:
            github_request("PUT", f"{api}/actions/workflows/{wf_id}/enable", token)
            fixed.append(name)
            print(f"enabled: {name}")
        except Exception as exc:
            problems.append(f"{name} 自动启用失败: {exc}")
            print(f"ERROR enable {name}: {exc}", file=sys.stderr)

    # Freshness: Indonesia should have any successful run within last 3 days once active.
    # (schedule may lag one day right after re-enable; manual runs also count.)
    id_wf = next((w for w in watched if w["path"].endswith("id-holiday-reminders.yml")), None)
    if id_wf and id_wf.get("state") == "active" and id_wf["name"] not in fixed:
        runs = github_request(
            "GET",
            f"{api}/actions/workflows/{id_wf['id']}/runs?per_page=10",
            token,
        )
        assert isinstance(runs, dict)
        latest_ok = next(
            (run for run in runs.get("workflow_runs", []) if run.get("conclusion") == "success"),
            None,
        )
        if latest_ok:
            created = datetime.fromisoformat(latest_ok["created_at"].replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - created).total_seconds() / 3600
            print(
                f"indonesia latest success event={latest_ok.get('event')} "
                f"age_hours={age_hours:.1f}"
            )
            if age_hours > 72:
                problems.append(
                    "Indonesia 超过 72 小时无成功运行"
                    f"（最近: {latest_ok['created_at']} / {latest_ok.get('event')}）"
                )
        else:
            problems.append("Indonesia 尚无成功运行记录")

    status = {
        "checked_at": now.isoformat(),
        "repository": repo,
        "ok": ok_names,
        "fixed": fixed,
        "problems": problems,
    }
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATUS_PATH.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("wrote", STATUS_PATH)

    if problems and alert and webhook and not dry_run:
        lines = [
            "⚠️ 假期提醒健康检查异常",
            f"仓库: {repo}",
            f"时间: {now.strftime('%Y-%m-%d %H:%M')} (WIB)",
        ]
        if fixed:
            lines.append("已自动重新启用: " + ", ".join(fixed))
        lines.append("问题:")
        lines.extend(f"- {p}" for p in problems)
        post_feishu("\n".join(lines), webhook)
        print("alerted: feishu")
    elif fixed and alert and webhook and not dry_run:
        post_feishu(
            "\n".join(
                [
                    "✅ 假期提醒工作流已自动恢复",
                    f"仓库: {repo}",
                    "重新启用: " + ", ".join(fixed),
                    f"时间: {now.strftime('%Y-%m-%d %H:%M')} (WIB)",
                ]
            ),
            webhook,
        )
        print("alerted: feishu (recovered)")

    # Exit 0 even after auto-fix, so keepalive commit can proceed.
    # Exit 1 only when unresolved problems remain.
    unresolved = [p for p in problems if "自动启用失败" in p or "超过 72 小时" in p or "尚无成功" in p]
    # If we just fixed disable, don't fail the job.
    if fixed and not any("自动启用失败" in p for p in problems):
        return 0
    return 1 if unresolved else 0


if __name__ == "__main__":
    raise SystemExit(main())
