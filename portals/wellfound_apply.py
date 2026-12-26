"""
Wellfound (formerly AngelList Talent) auto-apply.
Requires session_wellfound.json from: python login_capture.py wellfound
"""
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

from common import logger
from common.browser import is_india_only_match, open_portal_context, page_has_stop_signal, passes_filters, portal_has_saved_session, safe_evaluate
from common.profile import Profile
from portals.base_portal import record_outcome

SESSION_FILE = "session_wellfound.json"
SOURCE = "wellfound"


def _enumerate_cards(page) -> list[dict]:
    return safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('[data-test="StartupResult"], [class*="jobListing"], a[href*="/jobs/"]')).map(c => {
            const link = c.tagName === 'A' ? c : c.querySelector('a[href*="/jobs/"]');
            const titleEl = c.querySelector('a[href*="/jobs/"], [class*="jobTitle"]') || link;
            const wrapper = c.closest('[data-test="StartupResult"], [class*="startup"], section, article') || c;
            const compEl = wrapper.querySelector('h2, a[href*="/company/"], [class*="companyName"]');
            const locEl = c.querySelector('[class*="location"], [class*="compensation"]') || wrapper.querySelector('[class*="location"]');
            return {
                title: titleEl ? titleEl.innerText.trim() : '',
                href: link ? link.href : '',
                company: compEl ? compEl.innerText.trim().split('\\n')[0] : '',
                location: locEl ? locEl.innerText.trim().split('\\n')[0] : '',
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
    skip_dups = bool(portals_cfg.get("skip_already_applied", True))
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)
    applied_jobs: list[dict] = []
    narrative = str(profile.data.get("work_history_narrative", "")).strip()

    with sync_playwright() as p:
        context = open_portal_context(p, profile, SOURCE, session_file=SESSION_FILE)
        page = context.pages[0] if context.pages else context.new_page()

        for role in profile.target_roles:
            if len(applied_jobs) >= max_total:
                break
            slug = role.lower().replace(" ", "-")
            url = f"https://wellfound.com/role/{slug}"
            print(f"\n--- [{SOURCE}] Searching: {role} ({url}) ---")
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
                time.sleep(2.5)
            except Exception as e:
                print(f"  (navigation error: {e})")
                continue

            stop = page_has_stop_signal(page, login_url_hints=("wellfound.com/login",))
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
                    if not company or company == "-":
                        company = (safe_evaluate(page, """
                            () => {
                                const el = document.querySelector('a[href*="/company/"], h1 + div a, [class*="companyName"]');
                                return el ? el.innerText.trim().split('\\n')[0] : '';
                            }
                        """, default="") or "").strip()
                    detail_loc = (safe_evaluate(page, """
                        () => {
                            // Never select bare <dt> (it matches the heading label "Location" itself).
                            const locEl = document.querySelector('[data-test*="location"], [class*="locationText"], [class*="JobLocation"]');
                            if (locEl && locEl.innerText.trim() && locEl.innerText.trim().toLowerCase() !== 'location') {
                                return locEl.innerText.trim().slice(0, 120);
                            }
                            const dts = Array.from(document.querySelectorAll('dt'));
                            for (const dt of dts) {
                                if ((dt.innerText || '').trim().toLowerCase().includes('location') && dt.nextElementSibling) {
                                    return (dt.nextElementSibling.innerText || '').trim().slice(0, 120);
                                }
                            }
                            return '';
                        }
                    """, default="") or "").strip()
                    if str(profile.data.get("country_only") or "").strip().lower() == "india":
                        ok_loc, loc_reason = is_india_only_match(title=title, location=f"{card.get('location', '')} {detail_loc}")
                        if not ok_loc:
                            record_outcome(profile, SOURCE, title, company, "skipped", loc_reason, url=href, location=detail_loc, send_email=False)
                            continue
                        # Only reject unspecified locations when a real non-empty location string was extracted
                        if detail_loc and detail_loc.lower() != "location" and not any(m in f"{title} {card.get('location', '')} {detail_loc}".lower() for m in ("india", "bengaluru", "bangalore", "hyderabad", "chennai", "pune", "mumbai", "delhi", "noida", "gurugram", "gurgaon", "kolkata", "visakhapatnam", "kochi", "ahmedabad", "jaipur", "chandigarh", "remote", "anywhere")):
                            record_outcome(profile, SOURCE, title, company, "skipped", f"outside India ({detail_loc[:60]})", url=href, location=detail_loc, send_email=False)
                            continue
                    stop = page_has_stop_signal(page, login_url_hints=("wellfound.com/login",))
                    if stop:
                        record_outcome(profile, SOURCE, title, company, "stopped", stop, url=href, send_email=False)
                        context.close()
                        return applied_jobs

                    clicked = safe_evaluate(page, """
                        () => {
                            const b = Array.from(document.querySelectorAll('button')).find(el =>
                                ['apply', 'apply now'].includes((el.innerText || '').trim().toLowerCase())
                            );
                            if (b) { b.click(); return true; }
                            return false;
                        }
                    """, default=False)
                    if not clicked:
                        record_outcome(profile, SOURCE, title, company, "skipped", "no apply button found", url=href, send_email=False)
                        continue
                    time.sleep(1.5)

                    if narrative:
                        safe_evaluate(page, """
                            (text) => {
                                const ta = document.querySelector('textarea');
                                if (ta && !ta.value) {
                                    ta.value = text;
                                    ta.dispatchEvent(new Event('input', {bubbles: true}));
                                    ta.dispatchEvent(new Event('change', {bubbles: true}));
                                }
                            }
                        """, arg=narrative)

                    submitted = safe_evaluate(page, """
                        () => {
                            const b = Array.from(document.querySelectorAll('button[type="submit"], button')).find(el =>
                                ['send application', 'submit application', 'apply'].includes((el.innerText || '').trim().toLowerCase())
                            );
                            if (b && !b.disabled) { b.click(); return true; }
                            return false;
                        }
                    """, default=False)
                    if not submitted:
                        record_outcome(profile, SOURCE, title, company, "skipped", "submit button not found", url=href, send_email=False)
                        continue

                    time.sleep(2.5)
                    body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
                    if any(k in body for k in ("application sent", "applied", "thank you for applying")):
                        record_outcome(
                            profile, SOURCE, title, company, "applied", "Wellfound Apply",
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

