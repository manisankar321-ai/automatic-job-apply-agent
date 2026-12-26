"""Shared helpers for portal adapters (logging, email confirmation, dedup)."""
from common import logger, notifier


def record_outcome(
    profile,
    source: str,
    title: str,
    company: str,
    status: str,
    reason: str = "",
    url: str = "",
    location: str = "",
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
    send_email: bool = True,
) -> dict:
    """Logs outcome to CSV/JSONL and sends email confirmation if status is applied."""
    email_sent = None
    email_note = ""

    if status.lower() == "applied":
        if applied_urls is not None and applied_pairs is not None:
            logger.mark_applied_in_cache(title, company, url, applied_urls, applied_pairs)
        if send_email:
            email_sent, email_note = notifier.send_application_confirmation(
                profile=profile,
                source=source,
                title=title,
                company=company,
                status=status,
                url=url,
                location=location,
                notes=reason,
            )

    return logger.log_application(
        source=source,
        title=title,
        company=company,
        status=status,
        reason=reason,
        url=url,
        location=location,
        email_sent=email_sent,
        email_note=email_note,
    )

