#!/usr/bin/env python3
"""Health-check GitHub Actions holiday reminder workflows.

- Detect workflows disabled by inactivity
- Try to re-enable them via GitHub API
- Remind before cron-job.org GitHub PAT expires
- Alert on recent failed reminder runs
- Optionally alert Feishu when something is wrong
- Write a small status file for keepalive commits
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=7))
REPO_ROOT = Path(__file__).resolve().parents[1]
STATUS_PATH = REPO_ROOT / "data" / "healthcheck-status.json"

# Workflow filenames we must keep alive.
WATCH_PATHS = {
    ".github/workflows/id-holiday-reminders.yml",
    ".github/workflows/th-holiday-reminders.yml",
    ".github/workflows/ar-holiday-reminders.yml",
    ".github/workflows/holiday-healthcheck.yml",
}

# Reminder workflows that cron-job.org should trigger every morning.
REMINDER_PATHS = {
    ".github/workflows/id-holiday-reminders.yml": "Indonesia",
    ".github/workflows/th-holiday-reminders.yml": "Thailand",
    ".github/workflows/ar-holiday-reminders.yml": "Argentina",
}

# Fine-grained PAT used by cron-job.org Authorization header.
# Override with CRON_GITHUB_PAT_EXPIRES=YYYY-MM-DD after rotating.
DEFAULT_PAT_EXPIRES = "2027-12-04"
PAT_ALERT_DAYS = (30, 14, 7, 3, 1, 0)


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

    # Freshness + recent failures for morning reminder workflows (cron-job.org dispatch).
    for wf in watched:
        if wf.get("path") not in REMINDER_PATHS:
            continue
        if wf.get("state") != "active" or wf["name"] in fixed:
            continue

        label = REMINDER_PATHS[wf["path"]]
        runs = github_request(
            "GET",
            f"{api}/actions/workflows/{wf['id']}/runs?per_page=10",
            token,
        )
        assert isinstance(runs, dict)
        workflow_runs = runs.get("workflow_runs", [])

        latest_ok = next(
            (run for run in workflow_runs if run.get("conclusion") == "success"),
            None,
        )
        if latest_ok:
            created = datetime.fromisoformat(latest_ok["created_at"].replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - created).total_seconds() / 3600
            print(
                f"{label.lower()} latest success event={latest_ok.get('event')} "
                f"age_hours={age_hours:.1f}"
            )
            if age_hours > 72:
                problems.append(
                    f"{label} 超过 72 小时无成功运行"
                    f"（最近: {latest_ok['created_at']} / {latest_ok.get('event')}）"
                    "；请检查 cron-job.org 任务是否停用或 GitHub PAT 是否失效"
                )
        else:
            problems.append(f"{label} 尚无成功运行记录")

        latest = workflow_runs[0] if workflow_runs else None
        if latest and latest.get("conclusion") == "failure":
            created = datetime.fromisoformat(latest["created_at"].replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - created).total_seconds() / 3600
            if age_hours <= 36:
                problems.append(
                    f"{label} 最近一次运行失败"
                    f"（{latest['created_at']} / {latest.get('html_url', '')}）"
                )

    # cron-job.org uses a fine-grained GitHub PAT; remind before it expires.
    pat_expires_raw = os.getenv("CRON_GITHUB_PAT_EXPIRES", DEFAULT_PAT_EXPIRES).strip()
    try:
        pat_expires = date.fromisoformat(pat_expires_raw)
    except ValueError:
        problems.append(f"CRON_GITHUB_PAT_EXPIRES 格式无效: {pat_expires_raw}（需要 YYYY-MM-DD）")
        pat_expires = None

    pat_days_left = None
    if pat_expires is not None:
        pat_days_left = (pat_expires - now.date()).days
        print(f"cron GitHub PAT expires {pat_expires.isoformat()} ({pat_days_left} day(s) left)")
        if pat_days_left < 0:
            problems.append(
                f"cron-job.org 使用的 GitHub PAT 已过期（{pat_expires.isoformat()}）；"
                "请更换 token 并更新所有 cron 任务（印尼、泰国、阿根廷）的 Authorization 标头"
            )
        elif pat_days_left in PAT_ALERT_DAYS:
            problems.append(
                f"请更换 cron-job.org 的 GitHub PAT（还剩 {pat_days_left} 天，"
                f"到期日 {pat_expires.isoformat()}）；"
                "在 GitHub 创建新 fine-grained token 后更新所有任务（印尼、泰国、阿根廷）的 Authorization"
            )

    status = {
        "checked_at": now.isoformat(),
        "repository": repo,
        "ok": ok_names,
        "fixed": fixed,
        "problems": problems,
        "cron_github_pat_expires": pat_expires.isoformat() if pat_expires else pat_expires_raw,
        "cron_github_pat_days_left": pat_days_left,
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
    unresolved = [
        p
        for p in problems
        if any(
            key in p
            for key in (
                "自动启用失败",
                "超过 72 小时",
                "尚无成功",
                "最近一次运行失败",
                "GitHub PAT",
                "CRON_GITHUB_PAT_EXPIRES",
            )
        )
    ]
    # If we just fixed disable, don't fail the job unless other issues remain.
    if fixed and not any("自动启用失败" in p for p in problems) and not unresolved:
        return 0
    return 1 if unresolved else 0


if __name__ == "__main__":
    raise SystemExit(main())
