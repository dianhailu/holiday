#!/usr/bin/env python3
"""Send Feishu reminders for Argentine holidays.

Includes national holidays (feriados nacionales) and statutory non-working days
(días no laborables). Tourism days are excluded.
Reminder offsets: +30, +7, +3, +1, 0 (today), -1 (day after holiday).

Languages: Chinese and Spanish.
The audience is in China, so reminders use the same morning schedule and
calendar date as Indonesia: 08:00 Asia/Jakarta (UTC+7).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

TZ = timezone(timedelta(hours=7))
REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"

WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAY_ES = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")

REMINDER_META = {
    30: {"zh_title": "阿根廷业务假期 · 提前 30 天", "es_title": "Feriados AR · 30 días antes"},
    7: {"zh_title": "阿根廷业务假期 · 提前 7 天", "es_title": "Feriados AR · 7 días antes"},
    3: {"zh_title": "阿根廷业务假期 · 提前 3 天", "es_title": "Feriados AR · 3 días antes"},
    1: {"zh_title": "阿根廷业务假期 · 明天", "es_title": "Feriados AR · mañana"},
    0: {"zh_title": "阿根廷业务假期 · 今天", "es_title": "Feriados AR · hoy"},
    -1: {"zh_title": "阿根廷业务假期 · 已结束", "es_title": "Feriados AR · finalizado"},
}

DEFAULT_TYPES = {"national", "non_working"}


@dataclass(frozen=True)
class Holiday:
    date: date
    name_es: str
    name_zh: str
    type: str
    note_zh: str = ""
    note_es: str = ""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--today", help="Override today as YYYY-MM-DD (Jakarta date). Useful for dry runs.")
    parser.add_argument("--dry-run", action="store_true", help="Print messages instead of posting to Feishu.")
    return parser.parse_args()


def resolve_today(override: str | None) -> date:
    if override:
        return date.fromisoformat(override)
    return datetime.now(TZ).date()


def load_holidays_for_years(years: set[int]) -> list[Holiday]:
    holidays: list[Holiday] = []
    for year in sorted(years):
        path = DATA_DIR / f"ar-holidays-{year}.json"
        if not path.exists():
            print(f"warn: missing holiday file {path}", file=sys.stderr)
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for item in payload.get("holidays", []):
            holiday_type = item.get("type", "national")
            if holiday_type not in DEFAULT_TYPES:
                continue
            holidays.append(
                Holiday(
                    date=date.fromisoformat(item["date"]),
                    name_es=item["name_es"],
                    name_zh=item["name_zh"],
                    type=holiday_type,
                    note_zh=item.get("note_zh", ""),
                    note_es=item.get("note_es", ""),
                )
            )
    return holidays


def matched_reminders(today: date, holidays: list[Holiday]) -> list[tuple[int, Holiday]]:
    matches = []
    for holiday in holidays:
        day_diff = (holiday.date - today).days
        if day_diff in REMINDER_META:
            matches.append((day_diff, holiday))
    matches.sort(key=lambda row: (-row[0], row[1].date, row[1].name_zh))
    return matches


def type_label(holiday_type: str) -> tuple[str, str]:
    labels = {
        "national": ("全国公共假期", "feriado nacional"),
        "non_working": ("法定非工作日", "día no laborable"),
    }
    return labels[holiday_type]


def scope_phrase(holiday_type: str) -> tuple[str, str]:
    if holiday_type == "non_working":
        return "阿根廷法定非工作日", "Argentina tiene un día no laborable"
    return "阿根廷全国放假", "Argentina tiene un feriado nacional"


def build_bodies(day_diff: int, holiday: Holiday) -> tuple[str, str]:
    d = holiday.date.isoformat()
    name = holiday.name_zh
    name_es = holiday.name_es
    wd = WEEKDAY_ZH[holiday.date.weekday()]
    wd_es = WEEKDAY_ES[holiday.date.weekday()]
    scope_zh, scope_es = scope_phrase(holiday.type)

    if day_diff in (30, 7, 3):
        when_zh = {30: d, 7: f"7天后（{wd}，{d}）", 3: f"3天后（{wd}，{d}）"}[day_diff]
        when_es = {30: f"El {d}", 7: f"En 7 días ({wd_es}, {d})", 3: f"En 3 días ({wd_es}, {d})"}[day_diff]
        zh = f"{when_zh}，{scope_zh}（{name}），请提前安排工作及关注业务变化。"
        es = f"{when_es}, {scope_es} ({name_es}). Organicen el trabajo con anticipación y sigan los cambios en el negocio."
    elif day_diff == 1:
        zh = f"明天（{wd}，{d}），{scope_zh}（{name}）；请关注业务变化及数据情况。"
        es = f"Mañana ({wd_es}, {d}), {scope_es} ({name_es}). Sigan los cambios en el negocio y en los datos."
    elif day_diff == 0:
        zh = f"今天（{d}），{scope_zh}（{name}）；请各部门关注当前业务变化及数据情况。"
        es = f"Hoy ({d}), {scope_es} ({name_es}). Todos los equipos deben seguir los cambios actuales en el negocio y en los datos."
    elif day_diff == -1:
        label_zh, label_es = type_label(holiday.type)
        zh = f"阿根廷{label_zh}已结束；请各部门关注昨天业务变化及数据情况。（假期：{name}，{d}）"
        es = f"Finalizó el día de ayer en Argentina ({label_es}: {name_es}, {d}). Todos los equipos deben revisar los cambios del negocio y los datos de ayer."
    else:
        raise ValueError(f"unsupported day_diff: {day_diff}")

    if holiday.type == "non_working" and day_diff != -1:
        zh += "私营企业由雇主决定是否放假；银行、保险及类似金融活动按各自规定安排。"
        es += " En el sector privado, cada empleador decide si se trabaja; los bancos, las aseguradoras y actividades financieras similares se rigen por sus propias normas."

    if holiday.note_zh:
        zh += holiday.note_zh
        es += " " + holiday.note_es
    elif holiday.date.weekday() >= 5 and day_diff != -1:
        zh += "该假期适逢周末，不额外顺延。"
        es += " Este feriado cae en fin de semana y no se traslada."
    return zh, es


def build_message(today: date, day_diff: int, holiday: Holiday) -> str:
    meta = REMINDER_META[day_diff]
    type_zh, type_es = type_label(holiday.type)
    zh_body, es_body = build_bodies(day_diff, holiday)
    return "\n".join(
        [
            f"🇦🇷 {meta['zh_title']} / {meta['es_title']}",
            "",
            f"假期：{holiday.name_zh}（{type_zh}）",
            f"Fecha: {holiday.date.isoformat()} · {holiday.name_es} ({type_es})",
            "",
            f"【中文】{zh_body}",
            "",
            f"【Español】{es_body}",
        ]
    )


def feishu_sign(secret: str, timestamp: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def validate_webhook_url(webhook_url: str) -> None:
    if not webhook_url.startswith("https://"):
        raise RuntimeError("FEISHU_WEBHOOK_URL must start with https://")
    if "hook" not in webhook_url:
        raise RuntimeError(
            "FEISHU_WEBHOOK_URL does not look like a Feishu/Lark bot webhook "
            "(expected .../bot/v2/hook/...)."
        )


def explain_feishu_error(result: dict) -> str:
    code = result.get("code", result.get("StatusCode"))
    hints = {
        19021: "签名校验失败：机器人若开启了签名，请把密钥配到 FEISHU_SECRET；若未开启，请删除该 Secret。",
        19022: "时间戳无效或过期：请确认 Actions runner 时间正常，并重试。",
        19024: "Webhook 地址无效或机器人已被移除：请重新复制群机器人 Webhook。",
        11232: "消息内容被拦截：请检查文案是否触发了飞书安全关键词。",
    }
    hint = hints.get(code, "请检查 FEISHU_WEBHOOK_URL / FEISHU_SECRET 是否配置正确。")
    return f"Feishu API error: {result}. Hint: {hint}"


def post_feishu(text: str, webhook_url: str, secret: str | None) -> None:
    validate_webhook_url(webhook_url)
    payload: dict = {
        "msg_type": "text",
        "content": {"text": text},
    }
    if secret:
        timestamp = str(int(datetime.now(TZ).timestamp()))
        payload["timestamp"] = timestamp
        payload["sign"] = feishu_sign(secret, timestamp)

    request = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Feishu HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Feishu request failed: {exc}") from exc

    try:
        result = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Feishu returned non-JSON body: {body}") from exc

    code = result.get("code", result.get("StatusCode"))
    if code not in (0, None):
        raise RuntimeError(explain_feishu_error(result))


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    args = parse_args()
    dry_run = args.dry_run or env_flag("DRY_RUN")

    today_raw = (args.today or os.getenv("TODAY_OVERRIDE") or "").strip() or None
    today = resolve_today(today_raw)
    years = {
        today.year,
        (today + timedelta(days=30)).year,
        (today - timedelta(days=1)).year,
    }
    holidays = load_holidays_for_years(years)
    matches = matched_reminders(today, holidays)

    webhook_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    secret = os.getenv("FEISHU_SECRET", "").strip() or None
    print(
        f"debug: today={today.isoformat()} dry_run={dry_run} "
        f"webhook_set={bool(webhook_url)} secret_set={bool(secret)} "
        f"matches={len(matches)} holidays_loaded={len(holidays)}"
    )

    if not matches:
        print(f"No holiday reminders for {today.isoformat()} (WIB).")
        return 0

    if not dry_run and not webhook_url:
        print("FEISHU_WEBHOOK_URL is required unless --dry-run is set.", file=sys.stderr)
        return 2

    for index, (day_diff, holiday) in enumerate(matches):
        if index and not dry_run:
            time.sleep(1)
        text = build_message(today, day_diff, holiday)
        print("---")
        print(text)
        if dry_run:
            continue
        try:
            post_feishu(text, webhook_url, secret)
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print("posted: ok")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
