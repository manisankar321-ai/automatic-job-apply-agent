"""
Email confirmation notifier using Python's built-in smtplib (zero extra deps).

Configure credentials in `.env`:
    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587
    SMTP_USER=your.email@gmail.com
    SMTP_PASSWORD=your-16-char-app-password
    SMTP_FROM=your.email@gmail.com
    NOTIFY_EMAIL=your.email@gmail.com
    SMTP_USE_TLS=true

For Gmail, generate an App Password at https://myaccount.google.com/apppasswords
(requires 2-Step Verification). Never put your real password in profile.yaml.
"""
import html
import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage

from .env import get_env


def _resolve_email_config(profile) -> dict:
    cfg = profile.data.get("email_notifications", {}) if profile is not None else {}
    applicant = profile.data.get("applicant", {}) if profile is not None else {}

    enabled = bool(cfg.get("enabled", True))
    smtp_host = get_env("SMTP_HOST") or str(cfg.get("smtp_host", "smtp.gmail.com")).strip()
    port_raw = get_env("SMTP_PORT") or str(cfg.get("smtp_port", 587)).strip()
    try:
        smtp_port = int(port_raw)
    except ValueError:
        smtp_port = 587

    use_tls_env = get_env("SMTP_USE_TLS")
    if use_tls_env:
        use_tls = use_tls_env.lower() not in ("0", "false", "no")
    else:
        use_tls = bool(cfg.get("use_tls", True))

    smtp_user = get_env("SMTP_USER")
    smtp_password = get_env("SMTP_PASSWORD")
    from_email = get_env("SMTP_FROM") or smtp_user
    to_email = (
        get_env("NOTIFY_EMAIL")
        or str(cfg.get("to_email", "")).strip()
        or str(applicant.get("email", "")).strip()
        or smtp_user
    )

    notify_on_statuses = [
        str(s).strip().lower() for s in cfg.get("notify_on_statuses", ["applied"])
    ]
    send_summary = bool(cfg.get("send_run_summary", True))

    return {
        "enabled": enabled,
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "use_tls": use_tls,
        "smtp_user": smtp_user,
        "smtp_password": smtp_password,
        "from_email": from_email,
        "to_email": to_email,
        "notify_on_statuses": notify_on_statuses,
        "send_run_summary": send_summary,
    }


_PLACEHOLDER_MARKERS = (
    "your.email@gmail.com",
    "your-16-char-app-password",
    "your-email",
    "your@email.com",
    "example.com",
)


def _is_placeholder(val: str) -> bool:
    low = (val or "").strip().lower()
    return not low or any(m in low for m in _PLACEHOLDER_MARKERS)


def is_email_configured(profile) -> tuple[bool, str]:
    cfg = _resolve_email_config(profile)
    if not cfg["enabled"]:
        return False, "email_notifications.enabled is false in profile.yaml"
    missing = []
    if not cfg["smtp_host"]:
        missing.append("SMTP_HOST")
    if _is_placeholder(cfg["to_email"]):
        missing.append("NOTIFY_EMAIL (or email_notifications.to_email / applicant.email)")
    # Allow unauthenticated local SMTP servers (e.g., localhost / 127.0.0.1 test servers)
    is_local = cfg["smtp_host"].lower() in ("localhost", "127.0.0.1", "::1")
    if not is_local:
        if _is_placeholder(cfg["smtp_user"]):
            missing.append("SMTP_USER")
        if _is_placeholder(cfg["smtp_password"]):
            missing.append("SMTP_PASSWORD")
    if _is_placeholder(cfg["from_email"]):
        if is_local:
            return True, ""
        missing.append("SMTP_FROM")
    if missing:
        return False, "missing/placeholder email settings in .env: " + ", ".join(missing)
    return True, ""


def _send_email(cfg: dict, subject: str, text_body: str, html_body: str) -> tuple[bool, str]:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg["from_email"] or "job-auto-apply@localhost"
    msg["To"] = cfg["to_email"]
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")

    host = cfg["smtp_host"]
    port = cfg["smtp_port"]
    use_tls = cfg["use_tls"]
    user = cfg["smtp_user"]
    password = cfg["smtp_password"]
    is_local = host.lower() in ("localhost", "127.0.0.1", "::1")

    try:
        if port == 465:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as server:
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=20) as server:
                server.ehlo()
                if use_tls and not is_local:
                    context = ssl.create_default_context()
                    server.starttls(context=context)
                    server.ehlo()
                if user and password:
                    server.login(user, password)
                server.send_message(msg)
        return True, f"sent to {cfg['to_email']}"
    except Exception as e:
        return False, str(e)


def send_application_confirmation(
    profile,
    source: str,
    title: str,
    company: str,
    status: str = "applied",
    url: str = "",
    location: str = "",
    notes: str = "",
) -> tuple[bool, str]:
    """Sends an email confirmation for a job application."""
    cfg = _resolve_email_config(profile)
    if not cfg["enabled"]:
        return False, "email notifications disabled"
    if status.lower() not in cfg["notify_on_statuses"]:
        return False, f"status '{status}' not in notify_on_statuses"

    ok, reason = is_email_configured(profile)
    if not ok:
        print(f"  [Email] Skipped confirmation ({reason})")
        return False, reason

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    title_s = title or "Unknown Role"
    company_s = company or "Unknown Company"
    source_s = source or "portal"
    subject = f"[Job {status.title()}] {title_s} at {company_s} ({source_s})"

    text_lines = [
        f"Job Application Confirmation ({status.upper()})",
        "=" * 48,
        f"Role:      {title_s}",
        f"Company:   {company_s}",
        f"Portal:    {source_s}",
        f"Location:  {location or 'Not specified'}",
        f"URL:       {url or 'Not available'}",
        f"Status:    {status}",
        f"Applied:   {ts}",
    ]
    if notes:
        text_lines.append(f"Notes:     {notes}")
    text_body = "\n".join(text_lines)

    url_html = (
        f'<a href="{html.escape(url)}">{html.escape(url)}</a>'
        if url
        else "Not available"
    )
    notes_row = (
        f"<tr><td style='padding:6px 12px;font-weight:bold;'>Notes</td>"
        f"<td style='padding:6px 12px;'>{html.escape(notes)}</td></tr>"
        if notes
        else ""
    )
    html_body = f"""\
<html>
  <body style="font-family:Arial,sans-serif;color:#222;line-height:1.5;">
    <h2 style="color:#0b6e4f;margin-bottom:8px;">Job Application Confirmation</h2>
    <p>Your application has been marked as <strong>{html.escape(status.upper())}</strong>.</p>
    <table style="border-collapse:collapse;border:1px solid #ddd;">
      <tr><td style="padding:6px 12px;font-weight:bold;">Role</td><td style="padding:6px 12px;">{html.escape(title_s)}</td></tr>
      <tr><td style="padding:6px 12px;font-weight:bold;">Company</td><td style="padding:6px 12px;">{html.escape(company_s)}</td></tr>
      <tr><td style="padding:6px 12px;font-weight:bold;">Portal</td><td style="padding:6px 12px;">{html.escape(source_s)}</td></tr>
      <tr><td style="padding:6px 12px;font-weight:bold;">Location</td><td style="padding:6px 12px;">{html.escape(location or 'Not specified')}</td></tr>
      <tr><td style="padding:6px 12px;font-weight:bold;">Job URL</td><td style="padding:6px 12px;">{url_html}</td></tr>
      <tr><td style="padding:6px 12px;font-weight:bold;">Time</td><td style="padding:6px 12px;">{html.escape(ts)}</td></tr>
      {notes_row}
    </table>
    <p style="font-size:12px;color:#666;margin-top:16px;">Sent automatically by your Multi-Portal Job Auto-Apply tool.</p>
  </body>
</html>
"""
    sent, note = _send_email(cfg, subject, text_body, html_body)
    if sent:
        print(f"  [Email] Confirmation sent to {cfg['to_email']}: {title_s} @ {company_s}")
    else:
        print(f"  [Email] Failed to send confirmation: {note}")
    return sent, note


def send_run_summary(profile, summary: dict) -> tuple[bool, str]:
    """Sends a summary email after a multi-portal run completes."""
    cfg = _resolve_email_config(profile)
    if not cfg["enabled"] or not cfg["send_run_summary"]:
        return False, "summary email disabled"

    ok, reason = is_email_configured(profile)
    if not ok:
        print(f"  [Email] Skipped run summary ({reason})")
        return False, reason

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    total_applied = summary.get("total_applied", 0)
    per_portal = summary.get("per_portal", {})
    applied_jobs = summary.get("applied_jobs", [])

    subject = f"[Job Auto-Apply Summary] {total_applied} applied ({ts})"

    text_lines = [
        f"Job Auto-Apply Run Summary — {ts}",
        "=" * 48,
        f"Total Applied: {total_applied}",
        "",
        "By Portal:",
    ]
    for portal, count in per_portal.items():
        text_lines.append(f"  - {portal}: {count}")
    if applied_jobs:
        text_lines.append("")
        text_lines.append("Applied Jobs:")
        for job in applied_jobs:
            text_lines.append(
                f"  - {job.get('title')} @ {job.get('company')} ({job.get('source')}) {job.get('url', '')}".rstrip()
            )
    text_body = "\n".join(text_lines)

    portal_rows = "".join(
        f"<tr><td style='padding:4px 10px;'>{html.escape(str(p))}</td>"
        f"<td style='padding:4px 10px;text-align:right;'>{html.escape(str(c))}</td></tr>"
        for p, c in per_portal.items()
    )
    job_items = "".join(
        f"<li><strong>{html.escape(str(j.get('title', '')))}</strong> at "
        f"{html.escape(str(j.get('company', '')))} ({html.escape(str(j.get('source', '')))})"
        + (
            f' — <a href="{html.escape(str(j.get("url")))}">Link</a>'
            if j.get("url")
            else ""
        )
        + "</li>"
        for j in applied_jobs
    )
    html_body = f"""\
<html>
  <body style="font-family:Arial,sans-serif;color:#222;line-height:1.5;">
    <h2>Job Auto-Apply Run Summary</h2>
    <p>Total applications confirmed: <strong>{total_applied}</strong></p>
    <table style="border-collapse:collapse;border:1px solid #ddd;">
      <tr><th style="padding:4px 10px;text-align:left;background:#f4f4f4;">Portal</th><th style="padding:4px 10px;text-align:right;background:#f4f4f4;">Applied</th></tr>
      {portal_rows}
    </table>
    {"<h3>Applied Jobs</h3><ul>" + job_items + "</ul>" if job_items else ""}
    <p style="font-size:12px;color:#666;">Completed at {html.escape(ts)}</p>
  </body>
</html>
"""
    sent, note = _send_email(cfg, subject, text_body, html_body)
    if sent:
        print(f"  [Email] Run summary sent to {cfg['to_email']}")
    else:
        print(f"  [Email] Failed to send run summary: {note}")
    return sent, note


def send_test_email(profile) -> tuple[bool, str]:
    """Sends a single test confirmation email to verify SMTP settings."""
    return send_application_confirmation(
        profile=profile,
        source="test",
        title="Software Engineer (Test Confirmation)",
        company="Example Corp",
        status="applied",
        url="https://example.com/careers/test-job",
        location=str(profile.data.get("current_city", "Remote")),
        notes="This is a test email from job-auto-apply confirming SMTP setup works.",
    )

