"""
Internshala auto-apply (jobs & internships — ideal for freshers/students).
Requires session_internshala.json from: python login_capture.py internshala
"""
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from common import learned_answers, llm, logger
from common.browser import (
    SkipJob,
    is_browser_closed_error,
    is_sensitive_field,
    open_portal_context,
    page_has_stop_signal,
    passes_filters,
    portal_has_saved_session,
    safe_evaluate,
)
from common.human_input import ask_user
from common.profile import Profile
from portals.base_portal import record_outcome

SESSION_FILE = "session_internshala.json"
SOURCE = "internshala"

# Internshala uses specific category slugs; unknown slugs silently fall back
# to unfiltered listings (Sales, Marketing, Finance, etc.).
_CATEGORY_MAP = [
    ("front", "front-end-development"),
    ("react", "react-js-development"),
    ("full stack", "full-stack-development"),
    ("fullstack", "full-stack-development"),
    ("python", "python-django"),
    ("javascript", "javascript-development"),
    ("node", "node-js-development"),
    ("web", "web-development"),
    ("ui", "ui-ux-design"),
    ("software", "software-development"),
    ("application", "software-development"),
]


def _internshala_category_slugs(target_roles: list[str]) -> list[str]:
    slugs: list[str] = []
    for role in target_roles:
        low = role.lower()
        for hint, slug in _CATEGORY_MAP:
            if hint in low and slug not in slugs:
                slugs.append(slug)
    return slugs or ["web-development", "software-development", "python-django"]


def _enumerate_cards(page) -> list[dict]:
    return safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('.individual_internship, [internshipid]')).map(c => {
            const titleEl = c.querySelector('.job-internship-name a, .profile a, h3 a');
            const compEl = c.querySelector('.company-name, .company_name');
            const locEl = c.querySelector('.locations a, .location_link');
            return {
                title: titleEl ? titleEl.innerText.trim() : '',
                href: titleEl ? titleEl.href : '',
                company: compEl ? compEl.innerText.trim() : '',
                location: locEl ? locEl.innerText.trim() : '',
            };
        }).filter(x => x.title && x.href)
    """, default=[]) or []


def _fill_application_form(page, profile: Profile, job_context: str, timeout_s: int):
    fields = safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('#application-form textarea, #application-form input[type="text"], .assessment_question textarea')).map((el, idx) => {
            let label = '';
            const grp = el.closest('.form-group, .assessment_question');
            if (grp) {
                const lbl = grp.querySelector('label, .assessment_question_text');
                if (lbl) label = lbl.innerText.trim();
            }
            if (!label) label = el.placeholder || el.name || el.id || '';
            return {idx, label, value: el.value || '', name: el.name || ''};
        })
    """, default=[]) or []

    for f in fields:
        if f["value"]:
            continue
        q = f["label"] or f["name"] or "Why should you be hired for this role?"
        low = q.lower()
        ans = None
        if "cover_letter" in low or "why should you be hired" in low or "why do you want" in low:
            ans = str(profile.data.get("work_history_narrative", "")).strip()
        if not ans:
            ans = learned_answers.get_answer(q)
        if not ans:
            if is_sensitive_field(q):
                ans = ask_user(f"Internshala question ({job_context}):\n{q}", timeout_seconds=timeout_s)
            else:
                try:
                    draft = llm.draft_answer(q, profile.data, job_context)
                except Exception:
                    draft = "[NEEDS_HUMAN_INPUT: LLM unavailable]"
                ans = (
                    ask_user(f"Internshala question ({job_context}):\n{q}", timeout_seconds=timeout_s)
                    if draft.startswith("[NEEDS_HUMAN_INPUT")
                    else draft
                )
            if not ans:
                raise SkipJob(f"missing Internshala answer: {q[:80]}")
            learned_answers.save_answer(q, ans)

        safe_evaluate(page, """
            ([idx, text]) => {
                const els = document.querySelectorAll('#application-form textarea, #application-form input[type="text"], .assessment_question textarea');
                const el = els[idx];
                if (!el) return;
                el.value = text;
                el.dispatchEvent(new Event('input', {bubbles: true}));
                el.dispatchEvent(new Event('change', {bubbles: true}));
            }
        """, arg=[f["idx"], ans])


def run(
    profile: Profile | None = None,
    limit: int | None = None,
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    profile = profile or Profile.load()
    if not portal_has_saved_session(profile, SOURCE, SESSION_FILE):
        print(f"\n[{SOURCE}] No saved session found — run: python login_capture.py {SOURCE}")
        return []

    if applied_urls is None or applied_pairs is None:
        applied_urls, applied_pairs = logger.load_applied_keys()

    portals_cfg = profile.data.get("portals", {}) or {}
    skip_dups = bool(portals_cfg.get("skip_already_applied", True))
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)
    timeout_s = int(profile.data.get("human_input_timeout_seconds", 120))
    applied_jobs: list[dict] = []

    with sync_playwright() as p:
        context = open_portal_context(p, profile, SOURCE, session_file=SESSION_FILE)
        page = context.pages[0] if context.pages else context.new_page()

        category_slugs = _internshala_category_slugs(profile.target_roles)
        for cat in category_slugs:
            if len(applied_jobs) >= max_total:
                break
            stopped = False
            for section in ("jobs", "internships"):
                if len(applied_jobs) >= max_total or stopped:
                    break
                url = (
                    f"https://internshala.com/jobs/{cat}-jobs/"
                    if section == "jobs"
                    else f"https://internshala.com/internships/{cat}-internship/"
                )
                print(f"\n--- [{SOURCE}] Searching {section}: {cat} ({url}) ---")
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    time.sleep(2.5)
                except Exception as e:
                    if is_browser_closed_error(e):
                        print(f"Browser window closed — stopping {SOURCE} cleanly.")
                        context.close()
                        return applied_jobs
                    print(f"  (navigation error: {e})")
                    continue

                stop = page_has_stop_signal(page, login_url_hints=("internshala.com/login", "internshala.com/student/login"))
                if stop:
                    print(f"STOPPING [{SOURCE}]: {stop}")
                    record_outcome(profile, SOURCE, "-", "-", "stopped", stop, url=url, send_email=False)
                    stopped = True
                    break

                cards = _enumerate_cards(page)
                for card in cards:
                    if len(applied_jobs) >= max_total:
                        break
                    title = card.get("title", "")
                    company = card.get("company", "").splitlines()[0].strip() if card.get("company") else ""
                    href = card.get("href", "")
                    if skip_dups and logger.is_already_applied(title, company, href, applied_urls, applied_pairs):
                        continue
                    ok, reason = passes_filters(card, profile)
                    if not ok:
                        record_outcome(profile, SOURCE, title, company, "skipped", reason, url=href, send_email=False)
                        continue

                    try:
                        page.goto(href, wait_until="domcontentloaded", timeout=20000)
                        time.sleep(2)
                        stop = page_has_stop_signal(page, login_url_hints=("internshala.com/login", "internshala.com/student/login"))
                        if stop:
                            record_outcome(profile, SOURCE, title, company, "stopped", stop, url=href, send_email=False)
                            stopped = True
                            break

                        btn_state = safe_evaluate(page, """
                            () => {
                                const bodyTxt = (document.body.innerText || '').toLowerCase();
                                if (bodyTxt.includes('already applied')) return 'already_applied';
                                const direct = document.querySelector(
                                    '#easy_apply_button, #top_easy_apply_button, ' +
                                    '#continue_button, #apply_button, ' +
                                    'button.apply_now, a.apply_now_btn, a.apply_btn, ' +
                                    'button.top_apply_now_cta, .apply_now_btn'
                                );
                                if (direct) { direct.click(); return 'clicked'; }
                                const byText = Array.from(document.querySelectorAll('button, a')).find(el => {
                                    const t = (el.innerText || '').trim().toLowerCase();
                                    return t === 'apply now' || t === 'easy apply' || t === 'continue applying';
                                });
                                if (byText) { byText.click(); return 'clicked'; }
                                return 'none';
                            }
                        """, default="none")
                        if btn_state == "already_applied":
                            record_outcome(profile, SOURCE, title, company, "skipped", "already applied on Internshala", url=href, send_email=False)
                            continue
                        if btn_state != "clicked":
                            record_outcome(profile, SOURCE, title, company, "skipped", "no apply button found", url=href, send_email=False)
                            continue
                        time.sleep(1.5)

                        # Proceed to application form if a preview step is shown
                        safe_evaluate(page, """
                            () => {
                                const b = document.querySelector('.proceed-btn, #proceed-btn');
                                if (b) b.click();
                            }
                        """)
                        time.sleep(1.5)

                        _fill_application_form(page, profile, f"{title} at {company}", timeout_s)

                        submitted = safe_evaluate(page, """
                            () => {
                                const b = document.querySelector('#submit, input[type="submit"][value*="Submit"], button[type="submit"]');
                                if (b) { b.click(); return true; }
                                return false;
                            }
                        """, default=False)
                        if not submitted:
                            record_outcome(profile, SOURCE, title, company, "skipped", "submit button not found", url=href, send_email=False)
                            continue

                        time.sleep(2.5)
                        body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
                        if any(k in body for k in ("application has been submitted", "successfully applied", "already applied")):
                            record_outcome(
                                profile, SOURCE, title, company, "applied", "Internshala Apply",
                                url=href, location=card.get("location", ""),
                                applied_urls=applied_urls, applied_pairs=applied_pairs,
                            )
                            applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": href})
                            print(f"Applied [{SOURCE}]: {title} @ {company}")
                        else:
                            record_outcome(profile, SOURCE, title, company, "uncertain", "couldn't confirm submission", url=href, send_email=False)
                    except SkipJob as e:
                        record_outcome(profile, SOURCE, title, company, "skipped", str(e), url=href, send_email=False)
                    except Exception as e:
                        if is_browser_closed_error(e):
                            print(f"Browser window closed — stopping {SOURCE} cleanly.")
                            record_outcome(profile, SOURCE, title, company, "stopped", "browser closed by user", url=href, send_email=False)
                            context.close()
                            return applied_jobs
                        record_outcome(profile, SOURCE, title, company, "skipped", f"unexpected error: {e}", url=href, send_email=False)

                    time.sleep(profile.pace_seconds_between_actions)
            if stopped:
                break

        context.close()

    return applied_jobs


if __name__ == "__main__":
    done = run()
    print(f"\nDone ({SOURCE}). {len(done)} applications submitted.")

