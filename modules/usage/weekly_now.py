#!/usr/bin/python3
"""Send LA Portal's in-progress weekly usage report on demand."""

import argparse
import fcntl
from html import escape
import json
import socket
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory

sys.dont_write_bytecode = True
sys.path.insert(0, "/opt/la-portal/v1_core")
from generate_reports import DATABASE, workbook
from reporting import Reporting

HK = timezone(timedelta(hours=8))


def format_volume(value, unit):
    scale = {"GB": 1000**3, "GiB": 1024**3}[unit]
    return f"{value / scale:.3f} {unit}"


def report_body(start, cutoff, accounts, pending, month):
    unit = month.get("quota_unit", "GiB")
    allocated = sum(account["total_bytes"] for account in accounts)
    factor = month.get("billing_factor", 2)
    lines = [
        "Xray Weekly Usage Report - Week to Date",
        "",
        f"Start UTC: {start.astimezone(timezone.utc).isoformat(timespec='seconds')}",
        f"Latest collected sample UTC: {cutoff.astimezone(timezone.utc).isoformat(timespec='seconds')}",
        "",
        "Weekly traffic summary:",
        "",
    ]
    names = max([12, *(len(account["canonical_name"]) for account in accounts)])
    lines.extend(f"{account['canonical_name']:<{names}}  "
                 f"{format_volume(account['total_bytes'], unit):>16}" for account in accounts)
    lines.extend([
        "",
        f"Weekly allocated total: {format_volume(allocated, unit)}",
        f"Weekly pending: {format_volume(pending, unit)}",
        "",
        f"Billing period: {month['period_id']}",
        f"Monthly user traffic: {format_volume(month['monthly_total_bytes'], unit)}",
        f"Estimated VPS bandwidth x{factor}: {format_volume(month['estimated_vps_bytes'], unit)}",
        f"Remaining quota: {format_volume(month['remaining_bytes'], unit)}",
        "",
        "The current hour is partial. Missing hours display as zero.",
    ])
    return "\n".join(lines)


def mail_settings():
    config_path = Path("/etc/la-portal/mail.json")
    if not config_path.is_file():
        raise RuntimeError("Mail is not configured; run portal.py mail-setup --apply first")
    config = json.loads(config_path.read_text(encoding="utf-8"))
    return config["to"], config["from"], ["-C", "/etc/la-portal/msmtprc", "-a", "portal"]


def collect():
    report = Reporting(DATABASE)
    try:
        latest = report.db.execute(
            "SELECT MAX(observed_at_utc) FROM collection_batches"
        ).fetchone()[0]
        if not latest:
            raise RuntimeError("No traffic samples recorded")
        cutoff = datetime.fromisoformat(latest).astimezone(HK)
        now = datetime.now(HK)
        start = now.replace(hour=9, minute=0, second=0, microsecond=0)
        start -= timedelta(days=(start.weekday() - 4) % 7)
        if start > now:
            start -= timedelta(days=7)
        if cutoff < start:
            raise RuntimeError("No sample in the new report week; retry after the next collection")

        bucket_end = cutoff.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0
        ) + timedelta(hours=1)
        begin = start.astimezone(timezone.utc).isoformat()
        end = bucket_end.isoformat()
        week = report.weekly_window(end)
        week["hours"] = [
            row for row in week["hours"]
            if datetime.fromisoformat(row["hour_start_utc"]) >= start
        ]

        fields = ("upload_bytes", "download_bytes", "total_bytes")
        amounts = defaultdict(lambda: dict.fromkeys(fields, 0))
        for row in week["hours"]:
            for field in fields:
                amounts[row["canonical_name"]][field] += row[field]
        active = {row["canonical_name"] for row in report.rows(
            "SELECT canonical_name FROM accounts WHERE status = 'active'"
        )}
        accounts = [dict(canonical_name=name, **amounts[name])
                    for name in sorted(active | amounts.keys(), key=str.casefold)]
        pending = report.db.execute("""
            SELECT COALESCE(SUM(upload_bytes + download_bytes), 0)
            FROM v1_unmapped_hourly
            WHERE julianday(hour_start_utc) >= julianday(?)
              AND julianday(hour_start_utc) < julianday(?)
        """, (begin, end)).fetchone()[0]
        month = report.monthly_report()
        month["report_snapshot_utc"] = latest
        return start, cutoff, bucket_end, accounts, week["hours"], pending, month
    finally:
        report.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="Generate and validate without sending")
    args = parser.parse_args()
    with open("/var/lock/xray-usage-v1.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        start, cutoff, bucket_end, accounts, rows, pending, month = collect()

    utc_start = start.astimezone(timezone.utc)
    slots = [(utc_start + timedelta(hours=i)).isoformat()
             for i in range(int((bucket_end - utc_start).total_seconds()) // 3600)]
    recipient, sender, smtp_args = mail_settings()
    with TemporaryDirectory(prefix="weekly-now-") as directory:
        path = Path(directory) / "weekly_preview.xlsx"
        window = {"start_utc": utc_start.isoformat(), "end_utc_exclusive": cutoff.astimezone(timezone.utc).isoformat()}
        workbook(path, "Weekly Summary", "Week-to-Date Traffic by User", accounts,
                 slots, rows, month, pending, weekly_window=window)
        msg = EmailMessage()
        msg["Subject"] = f"Xray V1 Weekly Usage Report - {cutoff:%Y-%m-%d %H:%M} HKT ({socket.gethostname()}, Week to Date)"
        msg["To"] = recipient
        if sender:
            msg["From"] = sender
        body = report_body(start, cutoff, accounts, pending, month)
        msg.set_content(body)
        msg.add_alternative('<html><body><pre style="font-family:Consolas,monospace">'
                            + escape(body) + '</pre></body></html>', subtype="html")
        msg.add_attachment(path.read_bytes(), maintype="application",
                           subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           filename=path.name)
        if args.preview:
            from openpyxl import load_workbook
            book = load_workbook(path)
            try:
                if book.sheetnames != ["Weekly Summary", "Hourly Usage", "Monthly Status"]:
                    raise RuntimeError("Unexpected workbook structure")
            finally:
                book.close()
            if (msg.get_body(preferencelist=("html",)) is None
                    or len(list(msg.iter_attachments())) != 1
                    or "Weekly traffic summary:" not in body):
                raise RuntimeError("Unexpected report email structure")
            print(f"PREVIEW_OK {start.isoformat()} through {cutoff.isoformat()}; weekly body, one XLSX attachment")
            return

        subprocess.run(["msmtp", *smtp_args, recipient], input=msg.as_bytes(), check=True)
        print("SMTP_ACCEPTED: verify arrival in the recipient inbox")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))

