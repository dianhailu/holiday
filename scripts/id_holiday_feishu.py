#!/usr/bin/env python3
"""Send Feishu reminders for Indonesian public holidays.

Audience: China-based teammates monitoring Indonesia business and data.
Reminder offsets (relative to holiday date):
  +30, +7, +3, +1, 0 (today), -1 (day after holiday).

Finance (bank closures): government offices and banks close on national holidays and
joint leave days (cuti bersama). Each weekday holiday is merged with adjacent
holidays and weekends into one bank-closure block; finance is @mentioned via
FINANCE_AT_USER_IDS (comma separated Feishu user_id / open_id). Finance gets three messages per block: 7 days before the last
bank working day, on the last bank working day, and on the first day banks reopen.

Timezone: Asia/Jakarta (WIB). Default schedule: 08:00 WIB via cron.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Fixed WIB offset so CI does not depend on tzdata / ZoneInfo databases.
TZ = timezone(timedelta(hours=7))
REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"

# Monday=0 ... Sunday=6
WEEKDAY_ZH = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
WEEKDAY_ID = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")

# day_diff = holiday_date - today
REMINDER_META = {
    30: {"zh_title": "印尼业务假期 · 提前 30 天", "id_title": "Libur bisnis ID · H-30"},
    7: {"zh_title": "印尼业务假期 · 提前 7 天", "id_title": "Libur bisnis ID · H-7"},
    3: {"zh_title": "印尼业务假期 · 提前 3 天", "id_title": "Libur bisnis ID · H-3"},
    1: {"zh_title": "印尼业务假期 · 明天", "id_title": "Libur bisnis ID · H-1"},
    0: {"zh_title": "印尼业务假期 · 今天", "id_title": "Libur bisnis ID · hari ini"},
    -1: {"zh_title": "印尼业务假期 · 已结束", "id_title": "Libur bisnis ID · selesai"},
}


FINANCE_STAGE_META = {
    "h7": {
        "zh_title": "印尼银行停工提醒 · 财务 · 提前 7 天",
        "id_title": "Libur bank ID · Keuangan · H-7",
    },
    "last": {
        "zh_title": "印尼银行停工提醒 · 财务 · 今天是最后银行工作日",
        "id_title": "Libur bank ID · Keuangan · hari kerja terakhir",
    },
    "resume": {
        "zh_title": "印尼银行停工提醒 · 财务 · 今日复工",
        "id_title": "Libur bank ID · Keuangan · bank buka kembali",
    },
}


@dataclass(frozen=True)
class Holiday:
    date: date
    name_id: str
    name_zh: str
    type: str


@dataclass(frozen=True)
class ClosureBlock:
    start: date
    end: date
    last_work_day: date
    resume_day: date
    holidays: tuple[Holiday, ...]

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--today",
        help="Override today as YYYY-MM-DD (Jakarta calendar date). Useful for dry runs.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print messages instead of posting to Feishu.",
    )
    parser.add_argument(
        "--include-joint-leave",
        action="store_true",
        help="Also remind for cuti bersama (joint leave), not only libur nasional.",
    )
    return parser.parse_args()


def resolve_today(override: str | None) -> date:
    if override:
        return date.fromisoformat(override)
    return datetime.now(TZ).date()


def load_holidays_for_years(years: set[int], include_joint_leave: bool) -> list[Holiday]:
    holidays: list[Holiday] = []
    for year in sorted(years):
        path = DATA_DIR / f"id-holidays-{year}.json"
        if not path.exists():
            print(f"warn: missing holiday file {path}", file=sys.stderr)
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for item in payload.get("holidays", []):
            holiday_type = item.get("type", "national")
            if holiday_type != "national" and not include_joint_leave:
                continue
            holidays.append(
                Holiday(
                    date=date.fromisoformat(item["date"]),
                    name_id=item["name_id"],
                    name_zh=item["name_zh"],
                    type=holiday_type,
                )
            )
    return holidays


def build_closure_blocks(holidays: list[Holiday]) -> list[ClosureBlock]:
    """Merge each weekday holiday (national or joint leave) with adjacent
    holidays/weekends into a bank-closure block.

    Holidays that fall on a weekend are not triggers on their own, since banks are
    already closed; they only extend a block when adjacent to a weekday holiday.
    """
    by_date = {h.date: h for h in holidays}

    def closed(d: date) -> bool:
        return d.weekday() >= 5 or d in by_date

    blocks: list[ClosureBlock] = []
    covered: set[date] = set()
    triggers = sorted((h for h in holidays if h.date.weekday() < 5), key=lambda h: h.date)
    for joint in triggers:
        if joint.date in covered:
            continue
        start = joint.date
        while closed(start - timedelta(days=1)):
            start -= timedelta(days=1)
        end = joint.date
        while closed(end + timedelta(days=1)):
            end += timedelta(days=1)
        last_work_day = start - timedelta(days=1)
        resume_day = end + timedelta(days=1)
        span = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        covered.update(span)
        in_block = tuple(by_date[d] for d in span if d in by_date)
        blocks.append(ClosureBlock(start, end, last_work_day, resume_day, in_block))
    return blocks


def matched_finance_reminders(today: date, blocks: list[ClosureBlock]) -> list[tuple[str, ClosureBlock]]:
    matches: list[tuple[str, ClosureBlock]] = []
    for block in blocks:
        if today == block.last_work_day - timedelta(days=7):
            matches.append(("h7", block))
        elif today == block.last_work_day:
            matches.append(("last", block))
        elif today == block.resume_day:
            matches.append(("resume", block))
    return matches


def fmt_day(d: date) -> str:
    return f"{d.isoformat()}（{weekday_zh(d)}）"


def short_id_date(d: date) -> str:
    months = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")
    return f"{d.day} {months[d.month - 1]}"


def parse_mention_ids(raw: str) -> list[str]:
    return [p.strip() for p in raw.replace("，", ",").replace(";", ",").split(",") if p.strip()]


def build_finance_message(stage: str, block: ClosureBlock, mention_ids: list[str] | None = None) -> str:
    meta = FINANCE_STAGE_META[stage]
    header = f"🇮🇩 {meta['zh_title']} / {meta['id_title']}"
    mention_line = " ".join(f'<at user_id="{uid}">财务</at>' for uid in (mention_ids or []))
    span_zh = f"{block.start.isoformat()} ~ {block.end.isoformat()}"
    span_id = f"{short_id_date(block.start)}–{short_id_date(block.end)}"
    resume = block.resume_day

    if stage == "h7":
        names: dict[tuple[str, str], list[str]] = {}
        for h in block.holidays:
            names.setdefault((h.name_zh, h.name_id), []).append(h.date.strftime("%m-%d"))
        joint_line = "；".join(
            f"{'、'.join(dates)}（{zh} / {idn}）" for (zh, idn), dates in names.items()
        )
        types = {h.type for h in block.holidays}
        if "joint_leave" in types and "national" in types:
            zh_intro = "这段时间包含全国法定假期和共同假期，期间印尼政府机构和银行放假，"
            id_intro = (
                "Periode ini mencakup hari libur nasional dan cuti bersama; "
                "kantor pemerintah dan bank tutup; "
            )
        elif "joint_leave" in types:
            zh_intro = "共同假期期间印尼政府机构和银行放假，"
            id_intro = "Selama cuti bersama, kantor pemerintah dan bank libur; "
        else:
            zh_intro = "全国法定假期期间，印尼企业和政府机构放假，"
            id_intro = "Selama hari libur nasional, perusahaan dan kantor pemerintah di Indonesia libur; "
        zh = (
            f"{zh_intro}银行柜台和部分跨行转账可能暂停或延迟到账。"
            "请财务提前安排资金调拨、放款备付金和大额转账，并和支付通道确认假期期间的处理安排。"
        )
        idn = (
            f"{id_intro}layanan bank dan sebagian "
            "transfer antarbank dapat berhenti atau tertunda. Mohon tim keuangan siapkan transfer "
            "dana, saldo pencairan, dan transfer besar lebih awal, serta konfirmasi jadwal libur "
            "dengan payment channel."
        )
        lines = [
            header,
            "",
            f"停工时间：{fmt_day(block.start)} ~ {fmt_day(block.end)}，共 {block.days} 天",
            f"假期：{joint_line}",
            f"最后银行工作日：{fmt_day(block.last_work_day)}｜复工：{fmt_day(resume)}",
        ]
    elif stage == "last":
        zh = (
            f"今天是假期前最后一个银行工作日（明天起停工 {block.days} 天，"
            f"{resume.strftime('%m-%d')} 复工）。请今天完成资金调拨、对账和需要银行处理的付款，"
            "并确认放款账户余额够用到复工。"
        )
        idn = (
            f"Hari ini hari kerja bank terakhir sebelum libur (libur {block.days} hari mulai besok, "
            f"kembali {short_id_date(resume)}). Mohon selesaikan transfer dana, rekonsiliasi, dan "
            "pembayaran via bank hari ini, serta pastikan saldo pencairan cukup sampai bank buka kembali."
        )
        lines = [header]
    elif stage == "resume":
        zh = (
            f"银行今天恢复营业（停工：{span_zh}）。请核对假期期间的到账、还款入账和退款，"
            "跟进延迟或失败的交易。"
        )
        idn = (
            f"Bank kembali beroperasi hari ini (libur {span_id}). Mohon cek dana masuk, pembayaran "
            "nasabah, dan refund selama libur, serta tindak lanjuti transaksi yang tertunda atau gagal."
        )
        lines = [header]
    else:
        raise ValueError(f"unsupported finance stage: {stage}")

    if mention_line:
        lines.insert(1, mention_line)
    lines.extend(["", f"【中文】{zh}", "", f"【Indonesia】{idn}"])
    return "\n".join(lines)


def matched_reminders(today: date, holidays: list[Holiday]) -> list[tuple[int, Holiday]]:
    wanted = set(REMINDER_META)
    matches: list[tuple[int, Holiday]] = []
    for holiday in holidays:
        day_diff = (holiday.date - today).days
        if day_diff in wanted:
            matches.append((day_diff, holiday))
    matches.sort(key=lambda row: (-row[0], row[1].date, row[1].name_zh))
    return matches


def type_label(holiday_type: str) -> tuple[str, str]:
    if holiday_type == "joint_leave":
        return "集体假期", "cuti bersama"
    return "法定假期", "hari libur nasional"


def weekday_zh(d: date) -> str:
    return WEEKDAY_ZH[d.weekday()]


def weekday_id(d: date) -> str:
    return WEEKDAY_ID[d.weekday()]


def build_bodies(day_diff: int, holiday: Holiday) -> tuple[str, str]:
    """Return (zh_body, id_body) for the reminder stage."""
    d = holiday.date.isoformat()
    name = holiday.name_zh
    wd = weekday_zh(holiday.date)
    wd_id = weekday_id(holiday.date)

    if day_diff == 30:
        zh = f"{d}，印尼放假（{name}），请提前安排工作及关注业务变化。"
        idn = (
            f"{d}, Indonesia libur ({holiday.name_id}). "
            "Mohon siapkan pekerjaan lebih awal dan pantau perubahan bisnis."
        )
    elif day_diff == 7:
        zh = f"下周{wd}（{d}），印尼放假（{name}），请提前安排工作及关注业务变化。"
        idn = (
            f"Minggu depan {wd_id} ({d}), Indonesia libur ({holiday.name_id}). "
            "Mohon siapkan pekerjaan lebih awal dan pantau perubahan bisnis."
        )
    elif day_diff == 3:
        zh = f"3天后（{wd}，{d}），印尼放假（{name}），请提前安排工作及关注业务变化。"
        idn = (
            f"3 hari lagi ({wd_id}, {d}), Indonesia libur ({holiday.name_id}). "
            "Mohon siapkan pekerjaan lebih awal dan pantau perubahan bisnis."
        )
    elif day_diff == 1:
        zh = f"明天（{wd}），印尼放假（{name}）；请关注业务变化及数据情况。"
        idn = (
            f"Besok ({wd_id}), Indonesia libur ({holiday.name_id}). "
            "Mohon pantau perubahan bisnis dan kondisi data."
        )
    elif day_diff == 0:
        zh = f"今天印尼放假（{name}）；请各部门关注当前业务变化及数据情况。"
        idn = (
            f"Hari ini Indonesia libur ({holiday.name_id}). "
            "Mohon seluruh tim pantau perubahan bisnis dan kondisi data saat ini."
        )
    elif day_diff == -1:
        zh = f"假期结束；请各部门关注昨天业务变化及数据情况。（假期：{name}，{d}）"
        idn = (
            f"Libur telah berakhir; mohon seluruh tim pantau perubahan bisnis "
            f"dan kondisi data kemarin. (Libur: {holiday.name_id}, {d})"
        )
    else:
        raise ValueError(f"unsupported day_diff: {day_diff}")
    return zh, idn


def build_message(today: date, day_diff: int, holiday: Holiday) -> str:
    meta = REMINDER_META[day_diff]
    type_zh, type_id = type_label(holiday.type)
    zh_body, id_body = build_bodies(day_diff, holiday)
    return "\n".join(
        [
            f"🇮🇩 {meta['zh_title']} / {meta['id_title']}",
            "",
            f"假期：{holiday.name_zh}（{type_zh}）",
            f"Tanggal: {holiday.date.isoformat()} · {holiday.name_id} ({type_id})",
            "",
            f"【中文】{zh_body}",
            "",
            f"【Indonesia】{id_body}",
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

    # Feishu custom bots usually return {"code":0,"msg":"success"}
    code = result.get("code", result.get("StatusCode"))
    if code not in (0, None):
        raise RuntimeError(explain_feishu_error(result))


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    args = parse_args()
    include_joint_leave = args.include_joint_leave or env_flag("INCLUDE_JOINT_LEAVE")
    dry_run = args.dry_run or env_flag("DRY_RUN")

    today_raw = (args.today or os.getenv("TODAY_OVERRIDE") or "").strip() or None
    today = resolve_today(today_raw)
    years = {
        today.year,
        (today + timedelta(days=30)).year,
        (today - timedelta(days=1)).year,
    }
    holidays = load_holidays_for_years(years, include_joint_leave=include_joint_leave)
    matches = matched_reminders(today, holidays)

    # Closure blocks can cross a year boundary, so load neighbouring years too.
    all_holidays = load_holidays_for_years(
        {today.year - 1, today.year, today.year + 1}, include_joint_leave=True
    )
    finance_matches = matched_finance_reminders(today, build_closure_blocks(all_holidays))

    messages = [build_message(today, day_diff, holiday) for day_diff, holiday in matches]
    mention_ids = parse_mention_ids(os.getenv("FINANCE_AT_USER_IDS", ""))
    messages += [build_finance_message(stage, block, mention_ids) for stage, block in finance_matches]

    webhook_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    secret = os.getenv("FEISHU_SECRET", "").strip() or None
    print(
        f"debug: today={today.isoformat()} dry_run={dry_run} "
        f"webhook_set={bool(webhook_url)} secret_set={bool(secret)} "
        f"matches={len(matches)} finance_matches={len(finance_matches)} "
        f"holidays_loaded={len(holidays)}"
    )

    if not messages:
        print(f"No holiday reminders for {today.isoformat()} (WIB).")
        return 0

    if not dry_run and not webhook_url:
        print("FEISHU_WEBHOOK_URL is required unless --dry-run is set.", file=sys.stderr)
        return 2

    for text in messages:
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
