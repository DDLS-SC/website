#!/usr/bin/env python3
"""Send (or dry-run) profile verification emails to DDLS students.

Reads student/<cohort>/*.json, renders a personalized message from
script/templates/profile_verification_email.txt, and either writes the
bodies to research/verification_emails/ (default) or delivers them via SMTP.

Operator notes
--------------
1. Always dry-run first and spot-check a few files under research/verification_emails/.
2. Set SMTP env vars before a real send:
     SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASSWORD,
     MAIL_FROM, optional MAIL_REPLY_TO
3. Roll out in stages, e.g.:
     python3 script/send_profile_verification_emails.py --cohort 2024 --limit 5
     python3 script/send_profile_verification_emails.py --cohort 2024 --send
4. Successful --send rows are appended to research/verification_send_log.tsv.
5. Profiles with email "not available" are skipped and listed in the summary.

Examples:
  python3 script/send_profile_verification_emails.py
  python3 script/send_profile_verification_emails.py --cohort 2025
  python3 script/send_profile_verification_emails.py --path student/2024/adrian.baggstrom.json
  python3 script/send_profile_verification_emails.py --limit 3 --send
"""

from __future__ import annotations

import argparse
import csv
import os
import smtplib
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from orcid_dois import (  # noqa: E402
    NOT_AVAILABLE,
    ROOT,
    load_student,
    student_json_paths,
)

TEMPLATE_PATH = SCRIPT_DIR / "templates" / "profile_verification_email.txt"
OUT_DIR = ROOT / "research" / "verification_emails"
SEND_LOG = ROOT / "research" / "verification_send_log.tsv"
LOG_FIELDS = ("timestamp", "path", "email", "name", "status")

PROFILE_FIELDS = (
    "name",
    "university",
    "affiliation_note",
    "ra",
    "status",
    "email",
    "linkedin",
    "github",
    "ggscholar",
    "orcid",
)


@dataclass
class PreparedEmail:
    path: Path
    rel_path: str
    cohort: str
    name: str
    email: str
    subject: str
    body: str


def _publications_block(pubs: object) -> str:
    if not isinstance(pubs, list) or not pubs:
        return "  (none)"
    return "\n".join(f"  - {doi}" for doi in pubs)


def render_message(template: str, data: dict, cohort: str) -> tuple[str, str]:
    """Return (subject, body) from the template text."""
    values = {field: data.get(field) or NOT_AVAILABLE for field in PROFILE_FIELDS}
    values["cohort"] = cohort
    values["publications_block"] = _publications_block(data.get("publications"))

    rendered = template.format(**values)
    lines = rendered.splitlines()
    if not lines or not lines[0].lower().startswith("subject:"):
        raise ValueError(
            f"Template must start with 'Subject: ...' ({TEMPLATE_PATH})"
        )
    subject = lines[0].split(":", 1)[1].strip()
    body = "\n".join(lines[1:]).lstrip("\n")
    if not body.endswith("\n"):
        body += "\n"
    return subject, body


def has_email(value: object) -> bool:
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text) and text.lower() != NOT_AVAILABLE


def select_paths(cohort: str | None, path: Path | None) -> list[Path]:
    if path is not None:
        paths = student_json_paths(path)
    else:
        paths = student_json_paths()
        if cohort is not None:
            paths = [p for p in paths if p.parent.name == cohort]
            if not paths:
                raise SystemExit(f"No student JSON files for cohort {cohort!r}")
    return paths


def prepare_emails(paths: list[Path], template: str) -> tuple[list[PreparedEmail], list[dict]]:
    ready: list[PreparedEmail] = []
    skipped: list[dict] = []
    for path in paths:
        data = load_student(path)
        name = data.get("name") or path.stem
        email = data.get("email") or NOT_AVAILABLE
        rel = str(path.relative_to(ROOT))
        if not has_email(email):
            skipped.append(
                {
                    "path": rel,
                    "name": name,
                    "linkedin": data.get("linkedin") or NOT_AVAILABLE,
                    "github": data.get("github") or NOT_AVAILABLE,
                }
            )
            continue
        subject, body = render_message(template, data, path.parent.name)
        ready.append(
            PreparedEmail(
                path=path,
                rel_path=rel,
                cohort=path.parent.name,
                name=name,
                email=email.strip(),
                subject=subject,
                body=body,
            )
        )
    return ready, skipped


def write_dry_run(messages: list[PreparedEmail], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    for msg in messages:
        # Keep one file per student; cohort prefix avoids collisions across years.
        safe = msg.path.stem
        target = out_dir / f"{msg.cohort}_{safe}.eml.txt"
        target.write_text(
            f"To: {msg.email}\nSubject: {msg.subject}\n\n{msg.body}",
            encoding="utf-8",
        )


def smtp_settings() -> dict[str, str | int]:
    required = ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM")
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise SystemExit(
            "Missing SMTP environment variables: " + ", ".join(missing)
        )
    port_raw = os.environ.get("SMTP_PORT", "587")
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise SystemExit(f"Invalid SMTP_PORT: {port_raw!r}") from exc
    return {
        "host": os.environ["SMTP_HOST"],
        "port": port,
        "user": os.environ["SMTP_USER"],
        "password": os.environ["SMTP_PASSWORD"],
        "mail_from": os.environ["MAIL_FROM"],
        "reply_to": os.environ.get("MAIL_REPLY_TO", "").strip(),
    }


def build_email(msg: PreparedEmail, mail_from: str, reply_to: str) -> EmailMessage:
    email = EmailMessage()
    email["Subject"] = msg.subject
    email["From"] = mail_from
    email["To"] = msg.email
    if reply_to:
        email["Reply-To"] = reply_to
    email.set_content(msg.body)
    return email


def append_send_log(rows: list[dict], log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not log_path.is_file() or log_path.stat().st_size == 0
    with log_path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=LOG_FIELDS, delimiter="\t")
        if write_header:
            writer.writeheader()
        for row in rows:
            writer.writerow(row)


def send_messages(messages: list[PreparedEmail]) -> list[dict]:
    cfg = smtp_settings()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    log_rows: list[dict] = []

    with smtplib.SMTP(str(cfg["host"]), int(cfg["port"]), timeout=60) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(str(cfg["user"]), str(cfg["password"]))
        for msg in messages:
            status = "sent"
            try:
                smtp.send_message(
                    build_email(msg, str(cfg["mail_from"]), str(cfg["reply_to"]))
                )
            except Exception as exc:  # noqa: BLE001 - log and continue batch
                status = f"error:{type(exc).__name__}:{exc}"
                print(f"ERROR {msg.rel_path} -> {msg.email}: {exc}", file=sys.stderr)
            log_rows.append(
                {
                    "timestamp": now,
                    "path": msg.rel_path,
                    "email": msg.email,
                    "name": msg.name,
                    "status": status,
                }
            )
    append_send_log(log_rows, SEND_LOG)
    return log_rows


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Dry-run or SMTP-send student profile verification emails."
    )
    parser.add_argument(
        "--cohort",
        help="Only include student/<cohort>/*.json",
    )
    parser.add_argument(
        "--path",
        type=Path,
        help="Only include one student JSON path",
    )
    parser.add_argument(
        "--limit",
        type=int,
        help="Cap the number of emails after filtering/skipping",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Actually send via SMTP (default is dry-run to research/verification_emails/)",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=OUT_DIR,
        help=f"Dry-run output directory (default: {OUT_DIR.relative_to(ROOT)})",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.path is not None and args.cohort is not None:
        raise SystemExit("Use either --path or --cohort, not both")
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be >= 1")

    if not TEMPLATE_PATH.is_file():
        raise SystemExit(f"Missing email template: {TEMPLATE_PATH}")
    template = TEMPLATE_PATH.read_text(encoding="utf-8")

    paths = select_paths(args.cohort, args.path)
    messages, skipped = prepare_emails(paths, template)
    if args.limit is not None:
        messages = messages[: args.limit]

    mode = "SEND" if args.send else "DRY-RUN"
    print(f"Mode: {mode}")
    print(f"Candidates with email: {len(messages)}")
    print(f"Skipped (no email): {len(skipped)}")

    if skipped:
        print("\nSkipped profiles (reach via LinkedIn/GitHub or fill email first):")
        for row in skipped:
            print(
                f"  - {row['name']} ({row['path']})"
                f"  linkedin={row['linkedin']}  github={row['github']}"
            )

    if not messages:
        print("\nNothing to send.")
        return 0

    if args.send:
        log_rows = send_messages(messages)
        sent = sum(1 for row in log_rows if row["status"] == "sent")
        failed = len(log_rows) - sent
        print(f"\nSent: {sent}  Failed: {failed}")
        print(f"Log: {SEND_LOG.relative_to(ROOT)}")
        return 1 if failed else 0

    out_dir = args.out_dir if args.out_dir.is_absolute() else ROOT / args.out_dir
    write_dry_run(messages, out_dir)
    print(f"\nWrote {len(messages)} draft(s) to {out_dir.relative_to(ROOT)}/")
    preview = messages[0]
    print(f"Example: To={preview.email}  file={preview.cohort}_{preview.path.stem}.eml.txt")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
