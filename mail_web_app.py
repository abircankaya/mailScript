#!/usr/bin/env python3
"""
Tk gerektirmeyen yerel web arayuzu.
Product ekibi dosya duzenlemeden hesap ve mail metinlerini bu panelden yonetebilir.
"""

from __future__ import annotations

import datetime as dt
import html
import io
import json
import os
import socketserver
import threading
import traceback
import webbrowser
import zipfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import WSGIServer, make_server
from xml.sax.saxutils import escape as xml_escape

from mail_automation import run_auto_reply_pass
from mail_broadcaster import (
    Config,
    extract_recipients_from_support_inbox,
    load_env_file,
    load_state,
    normalize_email,
    parse_keyword_list,
    read_template,
    save_state,
    send_bulk_mail,
)


DEFAULT_BULK_TEXT = """Merhaba,

App: Vidy AI Android

App: Vidi Android
"""

DEFAULT_BULK_HTML = """<html>
  <body>
    <p>Merhaba,</p>
    <p>App: Vidy AI Android</p>
    <p>App: Vidi Android</p>
  </body>
</html>
"""

DEFAULT_AUTO_TEXT = """Merhaba,

Mesajiniz bize ulasti. Ilginiz icin tesekkur ederiz.

App: Vidy AI Android
App: Vidi Android
"""

DEFAULT_AUTO_HTML = """<html>
  <body>
    <p>Merhaba,</p>
    <p>Mesajiniz bize ulasti. Ilginiz icin tesekkur ederiz.</p>
    <p>App: Vidy AI Android</p>
    <p>App: Vidi Android</p>
  </body>
</html>
"""


DEFAULT_SETTINGS: dict[str, str] = {
    "env_file": ".env",
    "mailbox": "INBOX",
    "max_scan_messages": "0",
    "keywords": "vidy,vidi",
    "keyword_match": "any",
    "support_imap_host": "imap.gmail.com",
    "support_imap_port": "993",
    "support_email": "",
    "support_password": "",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": "587",
    "sbt_email": "",
    "sbt_password": "",
    "bulk_search": "ALL",
    "bulk_subject": "Vidy AI Feedback",
    "bulk_text_template": "templates/video_mail.txt",
    "bulk_html_template": "templates/video_mail.html",
    "bulk_text_content": DEFAULT_BULK_TEXT,
    "bulk_html_content": DEFAULT_BULK_HTML,
    "bulk_state_file": ".mail_state/sent_recipients.json",
    "test_recipient": "",
    "max_recipients": "0",
    "bulk_allow_resend": "0",
    "auto_search": "UNSEEN",
    "auto_subject": "Vidy AI Feedback",
    "auto_text_template": "templates/auto_reply.txt",
    "auto_html_template": "templates/auto_reply.html",
    "auto_text_content": DEFAULT_AUTO_TEXT,
    "auto_html_content": DEFAULT_AUTO_HTML,
    "auto_state_file": ".mail_state/auto_reply_state.json",
    "auto_interval": "60",
    "auto_allow_resend": "0",
    "auto_dry_run": "0",
}

BOOL_KEYS = {
    "bulk_allow_resend",
    "auto_allow_resend",
    "auto_dry_run",
}

PASSWORD_KEYS = {"support_password", "sbt_password"}


def now_str() -> str:
    return dt.datetime.now().strftime("%H:%M:%S")


def parse_bool(value: str | None) -> bool:
    return value == "1"


def parse_int(value: str, default: int) -> int:
    try:
        return int(value)
    except ValueError:
        return default


def env_quote(value: str) -> str:
    if any(char in value for char in [" ", "#", "\t", '"']):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return value


@dataclass
class AppState:
    settings_file: Path
    settings: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SETTINGS))
    logs: deque[str] = field(default_factory=lambda: deque(maxlen=3000))
    lock: threading.Lock = field(default_factory=threading.Lock)
    worker_thread: threading.Thread | None = None
    auto_thread: threading.Thread | None = None
    auto_stop_event: threading.Event = field(default_factory=threading.Event)
    last_preview_recipients: list[str] = field(default_factory=list)
    last_preview_updated_at: str = ""
    excluded_recipients: list[str] = field(default_factory=list)

    def log(self, message: str) -> None:
        with self.lock:
            self.logs.append(f"[{now_str()}] {message}")

    def _read_if_exists(self, path_value: str) -> str | None:
        path = Path(path_value)
        if not path.exists():
            return None
        return path.read_text(encoding="utf-8")

    def _hydrate_from_local_sources(self) -> None:
        env_file = Path(self.settings.get("env_file", ".env") or ".env")
        load_env_file(env_file)

        env_fallback = {
            "support_imap_host": os.environ.get("SUPPORT_IMAP_HOST", ""),
            "support_imap_port": os.environ.get("SUPPORT_IMAP_PORT", ""),
            "support_email": os.environ.get("SUPPORT_EMAIL", ""),
            "support_password": os.environ.get("SUPPORT_PASSWORD", ""),
            "smtp_host": os.environ.get("SBT_SMTP_HOST", ""),
            "smtp_port": os.environ.get("SBT_SMTP_PORT", ""),
            "sbt_email": os.environ.get("SBT_EMAIL", ""),
            "sbt_password": os.environ.get("SBT_PASSWORD", ""),
            "bulk_subject": os.environ.get("MAIL_SUBJECT", ""),
            "keywords": os.environ.get("MAIL_KEYWORDS", ""),
            "keyword_match": os.environ.get("MAIL_KEYWORD_MATCH", ""),
        }
        for key, value in env_fallback.items():
            if not self.settings.get(key, "").strip() and value:
                self.settings[key] = value.strip()

        if not self.settings.get("sbt_email", "").strip() and self.settings.get("support_email", "").strip():
            self.settings["sbt_email"] = self.settings["support_email"].strip()

        if not self.settings.get("sbt_password", "").strip() and self.settings.get("support_password", "").strip():
            self.settings["sbt_password"] = self.settings["support_password"].strip()

        template_fallback = [
            ("bulk_text_content", "bulk_text_template"),
            ("bulk_html_content", "bulk_html_template"),
            ("auto_text_content", "auto_text_template"),
            ("auto_html_content", "auto_html_template"),
        ]
        for content_key, path_key in template_fallback:
            if self.settings.get(content_key, "").strip():
                continue
            file_content = self._read_if_exists(self.settings.get(path_key, ""))
            if file_content is not None:
                self.settings[content_key] = file_content

        if self.settings.get("keyword_match", "").strip() not in {"any", "all"}:
            self.settings["keyword_match"] = "any"

    def load_settings(self) -> None:
        if self.settings_file.exists():
            try:
                payload = json.loads(self.settings_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.log("[WARN] Arayuz ayarlari bozuk, varsayilan degerler kullanildi.")
            else:
                for key, value in payload.items():
                    if key in DEFAULT_SETTINGS and isinstance(value, str):
                        self.settings[key] = value

        self._hydrate_from_local_sources()
        self.load_last_preview()
        self.save_settings()

    def save_settings(self) -> None:
        self.settings_file.parent.mkdir(parents=True, exist_ok=True)
        self.settings_file.write_text(
            json.dumps(self.settings, indent=2),
            encoding="utf-8",
        )

    def _write_compat_files(self) -> None:
        env_file = Path(self.settings.get("env_file", ".env") or ".env")
        env_file.parent.mkdir(parents=True, exist_ok=True)

        env_lines = [
            "# Bu dosya web arayuz tarafindan otomatik guncellenir",
            f"SUPPORT_IMAP_HOST={env_quote(self.settings['support_imap_host'].strip())}",
            f"SUPPORT_IMAP_PORT={env_quote(self.settings['support_imap_port'].strip())}",
            f"SUPPORT_EMAIL={env_quote(self.settings['support_email'].strip())}",
            f"SUPPORT_PASSWORD={env_quote(self.settings['support_password'])}",
            "",
            f"SBT_SMTP_HOST={env_quote(self.settings['smtp_host'].strip())}",
            f"SBT_SMTP_PORT={env_quote(self.settings['smtp_port'].strip())}",
            f"SBT_EMAIL={env_quote(self.settings['sbt_email'].strip())}",
            f"SBT_PASSWORD={env_quote(self.settings['sbt_password'])}",
            "",
            f"MAIL_SUBJECT={env_quote(self.settings['bulk_subject'].strip())}",
            f"MAIL_KEYWORDS={env_quote(self.settings['keywords'].strip())}",
            f"MAIL_KEYWORD_MATCH={env_quote(self.settings['keyword_match'].strip())}",
            "",
        ]
        env_file.write_text("\n".join(env_lines), encoding="utf-8")

        file_mappings = [
            ("bulk_text_template", "bulk_text_content"),
            ("bulk_html_template", "bulk_html_content"),
            ("auto_text_template", "auto_text_content"),
            ("auto_html_template", "auto_html_content"),
        ]
        for path_key, content_key in file_mappings:
            template_path_raw = self.settings.get(path_key, "").strip()
            if not template_path_raw:
                continue
            template_path = Path(template_path_raw)
            template_path.parent.mkdir(parents=True, exist_ok=True)
            template_path.write_text(self.settings.get(content_key, ""), encoding="utf-8")

    def update_from_form(self, form: dict[str, list[str]]) -> None:
        updated: dict[str, str] = {}
        for key in DEFAULT_SETTINGS:
            if key in BOOL_KEYS:
                updated[key] = "1" if form.get(key) else "0"
            else:
                updated[key] = form.get(key, [self.settings.get(key, "")])[0]

        with self.lock:
            self.settings.update(updated)
            self._write_compat_files()
            self.save_settings()

    def snapshot(self) -> dict[str, str]:
        with self.lock:
            return dict(self.settings)

    def logs_snapshot(self) -> list[str]:
        with self.lock:
            return list(self.logs)

    def _preview_state_path(self) -> Path:
        return Path(".mail_state/last_preview_recipients.json")

    def _persist_preview_state(
        self,
        recipients: list[str],
        updated_at: str,
        excluded_recipients: list[str],
    ) -> None:
        payload = {
            "updated_at": updated_at,
            "recipients": recipients,
            "excluded_recipients": excluded_recipients,
        }
        path = self._preview_state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError as exc:
            self.log(f"[WARN] Son hedef listesi kaydedilemedi: {exc}")

    def load_last_preview(self) -> None:
        path = self._preview_state_path()
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return

        raw_recipients = payload.get("recipients", [])
        raw_excluded = payload.get("excluded_recipients", [])
        updated_at = payload.get("updated_at", "")
        cleaned: list[str] = []
        cleaned_excluded: list[str] = []
        if isinstance(raw_recipients, list):
            for item in raw_recipients:
                if not isinstance(item, str):
                    continue
                normalized = normalize_email(item)
                if normalized and normalized not in cleaned:
                    cleaned.append(normalized)
        if isinstance(raw_excluded, list):
            for item in raw_excluded:
                if not isinstance(item, str):
                    continue
                normalized = normalize_email(item)
                if normalized and normalized not in cleaned_excluded:
                    cleaned_excluded.append(normalized)
        cleaned = [recipient for recipient in cleaned if recipient not in set(cleaned_excluded)]

        if not isinstance(updated_at, str):
            updated_at = ""

        with self.lock:
            self.last_preview_recipients = cleaned
            self.last_preview_updated_at = updated_at
            self.excluded_recipients = cleaned_excluded

    def set_last_preview_recipients(self, recipients: list[str]) -> None:
        cleaned: list[str] = []
        for item in recipients:
            normalized = normalize_email(item)
            if normalized and normalized not in cleaned:
                cleaned.append(normalized)

        updated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        excluded_snapshot: list[str] = []
        recipients_snapshot: list[str] = []
        with self.lock:
            excluded_set = set(self.excluded_recipients)
            self.last_preview_recipients = [recipient for recipient in cleaned if recipient not in excluded_set]
            self.last_preview_updated_at = updated_at
            recipients_snapshot = list(self.last_preview_recipients)
            excluded_snapshot = list(self.excluded_recipients)

        self._persist_preview_state(recipients_snapshot, updated_at, excluded_snapshot)

    def remove_from_preview(self, recipient: str) -> bool:
        normalized = normalize_email(recipient)
        if not normalized:
            return False

        updated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        removed = False
        recipients_snapshot: list[str] = []
        excluded_snapshot: list[str] = []
        with self.lock:
            if normalized in self.last_preview_recipients:
                self.last_preview_recipients = [item for item in self.last_preview_recipients if item != normalized]
                removed = True
            if normalized not in self.excluded_recipients:
                self.excluded_recipients.append(normalized)
            self.last_preview_updated_at = updated_at
            recipients_snapshot = list(self.last_preview_recipients)
            excluded_snapshot = list(self.excluded_recipients)

        self._persist_preview_state(recipients_snapshot, updated_at, excluded_snapshot)
        return removed

    def clear_excluded_recipients(self) -> int:
        updated_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        removed_count = 0
        recipients_snapshot: list[str] = []
        with self.lock:
            removed_count = len(self.excluded_recipients)
            self.excluded_recipients = []
            self.last_preview_updated_at = updated_at
            recipients_snapshot = list(self.last_preview_recipients)

        self._persist_preview_state(recipients_snapshot, updated_at, [])
        return removed_count

    def preview_snapshot(self) -> tuple[list[str], str]:
        with self.lock:
            return list(self.last_preview_recipients), self.last_preview_updated_at

    def excluded_recipients_snapshot(self) -> list[str]:
        with self.lock:
            return list(self.excluded_recipients)

    def status_snapshot(self) -> dict[str, Any]:
        with self.lock:
            auto_running = bool(self.auto_thread and self.auto_thread.is_alive())
            worker_running = bool(self.worker_thread and self.worker_thread.is_alive())
            return {
                "auto_status": "Calisiyor" if auto_running else "Durdu",
                "worker_status": "Calisiyor" if worker_running else "Bos",
                "preview_count": len(self.last_preview_recipients),
                "preview_updated_at": self.last_preview_updated_at,
                "excluded_count": len(self.excluded_recipients),
                "logs": list(self.logs),
                "timestamp": now_str(),
            }

    def is_worker_running(self) -> bool:
        with self.lock:
            return bool(self.worker_thread and self.worker_thread.is_alive())

    def start_background_action(self, action: str, settings: dict[str, str]) -> None:
        with self.lock:
            if self.worker_thread and self.worker_thread.is_alive():
                self.logs.append(f"[{now_str()}] [INFO] Baska bir islem zaten calisiyor, lutfen bekleyin.")
                return
            self.worker_thread = threading.Thread(
                target=self._background_action_runner,
                args=(action, settings),
                daemon=True,
            )
            self.worker_thread.start()

    def _background_action_runner(self, action: str, settings: dict[str, str]) -> None:
        self.log(f"[INFO] Islem basladi: {action}")
        try:
            run_action(self, action, settings)
        except Exception as exc:
            self.log(f"[ERROR] {exc}")
            self.log(traceback.format_exc())
        finally:
            self.log(f"[INFO] Islem tamamlandi: {action}")


def setting_or_env(
    settings: dict[str, str],
    setting_key: str,
    env_key: str,
    default: str = "",
    required: bool = False,
) -> str:
    value = settings.get(setting_key, "").strip()
    if not value:
        value = os.environ.get(env_key, "").strip()
    if not value:
        value = default
    if required and not value:
        raise ValueError(f"Eksik alan: {setting_key}")
    return value


def load_runtime(settings: dict[str, str]) -> tuple[Config, list[str]]:
    env_file = settings.get("env_file", ".env") or ".env"
    load_env_file(Path(env_file))

    support_email = setting_or_env(settings, "support_email", "SUPPORT_EMAIL", required=True)
    sbt_email = setting_or_env(settings, "sbt_email", "SBT_EMAIL", default=support_email)

    normalized_support_email = normalize_email(support_email)
    normalized_sbt_email = normalize_email(sbt_email)
    if not normalized_support_email:
        raise ValueError("SUPPORT_EMAIL gecersiz")
    if not normalized_sbt_email:
        raise ValueError("SBT_EMAIL gecersiz")

    config = Config(
        support_imap_host=setting_or_env(
            settings,
            "support_imap_host",
            "SUPPORT_IMAP_HOST",
            default="imap.gmail.com",
            required=True,
        ),
        support_imap_port=parse_int(
            setting_or_env(settings, "support_imap_port", "SUPPORT_IMAP_PORT", default="993"),
            993,
        ),
        support_email=normalized_support_email,
        support_password=setting_or_env(settings, "support_password", "SUPPORT_PASSWORD", required=True),
        sbt_smtp_host=setting_or_env(
            settings,
            "smtp_host",
            "SBT_SMTP_HOST",
            default="smtp.gmail.com",
            required=True,
        ),
        sbt_smtp_port=parse_int(
            setting_or_env(settings, "smtp_port", "SBT_SMTP_PORT", default="587"),
            587,
        ),
        sbt_email=normalized_sbt_email,
        sbt_password=setting_or_env(settings, "sbt_password", "SBT_PASSWORD", required=True),
    )

    keywords = parse_keyword_list(settings.get("keywords", ""))
    return config, keywords


def load_bulk_templates(settings: dict[str, str]) -> tuple[str, str | None]:
    text_template = settings.get("bulk_text_content", "")
    if not text_template.strip():
        text_template = read_template(Path(settings["bulk_text_template"]), required=True) or ""

    # Web panelde HTML govdesi kaldirildi; gonderimler duz metin olarak yapilir.
    return text_template, None


def load_auto_templates(settings: dict[str, str]) -> tuple[str, str | None]:
    text_template = settings.get("auto_text_content", "")
    if not text_template.strip():
        text_template = read_template(Path(settings["auto_text_template"]), required=True) or ""

    # Web panelde HTML govdesi kaldirildi; otomatik cevaplar duz metin olarak yapilir.
    return text_template, None


def collect_bulk_targets(
    state: AppState,
    settings: dict[str, str],
    config: Config,
    keywords: list[str],
) -> tuple[list[str], set[str]]:
    max_scan_messages = parse_int(settings.get("max_scan_messages", "0"), 0)
    if max_scan_messages < 0:
        max_scan_messages = 0

    state.log(f"[BULK] Tarama limiti: {max_scan_messages} mail")
    discovered = extract_recipients_from_support_inbox(
        config=config,
        mailbox=settings["mailbox"].strip() or "INBOX",
        search_criterion=settings["bulk_search"].strip() or "ALL",
        keywords=keywords,
        keyword_match=(settings["keyword_match"].strip() or "any"),
        max_scan_messages=max_scan_messages,
    )
    discovered.discard(config.support_email)
    discovered.discard(config.sbt_email)

    sent_before = load_state(Path(settings["bulk_state_file"].strip() or ".mail_state/sent_recipients.json"))
    if parse_bool(settings["bulk_allow_resend"]):
        pending = sorted(discovered)
    else:
        pending = sorted(discovered - sent_before)

    excluded_recipients = set(state.excluded_recipients_snapshot())
    if excluded_recipients:
        before_count = len(pending)
        pending = [recipient for recipient in pending if recipient not in excluded_recipients]
        excluded_count = before_count - len(pending)
        if excluded_count > 0:
            state.log(f"[BULK] Manuel kaldirilan adres dislandi: {excluded_count}")

    max_recipients = parse_int(settings["max_recipients"], 0)
    if max_recipients > 0:
        pending = pending[:max_recipients]

    state.log(f"[BULK] Toplanan unique alici: {len(discovered)}")
    state.log(f"[BULK] Gonderim adayi: {len(pending)}")
    return pending, sent_before


def action_save_only(state: AppState, _: dict[str, str]) -> None:
    state.log("[INFO] Ayarlar kaydedildi.")


def action_preview(state: AppState, settings: dict[str, str]) -> None:
    config, keywords = load_runtime(settings)
    targets, _ = collect_bulk_targets(state, settings, config, keywords)
    state.set_last_preview_recipients(targets)
    if not targets:
        state.log("[BULK] Hedef bulunamadi.")
        return
    for recipient in targets:
        state.log(f"[BULK-DRY] {recipient}")


def action_test_send(state: AppState, settings: dict[str, str]) -> None:
    config, _ = load_runtime(settings)
    text_template, html_template = load_bulk_templates(settings)
    test_recipient = normalize_email(settings["test_recipient"].strip() or config.sbt_email)
    if not test_recipient:
        raise ValueError("Test alicisi gecersiz")

    state.log(f"[TEST] Gonderim basladi: {test_recipient}")
    success, failed = send_bulk_mail(
        config=config,
        recipients=[test_recipient],
        subject=settings["bulk_subject"].strip() or "Vidy AI Feedback",
        text_content=text_template,
        html_content=html_template,
        dry_run=False,
    )
    state.log(f"[TEST] Basarili: {len(success)}, Hatali: {len(failed)}")


def action_send_to_preview(state: AppState, settings: dict[str, str]) -> None:
    config, _ = load_runtime(settings)
    text_template, html_template = load_bulk_templates(settings)
    recipients, _ = state.preview_snapshot()
    if not recipients:
        state.log("[TEST] Hedef liste bos. Once 'Hedefleri Listele' calistirin.")
        return

    state.log(f"[TEST-LISTE] Gonderim basladi. Alici: {len(recipients)}")
    success, failed = send_bulk_mail(
        config=config,
        recipients=recipients,
        subject=settings["bulk_subject"].strip() or "Vidy AI Feedback",
        text_content=text_template,
        html_content=html_template,
        dry_run=False,
    )
    state.log(
        f"[TEST-LISTE] Basarili: {len(success)}, Hatali: {len(failed)} "
        "(durum dosyasi guncellenmedi)"
    )


def action_broadcast(state: AppState, settings: dict[str, str]) -> None:
    config, keywords = load_runtime(settings)
    text_template, html_template = load_bulk_templates(settings)
    targets, sent_before = collect_bulk_targets(state, settings, config, keywords)
    if not targets:
        state.log("[BULK] Gonderilecek hedef yok.")
        return

    success, failed = send_bulk_mail(
        config=config,
        recipients=targets,
        subject=settings["bulk_subject"].strip() or "Vidy AI Feedback",
        text_content=text_template,
        html_content=html_template,
        dry_run=False,
    )
    merged_state = sent_before.union(success)
    save_state(Path(settings["bulk_state_file"].strip() or ".mail_state/sent_recipients.json"), merged_state)
    state.log(f"[BULK] Basarili: {len(success)}, Hatali: {len(failed)}")


def action_auto_once(state: AppState, settings: dict[str, str]) -> None:
    config, keywords = load_runtime(settings)
    reply_text, reply_html = load_auto_templates(settings)
    interval = parse_int(settings["auto_interval"], 60)
    if interval <= 0:
        raise ValueError("Tarama araligi 1 veya daha buyuk olmali")

    result = run_auto_reply_pass(
        config=config,
        mailbox=settings["mailbox"].strip() or "INBOX",
        search_criterion=settings["auto_search"].strip() or "UNSEEN",
        keywords=keywords,
        keyword_match=settings["keyword_match"].strip() or "any",
        reply_subject=settings["auto_subject"].strip() or "Vidy AI Feedback",
        reply_text=reply_text,
        reply_html=reply_html,
        state_file=Path(settings["auto_state_file"].strip() or ".mail_state/auto_reply_state.json"),
        dry_run=parse_bool(settings["auto_dry_run"]),
        allow_resend=parse_bool(settings["auto_allow_resend"]),
        logger=state.log,
    )
    state.log(
        "[AUTO] Ozet -> "
        f"scanned={result.scanned_count}, matched={result.matched_count}, "
        f"sent={result.sent_count}, failed={result.failed_count}, "
        f"skipped={result.skipped_count}, last_uid={result.last_uid}"
    )


def auto_loop_worker(state: AppState) -> None:
    state.log("[AUTO] Loop basladi.")
    while not state.auto_stop_event.is_set():
        settings = state.snapshot()
        try:
            action_auto_once(state, settings)
        except Exception as exc:
            state.log(f"[AUTO-ERROR] {exc}")
            state.log(traceback.format_exc())

        interval = parse_int(settings.get("auto_interval", "60"), 60)
        if interval < 1:
            interval = 60
            state.log("[AUTO] Gecersiz tarama araligi, 60 sn varsayilan kullanildi.")
        state.log(f"[AUTO] Sonraki kontrol: {interval} sn")
        if state.auto_stop_event.wait(interval):
            break
    state.log("[AUTO] Loop durduruldu.")


def action_auto_start(state: AppState, settings: dict[str, str]) -> None:
    interval = parse_int(settings["auto_interval"], 60)
    if interval <= 0:
        raise ValueError("Tarama araligi 1 veya daha buyuk olmali")

    if state.auto_thread and state.auto_thread.is_alive():
        state.log("[AUTO] Zaten calisiyor.")
        return

    state.auto_stop_event.clear()
    state.auto_thread = threading.Thread(target=auto_loop_worker, args=(state,), daemon=True)
    state.auto_thread.start()
    state.log(f"[AUTO] Baslatildi. Interval: {interval} sn")


def action_auto_stop(state: AppState) -> None:
    if not state.auto_thread or not state.auto_thread.is_alive():
        state.log("[AUTO] Calisan loop yok.")
        return
    state.auto_stop_event.set()
    state.log("[AUTO] Durdurma sinyali gonderildi.")


def run_action(state: AppState, action: str, settings: dict[str, str]) -> None:
    if action == "save":
        action_save_only(state, settings)
        return
    if action == "preview":
        action_preview(state, settings)
        return
    if action == "test_send":
        action_test_send(state, settings)
        return
    if action == "send_preview":
        action_send_to_preview(state, settings)
        return
    if action == "broadcast":
        action_broadcast(state, settings)
        return
    if action == "auto_once":
        action_auto_once(state, settings)
        return
    if action == "auto_start":
        action_auto_start(state, settings)
        return
    if action == "auto_stop":
        action_auto_stop(state)
        return
    raise ValueError(f"Bilinmeyen islem: {action}")


def html_field(
    label: str,
    name: str,
    value: str,
    width: int = 50,
    input_type: str = "text",
    placeholder: str = "",
) -> str:
    return (
        f"<label>{html.escape(label)}<br>"
        f"<input type='{html.escape(input_type)}' name='{html.escape(name)}' "
        f"value='{html.escape(value)}' size='{width}' placeholder='{html.escape(placeholder)}'></label>"
    )


def html_textarea(label: str, name: str, value: str, rows: int = 8) -> str:
    return (
        f"<label>{html.escape(label)}<br>"
        f"<textarea name='{html.escape(name)}' rows='{rows}' "
        "style='width:100%; font-family:Menlo, monospace; font-size:13px; line-height:1.45; resize:vertical;'>"
        f"{html.escape(value)}</textarea></label>"
    )


def checked_attr(value: str) -> str:
    return " checked" if parse_bool(value) else ""


def parse_post_form(environ: dict[str, Any]) -> dict[str, list[str]]:
    try:
        size = int(environ.get("CONTENT_LENGTH", "0") or "0")
    except ValueError:
        size = 0
    data = environ["wsgi.input"].read(size).decode("utf-8", errors="ignore")
    return parse_qs(data, keep_blank_values=True)


def render_preview_list_html(recipients: list[str]) -> str:
    if not recipients:
        return "<div class='muted'>Henuz hedef listesi yok. Once 'Hedefleri Listele' calistirin.</div>"

    rows: list[str] = []
    for recipient in recipients:
        safe = html.escape(recipient)
        rows.append(
            "<div class='recipient-row'>"
            f"<span class='recipient-email'>{safe}</span>"
            "<form method='post' action='/preview/remove' class='inline-form'>"
            f"<input type='hidden' name='recipient' value='{safe}'>"
            "<button type='submit' class='remove-btn' title='Listeden kaldir'>X</button>"
            "</form>"
            "</div>"
        )
    return "".join(rows)


def xlsx_inline_cell(ref: str, value: str) -> str:
    return f'<c r="{ref}" t="inlineStr"><is><t>{xml_escape(value)}</t></is></c>'


def build_preview_xlsx(recipients: list[str], generated_at: str) -> bytes:
    exported_at = generated_at or dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        "<row r=\"1\">"
        f"{xlsx_inline_cell('A1', 'Sira')}"
        f"{xlsx_inline_cell('B1', 'E-Posta')}"
        f"{xlsx_inline_cell('C1', 'Tarama Zamani')}"
        "</row>"
    ]
    for idx, recipient in enumerate(recipients, start=2):
        row_no = str(idx - 1)
        rows.append(
            f"<row r=\"{idx}\">"
            f"{xlsx_inline_cell(f'A{idx}', row_no)}"
            f"{xlsx_inline_cell(f'B{idx}', recipient)}"
            f"{xlsx_inline_cell(f'C{idx}', exported_at)}"
            "</row>"
        )

    sheet_xml = (
        "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>"
        "<worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">"
        f"<sheetData>{''.join(rows)}</sheetData>"
        "</worksheet>"
    )

    timestamp_utc = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
  <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>"""

    rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>"""

    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
  <sheets>
    <sheet name="Hedefler" sheetId="1" r:id="rId1"/>
  </sheets>
</workbook>"""

    workbook_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""

    core_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
 xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:dcterms="http://purl.org/dc/terms/"
 xmlns:dcmitype="http://purl.org/dc/dcmitype/"
 xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:creator>MailScript</dc:creator>
  <cp:lastModifiedBy>MailScript</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{timestamp_utc}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{timestamp_utc}</dcterms:modified>
</cp:coreProperties>"""

    app_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"
 xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>MailScript</Application>
</Properties>"""

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types_xml)
        archive.writestr("_rels/.rels", rels_xml)
        archive.writestr("docProps/core.xml", core_xml)
        archive.writestr("docProps/app.xml", app_xml)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels_xml)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)

    return buf.getvalue()


def render_page(state: AppState) -> bytes:
    s = state.snapshot()
    logs_html = "\n".join(html.escape(line) for line in state.logs_snapshot())
    preview_recipients, preview_updated_at = state.preview_snapshot()
    preview_count = len(preview_recipients)
    excluded_count = len(state.excluded_recipients_snapshot())
    preview_list_html = render_preview_list_html(preview_recipients)
    auto_running = bool(state.auto_thread and state.auto_thread.is_alive())
    auto_status = "Calisiyor" if auto_running else "Durdu"
    worker_status = "Calisiyor" if state.is_worker_running() else "Bos"

    page = f"""<!doctype html>
<html lang="tr">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>MailScript Yonetim Paneli</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; margin: 20px; background: #f7f8fa; color: #222; }}
    h1 {{ margin: 0 0 10px; }}
    h3 {{ margin-top: 0; }}
    .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }}
    .card {{ background: #fff; border: 1px solid #d7dce3; border-radius: 8px; padding: 12px; }}
    .row {{ margin-bottom: 8px; }}
    .buttons button {{ margin-right: 8px; margin-bottom: 8px; }}
    .buttons .link-btn {{
      display: inline-block;
      margin-right: 8px;
      margin-bottom: 8px;
      padding: 2px 8px;
      border: 1px solid #888;
      border-radius: 2px;
      background: #f2f2f2;
      color: #000;
      text-decoration: none;
      font-size: 13px;
      line-height: 20px;
    }}
    .inline-form {{ display: inline; margin: 0; }}
    .recipient-list {{
      border: 1px solid #d7dce3;
      border-radius: 8px;
      background: #fbfcfd;
      max-height: 260px;
      overflow: auto;
      margin-top: 8px;
    }}
    .recipient-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 8px 10px;
      border-bottom: 1px solid #e7ebf0;
    }}
    .recipient-row:last-child {{ border-bottom: 0; }}
    .recipient-email {{
      font-family: Menlo, monospace;
      font-size: 12px;
      word-break: break-all;
    }}
    .remove-btn {{
      width: 28px;
      height: 28px;
      border: 1px solid #c44646;
      color: #c44646;
      background: #fff;
      border-radius: 4px;
      cursor: pointer;
      font-weight: 700;
    }}
    .remove-btn:hover {{ background: #fff1f1; }}
    .two-col {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
    pre {{ background: #111; color: #ddd; padding: 12px; border-radius: 6px; height: 280px; overflow: auto; }}
    .muted {{ color: #666; font-size: 13px; }}
    .top {{ margin-bottom: 14px; }}
  </style>
</head>
<body>
  <h1>MailScript Yonetim Paneli (Web)</h1>
  <div class="top muted">Oto Cevap Durumu: <strong id="auto-status">{html.escape(auto_status)}</strong></div>
  <div class="top muted">Manuel Islem Durumu: <strong id="worker-status">{html.escape(worker_status)}</strong></div>
  <div class="top muted">Son Tarama Listesi: <strong id="preview-count">{preview_count}</strong> alici | Son Guncelleme: <span id="preview-updated">{html.escape(preview_updated_at or '-')}</span></div>
  <div class="top muted">Manuel Kaldirilan Adres: <strong id="excluded-count">{excluded_count}</strong></div>

  <form method="post" action="/action">
    <div class="card">
      <h3>Hesap ve Filtre Ayarlari</h3>
      <div class="two-col">
        <div>{html_field("Support IMAP Sunucu", "support_imap_host", s["support_imap_host"], 30)}</div>
        <div>{html_field("Support IMAP Port", "support_imap_port", s["support_imap_port"], 8)}</div>
        <div>{html_field("Support Mail", "support_email", s["support_email"], 30)}</div>
        <div>{html_field("Support Sifre / App Password", "support_password", s["support_password"], 30, input_type="password")}</div>
        <div>{html_field("SMTP Sunucu", "smtp_host", s["smtp_host"], 30)}</div>
        <div>{html_field("SMTP Port", "smtp_port", s["smtp_port"], 8)}</div>
        <div>{html_field("Gonderici Mail", "sbt_email", s["sbt_email"], 30)}</div>
        <div>{html_field("Gonderici Sifre / App Password", "sbt_password", s["sbt_password"], 30, input_type="password")}</div>
      </div>
      <div class="row" style="margin-top:8px;">{html_field("Posta Kutusu", "mailbox", s["mailbox"], 16)}</div>
      <div class="row">{html_field("Taranacak Maksimum Mail (0=tumu)", "max_scan_messages", s["max_scan_messages"], 8)}</div>
      <div class="row">{html_field("Anahtar Kelimeler (virgulle)", "keywords", s["keywords"], 20)}</div>
      <div class="row">{html_field("Eslesme Modu (any/all)", "keyword_match", s["keyword_match"], 8)}</div>
      <div class="row">{html_field("Ileri Seviye: .env Dosya Yolu", "env_file", s["env_file"], 50)}</div>
      <div class="buttons">
        <button type="submit" name="action" value="save">Ayarlari Kaydet</button>
      </div>
      <div class="muted">Not: Her butona bastiginizda ayarlar otomatik kaydedilir.</div>
    </div>

    <div class="grid" style="margin-top: 12px;">
      <div class="card">
        <h3>Toplu Gonderim</h3>
        <div class="row">{html_field("Arama Kosulu (IMAP)", "bulk_search", s["bulk_search"], 24)}</div>
        <div class="row">{html_field("Mail Konusu (Gonderimde kullanilir)", "bulk_subject", s["bulk_subject"], 64, placeholder="Ornek: Vidy AI Feedback - Test")}</div>
        <div class="row">{html_field("Durum Dosyasi", "bulk_state_file", s["bulk_state_file"], 34)}</div>
        <div class="row">{html_field("Test Alicisi", "test_recipient", s["test_recipient"], 34)}</div>
        <div class="row">{html_field("Maksimum Alici", "max_recipients", s["max_recipients"], 8)}</div>
        <div class="row"><label><input type="checkbox" name="bulk_allow_resend"{checked_attr(s["bulk_allow_resend"])}> Tekrar Gonderime Izin Ver</label></div>
        <div class="row">{html_textarea("Toplu Mail Icerigi (Duz Metin)", "bulk_text_content", s["bulk_text_content"], 14)}</div>
        <div class="row muted">Sablon dosyasi: {html.escape(s["bulk_text_template"])}</div>
        <div class="buttons">
          <button type="submit" name="action" value="preview">Hedefleri Listele (Gonderimsiz)</button>
          <button type="submit" name="action" value="test_send">Kendime Test Gonder</button>
          <button type="submit" name="action" value="send_preview">Listedekilere Test Gonder</button>
          <button type="submit" name="action" value="broadcast">Toplu Gonder</button>
          <a class="link-btn" href="/export/preview.xlsx">Excele Aktar</a>
        </div>
      </div>

      <div class="card">
        <h3>Otomatik Cevap</h3>
        <div class="row">{html_field("Arama Kosulu (IMAP)", "auto_search", s["auto_search"], 24)}</div>
        <div class="row">{html_field("Mail Konusu (Gonderimde kullanilir)", "auto_subject", s["auto_subject"], 64, placeholder="Ornek: Vidy AI Feedback")}</div>
        <div class="row">{html_field("Durum Dosyasi", "auto_state_file", s["auto_state_file"], 34)}</div>
        <div class="row">{html_field("Tarama Araligi (sn)", "auto_interval", s["auto_interval"], 8)}</div>
        <div class="row"><label><input type="checkbox" name="auto_allow_resend"{checked_attr(s["auto_allow_resend"])}> Tekrar Gonderime Izin Ver</label></div>
        <div class="row"><label><input type="checkbox" name="auto_dry_run"{checked_attr(s["auto_dry_run"])}> Gonderimsiz Mod</label></div>
        <div class="row">{html_textarea("Otomatik Cevap Icerigi (Duz Metin)", "auto_text_content", s["auto_text_content"], 12)}</div>
        <div class="row muted">Sablon dosyasi: {html.escape(s["auto_text_template"])}</div>
        <div class="buttons">
          <button type="submit" name="action" value="auto_once">Tek Sefer Calistir</button>
          <button type="submit" name="action" value="auto_start">Oto Cevap Baslat</button>
          <button type="submit" name="action" value="auto_stop">Oto Cevap Durdur</button>
        </div>
      </div>
    </div>
  </form>

  <div class="card" style="margin-top: 12px;">
    <h3>Hedef Liste (Duzenlenebilir)</h3>
    <div class="muted">Listeden kaldirmak istemedigin adresin yanindaki X butonuna bas.</div>
    <div class="muted">Kaldirilan adresler, sonraki tarama ve toplu gonderimde otomatik dislanir.</div>
    <div id="preview-list" class="recipient-list">{preview_list_html}</div>
    <div class="buttons" style="margin-top: 10px;">
      <form method="post" action="/preview/clear-removed" class="inline-form">
        <button type="submit">Kaldirilanlari Sifirla</button>
      </form>
    </div>
  </div>

  <div class="card" style="margin-top: 12px;">
    <h3>Kayitlar</h3>
    <div class="muted">Kayitlar otomatik yenilenir.</div>
    <pre id="log-output">{logs_html}</pre>
  </div>
  <script>
    const SCROLL_KEY = 'mailscript_scroll_y';

    function saveScrollPosition() {{
      try {{
        sessionStorage.setItem(SCROLL_KEY, String(window.scrollY || 0));
      }} catch (e) {{
        // ignore
      }}
    }}

    function restoreScrollPosition() {{
      try {{
        const raw = sessionStorage.getItem(SCROLL_KEY);
        if (!raw) return;
        const y = Number(raw);
        if (!Number.isNaN(y)) {{
          window.scrollTo(0, y);
        }}
      }} catch (e) {{
        // ignore
      }}
    }}

    restoreScrollPosition();
    window.addEventListener('beforeunload', saveScrollPosition);
    document.addEventListener('submit', function(event) {{
      if (event && event.target && event.target.tagName === 'FORM') {{
        saveScrollPosition();
      }}
    }});

    let lastPreviewUpdated = document.getElementById('preview-updated')?.textContent || '-';

    async function refreshStatus() {{
      try {{
        const resp = await fetch('/status', {{ cache: 'no-store' }});
        if (!resp.ok) return;
        const data = await resp.json();
        const autoEl = document.getElementById('auto-status');
        const workerEl = document.getElementById('worker-status');
        const previewCountEl = document.getElementById('preview-count');
        const previewUpdatedEl = document.getElementById('preview-updated');
        const excludedCountEl = document.getElementById('excluded-count');
        const logEl = document.getElementById('log-output');
        if (autoEl) autoEl.textContent = data.auto_status || '';
        if (workerEl) workerEl.textContent = data.worker_status || '';
        if (previewCountEl) previewCountEl.textContent = String(data.preview_count ?? 0);
        if (previewUpdatedEl) {{
          const incomingPreviewUpdated = data.preview_updated_at || '-';
          previewUpdatedEl.textContent = incomingPreviewUpdated;
          if (
            incomingPreviewUpdated !== '-' &&
            incomingPreviewUpdated !== lastPreviewUpdated &&
            (data.worker_status || '') === 'Bos'
          ) {{
            saveScrollPosition();
            window.location.reload();
            return;
          }}
          lastPreviewUpdated = incomingPreviewUpdated;
        }}
        if (excludedCountEl) excludedCountEl.textContent = String(data.excluded_count ?? 0);
        if (logEl && Array.isArray(data.logs)) {{
          logEl.textContent = data.logs.join('\\n');
          logEl.scrollTop = logEl.scrollHeight;
        }}
      }} catch (e) {{
        // polling errors are transient; ignore
      }}
    }}
    setInterval(refreshStatus, 1200);
  </script>
</body>
</html>"""
    return page.encode("utf-8")


class ThreadingWSGIServer(socketserver.ThreadingMixIn, WSGIServer):
    daemon_threads = True


def create_app(state: AppState):
    def app(environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")

        if method == "GET" and path == "/status":
            payload = state.status_snapshot()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            start_response(
                "200 OK",
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [body]

        if method == "GET" and path == "/export/preview.xlsx":
            recipients, updated_at = state.preview_snapshot()
            if not recipients:
                message = "Excel olusturmak icin once 'Hedefleri Listele' calistirin."
                start_response(
                    "409 Conflict",
                    [
                        ("Content-Type", "text/plain; charset=utf-8"),
                        ("Cache-Control", "no-store"),
                    ],
                )
                return [message.encode("utf-8")]

            body = build_preview_xlsx(recipients, updated_at)
            filename = f"mail_hedefleri_{dt.datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            start_response(
                "200 OK",
                [
                    ("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
                    ("Content-Disposition", f'attachment; filename="{filename}"'),
                    ("Cache-Control", "no-store"),
                    ("Content-Length", str(len(body))),
                ],
            )
            return [body]

        if method == "GET" and path == "/":
            body = render_page(state)
            start_response(
                "200 OK",
                [
                    ("Content-Type", "text/html; charset=utf-8"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [body]

        if method == "POST" and path == "/preview/remove":
            form = parse_post_form(environ)
            recipient = (form.get("recipient", [""])[0]).strip()
            removed = state.remove_from_preview(recipient)
            normalized = normalize_email(recipient) or recipient
            if removed:
                state.log(f"[BULK] Listeden kaldirildi: {normalized}")
            else:
                state.log(f"[BULK] Listede bulunamadi: {normalized}")
            start_response(
                "303 See Other",
                [
                    ("Location", "/"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [b""]

        if method == "POST" and path == "/preview/clear-removed":
            cleared = state.clear_excluded_recipients()
            state.log(f"[BULK] Manuel kaldirma listesi sifirlandi: {cleared}")
            start_response(
                "303 See Other",
                [
                    ("Location", "/"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [b""]

        if method == "POST" and path == "/action":
            form = parse_post_form(environ)
            state.update_from_form(form)
            action = (form.get("action", [""])[0]).strip()
            settings = state.snapshot()

            if action:
                state.start_background_action(action, settings)
            else:
                state.log("[WARN] Islem secilmedi.")

            start_response(
                "303 See Other",
                [
                    ("Location", "/"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [b""]

        start_response(
            "404 Not Found",
            [
                ("Content-Type", "text/plain; charset=utf-8"),
                ("Cache-Control", "no-store"),
            ],
        )
        return [b"Not Found"]

    return app


def main() -> None:
    state = AppState(settings_file=Path(".mail_state/ui_settings.json"))
    state.load_settings()
    state.log("[INFO] Web arayuz hazir.")

    port = 8765
    url = f"http://127.0.0.1:{port}"
    state.log(f"[INFO] URL: {url}")

    try:
        webbrowser.open(url)
    except Exception:
        state.log("[WARN] Tarayici otomatik acilamadi.")

    print(f"MailScript Web Arayuz: {url}")
    print("Kapatmak icin Ctrl+C")

    with make_server(
        "127.0.0.1",
        port,
        create_app(state),
        server_class=ThreadingWSGIServer,
    ) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nKapatiliyor...")
        finally:
            action_auto_stop(state)


if __name__ == "__main__":
    main()
