"""週次バッチ: S3 正規化データ → 社員×日付の勤怠表 → Teams 投稿。

EventBridge Scheduler から毎週月曜に起動され、前週（月〜日）の正規化レコードを
社員ごとに集約し、Markdown テーブルで専用チャネルへ投稿する。CSV も S3 に保存する。

Markdown 整形の前提（report_usage.py の実測知見を踏襲）:
  - Teams（Power Automate 経由）は単独 \n がスペースに潰れる（ソフト改行）
  - 空行(\n\n) は段落区切り。コードブロック(```)は非対応
  → 桁揃えは空白でなく Markdown テーブルで行う

環境変数:
  ATTENDANCE_BUCKET     勤怠データ S3 バケット
  WEBHOOK_PARAM         Teams Workflows webhook URL を格納した SSM Parameter 名
  LEAVE_LOOKBACK_DAYS   事前申請（有給等）を拾うため、集計対象週より何日前まで正規化 JSONL を読むか（既定 21）
  GRAPH_SECRET_PARAM    Graph 資格情報 JSON の SSM Parameter 名。client_secret_expires（YYYY-MM-DD）を
                        読んで期限切れ前の警告をレポート冒頭に出す（未設定ならチェックしない）
  SECRET_EXPIRY_WARN_DAYS  期限の何日前から警告するか（既定 30。週次なので約4回通知される）
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

import boto3

from date_extract import merge_target_dates
from teams import post_teams

_PUNCH_TYPES = {"clock_in", "clock_out", "overtime"}

logger = logging.getLogger()
logger.setLevel(logging.INFO)

JST = timezone(timedelta(hours=9))

BUCKET = os.environ["ATTENDANCE_BUCKET"]
WEBHOOK_PARAM = os.environ["WEBHOOK_PARAM"]
# 有給は数週間前に申請されるため、対象週の JSONL だけでは拾えない。
# レコードは ingest 実行日（≒投稿日）のファイルに保存され、target_date は申請対象日。
LEAVE_LOOKBACK_DAYS = int(os.environ.get("LEAVE_LOOKBACK_DAYS", "21"))
GRAPH_SECRET_PARAM = os.environ.get("GRAPH_SECRET_PARAM")
SECRET_EXPIRY_WARN_DAYS = int(os.environ.get("SECRET_EXPIRY_WARN_DAYS", "30"))

s3 = boto3.client("s3")
ssm = boto3.client("ssm")

_NORMALIZED_PREFIX = "attendance/normalized"
_REPORT_PREFIX = "attendance/reports"

# 表示用ラベル（type → 日本語）
TYPE_LABELS = {
    "clock_in": "出勤",
    "clock_out": "退勤",
    "late": "遅刻",
    "early_leave": "早退",
    "paid_leave": "休暇",
    "absence": "欠勤",
    "remote": "在宅",
    "out_of_office": "終日外出",
    "overtime": "残業",
    "other": "報告",
    "unknown": "不明",
}


def _prev_week_range(today_jst: datetime) -> tuple[datetime, datetime]:
    """今日(月曜想定)から見た前週の月曜〜日曜を返す。"""
    this_monday = (today_jst - timedelta(days=today_jst.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = this_monday - timedelta(days=7)
    end = this_monday - timedelta(days=1)
    return start, end


def _load_records(start: datetime, end: datetime) -> list[dict]:
    """対象週のレコードに加え、事前申請を拾うため LEAVE_LOOKBACK_DAYS 日前までの JSONL も読む。

    集約側は target_date で対象週に絞るので、過去ファイルに残った「来週有給」等が
    表示週のセルに載る。ingest は 05:00 JST 実行のため投稿の翌日ファイルに入ることがあり、
    1 日分余分に遡る。
    """
    records = []
    day = start - timedelta(days=LEAVE_LOOKBACK_DAYS + 1)
    # 上限も +1 日。日中の投稿は翌日ファイルに入るため、前週日曜分は当週月曜ファイルにある
    # （target_date で週に絞るので、翌週分が混ざることはない）。
    while day <= end + timedelta(days=1):
        key = f"{_NORMALIZED_PREFIX}/{day:%Y/%m/%d}.jsonl"
        try:
            body = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read().decode("utf-8")
        except s3.exceptions.NoSuchKey:
            day += timedelta(days=1)
            continue
        for line in body.splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))
        day += timedelta(days=1)
    return records


# 独立して1行表示する在席状態（出退勤とは別に、その日の勤務形態を表す）。
_STANDALONE_LABELS = {
    "remote": "在宅",
    "out_of_office": "終日外出",
    "paid_leave": "休暇",
    "absence": "欠勤",
}

# 半休は type では区別できない（paid_leave 止まり、または退勤連絡に併記される）ため、
# 本文からコード側で検出して注記する。全日の休みは「休暇」のまま。
_HALF_DAY_RE = re.compile(r"午前休|午後休|半休")


def _half_day_label(day_records: list[dict]) -> str | None:
    for r in day_records:
        m = _HALF_DAY_RE.search(r.get("raw_text") or "")
        if m:
            return m.group(0)
    return None


def _format_cell_lines(day_records: list[dict]) -> list[str]:
    """同一社員・同一日のレコード群を「状態／出勤／退勤」の表示行に整形する。

    形式:
        在宅              （remote 等の在席状態があれば）
        出勤：08:58（遅刻） （clock_in。late があれば注記）
        退勤：19:40（残業） （clock_out。overtime/early_leave があれば注記）
    """
    types = [r.get("type") for r in day_records]

    def first_time(*wanted):
        for r in day_records:
            if r.get("type") in wanted and r.get("time"):
                return r["time"]
        return None

    lines: list[str] = []
    half = _half_day_label(day_records)  # 午前休／午後休／半休 or None

    # 1) 在席状態（独立行）。重複は除きつつ出現順を保つ
    seen = set()
    for r in day_records:
        lbl = _STANDALONE_LABELS.get(r.get("type"))
        if not lbl:
            continue
        # 休暇が半休なら「休暇」ではなく午前休／午後休と表示する
        if r.get("type") == "paid_leave" and half:
            lbl = half
        if lbl not in seen:
            seen.add(lbl)
            lines.append(lbl)
    # 退勤連絡等（clock_out）に半休が併記されていた場合も注記を立てる
    if half and half not in seen:
        seen.add(half)
        lines.append(half)

    # 2) 出勤行（遅刻注記）
    in_time = first_time("clock_in") or first_time("late")
    in_notes = ["遅刻"] if "late" in types else []
    if in_time or "clock_in" in types:
        note = f"（{'／'.join(in_notes)}）" if in_notes else ""
        lines.append(f"出勤：{in_time or '—'}{note}")
    elif in_notes:  # 遅刻連絡のみで出勤打刻なし
        lines.append(f"出勤：{in_time or '—'}（{'／'.join(in_notes)}）")

    # 3) 退勤行（残業／早退注記）
    out_time = first_time("clock_out") or first_time("early_leave")
    out_notes = []
    if "overtime" in types:
        out_notes.append("残業")
    if "early_leave" in types:
        out_notes.append("早退")
    if out_time or "clock_out" in types or out_notes:
        note = f"（{'／'.join(out_notes)}）" if out_notes else ""
        lines.append(f"退勤：{out_time or '—'}{note}")

    return lines


def _aggregate(records: list[dict], start: datetime):
    """employee_name → {date_str → [表示行,...]} に集約（状態／出勤／退勤の3系統に整形）。"""
    week_days = [(start + timedelta(days=i)) for i in range(7)]
    date_strs = [f"{d:%m/%d}" for d in week_days]
    iso_dates = [f"{d:%Y-%m-%d}" for d in week_days]

    # まず (emp, col) ごとに、投稿時刻順でレコードを溜める
    grouped: dict[str, dict[str, list[tuple[str, dict]]]] = {}
    for r in records:
        emp = r.get("employee_name") or r.get("employee_id") or "(unknown)"
        merged = merge_target_dates(r, r.get("raw_text") or "", r.get("posted_at_jst") or "")
        target_dates = merged.get("target_dates") or ([merged.get("target_date")] if merged.get("target_date") else [])
        sort_key = r.get("posted_at_jst") or "9999"
        primary = merged.get("target_date")
        for td in target_dates:
            if td not in iso_dates:
                continue
            col = date_strs[iso_dates.index(td)]
            rec = r
            # 退勤連絡に複数の休暇日が混在する場合、主日付以外は休暇として展開する
            if r.get("type") in _PUNCH_TYPES and td != primary and len(target_dates) > 1:
                rec = {**r, "type": "paid_leave", "time": None}
            grouped.setdefault(emp, {}).setdefault(col, []).append((sort_key, rec))

    by_emp: dict[str, dict[str, list[str]]] = {}
    for emp, cols in grouped.items():
        by_emp[emp] = {}
        for col, entries in cols.items():
            day_records = [r for _, r in sorted(entries, key=lambda x: x[0])]
            by_emp[emp][col] = _format_cell_lines(day_records)
    return by_emp, date_strs


def _build_markdown(period_label: str, by_emp: dict, date_strs: list[str]) -> str:
    header = "| 社員 | " + " | ".join(date_strs) + " |"
    sep = "|:--|" + "".join(["--:|"] * len(date_strs))
    lines = [f"**【勤怠週次サマリ】{period_label}**", "", header, sep]
    for emp in sorted(by_emp):
        cells = []
        for col in date_strs:
            entries = by_emp[emp].get(col, [])
            cells.append("<br>".join(entries) if entries else "-")
        lines.append(f"| {emp} | " + " | ".join(cells) + " |")
    if not by_emp:
        lines.append("| (該当データなし) |" + " |" * len(date_strs))
    return "\n".join(lines)


def _build_csv(by_emp: dict, date_strs: list[str]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["社員"] + date_strs)
    for emp in sorted(by_emp):
        writer.writerow([emp] + [" / ".join(by_emp[emp].get(c, [])) for c in date_strs])
    return buf.getvalue()


def _secret_expiry_notice(secret: dict, today: datetime) -> str | None:
    """Entra クライアントシークレットの期限が近い/過ぎている/未登録なら警告文を返す。

    Entra にはアプリ登録シークレットの期限切れ通知がないため、更新時に SSM へ
    client_secret_expires（Entra の「証明書とシークレット」の有効期限）を併記してもらい、ここで判定する。
    """
    raw = secret.get("client_secret_expires")
    if not raw:
        return (
            "⚠️ **Entra クライアントシークレットの有効期限が未登録です。** "
            "SSM `graph-credentials` に `\"client_secret_expires\":\"YYYY-MM-DD\"` を追加してください。"
        )
    try:
        expires = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return f"⚠️ **Entra クライアントシークレットの有効期限の形式が不正です**（`{raw}`）。YYYY-MM-DD で登録してください。"
    days_left = (expires - today.date()).days
    if days_left < 0:
        return f"🚨 **Entra クライアントシークレットが {expires} に期限切れです。** 至急更新してください（勤怠取り込みが停止しています）。"
    if days_left <= SECRET_EXPIRY_WARN_DAYS:
        return (
            f"⚠️ **Entra クライアントシークレットの有効期限が近づいています**（{expires}、あと {days_left} 日）。"
            "新しいシークレットを発行し、SSM の client_secret と client_secret_expires を更新してください。"
        )
    return None


def _load_secret_expiry_notice(today: datetime) -> str | None:
    """期限チェック自体の失敗で週次レポートを止めないよう、例外は警告文に変換する。"""
    if not GRAPH_SECRET_PARAM:
        return None
    try:
        val = ssm.get_parameter(Name=GRAPH_SECRET_PARAM, WithDecryption=True)["Parameter"]["Value"]
        return _secret_expiry_notice(json.loads(val), today)
    except Exception:  # noqa: BLE001
        logger.exception("シークレット期限チェックに失敗")
        return "⚠️ Entra クライアントシークレットの期限チェックに失敗しました（Lambda ログを確認してください）。"


def lambda_handler(event, context):
    today = datetime.now(JST)
    start, end = _prev_week_range(today)
    period_label = f"{start:%Y-%m-%d}〜{end:%Y-%m-%d}"

    records = _load_records(start, end)
    by_emp, date_strs = _aggregate(records, start)

    # CSV を S3 に保存（Graph 添付はフェーズ2。まずはリンク可能な成果物として残す）
    csv_body = _build_csv(by_emp, date_strs)
    csv_key = f"{_REPORT_PREFIX}/{start:%Y-%m-%d}_{end:%Y-%m-%d}.csv"
    s3.put_object(Bucket=BUCKET, Key=csv_key, Body=csv_body.encode("utf-8-sig"))

    message = _build_markdown(period_label, by_emp, date_strs)
    notice = _load_secret_expiry_notice(today)
    if notice:
        message = f"{notice}\n\n{message}"
    webhook_url = ssm.get_parameter(Name=WEBHOOK_PARAM, WithDecryption=True)["Parameter"]["Value"]
    post_teams(webhook_url, message)

    logger.info("週次レポート投稿完了 period=%s 社員数=%d", period_label, len(by_emp))
    return {"period": period_label, "employees": len(by_emp), "csv_key": csv_key}
