"""
Shared application logger and deduplication store.

- Keeps `applications_log.csv` in the original 6-column format for full
  backward compatibility: timestamp, source, title, company, status, reason
- Also appends rich JSON records (including job URL and email notification
  status) to `applications_history.jsonl` so duplicate jobs and email delivery
  can be tracked accurately across all portals and career pages.
"""
import csv
import json
import re
import threading
from datetime import datetime
from pathlib import Path

LOG_FILE = Path("applications_log.csv")
HISTORY_FILE = Path("applications_history.jsonl")
_LOCK = threading.Lock()


def _norm(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", text.lower())).strip()


def _canonical_url(url: str | None) -> str:
    if not url:
        return ""
    return url.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()


def log_application(
    source: str,
    title: str | None,
    company: str | None,
    status: str,
    reason: str = "",
    url: str = "",
    location: str = "",
    email_sent: bool | None = None,
    email_note: str = "",
    log_file: Path | str | None = None,
    history_file: Path | str | None = None,
) -> dict:
    """Appends one outcome to both CSV and JSONL logs and returns the record."""
    ts = datetime.now().isoformat(sep=" ", timespec="seconds")
    csv_path = Path(log_file) if log_file else LOG_FILE
    jsonl_path = Path(history_file) if history_file else HISTORY_FILE

    title_s = (title or "-").strip() or "-"
    company_s = (company or "-").strip() or "-"
    reason_s = reason or ""
    if email_sent is True and "mail confirmed" not in reason_s.lower():
        reason_s = f"{reason_s}; email sent".strip("; ")
    elif email_sent is False and email_note:
        reason_s = f"{reason_s}; email failed: {email_note}".strip("; ")

    with _LOCK:
        new_csv = not csv_path.exists()
        with csv_path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new_csv:
                w.writerow(["timestamp", "source", "title", "company", "status", "reason"])
            w.writerow([ts, source, title_s, company_s, status, reason_s])

        record = {
            "timestamp": ts,
            "source": source,
            "title": title_s,
            "company": company_s,
            "status": status,
            "reason": reason or "",
            "url": url or "",
            "location": location or "",
            "email_sent": email_sent,
            "email_note": email_note or "",
        }
        with jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    return record


def load_applied_keys(
    log_file: Path | str | None = None,
    history_file: Path | str | None = None,
) -> tuple[set[str], set[tuple[str, str]]]:
    """Returns (canonical_urls, normalized_(title, company)_pairs) already applied."""
    urls: set[str] = set()
    pairs: set[tuple[str, str]] = set()

    csv_path = Path(log_file) if log_file else LOG_FILE
    if csv_path.exists():
        try:
            with csv_path.open("r", newline="", encoding="utf-8", errors="replace") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if (row.get("status") or "").strip().lower() == "applied":
                        key = (_norm(row.get("title")), _norm(row.get("company")))
                        if key[0] and key[1]:
                            pairs.add(key)
        except OSError:
            pass

    jsonl_path = Path(history_file) if history_file else HISTORY_FILE
    if jsonl_path.exists():
        try:
            with jsonl_path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if (rec.get("status") or "").strip().lower() == "applied":
                        cu = _canonical_url(rec.get("url"))
                        if cu:
                            urls.add(cu)
                        key = (_norm(rec.get("title")), _norm(rec.get("company")))
                        if key[0] and key[1]:
                            pairs.add(key)
        except OSError:
            pass

    return urls, pairs


def is_already_applied(
    title: str | None,
    company: str | None,
    url: str | None = None,
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
) -> bool:
    if applied_urls is None or applied_pairs is None:
        loaded_urls, loaded_pairs = load_applied_keys()
        applied_urls = applied_urls if applied_urls is not None else loaded_urls
        applied_pairs = applied_pairs if applied_pairs is not None else loaded_pairs

    cu = _canonical_url(url)
    if cu and cu in applied_urls:
        return True

    key = (_norm(title), _norm(company))
    if key[0] and key[1] and key in applied_pairs:
        return True

    return False


def mark_applied_in_cache(
    title: str | None,
    company: str | None,
    url: str | None,
    applied_urls: set[str],
    applied_pairs: set[tuple[str, str]],
) -> None:
    with _LOCK:
        cu = _canonical_url(url)
        if cu:
            applied_urls.add(cu)
        key = (_norm(title), _norm(company))
        if key[0] and key[1]:
            applied_pairs.add(key)

