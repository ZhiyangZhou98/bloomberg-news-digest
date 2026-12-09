"""Read Bloomberg emails over IMAP, label them as processed, and send the digest over SMTP."""
from __future__ import annotations

import email
import imaplib
import logging
import re
import smtplib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage, Message
from email.policy import default as default_policy
from email.utils import parseaddr, parsedate_to_datetime

from .config import Config

log = logging.getLogger(__name__)

IMAP_HOST = "imap.gmail.com"
SMTP_HOST = "smtp.gmail.com"

# Subscription admin emails (no news): labelled as processed without analysis.
SKIP_SUBJECT_RE = re.compile(
    r"^\s*(you'?ve subscribed|you’ve subscribed|welcome|confirm|please confirm|thanks for (subscribing|signing up)|"
    r"your subscription|you('| a)re (now )?subscribed)",
    re.I,
)

# Authentication-Results must show a passing DKIM signature from a Bloomberg domain.
_DKIM_RE = re.compile(r"dkim=pass[^;]*header\.(?:i|d)=@?(?:[\w-]+\.)*bloomberg\.(?:com|net)\b", re.I)


@dataclass
class RawEmail:
    uid: str
    message: Message

    @property
    def subject(self) -> str:
        return str(self.message.get("Subject", "(no subject)"))

    @property
    def date(self) -> str:
        return str(self.message.get("Date", ""))

    @property
    def message_id(self) -> str:
        return str(self.message.get("Message-ID", "")).strip()


def dkim_ok(msg: Message) -> bool:
    results = " ".join(str(h) for h in (msg.get_all("Authentication-Results") or []))
    return bool(_DKIM_RE.search(results))


class GmailClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.imap: imaplib.IMAP4_SSL | None = None

    def __enter__(self) -> "GmailClient":
        self.imap = imaplib.IMAP4_SSL(IMAP_HOST)
        self.imap.login(self.cfg.gmail_address, self.cfg.gmail_app_password)
        mailbox = self._all_mail_mailbox()
        typ, _ = self.imap.select(mailbox, readonly=False)
        if typ != "OK":
            raise RuntimeError(f"Could not open mailbox {mailbox}")
        log.info("Opened mailbox %s", mailbox)
        return self

    def __exit__(self, *exc) -> None:
        if self.imap is not None:
            try:
                self.imap.logout()
            except Exception:  # noqa: BLE001 - best-effort close
                pass

    def _all_mail_mailbox(self) -> str:
        """Find Gmail's 'All Mail' folder (name varies by language), so archived emails are seen too."""
        typ, boxes = self.imap.list()
        if typ == "OK":
            for raw in boxes or []:
                line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
                if "\\All" in line:
                    m = re.search(r'"([^"]+)"\s*$', line) or re.search(r"(\S+)\s*$", line)
                    if m:
                        return f'"{m.group(1)}"'
        return "INBOX"

    def fetch_new(
        self, lookback_days: int, include_processed: bool = False, limit: int = 12
    ) -> tuple[list[RawEmail], list[str]]:
        """Bloomberg emails from the last N days without the processed label (oldest first).

        Returns (emails to analyse, UIDs of subscription-admin emails to just label).
        """
        query = f"from:{self.cfg.bloomberg_sender} newer_than:{lookback_days}d"
        if not include_processed:
            query += f" -label:{self.cfg.processed_label}"
        typ, data = self.imap.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed: {data}")
        uids = data[0].split() if data and data[0] else []
        log.info("Search %r -> %d email(s)", query, len(uids))

        emails: list[RawEmail] = []
        admin_uids: list[str] = []
        for uid in uids:
            if len(emails) >= limit:
                log.info("Reached %d emails; the rest wait for the next run", limit)
                break
            uid_s = uid.decode()
            # BODY.PEEK keeps the email unread in Gmail.
            typ, parts = self.imap.uid("FETCH", uid_s, "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                log.warning("Could not fetch UID %s", uid_s)
                continue
            msg = email.message_from_bytes(parts[0][1], policy=default_policy)
            if self.cfg.require_dkim and not dkim_ok(msg):
                log.warning("Skipping UID %s (%s): no passing Bloomberg DKIM signature", uid_s, msg.get("Subject"))
                continue
            if SKIP_SUBJECT_RE.search(str(msg.get("Subject", ""))):
                log.info("Skipping subscription email UID %s: %r", uid_s, str(msg.get("Subject")))
                admin_uids.append(uid_s)
                continue
            emails.append(RawEmail(uid=uid_s, message=msg))
        return emails, admin_uids

    def recent_digest_texts(self, hours: int = 24, limit: int = 40) -> list[tuple[datetime, str]]:
        """Plain-text bodies of production digests sent in the last N hours (oldest first).
        Used to tell Claude which stories were already reported."""
        # Broad Gmail search; the exact subject/sender/time checks happen below.
        query = f"from:{self.cfg.gmail_address} subject:BBG subject:Digest newer_than:{max(1, (hours + 23) // 24)}d"
        typ, data = self.imap.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        if typ != "OK":
            log.warning("Previous-digest search failed: %s", data)
            return []
        uids = (data[0].split() if data and data[0] else [])[-limit:]
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        out: list[tuple[datetime, str]] = []
        for uid in uids:
            typ, parts = self.imap.uid("FETCH", uid.decode(), "(BODY.PEEK[])")
            if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                continue
            msg = email.message_from_bytes(parts[0][1], policy=default_policy)
            subject = str(msg.get("Subject", ""))
            sender = parseaddr(str(msg.get("From", "")))[1].lower()
            if "[TEST]" in subject or "[BBG Digest]" not in subject or sender != self.cfg.gmail_address.lower():
                continue
            try:
                sent = parsedate_to_datetime(str(msg.get("Date")))
            except (TypeError, ValueError):
                continue
            if sent < cutoff:
                continue
            body = msg.get_body(preferencelist=("plain",))
            if body is not None:
                out.append((sent, body.get_content()))
        log.info("Found %d earlier digest(s) from the last %dh", len(out), hours)
        return sorted(out, key=lambda x: x[0])

    def mark_processed(self, uids: list[str]) -> None:
        if not uids:
            return
        label = self.cfg.processed_label
        self.imap.create(label)  # creates the Gmail label; harmless "already exists" error otherwise
        typ, data = self.imap.uid("STORE", ",".join(uids), "+X-GM-LABELS", f"({label})")
        if typ != "OK":
            raise RuntimeError(f"Could not apply label {label}: {data}")
        log.info("Labelled %d email(s) as %s", len(uids), label)
        self.mark_read(uids)

    def mark_read(self, uids: list[str]) -> None:
        """Mark emails as read in Gmail. Best effort: the label is what prevents reprocessing."""
        if not uids:
            return
        typ, data = self.imap.uid("STORE", ",".join(uids), "+FLAGS", "(\\Seen)")
        if typ == "OK":
            log.info("Marked %d email(s) as read", len(uids))
        else:
            log.warning("Could not mark emails as read: %s", data)

    def _search(self, query: str) -> list[str]:
        typ, data = self.imap.uid("SEARCH", "X-GM-RAW", f'"{query}"')
        if typ != "OK":
            raise RuntimeError(f"IMAP search failed: {data}")
        return [u.decode() for u in (data[0].split() if data and data[0] else [])]

    def mark_processed_read(self, days: int = 30) -> tuple[int, int]:
        """One-off clean-up: mark already-labelled Bloomberg emails as read.
        Returns (unread before, unread after) so the change can be verified."""
        query = f"from:{self.cfg.bloomberg_sender} label:{self.cfg.processed_label} is:unread newer_than:{days}d"
        before = self._search(query)
        for i in range(0, len(before), 200):
            self.mark_read(before[i:i + 200])
        after = self._search(query)
        log.info("Processed-but-unread Bloomberg emails (last %dd): %d before, %d after", days, len(before), len(after))
        return len(before), len(after)


def send_email(cfg: Config, msg: EmailMessage) -> None:
    msg["From"] = cfg.gmail_address
    msg["To"] = cfg.report_to
    with smtplib.SMTP_SSL(SMTP_HOST, 465) as smtp:
        smtp.login(cfg.gmail_address, cfg.gmail_app_password)
        smtp.send_message(msg)
    log.info("Sent digest to %s", cfg.report_to)
