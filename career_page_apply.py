"""
Company career page & external ATS applier.

Supports:
- Greenhouse (boards.greenhouse.io / job-boards.greenhouse.io)
- Lever (jobs.lever.co)
- Ashby (jobs.ashbyhq.com)
- Workday (*.myworkdayjobs.com) — detects login/account-creation gates cleanly
- Generic HTML career pages & application forms

Can be used in two ways:
1. Standalone: `python career_page_apply.py` (reads `career_pages.urls` in profile.yaml)
2. Handed off from job portals when a listing has an external "Apply on company site" link.
"""
import re
import time
from urllib.parse import urljoin, urlparse

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from common import learned_answers, llm, logger, resume_tailor, skill_gap
from common.browser import (
    SkipJob,
    StopRun,
    TRIGGER_PHRASES,
    is_sensitive_field,
    launch_browser,
    page_has_stop_signal,
    safe_evaluate,
    save_debug_screenshot,
    title_matches_role,
)
from common.human_input import ask_user
from common.profile import Profile
from portals.base_portal import record_outcome

APPLY_BUTTON_PATTERNS = [
    "apply for this job",
    "apply for this position",
    "apply now",
    "apply online",
    "submit application",
    "quick apply",
    "easy apply",
    "apply",
]

CONFIRMATION_PHRASES = [
    "thank you for applying",
    "thanks for applying",
    "application received",
    "application submitted",
    "successfully applied",
    "your application has been submitted",
    "your application has been received",
    "we have received your application",
    "we've received your application",
    "application complete",
    "applied successfully",
]

LOGIN_GATE_PHRASES = [
    "sign in to apply",
    "create an account to apply",
    "log in to continue",
    "create account",
    "forgot your password",
]


def detect_ats(url: str) -> str:
    """Identifies the ATS platform from a career page or job posting URL."""
    host = urlparse(url or "").netloc.lower()
    if "greenhouse.io" in host:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    if "myworkdayjobs.com" in host or "workday.com" in host:
        return "workday"
    if "smartrecruiters.com" in host:
        return "smartrecruiters"
    if "icims.com" in host:
        return "icims"
    if "bamboohr.com" in host:
        return "bamboohr"
    if "workable.com" in host:
        return "workable"
    return "generic"


def _normalize_career_entries(profile: Profile) -> list[dict]:
    cp = profile.data.get("career_pages", {}) or {}
    raw_urls = cp.get("urls", []) or []
    entries = []
    for item in raw_urls:
        if isinstance(item, str) and item.strip():
            url = item.strip()
            name = urlparse(url).netloc or url
            entries.append({"name": name, "url": url})
        elif isinstance(item, dict) and item.get("url"):
            url = str(item["url"]).strip()
            name = str(item.get("name") or urlparse(url).netloc or url).strip()
            entries.append({"name": name, "url": url})
    return entries


def _split_name(full_name: str) -> tuple[str, str]:
    parts = (full_name or "").strip().split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    return parts[0], " ".join(parts[1:])


def _inspect_form_fields(page) -> list[dict]:
    """Reads visible form fields (input, textarea, select) along with labels."""
    return safe_evaluate(page, """
        () => {
            const getLabel = (el) => {
                if (el.id) {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                }
                const parentLabel = el.closest('label');
                if (parentLabel && parentLabel.innerText.trim()) {
                    return parentLabel.innerText.trim();
                }
                const aria = el.getAttribute('aria-label');
                if (aria && aria.trim()) return aria.trim();
                const ph = el.getAttribute('placeholder');
                if (ph && ph.trim()) return ph.trim();
                const container = el.closest('.field, .form-group, .application-question, [data-field], div');
                if (container) {
                    const lbl = container.querySelector('label, .label, legend');
                    if (lbl && lbl.innerText.trim()) return lbl.innerText.trim();
                }
                return el.name || el.id || '';
            };

            const els = Array.from(document.querySelectorAll('input, textarea, select'));
            return els.map((el, domIndex) => {
                const style = window.getComputedStyle(el);
                const hidden = el.type === 'hidden' || style.display === 'none' || style.visibility === 'hidden';
                const options = el.tagName === 'SELECT'
                    ? Array.from(el.options).map(o => ({value: o.value, text: (o.innerText || '').trim()}))
                    : [];
                return {
                    domIndex,
                    tag: el.tagName,
                    type: (el.type || '').toLowerCase(),
                    id: el.id || '',
                    name: el.name || '',
                    required: !!(el.required || el.getAttribute('aria-required') === 'true'),
                    hidden,
                    value: el.value || '',
                    checked: !!el.checked,
                    label: getLabel(el).slice(0, 200),
                    options,
                };
            }).filter(f => !f.hidden && !['submit', 'button', 'reset', 'image'].includes(f.type));
        }
    """, default=[]) or []


def _set_input_value(page, dom_index: int, value: str) -> bool:
    return bool(safe_evaluate(page, """
        ([domIndex, value]) => {
            const el = document.querySelectorAll('input, textarea, select')[domIndex];
            if (!el) return false;
            el.focus();
            const proto = el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
            if (setter) setter.call(el, value);
            else el.value = value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.blur();
            return true;
        }
    """, arg=[dom_index, value], default=False))


def _select_dropdown_option(page, dom_index: int, desired_text: str) -> bool:
    return bool(safe_evaluate(page, """
        ([domIndex, desired]) => {
            const el = document.querySelectorAll('input, textarea, select')[domIndex];
            if (!el || el.tagName !== 'SELECT') return false;
            const target = desired.trim().toLowerCase();
            const opt = Array.from(el.options).find(o =>
                o.value.trim().toLowerCase() === target ||
                (o.innerText || '').trim().toLowerCase() === target ||
                (o.innerText || '').trim().toLowerCase().includes(target)
            );
            if (!opt) return false;
            el.value = opt.value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        }
    """, arg=[dom_index, desired_text], default=False))


def _match_profile_field(label: str, name: str, field_type: str, profile: Profile) -> str | None:
    """Maps a form field label/name to a known, non-empty profile value."""
    hay = f"{label} {name}".lower()
    applicant = profile.applicant_info()
    first_name, last_name = _split_name(applicant.get("full_name", ""))
    answers = profile.answer_library()

    exact_map = [
        (["first name", "fname", "first_name", "given name"], first_name),
        (["last name", "lname", "last_name", "surname", "family name"], last_name),
        (["full name", "your name", "candidate name", "applicant name"], applicant.get("full_name", "")),
        (["email", "e-mail"], applicant.get("email", "")),
        (["phone", "mobile", "telephone", "contact number", "whatsapp"], applicant.get("phone", "")),
        (["linkedin"], applicant.get("linkedin_url", "")),
        (["github"], applicant.get("github_url", "")),
        (["portfolio", "website", "personal site", "blog"], applicant.get("portfolio_url", "")),
    ]
    for hints, val in exact_map:
        if any(h in hay for h in hints):
            return val or None

    if field_type == "email":
        return applicant.get("email") or None
    if field_type == "tel":
        return applicant.get("phone") or None

    # Generic "name" only if clearly not company/reference/school/etc.
    if re.search(r"\bname\b", hay) and not any(
        bad in hay for bad in ("company", "employer", "college", "school", "university", "father", "mother", "reference")
    ):
        return applicant.get("full_name") or None

    for key, phrases in TRIGGER_PHRASES.items():
        if key in answers and any(p in hay for p in phrases):
            return str(answers[key]) or None

    return None


def _upload_resume_if_present(page, profile: Profile, override_path=None) -> bool:
    resume = override_path if override_path is not None else profile.resume_path()
    file_inputs = page.query_selector_all('input[type="file"]')
    if not file_inputs:
        return False
    if not resume or not resume.exists():
        print(f"  (Resume file '{profile.data.get('resume_file_name')}' not found on disk — skipping file upload)")
        return False
    for inp in file_inputs:
        try:
            inp.set_input_files(str(resume.resolve()))
            print(f"  (Uploaded resume: {resume.name})")
            time.sleep(0.5)
            return True
        except Exception as e:
            print(f"  (Could not upload resume to file input: {e})")
    return False


def _click_apply_trigger_if_needed(page) -> bool:
    """If the page shows an Apply button instead of an open form, click it."""
    has_form = safe_evaluate(page, """
        () => {
            const inputs = Array.from(document.querySelectorAll('input, textarea'))
                .filter(el => el.type !== 'hidden' && el.type !== 'search' && el.offsetParent !== null);
            return inputs.length >= 2;
        }
    """, default=False)
    if has_form:
        return False

    clicked = safe_evaluate(page, """
        (patterns) => {
            const els = Array.from(document.querySelectorAll('a, button'));
            for (const pat of patterns) {
                const match = els.find(el => {
                    const text = (el.innerText || el.value || '').trim().toLowerCase();
                    if (!text || text.length > 40) return false;
                    return text === pat || text.includes(pat);
                });
                if (match) {
                    match.click();
                    return true;
                }
            }
            return false;
        }
    """, arg=APPLY_BUTTON_PATTERNS, default=False)
    if clicked:
        time.sleep(2)
    return bool(clicked)


def _click_submit_button(page) -> bool:
    return bool(safe_evaluate(page, """
        () => {
            const candidates = Array.from(document.querySelectorAll('button[type="submit"], input[type="submit"], button'));
            const patterns = ['submit application', 'apply now', 'submit', 'send application', 'complete application', 'apply'];
            for (const pat of patterns) {
                const btn = candidates.find(el => {
                    if (el.disabled) return false;
                    const txt = (el.innerText || el.value || '').trim().toLowerCase();
                    if (!txt || txt.length > 40) return false;
                    return txt === pat || txt.includes(pat);
                });
                if (btn) {
                    btn.click();
                    return true;
                }
            }
            return false;
        }
    """, default=False))


def _verify_career_submitted(page) -> bool:
    try:
        page.wait_for_timeout(2000)
        text = page.inner_text("body").lower()
    except Exception:
        return False
    return any(p in text for p in CONFIRMATION_PHRASES)


def fill_career_form(
    page,
    profile: Profile,
    job_context: str,
    timeout_s: int = 120,
    resume_override=None,
) -> int:
    """Fills visible application form fields. Returns number of fields filled."""
    _upload_resume_if_present(page, profile, override_path=resume_override)
    fields = _inspect_form_fields(page)
    filled_count = 0

    for field in fields:
        if field["type"] in ("file", "checkbox", "radio"):
            continue
        if field["value"]:
            continue

        label = field["label"] or field["name"] or field["id"]
        if not label:
            continue

        val = _match_profile_field(label, field["name"], field["type"], profile)
        if val is None:
            stored = learned_answers.get_answer(label)
            if stored:
                val = stored

        if val is None and field["required"]:
            if is_sensitive_field(label):
                val = ask_user(
                    f"Career page form needs personal info ({job_context}):\n{label}",
                    timeout_seconds=timeout_s,
                )
                if not val:
                    raise SkipJob(f"missing required sensitive field: {label[:80]}")
                learned_answers.save_answer(label, val)
            else:
                try:
                    draft = llm.draft_answer(label, profile.data, job_context)
                except Exception:
                    draft = "[NEEDS_HUMAN_INPUT: LLM unavailable]"
                if draft.startswith("[NEEDS_HUMAN_INPUT"):
                    val = ask_user(
                        f"Career page form needs answer ({job_context}):\n{label}",
                        timeout_seconds=timeout_s,
                    )
                    if not val:
                        raise SkipJob(f"missing required field: {label[:80]}")
                    learned_answers.save_answer(label, val)
                else:
                    val = draft

        if val:
            if field["tag"] == "SELECT":
                if _select_dropdown_option(page, field["domIndex"], str(val)):
                    filled_count += 1
            else:
                if _set_input_value(page, field["domIndex"], str(val)):
                    filled_count += 1

    return filled_count


def apply_to_career_url(
    page,
    url: str,
    profile: Profile,
    title: str = "",
    company: str = "",
    source: str = "career_pages",
    location: str = "",
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
    send_email: bool = True,
) -> tuple[str, str]:
    """
    Visits a direct career-page / ATS job URL and attempts to apply safely.
    Returns (status, reason) where status in {'applied', 'skipped', 'uncertain', 'stopped'}.
    """
    ats = detect_ats(url)
    timeout_s = int(profile.data.get("human_input_timeout_seconds", 120))
    require_confirm = bool(
        (profile.data.get("portals", {}) or {}).get("require_confirm_before_submit", False)
    )
    job_title = title or "Unknown Role"
    job_company = company or urlparse(url).netloc or "Company"
    job_context = f"{job_title} at {job_company} ({ats})"

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        time.sleep(2)
    except PWTimeout:
        return "skipped", f"timeout loading career page ({ats})"
    except Exception as e:
        return "skipped", f"failed to load career page: {e}"

    stop = page_has_stop_signal(page)
    if stop:
        return "stopped", f"stop signal on {ats}: {stop}"

    body_lower = ""
    raw_jd = ""
    try:
        raw_jd = page.inner_text("body")
        body_lower = raw_jd.lower()
    except Exception:
        pass

    if ats == "workday" and any(p in body_lower for p in LOGIN_GATE_PHRASES):
        return "skipped", "Workday account login required (manual apply needed)"

    # Score JD match & generate a tailored PDF (strictly from real profile facts)
    # BEFORE clicking Apply so the tailored PDF is uploaded to the form.
    tailored_pdf = None
    tailor_note = ""
    if raw_jd.strip():
        skill_gap.analyze_and_record(
            profile=profile,
            source=source,
            title=job_title,
            company=job_company,
            jd_text=raw_jd,
        )
        tailored_pdf, match_report = resume_tailor.generate_tailored_resume_pdf(
            browser_context=page.context,
            profile=profile,
            job_title=job_title,
            company=job_company,
            jd_text=raw_jd,
        )
        if tailored_pdf:
            tailor_note = f"; tailored resume: {tailored_pdf.name} (match {int(match_report['score'] * 100)}%)"

    _click_apply_trigger_if_needed(page)

    stop = page_has_stop_signal(page)
    if stop:
        return "stopped", f"stop signal after clicking Apply on {ats}: {stop}"

    try:
        body_lower = page.inner_text("body").lower()
    except Exception:
        body_lower = ""

    if any(p in body_lower for p in LOGIN_GATE_PHRASES):
        fields = _inspect_form_fields(page)
        if not any(f["type"] == "email" or "name" in f["label"].lower() for f in fields):
            return "skipped", f"login/account required on {ats}"

    try:
        filled = fill_career_form(
            page, profile, job_context, timeout_s=timeout_s, resume_override=tailored_pdf
        )
    except SkipJob as e:
        return "skipped", str(e)

    if filled == 0:
        return "skipped", f"no fillable application form detected ({ats})"

    if require_confirm:
        ans = ask_user(
            f"Ready to submit application for {job_context} ({url}).\n"
            f"Filled {filled} fields. Type 'yes' to submit, anything else to skip:",
            timeout_seconds=timeout_s,
        )
        if not ans or ans.strip().lower() not in ("y", "yes"):
            return "skipped", "user declined before submit"

    clicked = _click_submit_button(page)
    if not clicked:
        return "skipped", f"submit button not found ({ats})"

    time.sleep(2)
    stop = page_has_stop_signal(page)
    if stop:
        return "stopped", f"stop signal after submit on {ats}: {stop}"

    if _verify_career_submitted(page):
        reason_msg = f"via {ats}{tailor_note}"
        record_outcome(
            profile=profile,
            source=source,
            title=job_title,
            company=job_company,
            status="applied",
            reason=reason_msg,
            url=url,
            location=location,
            applied_urls=applied_urls,
            applied_pairs=applied_pairs,
            send_email=send_email,
        )
        return "applied", reason_msg

    shot = save_debug_screenshot(page, job_title, prefix=ats)
    record_outcome(
        profile=profile,
        source=source,
        title=job_title,
        company=job_company,
        status="uncertain",
        reason=f"couldn't confirm career page submission ({ats}) — screenshot: {shot}",
        url=url,
        location=location,
        send_email=False,
    )
    return "uncertain", f"couldn't confirm submission ({ats})"


def scan_career_page_jobs(page, board_url: str, profile: Profile) -> list[dict]:
    """Scans a career/ATS listing page and returns job links matching target roles."""
    links = safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('a[href]'))
          .map(a => ({
            text: (a.innerText || '').trim().replace(/\\s+/g, ' '),
            href: a.getAttribute('href') || ''
          }))
          .filter(x => x.text && x.href && x.text.length >= 4 && x.text.length <= 120)
    """, default=[]) or []

    seen = set()
    matched = []
    for item in links:
        full_url = urljoin(board_url, item["href"])
        if full_url in seen or full_url.startswith(("mailto:", "tel:", "javascript:")):
            continue
        ok, _ = title_matches_role(item["text"], profile)
        if not ok:
            continue
        if str(profile.data.get("country_only") or "").strip().lower() == "india":
            from common.browser import is_india_only_match
            ok_loc, _ = is_india_only_match(title=item["text"], location="")
            if not ok_loc:
                continue
        seen.add(full_url)
        matched.append({"title": item["text"], "url": full_url})
    return matched


def run(
    profile: Profile | None = None,
    limit: int | None = None,
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    """Runs across all direct company career pages configured in profile.yaml."""
    profile = profile or Profile.load()
    entries = _normalize_career_entries(profile)
    if not entries:
        print("\n[career_pages] No URLs configured under career_pages.urls in profile.yaml — skipping.")
        return []

    if applied_urls is None or applied_pairs is None:
        applied_urls, applied_pairs = logger.load_applied_keys()

    cp_cfg = profile.data.get("career_pages", {}) or {}
    max_per_page = int(cp_cfg.get("max_jobs_per_page", 5))
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)
    skip_dups = bool((profile.data.get("portals", {}) or {}).get("skip_already_applied", True))

    applied_jobs: list[dict] = []

    with sync_playwright() as p:
        browser = launch_browser(p, profile)
        context = browser.new_context()
        page = context.new_page()

        for entry in entries:
            if len(applied_jobs) >= max_total:
                break
            company = entry["name"]
            board_url = entry["url"]
            print(f"\n--- [career_pages] Scanning {company}: {board_url} ---")

            try:
                page.goto(board_url, wait_until="domcontentloaded", timeout=25000)
                time.sleep(2)
            except Exception as e:
                print(f"  Skipped board ({e})")
                record_outcome(profile, "career_pages", "-", company, "skipped", str(e), url=board_url, send_email=False)
                continue

            stop = page_has_stop_signal(page)
            if stop:
                print(f"  STOPPING board {company}: {stop}")
                record_outcome(profile, "career_pages", "-", company, "stopped", stop, url=board_url, send_email=False)
                continue

            jobs = scan_career_page_jobs(page, board_url, profile)
            print(f"  Found {len(jobs)} role-matching links on {company}.")

            for job in jobs[:max_per_page]:
                if len(applied_jobs) >= max_total:
                    break
                title = job["title"]
                job_url = job["url"]
                if skip_dups and logger.is_already_applied(title, company, job_url, applied_urls, applied_pairs):
                    print(f"  Skipped (already applied): {title} @ {company}")
                    continue

                status, reason = apply_to_career_url(
                    page=page,
                    url=job_url,
                    profile=profile,
                    title=title,
                    company=company,
                    source="career_pages",
                    applied_urls=applied_urls,
                    applied_pairs=applied_pairs,
                )
                print(f"  [{status.upper()}] {title} @ {company} — {reason}")
                if status == "applied":
                    applied_jobs.append({
                        "source": "career_pages",
                        "title": title,
                        "company": company,
                        "url": job_url,
                    })
                elif status == "stopped":
                    break
                time.sleep(profile.pace_seconds_between_actions)

        browser.close()

    return applied_jobs


if __name__ == "__main__":
    results = run()
    print(f"\nDone (career_pages). {len(results)} applications submitted.")

