#!/usr/bin/env python3
"""
Basit macOS arayuzu:
1) filtreli toplu gonderim
2) surekli otomatik cevap dongusu
"""

from __future__ import annotations

import datetime as dt
import threading
import traceback
from pathlib import Path
from queue import Empty, Queue
from typing import Callable
from tkinter import BooleanVar, StringVar, Text, Tk
from tkinter import messagebox
from tkinter import ttk

from mail_automation import run_auto_reply_pass
from mail_broadcaster import (
    extract_recipients_from_support_inbox,
    load_config,
    load_env_file,
    load_state,
    normalize_email,
    parse_keyword_list,
    read_template,
    save_state,
    send_bulk_mail,
)


class MailMacApp(Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("MailScript Yonetim Paneli")
        self.geometry("1050x760")
        self.minsize(920, 620)

        self.log_queue: Queue[str] = Queue()
        self.worker_thread: threading.Thread | None = None
        self.auto_thread: threading.Thread | None = None
        self.auto_stop_event = threading.Event()

        self._build_vars()
        self._build_ui()
        self.after(200, self._drain_log_queue)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_vars(self) -> None:
        self.env_file_var = StringVar(value=".env")
        self.mailbox_var = StringVar(value="INBOX")
        self.keywords_var = StringVar(value="vidy,vidi")
        self.keyword_match_var = StringVar(value="any")

        self.bulk_search_var = StringVar(value="ALL")
        self.bulk_subject_var = StringVar(value="Vidy AI Feedback")
        self.bulk_text_template_var = StringVar(value="templates/video_mail.txt")
        self.bulk_html_template_var = StringVar(value="templates/video_mail.html")
        self.bulk_state_file_var = StringVar(value=".mail_state/sent_recipients.json")
        self.test_recipient_var = StringVar(value="")
        self.max_recipients_var = StringVar(value="0")
        self.bulk_allow_resend_var = BooleanVar(value=False)

        self.auto_search_var = StringVar(value="UNSEEN")
        self.auto_subject_var = StringVar(value="Vidy AI Feedback")
        self.auto_text_template_var = StringVar(value="templates/auto_reply.txt")
        self.auto_html_template_var = StringVar(value="templates/auto_reply.html")
        self.auto_state_file_var = StringVar(value=".mail_state/auto_reply_state.json")
        self.auto_interval_var = StringVar(value="60")
        self.auto_allow_resend_var = BooleanVar(value=False)
        self.auto_dry_run_var = BooleanVar(value=False)

    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=12)
        root.pack(fill="both", expand=True)

        common = ttk.LabelFrame(root, text="Ortak Ayarlar", padding=10)
        common.pack(fill="x")
        self._add_labeled_entry(common, "Ortam Dosyasi (.env)", self.env_file_var, 0, 70)
        self._add_labeled_entry(common, "Posta Kutusu", self.mailbox_var, 1, 26)
        self._add_labeled_entry(common, "Anahtar Kelimeler", self.keywords_var, 2, 26)

        ttk.Label(common, text="Eslesme Modu").grid(row=3, column=0, sticky="w", pady=4)
        keyword_match = ttk.Combobox(
            common,
            textvariable=self.keyword_match_var,
            values=("any", "all"),
            state="readonly",
            width=12,
        )
        keyword_match.grid(row=3, column=1, sticky="w", pady=4)

        sections = ttk.Panedwindow(root, orient="horizontal")
        sections.pack(fill="both", expand=True, pady=(12, 0))

        bulk_frame = ttk.LabelFrame(sections, text="Toplu Gonderim", padding=10)
        auto_frame = ttk.LabelFrame(sections, text="Oto Cevap", padding=10)
        sections.add(bulk_frame, weight=1)
        sections.add(auto_frame, weight=1)

        self._build_bulk_section(bulk_frame)
        self._build_auto_section(auto_frame)

        log_frame = ttk.LabelFrame(root, text="Kayitlar", padding=8)
        log_frame.pack(fill="both", expand=True, pady=(12, 0))

        self.log_text = Text(log_frame, height=16, wrap="word")
        self.log_text.pack(fill="both", expand=True, side="left")

        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        scroll.pack(fill="y", side="right")
        self.log_text.configure(yscrollcommand=scroll.set)

    def _build_bulk_section(self, parent: ttk.LabelFrame) -> None:
        self._add_labeled_entry(parent, "Arama Kosulu (IMAP)", self.bulk_search_var, 0, 40)
        self._add_labeled_entry(parent, "Mail Konusu", self.bulk_subject_var, 1, 40)
        self._add_labeled_entry(parent, "Metin Sablonu", self.bulk_text_template_var, 2, 40)
        self._add_labeled_entry(parent, "HTML Sablonu", self.bulk_html_template_var, 3, 40)
        self._add_labeled_entry(parent, "Durum Dosyasi", self.bulk_state_file_var, 4, 40)
        self._add_labeled_entry(parent, "Test Alicisi", self.test_recipient_var, 5, 40)
        self._add_labeled_entry(parent, "Maksimum Alici", self.max_recipients_var, 6, 12)

        ttk.Checkbutton(
            parent,
            text="Tekrar Gonderime Izin Ver",
            variable=self.bulk_allow_resend_var,
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=6)

        btn_row = ttk.Frame(parent)
        btn_row.grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 2))

        ttk.Button(
            btn_row,
            text="Hedefleri Listele (Gonderimsiz)",
            command=lambda: self._run_once_in_worker(self._preview_recipients_worker),
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btn_row,
            text="Kendime Test Gonder",
            command=lambda: self._run_once_in_worker(self._test_send_worker),
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btn_row,
            text="Toplu Gonder",
            command=lambda: self._run_once_in_worker(self._broadcast_worker),
        ).pack(side="left")

    def _build_auto_section(self, parent: ttk.LabelFrame) -> None:
        self._add_labeled_entry(parent, "Arama Kosulu (IMAP)", self.auto_search_var, 0, 40)
        self._add_labeled_entry(parent, "Mail Konusu", self.auto_subject_var, 1, 40)
        self._add_labeled_entry(parent, "Metin Sablonu", self.auto_text_template_var, 2, 40)
        self._add_labeled_entry(parent, "HTML Sablonu", self.auto_html_template_var, 3, 40)
        self._add_labeled_entry(parent, "Durum Dosyasi", self.auto_state_file_var, 4, 40)
        self._add_labeled_entry(parent, "Tarama Araligi (sn)", self.auto_interval_var, 5, 12)

        ttk.Checkbutton(
            parent,
            text="Tekrar Gonderime Izin Ver",
            variable=self.auto_allow_resend_var,
        ).grid(row=6, column=0, columnspan=2, sticky="w", pady=4)

        ttk.Checkbutton(
            parent,
            text="Gonderimsiz Mod",
            variable=self.auto_dry_run_var,
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=4)

        btn_row = ttk.Frame(parent)
        btn_row.grid(row=8, column=0, columnspan=2, sticky="w", pady=(8, 2))

        ttk.Button(
            btn_row,
            text="Oto Cevap Baslat",
            command=self._start_auto_loop,
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btn_row,
            text="Oto Cevap Durdur",
            command=self._stop_auto_loop,
        ).pack(side="left", padx=(0, 6))

        ttk.Button(
            btn_row,
            text="Tek Sefer Calistir",
            command=lambda: self._run_once_in_worker(self._run_auto_pass_once),
        ).pack(side="left")

    @staticmethod
    def _add_labeled_entry(
        parent: ttk.LabelFrame,
        label: str,
        variable: StringVar,
        row: int,
        width: int,
    ) -> None:
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", pady=4, padx=(0, 8))
        ttk.Entry(parent, textvariable=variable, width=width).grid(
            row=row,
            column=1,
            sticky="we",
            pady=4,
        )
        parent.grid_columnconfigure(1, weight=1)

    def _log(self, message: str) -> None:
        timestamp = dt.datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{timestamp}] {message}")

    def _drain_log_queue(self) -> None:
        try:
            while True:
                message = self.log_queue.get_nowait()
                self.log_text.insert("end", message + "\n")
                self.log_text.see("end")
        except Empty:
            pass
        self.after(200, self._drain_log_queue)

    def _run_once_in_worker(self, task: Callable[[], None]) -> None:
        if self.worker_thread and self.worker_thread.is_alive():
            messagebox.showinfo("Calisiyor", "Baska bir manuel islem zaten calisiyor.")
            return

        self.worker_thread = threading.Thread(target=self._safe_worker, args=(task,), daemon=True)
        self.worker_thread.start()

    def _safe_worker(self, task: Callable[[], None]) -> None:
        try:
            task()
        except Exception as exc:
            self._log(f"[ERROR] {exc}")
            self._log(traceback.format_exc())

    def _load_runtime(self) -> tuple[object, list[str]]:
        load_env_file(Path(self.env_file_var.get().strip() or ".env"))
        config = load_config()
        keywords = parse_keyword_list(self.keywords_var.get().strip())
        return config, keywords

    def _load_bulk_templates(self) -> tuple[str, str | None]:
        text_template = read_template(Path(self.bulk_text_template_var.get().strip()), required=True)
        html_template = read_template(Path(self.bulk_html_template_var.get().strip()), required=False)
        return text_template or "", html_template

    def _load_auto_templates(self) -> tuple[str, str | None]:
        text_template = read_template(Path(self.auto_text_template_var.get().strip()), required=True)
        html_template = read_template(Path(self.auto_html_template_var.get().strip()), required=False)
        return text_template or "", html_template

    def _collect_bulk_targets(self, config: object, keywords: list[str]) -> tuple[list[str], set[str]]:
        search_criterion = self.bulk_search_var.get().strip() or "ALL"
        keyword_match = self.keyword_match_var.get().strip() or "any"
        mailbox = self.mailbox_var.get().strip() or "INBOX"

        discovered = extract_recipients_from_support_inbox(
            config=config,
            mailbox=mailbox,
            search_criterion=search_criterion,
            keywords=keywords,
            keyword_match=keyword_match,
        )
        discovered.discard(config.support_email)  # type: ignore[attr-defined]
        discovered.discard(config.sbt_email)  # type: ignore[attr-defined]

        state_file = Path(self.bulk_state_file_var.get().strip())
        sent_before = load_state(state_file)
        if self.bulk_allow_resend_var.get():
            pending = sorted(discovered)
        else:
            pending = sorted(discovered - sent_before)

        max_recipients_raw = self.max_recipients_var.get().strip() or "0"
        try:
            max_recipients = int(max_recipients_raw)
        except ValueError:
            max_recipients = 0
        if max_recipients > 0:
            pending = pending[:max_recipients]

        self._log(f"[BULK] Toplanan unique alici: {len(discovered)}")
        self._log(f"[BULK] Gonderim adayi: {len(pending)}")
        return pending, sent_before

    def _preview_recipients_worker(self) -> None:
        config, keywords = self._load_runtime()
        targets, _ = self._collect_bulk_targets(config, keywords)
        if not targets:
            self._log("[BULK] Hedef bulunamadi.")
            return
        for recipient in targets:
            self._log(f"[BULK-DRY-RUN] {recipient}")

    def _test_send_worker(self) -> None:
        config, _ = self._load_runtime()
        text_template, html_template = self._load_bulk_templates()
        subject = self.bulk_subject_var.get().strip() or "Vidy AI Feedback"

        test_recipient = normalize_email(
            self.test_recipient_var.get().strip() or config.sbt_email  # type: ignore[attr-defined]
        )
        if not test_recipient:
            raise ValueError("Test alicisi gecersiz.")

        self._log(f"[TEST] Gonderim basladi: {test_recipient}")
        success, failed = send_bulk_mail(
            config=config,
            recipients=[test_recipient],
            subject=subject,
            text_content=text_template,
            html_content=html_template,
            dry_run=False,
        )
        self._log(f"[TEST] Basarili: {len(success)}, Hatali: {len(failed)}")

    def _broadcast_worker(self) -> None:
        config, keywords = self._load_runtime()
        text_template, html_template = self._load_bulk_templates()
        subject = self.bulk_subject_var.get().strip() or "Vidy AI Feedback"

        targets, sent_before = self._collect_bulk_targets(config, keywords)
        if not targets:
            self._log("[BULK] Gonderilecek hedef yok.")
            return

        success, failed = send_bulk_mail(
            config=config,
            recipients=targets,
            subject=subject,
            text_content=text_template,
            html_content=html_template,
            dry_run=False,
        )
        merged_state = sent_before.union(success)
        save_state(Path(self.bulk_state_file_var.get().strip()), merged_state)
        self._log(f"[BULK] Basarili: {len(success)}, Hatali: {len(failed)}")

    def _run_auto_pass_once(self) -> None:
        config, keywords = self._load_runtime()
        reply_text, reply_html = self._load_auto_templates()
        interval = self._get_auto_interval_seconds()
        if interval <= 0:
            raise ValueError("Tarama araligi 1 veya daha buyuk olmali.")

        result = run_auto_reply_pass(
            config=config,
            mailbox=self.mailbox_var.get().strip() or "INBOX",
            search_criterion=self.auto_search_var.get().strip() or "ALL",
            keywords=keywords,
            keyword_match=self.keyword_match_var.get().strip() or "any",
            reply_subject=self.auto_subject_var.get().strip() or "Vidy AI Feedback",
            reply_text=reply_text,
            reply_html=reply_html,
            state_file=Path(self.auto_state_file_var.get().strip()),
            dry_run=self.auto_dry_run_var.get(),
            allow_resend=self.auto_allow_resend_var.get(),
            logger=self._log,
        )
        self._log(
            "[AUTO] Ozet -> "
            f"scanned={result.scanned_count}, matched={result.matched_count}, "
            f"sent={result.sent_count}, failed={result.failed_count}, "
            f"skipped={result.skipped_count}, last_uid={result.last_uid}"
        )

    def _get_auto_interval_seconds(self) -> int:
        raw = self.auto_interval_var.get().strip() or "60"
        try:
            interval = int(raw)
        except ValueError as exc:
            raise ValueError("Tarama araligi sayi olmali.") from exc
        return interval

    def _start_auto_loop(self) -> None:
        if self.auto_thread and self.auto_thread.is_alive():
            messagebox.showinfo("Calisiyor", "Oto cevap zaten calisiyor.")
            return

        try:
            interval = self._get_auto_interval_seconds()
        except ValueError as exc:
            messagebox.showerror("Hata", str(exc))
            return

        if interval <= 0:
            messagebox.showerror("Hata", "Tarama araligi 1 veya daha buyuk olmali.")
            return

        self.auto_stop_event.clear()
        self.auto_thread = threading.Thread(target=self._auto_loop, daemon=True)
        self.auto_thread.start()
        self._log(f"[AUTO] Basladi. Interval: {interval} sn")

    def _auto_loop(self) -> None:
        while not self.auto_stop_event.is_set():
            try:
                self._run_auto_pass_once()
            except Exception as exc:
                self._log(f"[AUTO-ERROR] {exc}")
                self._log(traceback.format_exc())

            try:
                interval = max(1, self._get_auto_interval_seconds())
            except ValueError:
                interval = 60
                self._log("[AUTO] Tarama araligi gecersiz. 60 sn varsayilan kullanildi.")
            self._log(f"[AUTO] Sonraki kontrol: {interval} sn")
            if self.auto_stop_event.wait(interval):
                break

        self._log("[AUTO] Durduruldu.")

    def _stop_auto_loop(self) -> None:
        if not self.auto_thread or not self.auto_thread.is_alive():
            self._log("[AUTO] Calisan bir loop yok.")
            return
        self.auto_stop_event.set()

    def _on_close(self) -> None:
        self.auto_stop_event.set()
        self.destroy()


def main() -> None:
    app = MailMacApp()
    app.mainloop()


if __name__ == "__main__":
    main()
