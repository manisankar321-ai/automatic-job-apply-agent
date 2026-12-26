"""
Glassdoor auto-apply (`glassdoor.co.in`).
Requires session_glassdoor.json from: python login_capture.py glassdoor
"""
import time
from pathlib import Path
from urllib.parse import quote_plus

from playwright.sync_api import sync_playwright

import career_page_apply
from common import logger
from common.browser import open_portal_context, page_has_stop_signal, passes_filters, portal_has_saved_session, safe_evaluate
from common.profile import Profile
from portals.base_portal import record_outcome

SESSION_FILE = "session_glassdoor.json"
SOURCE = "glassdoor"


def _enumerate_cards(page) -> list[dict]:
    return safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('li[data-test="jobListing"], [data-test="job-card-wrapper"]')).map(c => {
            const titleEl = c.querySelector('[data-test="job-title"], a.JobCard_jobTitle__GLyJ1');
            const compEl = c.querySelector('[class*="EmployerProfile_compactEmployerName"], [data-test="employer-short-name"]');
            const locEl = c.querySelector('[data-test="emp-location"]');
            return {
                title: titleEl ? titleEl.innerText.trim() : '',
                href: titleEl && titleEl.href ? titleEl.href : '',
                company: compEl ? compEl.innerText.trim() : '',
                location: locEl ? locEl.innerText.trim() : '',
            };
        }).filter(x => x.title && x.href)
    """, default=[]) or []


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
    applied_jobs: list[dict] = []

    with sync_playwright() as p:
        context = open_portal_context(p, profile, SOURCE, session_file=SESSION_FILE)
        page = context.pages[0] if context.pages else context.new_page()

        for role in profile.target_roles:
            if len(applied_jobs) >= max_total:
                break
            url = f"https://www.glassdoor.co.in/Job/jobs.htm?sc.keyword={quote_plus(role)}&fromAge={int(profile.data.get('job_freshness_days', 3))}"
            print(f"\n--- [{SOURCE}] Searching: {role} ---")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                time.sleep(2.5)
            except Exception as e:
                print(f"  (navigation error: {e})")
                continue

            stop = page_has_stop_signal(page, login_url_hints=("glassdoor.co.in/profile/login",))
            if stop:
                print(f"STOPPING [{SOURCE}]: {stop}")
                record_outcome(profile, SOURCE, "-", "-", "stopped", stop, url=url, send_email=False)
                break

            cards = _enumerate_cards(page)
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
                    stop = page_has_stop_signal(page, login_url_hints=("glassdoor.co.in/profile/login",))
                    if stop:
                        record_outcome(profile, SOURCE, title, company, "stopped", stop, url=href, send_email=False)
                        context.close()
                        return applied_jobs

                    btn_info = safe_evaluate(page, """
                        () => {
                            const ext = document.querySelector('a[data-test="applyButton"], a[href*="company"]');
                            if (ext && ext.href && !ext.href.includes('glassdoor')) {
                                return {kind: 'external', href: ext.href};
                            }
                            const easy = Array.from(document.querySelectorAll('button')).find(b =>
                                (b.innerText || '').trim().toLowerCase().includes('easy apply')
                            );
                            if (easy) { easy.click(); return {kind: 'native', href: ''}; }
                            return {kind: 'none', href: ''};
                        }
                    """, default={"kind": "none", "href": ""})

                    if btn_info["kind"] == "external":
                        if apply_external and btn_info["href"]:
                            status, _ = career_page_apply.apply_to_career_url(
                                page, btn_info["href"], profile, title=title, company=company,
                                source=f"{SOURCE}->career_page", location=card.get("location", ""),
                                applied_urls=applied_urls, applied_pairs=applied_pairs,
                            )
                            if status == "applied":
                                applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": btn_info["href"]})
                            elif status == "stopped":
                                context.close()
                                return applied_jobs
                        else:
                            record_outcome(profile, SOURCE, title, company, "skipped", "external apply", url=btn_info["href"], send_email=False)
                        continue

                    if btn_info["kind"] == "none":
                        record_outcome(profile, SOURCE, title, company, "skipped", "no apply button found", url=href, send_email=False)
                        continue

                    time.sleep(2.5)
                    body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
                    if any(k in body for k in ("application submitted", "you applied", "successfully applied")):
                        record_outcome(
                            profile, SOURCE, title, company, "applied", "Glassdoor Easy Apply",
                            url=href, location=card.get("location", ""),
                            applied_urls=applied_urls, applied_pairs=applied_pairs,
                        )
                        applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": href})
                        print(f"Applied [{SOURCE}]: {title} @ {company}")
                    else:
                        record_outcome(profile, SOURCE, title, company, "uncertain", "couldn't confirm submission", url=href, send_email=False)
                except Exception as e:
                    record_outcome(profile, SOURCE, title, company, "skipped", f"unexpected error: {e}", url=href, send_email=False)

                time.sleep(profile.pace_seconds_between_actions)

        context.close()

    return applied_jobs


if __name__ == "__main__":
    done = run()
    print(f"\nDone ({SOURCE}). {len(done)} applications submitted.")

