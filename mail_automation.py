#!/usr/bin/env python3
"""
Reusable automation helpers for auto-reply workflow.
"""

from __future__ import annotations

import datetime as dt
import imaplib
import json
import shlex
import smtplib
from dataclasses import dataclass
from email.message import Message
from email.parser import BytesParser
from email.policy import default as default_policy
from email.utils import getaddresses
from pathlib import Path
from typing import Callable

from mail_broadcaster import Config, build_message, message_matches_keywords, normalize_email


@dataclass
class AutoReplyResult:
    scanned_count: int = 0
    matched_count: int = 0
    sent_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    last_uid: int = 0


def load_auto_reply_state(path: Path) -> tuple[int, set[str]]:
    if not path.exists():
        return 0, set()

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return 0, set()

    raw_last_uid = payload.get("last_uid", 0)
    try:
        last_uid = int(raw_last_uid)
    except (TypeError, ValueError):
        last_uid = 0

    raw_keys = payload.get("replied_keys", [])
    replied_keys = {str(item) for item in raw_keys if isinstance(item, str)}
    return last_uid, replied_keys


def save_auto_reply_state(path: Path, last_uid: int, replied_keys: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    # Keep state bounded to avoid unbounded file growth.
    trimmed_keys = sorted(replied_keys)[-10000:]
    payload = {
        "updated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "last_uid": int(last_uid),
        "replied_keys": trimmed_keys,
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _extract_sender(msg: Message) -> str | None:
    addresses = getaddresses([msg.get("Reply-To", ""), msg.get("From", "")])
    for _, email_address in addresses:
        normalized = normalize_email(email_address)
        if normalized:
            return normalized
    return None


def _build_reply_key(sender: str, msg: Message, uid: int) -> str:
    message_id = str(msg.get("Message-ID", "")).strip()
    if message_id:
        return f"{sender}|{message_id}"
    return f"{sender}|uid:{uid}"


def _fetch_messages_since_uid(
    config: Config,
    mailbox: str,
    search_criterion: str,
    since_uid: int,
) -> list[tuple[int, Message]]:
    parser = BytesParser(policy=default_policy)
    messages: list[tuple[int, Message]] = []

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
        status, uid_data = client.uid("search", None, *criterion_parts)
        if status != "OK":
            raise RuntimeError(f"IMAP UID search failed for criterion: {search_criterion}")

        if not uid_data or not uid_data[0]:
            return messages

        candidate_uids: list[int] = []
        for raw_uid in uid_data[0].split():
            try:
                uid = int(raw_uid)
            except ValueError:
                continue
            if uid > since_uid:
                candidate_uids.append(uid)
        candidate_uids.sort()

        for uid in candidate_uids:
            status, msg_data = client.uid("fetch", str(uid), "(BODY.PEEK[])")
            if status != "OK" or not msg_data:
                continue

            raw_message_bytes = b""
            for part in msg_data:
                if isinstance(part, tuple) and len(part) > 1 and isinstance(part[1], bytes):
                    raw_message_bytes += part[1]
            if not raw_message_bytes:
                continue

            msg = parser.parsebytes(raw_message_bytes)
            messages.append((uid, msg))

    return messages


def run_auto_reply_pass(
    config: Config,
    mailbox: str,
    search_criterion: str,
    keywords: list[str],
    keyword_match: str,
    reply_subject: str,
    reply_text: str,
    reply_html: str | None,
    state_file: Path,
    dry_run: bool = False,
    allow_resend: bool = False,
    logger: Callable[[str], None] = print,
) -> AutoReplyResult:
    last_uid, replied_keys = load_auto_reply_state(state_file)
    messages = _fetch_messages_since_uid(
        config=config,
        mailbox=mailbox,
        search_criterion=search_criterion,
        since_uid=last_uid,
    )

    result = AutoReplyResult(last_uid=last_uid)
    if not messages:
        logger("[AUTO] Yeni mail bulunamadi.")
        return result

    highest_uid = max(uid for uid, _ in messages)
    result.scanned_count = len(messages)
    logger(f"[AUTO] Yeni taranan mail sayisi: {result.scanned_count}")

    candidates: list[tuple[str, str, Message]] = []
    pass_seen_keys: set[str] = set()
    for uid, msg in messages:
        if not message_matches_keywords(msg, keywords=keywords, keyword_match=keyword_match):
            result.skipped_count += 1
            continue

        result.matched_count += 1
        sender = _extract_sender(msg)
        if not sender:
            result.skipped_count += 1
            continue

        if sender in {config.support_email, config.sbt_email}:
            result.skipped_count += 1
            continue

        reply_key = _build_reply_key(sender=sender, msg=msg, uid=uid)
        if not allow_resend and reply_key in replied_keys:
            result.skipped_count += 1
            continue
        if reply_key in pass_seen_keys:
            result.skipped_count += 1
            continue

        pass_seen_keys.add(reply_key)
        candidates.append((sender, reply_key, msg))

    if not candidates:
        result.last_uid = highest_uid
        save_auto_reply_state(state_file, last_uid=result.last_uid, replied_keys=replied_keys)
        logger("[AUTO] Eslesen yeni hedef bulunamadi.")
        return result

    if dry_run:
        for sender, _, _ in candidates:
            logger(f"[AUTO-DRY-RUN] {sender}")
        result.sent_count = len(candidates)
        result.last_uid = highest_uid
        logger(f"[AUTO] Dry-run hedef sayisi: {result.sent_count}")
        return result

    sent_keys: set[str] = set()
    with smtplib.SMTP(config.sbt_smtp_host, config.sbt_smtp_port, timeout=30) as smtp:
        smtp.ehlo()
        smtp.starttls()
        smtp.ehlo()
        smtp.login(config.sbt_email, config.sbt_password)

        for sender, reply_key, source_msg in candidates:
            reply_message = build_message(
                sender=config.sbt_email,
                recipient=sender,
                subject=reply_subject,
                text_content=reply_text,
                html_content=reply_html,
            )
            original_message_id = str(source_msg.get("Message-ID", "")).strip()
            if original_message_id:
                reply_message["In-Reply-To"] = original_message_id
                reply_message["References"] = original_message_id

            try:
                smtp.send_message(reply_message)
                sent_keys.add(reply_key)
                result.sent_count += 1
                logger(f"[AUTO-OK] {sender}")
            except Exception as exc:
                result.failed_count += 1
                logger(f"[AUTO-FAIL] {sender} ({exc})")

    result.last_uid = highest_uid
    updated_replied_keys = replied_keys.union(sent_keys)
    save_auto_reply_state(
        state_file,
        last_uid=result.last_uid,
        replied_keys=updated_replied_keys,
    )
    return result
