"""
Indeed India auto-apply (`in.indeed.com`).
Requires session_indeed.json from: python login_capture.py indeed
"""
import time
from pathlib import Path
from urllib.parse import quote_plus

from playwright.sync_api import sync_playwright

import career_page_apply
from common import learned_answers, llm, logger
from common.browser import (
    SkipJob,
    TRIGGER_PHRASES,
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

SESSION_FILE = "session_indeed.json"
SOURCE = "indeed"


def _enumerate_cards(page) -> list[dict]:
    return safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('.job_seen_beacon, [data-jk]')).map(c => {
            const titleEl = c.querySelector('h2.jobTitle a, a[data-jk], a.jcs-JobTitle');
            const compEl = c.querySelector('[data-testid="company-name"], .companyName');
            const locEl = c.querySelector('[data-testid="text-location"], .companyLocation');
            return {
                title: titleEl ? titleEl.innerText.trim() : '',
                href: titleEl ? titleEl.href : '',
                company: compEl ? compEl.innerText.trim() : '',
                location: locEl ? locEl.innerText.trim() : '',
            };
        }).filter(x => x.title && x.href)
    """, default=[]) or []


def _handle_indeed_apply(page, profile: Profile, job_context: str, timeout_s: int) -> bool:
    """Completes Indeed Smart Apply steps if available; returns True only on verified submit."""
    answers = profile.answer_library()
    for _ in range(10):
        stop = page_has_stop_signal(page, login_url_hints=("secure.indeed.com/auth",))
        if stop:
            raise RuntimeError(stop)

        body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
        if any(p in body for p in ("your application has been submitted", "application submitted", "you applied to")):
            return True

        fields = safe_evaluate(page, """
            () => Array.from(document.querySelectorAll('input, textarea')).map((el, i) => {
                if (['hidden', 'submit', 'button', 'file', 'radio', 'checkbox'].includes(el.type)) return null;
                let label = '';
                if (el.id) {
                    const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                    if (lbl) label = lbl.innerText.trim();
                }
                if (!label) label = el.getAttribute('aria-label') || el.placeholder || el.name || '';
                return {i, label, value: el.value || '', required: !!el.required};
            }).filter(Boolean)
        """, default=[]) or []

        for f in fields:
            if f["value"]:
                continue
            label = f["label"]
            low = label.lower()
            val = None
            for key, phrases in TRIGGER_PHRASES.items():
                if key in answers and any(p in low for p in phrases):
                    val = str(answers[key])
                    break
            if not val:
                val = learned_answers.get_answer(label)
            if not val and f["required"]:
                if is_sensitive_field(label):
                    val = ask_user(f"Indeed question ({job_context}):\n{label}", timeout_seconds=timeout_s)
                else:
                    try:
                        draft = llm.draft_answer(label, profile.data, job_context)
                    except Exception:
                        draft = "[NEEDS_HUMAN_INPUT: LLM unavailable]"
                    val = (
                        ask_user(f"Indeed question ({job_context}):\n{label}", timeout_seconds=timeout_s)
                        if draft.startswith("[NEEDS_HUMAN_INPUT")
                        else draft
                    )
                if not val:
                    raise SkipJob(f"missing required Indeed answer: {label[:80]}")
                learned_answers.save_answer(label, val)
            if val:
                safe_evaluate(page, """
                    ([idx, val]) => {
                        const el = document.querySelectorAll('input, textarea')[idx];
                        if (!el) return;
                        el.value = val;
                        el.dispatchEvent(new Event('input', {bubbles: true}));
                        el.dispatchEvent(new Event('change', {bubbles: true}));
                    }
                """, arg=[f["i"], val])

        clicked = safe_evaluate(page, """
            () => {
                const btns = Array.from(document.querySelectorAll('button'));
                for (const label of ['submit your application', 'submit application', 'review your application', 'continue']) {
                    const b = btns.find(el => !el.disabled && (el.innerText || '').trim().toLowerCase().includes(label));
                    if (b) { b.click(); return true; }
                }
                return false;
            }
        """, default=False)
        if not clicked:
            break
        time.sleep(2)

    body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
    return any(p in body for p in ("your application has been submitted", "application submitted", "you applied to"))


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
    apply_external = bool(portals_cfg.get("apply_external_career_pages", True))
    skip_dups = bool(portals_cfg.get("skip_already_applied", True))
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)
    max_pages = int(profile.data.get("max_pages_per_role", 3))
    timeout_s = int(profile.data.get("human_input_timeout_seconds", 120))
    freshness = int(profile.data.get("job_freshness_days", 3))
    location = str(profile.data.get("current_city", "India"))

    applied_jobs: list[dict] = []

    with sync_playwright() as p:
        context = open_portal_context(p, profile, SOURCE, session_file=SESSION_FILE)
        page = context.pages[0] if context.pages else context.new_page()

        for role in profile.target_roles:
            if len(applied_jobs) >= max_total:
                break
            stopped = False
            for page_no in range(max_pages):
                if len(applied_jobs) >= max_total:
                    break
                start = page_no * 10
                url = (
                    f"https://in.indeed.com/jobs?q={quote_plus(role)}"
                    f"&l={quote_plus(location)}&fromage={freshness}&start={start}"
                )
                print(f"\n--- [{SOURCE}] Searching: {role}, page {page_no + 1} ---")
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    time.sleep(2.5)
                except Exception as e:
                    print(f"  (navigation error: {e})")
                    break

                stop = page_has_stop_signal(page, login_url_hints=("secure.indeed.com/auth",))
                if stop:
                    print(f"STOPPING [{SOURCE}]: {stop}")
                    record_outcome(profile, SOURCE, "-", "-", "stopped", stop, url=url, send_email=False)
                    stopped = True
                    break

                cards = _enumerate_cards(page)
                if not cards:
                    break

                for card in cards:
                    if len(applied_jobs) >= max_total:
                        break
                    title = card.get("title", "")
                    company = card.get("company", "")
                    href = card.get("href", "")
                    if skip_dups and logger.is_already_applied(title, company, href, applied_urls, applied_pairs):
                        continue

                    ok, reason = passes_filters(card, profile, role)
                    if not ok:
                        record_outcome(profile, SOURCE, title, company, "skipped", reason, url=href, send_email=False)
                        continue

                    try:
                        page.goto(href, wait_until="domcontentloaded", timeout=20000)
                        time.sleep(2)

                        stop = page_has_stop_signal(page, login_url_hints=("secure.indeed.com/auth",))
                        if stop:
                            record_outcome(profile, SOURCE, title, company, "stopped", stop, url=href, send_email=False)
                            stopped = True
                            break

                        ext_href = safe_evaluate(page, """
                            () => {
                                const btn = document.querySelector(
                                    '#applyButtonLinkContainer a, ' +
                                    'a[data-testid="indeedApply-external-link"], ' +
                                    'a[href*="applystart"], ' +
                                    'a[aria-label*="company site" i]'
                                );
                                if (btn && btn.href) return btn.href;
                                const link = Array.from(document.querySelectorAll('a[href]')).find(a =>
                                    (a.innerText || '').trim().toLowerCase().includes('apply on company site')
                                );
                                return link ? link.href : '';
                            }
                        """, default="")
                        if ext_href and "indeed.com" not in ext_href.lower():
                            if apply_external:
                                status, ext_reason = career_page_apply.apply_to_career_url(
                                    page, ext_href, profile, title=title, company=company,
                                    source=f"{SOURCE}->career_page", location=card.get("location", ""),
                                    applied_urls=applied_urls, applied_pairs=applied_pairs,
                                )
                                print(f"  [{status.upper()}] {title} @ {company} — {ext_reason}")
                                if status == "applied":
                                    applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": ext_href})
                                elif status == "stopped":
                                    stopped = True
                                    break
                            else:
                                record_outcome(profile, SOURCE, title, company, "skipped", "external apply", url=ext_href, send_email=False)
                            continue

                        btn_state = safe_evaluate(page, """
                            () => {
                                const bodyTxt = (document.body.innerText || '').toLowerCase();
                                if (bodyTxt.includes('already applied') || bodyTxt.includes('applied on ')) {
                                    return 'already_applied';
                                }
                                const direct = document.querySelector(
                                    '#indeedApplyButton, ' +
                                    'button[id*="indeedApply"], ' +
                                    'button[data-testid="indeedApplyButton"], ' +
                                    'button[aria-label*="Apply now" i], ' +
                                    '.indeed-apply-button'
                                );
                                if (direct && !direct.disabled) { direct.click(); return 'clicked'; }
                                const byText = Array.from(document.querySelectorAll('button, a')).find(el => {
                                    if (el.disabled) return false;
                                    const t = (el.innerText || '').trim().toLowerCase();
                                    return t === 'apply now' || t === 'easily apply' || t === 'quick apply';
                                });
                                if (byText) { byText.click(); return 'clicked'; }
                                if (bodyTxt.includes('sign in to apply') || document.querySelector('a[href*="secure.indeed.com/auth"]')) {
                                    return 'needs_login';
                                }
                                return 'none';
                            }
                        """, default="none")
                        if btn_state == "already_applied":
                            record_outcome(profile, SOURCE, title, company, "skipped", "already applied on Indeed", url=href, send_email=False)
                            continue
                        if btn_state == "needs_login":
                            print(f"STOPPING [{SOURCE}]: session not logged in (Sign in to apply shown)")
                            record_outcome(profile, SOURCE, title, company, "stopped", "not logged in — run: python login_capture.py indeed", url=href, send_email=False)
                            stopped = True
                            break
                        if btn_state != "clicked":
                            record_outcome(profile, SOURCE, title, company, "skipped", "no apply button found", url=href, send_email=False)
                            continue

                        time.sleep(2)
                        if _handle_indeed_apply(page, profile, f"{title} at {company}", timeout_s):
                            record_outcome(
                                profile, SOURCE, title, company, "applied", "Indeed Apply",
                                url=href, location=card.get("location", ""),
                                applied_urls=applied_urls, applied_pairs=applied_pairs,
                            )
                            applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": href})
                            print(f"Applied [{SOURCE}]: {title} @ {company}")
                        else:
                            record_outcome(profile, SOURCE, title, company, "uncertain", "couldn't confirm Indeed submission", url=href, send_email=False)
                    except SkipJob as e:
                        record_outcome(profile, SOURCE, title, company, "skipped", str(e), url=href, send_email=False)
                    except RuntimeError as e:
                        record_outcome(profile, SOURCE, title, company, "stopped", str(e), url=href, send_email=False)
                        stopped = True
                        break
                    except Exception as e:
                        record_outcome(profile, SOURCE, title, company, "skipped", f"unexpected error: {e}", url=href, send_email=False)

                    time.sleep(profile.pace_seconds_between_actions)
                if stopped:
                    break
            if stopped:
                break

        context.close()

    return applied_jobs


if __name__ == "__main__":
    done = run()
    print(f"\nDone ({SOURCE}). {len(done)} applications submitted.")

