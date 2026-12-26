# Multi-Portal & Career Page Job Auto-Apply

A personal automation tool that searches multiple job portals **and direct company career pages** for roles matching your profile, applies to them, answers screening questions using your profile + a free AI provider (Gemini with Groq fallback), deduplicates already-applied jobs, and **sends an email confirmation whenever a job application is confirmed**.

## Supported Portals & Career Pages

| Target | Module | Session File |
| --- | --- | --- |
| Naukri | `naukri_apply.py` | `session_naukri.json` |
| LinkedIn | `linkedin_apply.py` | `session_linkedin.json` |
| Indeed (`in.indeed.com`) | `portals/indeed_apply.py` | `session_indeed.json` |
| Internshala | `portals/internshala_apply.py` | `session_internshala.json` |
| Foundit (Monster India) | `portals/foundit_apply.py` | `session_foundit.json` |
| Glassdoor (`glassdoor.co.in`) | `portals/glassdoor_apply.py` | `session_glassdoor.json` |
| Wellfound | `portals/wellfound_apply.py` | `session_wellfound.json` |
| Company Career Pages / External ATS (Greenhouse, Lever, Ashby, Workday detection, generic HTML forms) | `career_page_apply.py` | None needed |

## Read this before you use it

- **Terms of service risk:** Job portals prohibit automated applying and may suspend accounts for bot-like behavior. This tool paces actions, uses real manual login sessions, and stops immediately on any CAPTCHA, rate-limit warning, or login wall. Never attempt to bypass anti-bot gates.
- **No passwords stored for portals:** Log in by hand using `login_capture.py`; only session cookies/local storage are saved locally (`session_*.json`, gitignored).
- **Email password safety:** Use a Gmail **App Password** in `.env` (not your main password). `.env` is gitignored.

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 1. Configure `.env` (AI keys + Email confirmations)

```bash
cp .env.example .env
```

Fill in:

```env
GEMINI_API_KEY=your-gemini-api-key
GROQ_API_KEY=your-groq-api-key

SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USER=your.email@gmail.com
SMTP_PASSWORD=your-16-char-app-password
SMTP_FROM=your.email@gmail.com
NOTIFY_EMAIL=your.email@gmail.com
SMTP_USE_TLS=true
```

Test your email setup right away:

```bash
python apply_all.py --test-email
```

### 2. Configure `profile.yaml`

Fill in the new sections added to `profile.yaml`:

- **`applicant`**: `full_name`, `email`, `phone`, `linkedin_url`, `github_url`, `portfolio_url` (used to fill career page forms).
- **`email_notifications`**: enable/disable confirmation emails, choose `notify_on_statuses`, toggle `send_run_summary`.
- **`portals`**: choose which portals run under `enabled`, `per_portal_limit`, `skip_already_applied`, `apply_external_career_pages`, and optional `require_confirm_before_submit`.
- **`career_pages`**: add direct company career pages or ATS boards under `urls`:

```yaml
career_pages:
  max_jobs_per_page: 5
  urls:
    - name: "Example Tech"
      url: "https://boards.greenhouse.io/exampletech"
    - name: "Sample Labs"
      url: "https://jobs.lever.co/samplelabs"
```

Place your resume PDF in the project folder matching `resume_file_name`.

### 3. Capture login sessions (once per portal)

```bash
python login_capture.py naukri
python login_capture.py linkedin
python login_capture.py indeed
python login_capture.py internshala
python login_capture.py foundit
python login_capture.py glassdoor
python login_capture.py wellfound
```

(Portals without a saved session file are skipped cleanly with instructions instead of crashing the run. Public `career_pages` need no session.)

### 4. Run

```bash
# Dry-run check (config, sessions, email readiness, career pages)
python apply_all.py --dry-run

# Run all enabled portals + career pages
python apply_all.py

# Run specific portals only
python apply_all.py --portals naukri,indeed,career_pages

# Run direct career pages only
python career_page_apply.py

# Override limits
python apply_all.py --limit 10 --per-portal 3
```

## Logs & Email Tracking

- `applications_log.csv` — original 6-column log (`timestamp,source,title,company,status,reason`), kept backward-compatible.
- `applications_history.jsonl` — structured log with job URLs and email confirmation status (`email_sent`, `email_note`).
- Every verified `applied` outcome triggers an HTML + plain-text confirmation email, plus an optional run summary email when `apply_all.py` finishes.

## Testing

Run the automated test suite (uses a local mock SMTP server and local HTML career-page mock server with Playwright — sends no real emails and submits no live applications):

```bash
python -m unittest tests/test_multi_portal.py -v
```

## License

MIT
