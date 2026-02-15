#!/usr/bin/env python3
"""
Collect sender emails from a support inbox and send a prepared campaign mail
from an SBT mailbox.

Usage examples:
  python3 mail_broadcaster.py --mode test --test-recipient mymail@example.com
  python3 mail_broadcaster.py --mode broadcast
"""

from __future__ import annotations

import argparse
import datetime as dt
import imaplib
import json
import os
import shlex
import smtplib
import sys
from dataclasses import dataclass
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.policy import default as default_policy
from email.utils import getaddresses
from pathlib import Path
from typing import Iterable


@dataclass
class Config:
    support_imap_host: str
    support_imap_port: int
    support_email: str
    support_password: str
    sbt_smtp_host: str
    sbt_smtp_port: int
    sbt_email: str
    sbt_password: str


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def required_env(key: str) -> str:
    value = os.environ.get(key, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {key}")
    return value


def load_config() -> Config:
    return Config(
        support_imap_host=required_env("SUPPORT_IMAP_HOST"),
        support_imap_port=int(os.environ.get("SUPPORT_IMAP_PORT", "993")),
        support_email=required_env("SUPPORT_EMAIL").lower(),
        support_password=required_env("SUPPORT_PASSWORD"),
        sbt_smtp_host=required_env("SBT_SMTP_HOST"),
        sbt_smtp_port=int(os.environ.get("SBT_SMTP_PORT", "587")),
        sbt_email=required_env("SBT_EMAIL").lower(),
        sbt_password=required_env("SBT_PASSWORD"),
    )


def normalize_email(email_address: str) -> str | None:
    candidate = email_address.strip().lower()
    if not candidate or "@" not in candidate:
        return None
    local, _, domain = candidate.partition("@")
    if not local or "." not in domain:
        return None
    return candidate


def parse_keyword_list(raw_keywords: str) -> list[str]:
    items: list[str] = []
    for item in raw_keywords.split(","):
        normalized = item.strip().lower()
        if normalized and normalized not in items:
            items.append(normalized)
    return items


def text_matches_keywords(text: str, keywords: list[str], keyword_match: str) -> bool:
    if not keywords:
        return True
    haystack = text.lower()
    if keyword_match == "all":
        return all(keyword in haystack for keyword in keywords)
    return any(keyword in haystack for keyword in keywords)


def _imap_search_ids(client: imaplib.IMAP4_SSL, search_parts: list[str]) -> list[bytes]:
    status, message_ids = client.search(None, *search_parts)
    if status != "OK":
        raise RuntimeError(f"IMAP search failed for criterion parts: {search_parts}")
    if not message_ids or not message_ids[0]:
        return []
    return message_ids[0].split()


def _sorted_message_ids(ids: set[bytes] | list[bytes]) -> list[bytes]:
    def parse_num(raw: bytes) -> int:
        try:
            return int(raw)
        except ValueError:
            return 0

    return sorted(ids, key=parse_num)


def _server_side_keyword_search(
    client: imaplib.IMAP4_SSL,
    base_criterion_parts: list[str],
    keywords: list[str],
    keyword_match: str,
) -> list[bytes]:
    if not keywords:
        return _imap_search_ids(client, base_criterion_parts)

    if keyword_match == "all":
        intersection: set[bytes] | None = None
        for keyword in keywords:
            ids = set(_imap_search_ids(client, base_criterion_parts + ["TEXT", keyword]))
            if intersection is None:
                intersection = ids
            else:
                intersection &= ids
            if not intersection:
                return []
        return _sorted_message_ids(intersection or set())

    union_ids: set[bytes] = set()
    for keyword in keywords:
        ids = _imap_search_ids(client, base_criterion_parts + ["TEXT", keyword])
        union_ids.update(ids)
    return _sorted_message_ids(union_ids)


def message_to_searchable_text(msg: Message) -> str:
    parts: list[str] = []
    subject = msg.get("Subject", "")
    if subject:
        parts.append(str(subject))

    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            disposition = str(part.get("Content-Disposition", "")).lower()
            if "attachment" in disposition:
                continue
            content_type = part.get_content_type()
            if content_type not in {"text/plain", "text/html"}:
                continue
            try:
                content = part.get_content()
            except Exception:
                raw_bytes = part.get_payload(decode=True) or b""
                charset = part.get_content_charset() or "utf-8"
                content = raw_bytes.decode(charset, errors="replace")
            if content:
                parts.append(str(content))
    else:
        try:
            content = msg.get_content()
        except Exception:
            raw_bytes = msg.get_payload(decode=True) or b""
            charset = msg.get_content_charset() or "utf-8"
            content = raw_bytes.decode(charset, errors="replace")
        if content:
            parts.append(str(content))

    return "\n".join(parts).lower()


def message_matches_keywords(msg: Message, keywords: list[str], keyword_match: str) -> bool:
    if not keywords:
        return True
    searchable = message_to_searchable_text(msg)
    if keyword_match == "all":
        return all(keyword in searchable for keyword in keywords)
    return any(keyword in searchable for keyword in keywords)


def extract_recipients_from_support_inbox(
    config: Config,
    mailbox: str,
    search_criterion: str,
    keywords: list[str],
    keyword_match: str,
    max_scan_messages: int = 0,
) -> set[str]:
    recipients: set[str] = set()
    parser = BytesParser(policy=default_policy)

    with imaplib.IMAP4_SSL(
        config.support_imap_host,
        config.support_imap_port,
        timeout=30,
    ) as client:
        client.login(config.support_email, config.support_password)
        status, _ = client.select(mailbox, readonly=True)
        if status != "OK":
            raise RuntimeError(f"Could not select mailbox '{mailbox}'")

        criterion_parts = shlex.split(search_criterion.strip()) or ["ALL"]
        message_id_list = _imap_search_ids(client, criterion_parts)

        server_filtered_by_keywords = False
        if keywords:
            try:
                message_id_list = _server_side_keyword_search(
                    client=client,
                    base_criterion_parts=criterion_parts,
                    keywords=keywords,
                    keyword_match=keyword_match,
                )
                server_filtered_by_keywords = True
            except Exception:
                # If server-side TEXT search is unavailable, fallback to local body scan.
                server_filtered_by_keywords = False

        if not message_id_list:
            return recipients
        if max_scan_messages > 0:
            message_id_list = message_id_list[-max_scan_messages:]

        for message_id in message_id_list:
            try:
                status, msg_data = client.fetch(
                    message_id,
                    "(BODY.PEEK[HEADER.FIELDS (FROM REPLY-TO SUBJECT)])",
                )
                if status != "OK" or not msg_data:
                    continue

                header_bytes = b""
                for part in msg_data:
                    if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes):
                        header_bytes += part[1]
                if not header_bytes:
                    continue

                msg = parser.parsebytes(header_bytes)

                if keywords and not server_filtered_by_keywords:
                    subject = str(msg.get("Subject", ""))
                    searchable = subject
                    if not text_matches_keywords(searchable, keywords, keyword_match):
                        # Fetch only the first chunk of message text to keep scan fast on big inboxes.
                        status, body_data = client.fetch(message_id, "(BODY.PEEK[TEXT]<0.100000>)")
                        if status != "OK" or not body_data:
                            continue
                        body_bytes = b""
                        for part in body_data:
                            if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes):
                                body_bytes += part[1]
                        body_text = body_bytes.decode("utf-8", errors="replace")
                        searchable = f"{subject}\n{body_text}"
                        if not text_matches_keywords(searchable, keywords, keyword_match):
                            continue

                addresses = getaddresses([msg.get("Reply-To", ""), msg.get("From", "")])
                for _, email_address in addresses:
                    normalized = normalize_email(email_address)
                    if normalized:
                        recipients.add(normalized)
            except Exception:
                # Skip malformed/unreadable messages and continue scanning others.
                continue

    return recipients


def build_message(
    sender: str,
    recipient: str,
    subject: str,
    text_content: str,
    html_content: str | None,
) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(text_content)
    if html_content:
        message.add_alternative(html_content, subtype="html")
    return message


def send_bulk_mail(
    config: Config,
    recipients: Iterable[str],
    subject: str,
    text_content: str,
    html_content: str | None,
    dry_run: bool,
) -> tuple[list[str], list[str]]:
    success: list[str] = []
    failed: list[str] = []

    recipient_list = list(dict.fromkeys(recipients))
    if not recipient_list:
        return success, failed

    if dry_run:
        print(f"[DRY-RUN] Would send to {len(recipient_list)} recipient(s).")
        for recipient in recipient_list:
            print(f"[DRY-RUN] {recipient}")
        return recipient_list, failed

    with smtplib.SMTP(config.sbt_smtp_host, config.sbt_smtp_port, timeout=30) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(config.sbt_email, config.sbt_password)

        for recipient in recipient_list:
            message = build_message(
                sender=config.sbt_email,
                recipient=recipient,
                subject=subject,
                text_content=text_content,
                html_content=html_content,
            )
            try:
                smtp.send_message(message)
                success.append(recipient)
                print(f"[OK] {recipient}")
            except Exception:
                failed.append(recipient)
                print(f"[FAIL] {recipient}")

    return success, failed


def load_state(path: Path) -> set[str]:
    if not path.exists():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return set()
    values = payload.get("sent_recipients", [])
    return {item.lower() for item in values if isinstance(item, str)}


def save_state(path: Path, recipients: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "sent_recipients": sorted(recipients),
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect support inbox contacts and send campaign mails via SBT account."
    )
    parser.add_argument(
        "--mode",
        choices=["test", "broadcast"],
        default="test",
        help="test: send only to one address. broadcast: send to all collected recipients.",
    )
    parser.add_argument(
        "--test-recipient",
        help="Required in test mode unless same as SBT_EMAIL.",
    )
    parser.add_argument(
        "--mailbox",
        default="INBOX",
        help="IMAP mailbox/folder name (default: INBOX).",
    )
    parser.add_argument(
        "--search",
        default="ALL",
        help="IMAP search criterion (default: ALL). Example: SINCE 01-Feb-2026",
    )
    parser.add_argument(
        "--subject",
        default=os.environ.get("MAIL_SUBJECT", "Vidy AI Feedback"),
        help="Mail subject line.",
    )
    parser.add_argument(
        "--keywords",
        default=os.environ.get("MAIL_KEYWORDS", "vidy,vidi"),
        help="Comma-separated keyword filter for incoming mails (subject/body).",
    )
    parser.add_argument(
        "--keyword-match",
        choices=["any", "all"],
        default=os.environ.get("MAIL_KEYWORD_MATCH", "any"),
        help="Keyword matching mode: any (default) or all.",
    )
    parser.add_argument(
        "--text-template",
        default="templates/video_mail.txt",
        help="Text template file path.",
    )
    parser.add_argument(
        "--html-template",
        default="templates/video_mail.html",
        help="Optional HTML template file path.",
    )
    parser.add_argument(
        "--state-file",
        default=".mail_state/sent_recipients.json",
        help="Path to JSON file that tracks already-sent recipients.",
    )
    parser.add_argument(
        "--allow-resend",
        action="store_true",
        help="Ignore state file and send to recipients even if sent before.",
    )
    parser.add_argument(
        "--max-recipients",
        type=int,
        default=0,
        help="Safety limit for number of recipients (0 = no limit).",
    )
    parser.add_argument(
        "--max-scan-messages",
        type=int,
        default=int(os.environ.get("MAX_SCAN_MESSAGES", "300")),
        help="Max inbox messages to scan after search (0 = no limit).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not send mail, only print recipient list.",
    )
    parser.add_argument(
        "--env-file",
        default=".env",
        help="Path to env file (default: .env).",
    )
    return parser.parse_args()


def read_template(path: Path, required: bool) -> str | None:
    if not path.exists():
        if required:
            raise FileNotFoundError(f"Template file not found: {path}")
        return None
    content = path.read_text(encoding="utf-8").strip()
    if required and not content:
        raise ValueError(f"Template is empty: {path}")
    return content


def main() -> int:
    args = parse_args()
    load_env_file(Path(args.env_file))

    try:
        config = load_config()
    except Exception as exc:
        print(f"[ERROR] {exc}")
        return 2

    try:
        text_template = read_template(Path(args.text_template), required=True)
        html_template = read_template(Path(args.html_template), required=False)
    except Exception as exc:
        print(f"[ERROR] {exc}")
        return 2

    keywords = parse_keyword_list(args.keywords)
    if keywords:
        print(
            "[INFO] Incoming mail keyword filter is active: "
            f"{keywords} (match={args.keyword_match})"
        )
    else:
        print("[INFO] Incoming mail keyword filter is disabled.")
    print(f"[INFO] Max scan messages: {max(0, args.max_scan_messages)}")

    try:
        discovered = extract_recipients_from_support_inbox(
            config=config,
            mailbox=args.mailbox,
            search_criterion=args.search,
            keywords=keywords,
            keyword_match=args.keyword_match,
            max_scan_messages=max(0, args.max_scan_messages),
        )
    except Exception as exc:
        print(f"[ERROR] Could not collect recipients: {exc}")
        return 2

    discovered.discard(config.support_email)
    discovered.discard(config.sbt_email)
    print(f"[INFO] Collected {len(discovered)} unique recipient(s) from support inbox.")

    sent_before = load_state(Path(args.state_file))
    if args.allow_resend:
        pending_recipients = sorted(discovered)
    else:
        pending_recipients = sorted(discovered - sent_before)

    if args.max_recipients > 0:
        pending_recipients = pending_recipients[: args.max_recipients]

    print(f"[INFO] Pending recipient count after dedupe/state filter: {len(pending_recipients)}")

    if args.mode == "test":
        test_recipient = normalize_email(args.test_recipient or config.sbt_email)
        if not test_recipient:
            print("[ERROR] Invalid --test-recipient value.")
            return 2
        targets = [test_recipient]
        print(f"[INFO] Running TEST mode. Mail will be sent only to: {test_recipient}")
    else:
        targets = pending_recipients
        print("[INFO] Running BROADCAST mode.")

    if not targets:
        print("[INFO] No targets to send.")
        return 0

    successful, failed = send_bulk_mail(
        config=config,
        recipients=targets,
        subject=args.subject,
        text_content=text_template or "",
        html_content=html_template,
        dry_run=args.dry_run,
    )

    if args.mode == "broadcast" and not args.dry_run:
        merged_state = sent_before.union(successful)
        save_state(Path(args.state_file), merged_state)

    print(f"[SUMMARY] Success: {len(successful)}, Failed: {len(failed)}")
    if failed:
        print("[SUMMARY] Failed recipients:")
        for item in failed:
            print(f"- {item}")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
