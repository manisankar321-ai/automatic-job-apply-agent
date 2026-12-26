"""
Naukri auto-apply. Requires session_naukri.json from login_capture.py.

Usage:
    python naukri_apply.py

Stops the ENTIRE run immediately and reports if it hits a CAPTCHA, a login
prompt, or a rate-limit warning. Never attempts to solve any of those --
that's the point. Everything else (a bad selector, a question it can't
answer, a stray page error) is handled per-listing: that one listing is
skipped and logged, and the run continues.
"""
import csv
import time
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from common.profile import Profile
from common import llm
from common import learned_answers
from common import logger
from common import skill_gap
from common.human_input import ask_user
from common.browser import (
    open_portal_context,
    passes_filters as shared_passes_filters,
    portal_has_saved_session,
    STOP_PHRASES as SHARED_STOP_PHRASES,
)
from portals.base_portal import record_outcome
import career_page_apply

SESSION_FILE = "session_naukri.json"
LOG_FILE = "applications_log.csv"

STOP_PHRASES = SHARED_STOP_PHRASES

# Questions matching any of these should NEVER be answered by the LLM --
# these are exact personal facts an LLM could easily hallucinate wrong.
# Always routed straight to you (and then remembered for next time).
SENSITIVE_FIELD_HINTS = [
    "date of birth", "dob", "pan number", "pan card", "aadhar", "aadhaar",
    "passport", "bank account", "ifsc", "father's name", "father name",
    "mother's name", "mother name", "marital status", "blood group",
    "emergency contact", "voter id", "driving licence", "driving license",
]


# Specific phrases per answer-library key, checked as whole phrases (not
# single split words) so "current ctc" and "current city" can never collide
# just because they both start with "current". This is what the old
# key.split("_")[0] logic got wrong -- it reduced both to "current" and
# whichever key came first in the dict won, regardless of what was asked.
TRIGGER_PHRASES = {
    "years_experience": ["years of experience", "total experience", "how many years", "work experience"],
    "notice_period": ["notice period"],
    "current_ctc": ["current ctc", "current salary", "current compensation", "present ctc", "present salary"],
    "expected_ctc": ["expected ctc", "expected salary", "expected compensation"],
    "current_city": ["current city", "current location", "which city", "current place"],
    "relocate": ["relocate", "relocation", "willing to move"],
    "night_shift": ["night shift"],
    "weekend_work": ["weekend"],
}


def log_row(row: list, url: str = "", location: str = ""):
    """Backward-compatible wrapper around common.logger."""
    _, source, title, company, status, reason = (row + [""] * 6)[:6]
    logger.log_application(
        source=source,
        title=title,
        company=company,
        status=status,
        reason=reason,
        url=url,
        location=location,
    )


def passes_filters(card: dict, profile: Profile, role: str) -> tuple[bool, str]:
    return shared_passes_filters(card, profile, role)


def safe_evaluate(page, script, arg=None, default=None):
    """Runs page.evaluate but never lets a destroyed-context or stray JS error
    crash the whole run -- returns `default` instead. Naukri's own chat widget
    and SPA navigation can tear down the page mid-script, which raises
    Playwright's 'Execution context was destroyed' error; that's expected
    occasionally, not something to crash over."""
    try:
        return page.evaluate(script, arg) if arg is not None else page.evaluate(script)
    except Exception as e:
        print(f"  (page.evaluate failed, continuing anyway: {e})")
        return default


def enumerate_cards(page):
    """Reads real job cards off the search results page. Card wrapper is
    div.srp-jobtuple-wrapper with a data-job-id attribute -- that attribute
    is the reliable marker; filter/promo widgets on the same page don't
    have it."""
    return safe_evaluate(page, """
        () => Array.from(document.querySelectorAll('.srp-jobtuple-wrapper[data-job-id]'))
          .map((c, i) => ({
            i,
            jobId: c.getAttribute('data-job-id'),
            title: c.querySelector('a.title')?.innerText.trim(),
            href: c.querySelector('a.title')?.href,
            company: c.querySelector('a.comp-name, .comp-dtls-wrap a')?.innerText.trim(),
            exp: c.querySelector('.expwdth')?.innerText,
            location: c.querySelector('.locWdth')?.innerText,
          }))
          .filter(c => c.title && c.href)
    """, default=[]) or []


def check_apply_button(page) -> str:
    """Returns 'external', 'native', or 'none' based on the detail page's apply button."""
    if page.query_selector('#company-site-button'):
        return "external"
    if page.query_selector('#apply-button'):
        return "native"
    return "none"


def _wait_send_enabled(page, timeout_ms: int = 4000) -> bool:
    """Polls until the Send control's wrapper no longer has Naukri's
    'disabled' class. Confirmed real markup (from a debug HTML dump you
    sent): <div id="sendMsg__..." class="send disabled"> wraps the
    clickable <div class="sendMsg">Save</div>. It starts disabled and only
    becomes clickable after Naukri's frontend registers your selection and
    re-renders -- clicking Send before that happens is a silent no-op,
    which is what was causing radio/checkbox answers to never actually save."""
    waited = 0
    step = 300
    while waited <= timeout_ms:
        enabled = safe_evaluate(page, """
            () => {
                const wrapper = document.querySelector('[id^="sendMsg__"]');
                if (!wrapper) return true;  // no wrapper found -- don't block forever on a guess
                return !wrapper.className.includes('disabled');
            }
        """, default=True)
        if enabled:
            return True
        time.sleep(step / 1000)
        waited += step
    return False


def _js_click_send(page) -> bool:
    """Clicks Naukri's screening-chat Send/Save control -- a <div class="sendMsg">,
    not a <button>. A JS click bypasses the chatbot_Overlay div that sits
    visually on top of it and blocks Playwright's normal .click()."""
    return safe_evaluate(page, """
        () => {
            const el = document.querySelector('.sendMsg');
            if (!el) return false;
            el.click();
            return true;
        }
    """, default=False)


def click_native_apply(page) -> bool:
    """Clicks the Apply button and returns whether the click actually
    registered, so the caller can tell 'click failed' apart from 'clicked
    fine, just couldn't confirm success afterward' -- those need different
    handling."""
    return bool(safe_evaluate(page, """
        () => {
            const btn = document.getElementById('apply-button');
            if (btn) { btn.click(); return true; }
            return false;
        }
    """, default=False))


def page_has_stop_signal(page) -> str | None:
    try:
        text = page.inner_text("body").lower()
    except Exception:
        return None  # page mid-navigation -- checked again on the next loop iteration
    for phrase in STOP_PHRASES:
        if phrase in text:
            return phrase
    if "login" in page.url and "naukri.com/nlogin" in page.url:
        return "session expired / login prompt"
    return None


def _save_debug_screenshot(page, job_title: str) -> str:
    """Saves a screenshot when the outcome is uncertain, so it can be looked
    at afterward instead of needing to catch it live. Also saves the page's
    HTML for the same reason — a screenshot shows what it looked like, the
    HTML shows exactly why the confirmation-text check missed it."""
    debug_dir = Path("debug_screenshots")
    debug_dir.mkdir(exist_ok=True)
    safe_name = "".join(c if c.isalnum() else "_" for c in (job_title or "unknown"))[:60]
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    png_path = debug_dir / f"{safe_name}_{timestamp}.png"
    html_path = debug_dir / f"{safe_name}_{timestamp}.html"
    try:
        page.screenshot(path=str(png_path))
    except Exception as e:
        print(f"  (couldn't save debug screenshot: {e})")
    try:
        html_path.write_text(page.content())
    except Exception as e:
        print(f"  (couldn't save debug HTML: {e})")
    return str(png_path)


def verify_applied(page) -> bool:
    """Best-effort check that the application actually went through. Confirmed
    real pattern: Naukri shows a green checkmark panel reading
    'Applied to "<job title>"' a few seconds after submit -- checking for
    that prefix specifically, plus a short wait since it isn't instant."""
    try:
        page.wait_for_timeout(3000)  # the confirmation panel takes a moment to appear
    except Exception:
        pass
    try:
        text = page.inner_text("body").lower()
    except Exception:
        return False
    success_phrases = [
        'applied to "', "application sent", "successfully applied",
        "you have applied", "applied successfully",
    ]
    if any(p in text for p in success_phrases):
        return True
    btn = page.query_selector('#apply-button')
    if btn:
        try:
            label = btn.inner_text().strip().lower()
            if label and label != "apply":
                return True
        except Exception:
            pass
    return False


class StopRun(Exception):
    """Something genuinely dangerous or account-risking happened -- CAPTCHA,
    login expired, rate-limit warning. Halts the entire run immediately."""


class SkipJob(Exception):
    """This one listing can't be completed -- logs it and moves to the next
    listing. Does NOT stop the run."""


def _get_options(page) -> list[dict]:
    """Reads radio/checkbox options in the chat drawer, with their visible labels."""
    return safe_evaluate(page, """
        () => {
            const root = document.querySelector('[class*="chatbot_Drawer"]') || document;
            const inputs = Array.from(root.querySelectorAll('input[type=radio], input[type=checkbox]'));
            return inputs.map((el, idx) => {
                let label = '';
                if (el.id) {
                    const lbl = root.querySelector(`label[for="${el.id}"]`);
                    if (lbl) label = lbl.innerText.trim();
                }
                if (!label) {
                    const parentLabel = el.closest('label');
                    if (parentLabel) label = parentLabel.innerText.trim();
                }
                if (!label && el.nextElementSibling) {
                    label = (el.nextElementSibling.innerText || '').trim();
                }
                return {idx, label, type: el.type};
            });
        }
    """, default=[]) or []


def _click_option(page, idx: int) -> bool:
    return safe_evaluate(page, """
        (idx) => {
            const root = document.querySelector('[class*="chatbot_Drawer"]') || document;
            const inputs = Array.from(root.querySelectorAll('input[type=radio], input[type=checkbox]'));
            if (inputs[idx]) { inputs[idx].click(); return true; }
            return false;
        }
    """, arg=idx, default=False)


def _is_sensitive_field(question: str) -> bool:
    lower_q = question.lower()
    return any(hint in lower_q for hint in SENSITIVE_FIELD_HINTS)


def _auto_decide_option(question: str, options: list[dict], profile: Profile) -> dict | None:
    """Tries to pick the correct option using known profile facts, for
    common Yes/No-style questions. Returns None (never guesses) if nothing
    in the profile clearly answers this specific question -- caller falls
    back to asking you directly rather than risk a wrong click."""
    lower_q = question.lower()
    by_label = {o["idx"]: o["label"].strip().lower() for o in options}

    def find_by_text(text: str):
        for idx, label in by_label.items():
            if label == text.lower():
                return next(o for o in options if o["idx"] == idx)
        return None

    rules = [
        (["relocate", "relocation", "willing to move"],
         "Yes" if profile.data.get("relocate_cities") else "No"),
        (["night shift"], "Yes" if profile.data.get("night_shift_ok") else "No"),
        (["weekend"], "Yes" if profile.data.get("weekend_ok") else "No"),
        (["immediately available", "immediate joiner"],
         "Yes" if profile.data.get("immediately_available") else "No"),
        (["currently employed", "currently working"],
         "Yes" if profile.data.get("current_employer") else "No"),
    ]
    for triggers, desired in rules:
        if any(t in lower_q for t in triggers):
            match = find_by_text(desired)
            if match:
                return match
    return None


def _handle_options_question(page, question: str, profile: Profile, timeout_s: int) -> bool:
    """Returns True if handled (clicked something), raises SkipJob otherwise."""
    options = _get_options(page)
    if not options:
        return False

    stored = learned_answers.get_answer(question)
    if stored:
        for opt in options:
            if opt["label"].strip().lower() == stored.strip().lower():
                _click_option(page, opt["idx"])
                print(f"  (used a remembered answer for: {question[:80]})")
                return True

    auto = _auto_decide_option(question, options, profile)
    if auto:
        _click_option(page, auto["idx"])
        learned_answers.save_answer(question, auto["label"])
        print(f"  (auto-picked '{auto['label']}' from your profile for: {question[:80]})")
        return True

    options_text = "\n".join(f"  {o['idx']}: {o['label']}" for o in options)
    response = ask_user(
        f"Screening question needs a choice:\n{question}\n\nOptions:\n{options_text}\n"
        f"Type the number of your choice (or numbers separated by commas for multi-select):",
        timeout_seconds=timeout_s,
    )
    if response is None:
        raise SkipJob(f"no response for options question: {question[:120]}")

    chosen_raw = [r.strip() for r in response.split(",") if r.strip()]
    matches = []
    for r in chosen_raw:
        try:
            idx = int(r)
            match = next((o for o in options if o["idx"] == idx), None)
        except ValueError:
            match = next((o for o in options if o["label"].strip().lower() == r.lower()), None)
        if match:
            matches.append(match)

    if not matches:
        raise SkipJob(f"couldn't match your response '{response}' to an option: {question[:120]}")

    for match in matches:
        _click_option(page, match["idx"])
    learned_answers.save_answer(question, matches[0]["label"] if len(matches) == 1 else response)
    return True


# If the chat's last message is one of these, it's wrapping up rather than
# asking something new -- stop cleanly instead of trying to draft an answer
# into a box that may no longer exist.
COMPLETION_PHRASES = [
    "thank you", "thanks for your response", "thanks for your time",
    "we will get back", "responses have been recorded", "no further questions",
    "application submitted", "that's all", "all the information we need",
]


def _is_completion_message(text: str) -> bool:
    lower = text.lower()
    return any(p in lower for p in COMPLETION_PHRASES)


def _has_answerable_input(page, timeout_ms: int = 3000) -> bool:
    """Checks for a text box or radio/checkbox to answer. Polls for up to
    timeout_ms instead of checking once -- the previous single-check version
    could wrongly conclude "nothing to answer" if the next question's input
    just hadn't rendered yet after the previous Save click, causing it to
    skip clicking Save on what was actually still a real question."""
    waited = 0
    step = 300
    while waited <= timeout_ms:
        found = safe_evaluate(page, """
            () => !!(document.querySelector('[id^="userInput"], [contenteditable="true"]') ||
                     document.querySelector('input[type=radio], input[type=checkbox]'))
        """, default=False)
        if found:
            return True
        time.sleep(step / 1000)
        waited += step
    return False


def _read_filled_text(page) -> str:
    return safe_evaluate(page, """
        () => {
            const ed = document.querySelector('[id^="userInput"], [contenteditable="true"]');
            return ed ? (ed.innerText || ed.textContent || '').trim() : '';
        }
    """, default="") or ""


def _fill_and_send(page, text: str, question: str):
    """Fills the answer box, VERIFIES the text actually landed before
    clicking Send, then sends. This is the fix for answers going through
    blank: previously Send could fire even if the fill silently failed
    (a timing hiccup, or the box wasn't there), which is what produces
    Naukri's "incomplete information" rejection on the final application."""
    _fill_freetext(page, text)
    time.sleep(0.4)
    filled = _read_filled_text(page)
    if not filled:
        _fill_freetext(page, text)  # one retry -- could be a focus/timing hiccup
        time.sleep(0.6)
        filled = _read_filled_text(page)
    if not filled:
        raise SkipJob(f"couldn't confirm the answer registered before sending: {question[:120]}")
    _wait_send_enabled(page)  # same disabled-until-registered pattern as the options branch
    _js_click_send(page)
    time.sleep(2.0)  # give Naukri's backend a moment to actually save it


def answer_screening_chat(page, profile: Profile, job_context: str, timeout_s: int):
    """Handles Naukri's post-apply screening chat drawer, if it appears."""
    answers = profile.answer_library()
    try:
        # Broadened on purpose: a pure radio/checkbox question has no text
        # box at all, so waiting only for contenteditable was causing the
        # function to give up immediately on those questions, thinking
        # there was no screening chat when there actually was one.
        page.wait_for_selector(
            '[contenteditable="true"], [contenteditable=""], '
            'input[type=radio], input[type=checkbox], .botMsg',
            timeout=4000,
        )
    except PWTimeout:
        return  # no screening chat for this listing

    for _ in range(15):
        stop = page_has_stop_signal(page)
        if stop:
            raise StopRun(f"stop signal during screening chat: {stop}")

        bubbles = page.query_selector_all('.botMsg')
        if not bubbles:
            break
        try:
            question = bubbles[-1].inner_text().strip()
        except Exception:
            break  # page likely navigated away mid-read; treat as chat finished
        if not question:
            break

        if _is_completion_message(question):
            time.sleep(1.5)  # let the "Applied" confirmation redirect begin before we check for it
            break  # chat is wrapping up, not asking a new question

        if not _has_answerable_input(page):
            break  # nothing to fill or click here — informational message only

        options = _get_options(page)
        if options:
            _handle_options_question(page, question, profile, timeout_s)
            if not _wait_send_enabled(page):
                raise SkipJob(f"Send button stayed disabled after selecting an option "
                               f"(selection may not have registered): {question[:120]}")
            _js_click_send(page)
            time.sleep(2.0)
            continue

        stored = learned_answers.get_answer(question)
        if stored:
            _fill_and_send(page, stored, question)
            print(f"  (used a remembered answer for: {question[:80]})")
            continue

        lower_q = question.lower()
        answered = False
        for key, phrases in TRIGGER_PHRASES.items():
            if key not in answers:
                continue
            if any(phrase in lower_q for phrase in phrases):
                _fill_and_send(page, str(answers[key]), question)
                answered = True
                break

        if answered:
            continue

        if _is_sensitive_field(question):
            response = ask_user(f"Screening question (personal detail):\n{question}", timeout_seconds=timeout_s)
            if response is None:
                raise SkipJob(f"no response for sensitive field: {question[:120]}")
            _fill_and_send(page, response, question)
            learned_answers.save_answer(question, response)
            continue

        draft = llm.draft_answer(question, profile.data, job_context)
        if draft.startswith("[NEEDS_HUMAN_INPUT"):
            response = ask_user(f"Screening question (AI couldn't answer from your profile):\n{question}",
                                 timeout_seconds=timeout_s)
            if response is None:
                raise SkipJob(f"no response for: {question[:120]}")
            _fill_and_send(page, response, question)
            learned_answers.save_answer(question, response)
        else:
            _fill_and_send(page, draft, question)


def _fill_freetext(page, text: str):
    safe_evaluate(page, """
        (text) => {
            const ed = document.querySelector('[id^="userInput"], [contenteditable="true"]');
            if (!ed) return;
            ed.focus();
            document.execCommand('insertText', false, text);
        }
    """, arg=text)


def _extract_naukri_job_signals(page) -> tuple[str, list[str], list[str]]:
    """Extracts (jd_text, keyskill_chips, mismatched_criteria) from a Naukri job page."""
    data = safe_evaluate(page, """
        () => {
            const jdEl = document.querySelector('[class*="job-desc"], .styles_JDC__dang-inner-html__h0K4t, main');
            const jdText = jdEl ? (jdEl.innerText || '').slice(0, 6000) : (document.body.innerText || '').slice(0, 6000);

            const chipEls = Array.from(document.querySelectorAll(
                '[class*="key-skill"] a, [class*="key-skill"] span, a[class*="chip"], [class*="styles_chip"]'
            ));
            const chips = [...new Set(chipEls.map(el => (el.innerText || '').trim()).filter(t => t && t.length <= 40))];

            // Parse Naukri's "What may work for you?" items for mismatch labels (e.g., Keyskills, Industry)
            const mismatches = [];
            const allLabels = ['Keyskills', 'Industry', 'Department', 'Location', 'Work Experience', 'Early Applicant'];
            const rows = Array.from(document.querySelectorAll('div, li')).filter(el => {
                const t = (el.innerText || '').trim();
                return el.children.length <= 3 && allLabels.includes(t);
            });
            for (const row of rows) {
                const parent = row.parentElement;
                if (!parent) continue;
                const html = parent.innerHTML.toLowerCase();
                if (html.includes('cross') || html.includes('ni-icon-cross') || html.includes('not-match') || html.includes('mismatch')) {
                    const name = (row.innerText || '').trim();
                    if (name && !mismatches.includes(name)) mismatches.push(name);
                }
            }
            return {jdText, chips, mismatches};
        }
    """, default={"jdText": "", "chips": [], "mismatches": []}) or {}
    return data.get("jdText", ""), data.get("chips", []), data.get("mismatches", [])


def _try_external_career_page(context, page, profile: Profile, card: dict, applied_urls, applied_pairs) -> tuple[str, str]:
    """Clicks Naukri's #company-site-button and hands off the external URL to career_page_apply."""
    title = card.get("title", "")
    company = card.get("company", "")
    location = card.get("location", "")
    ext_url = ""
    popup_page = None

    try:
        href = safe_evaluate(page, """
            () => {
                const el = document.querySelector('#company-site-button');
                if (!el) return '';
                if (el.tagName === 'A' && el.href) return el.href;
                const innerA = el.querySelector('a[href]');
                if (innerA) return innerA.href;
                return el.getAttribute('data-url') || '';
            }
        """, default="")
        if href and href.startswith("http") and "naukri.com" not in href.lower():
            ext_url = href
        else:
            with context.expect_page(timeout=6000) as popup_info:
                safe_evaluate(page, "() => document.querySelector('#company-site-button')?.click()")
            popup_page = popup_info.value
            popup_page.wait_for_load_state("domcontentloaded", timeout=15000)
            ext_url = popup_page.url
    except Exception:
        if page.url and "naukri.com" not in page.url.lower():
            ext_url = page.url

    if not ext_url or "naukri.com" in ext_url.lower():
        if popup_page:
            try:
                popup_page.close()
            except Exception:
                pass
        return "skipped", "external apply URL could not be resolved"

    target_page = popup_page or context.new_page()
    try:
        return career_page_apply.apply_to_career_url(
            page=target_page,
            url=ext_url,
            profile=profile,
            title=title,
            company=company,
            source="naukri->career_page",
            location=location,
            applied_urls=applied_urls,
            applied_pairs=applied_pairs,
        )
    finally:
        try:
            target_page.close()
        except Exception:
            pass


def run(
    profile: Profile | None = None,
    limit: int | None = None,
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    profile = profile or Profile.load()
    if not portal_has_saved_session(profile, "naukri", SESSION_FILE):
        print(f"[naukri] No saved session found. Run: python login_capture.py naukri")
        return []

    if applied_urls is None or applied_pairs is None:
        applied_urls, applied_pairs = logger.load_applied_keys()

    portals_cfg = profile.data.get("portals", {}) or {}
    apply_external = bool(portals_cfg.get("apply_external_career_pages", True))
    skip_dups = bool(portals_cfg.get("skip_already_applied", True))
    human_timeout = profile.data.get("human_input_timeout_seconds", 120)
    max_pages = profile.data.get("max_pages_per_role", 5)
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)

    applied = 0
    applied_jobs: list[dict] = []
    with sync_playwright() as p:
        context = open_portal_context(p, profile, "naukri", session_file=SESSION_FILE, slow_mo=150)
        page = context.pages[0] if context.pages else context.new_page()

        for role in profile.target_roles:
            if applied >= max_total:
                break

            slug = role.lower().replace(" ", "-")
            exp_param = int(profile.total_experience_years)
            seen_job_ids = set()
            stopped_entirely = False

            for page_no in range(1, max_pages + 1):
                if applied >= max_total:
                    break

                # Confirmed pattern: Naukri appends "-N" directly to the slug
                # for page N (page 1 has no suffix), e.g.
                # azure-data-engineer-jobs-2 for page 2.
                page_suffix = "" if page_no == 1 else f"-{page_no}"
                url = (
                    f"https://www.naukri.com/{slug}-jobs{page_suffix}"
                    f"?experience={exp_param}"
                    f"&jobAge={profile.job_freshness_days}"
                )
                print(f"\n--- Searching: {role}, page {page_no} ({url}) ---")
                try:
                    page.goto(url)
                    page.wait_for_selector('.srp-jobtuple-wrapper[data-job-id]', timeout=10000)
                except PWTimeout:
                    pass
                except Exception as e:
                    print(f"  (navigation error, treating as end of results for this role: {e})")
                    break
                time.sleep(1)

                stop = page_has_stop_signal(page)
                if stop:
                    print(f"STOPPING: {stop}")
                    record_outcome(profile, "naukri", "-", "-", "stopped", stop, url=url, send_email=False)
                    stopped_entirely = True
                    break

                cards = enumerate_cards(page)
                new_cards = [c for c in cards if c.get("jobId") not in seen_job_ids]
                print(f"Found {len(cards)} job cards ({len(new_cards)} new) on page {page_no}.")

                if not new_cards:
                    print("No new listings on this page -- treating as the last page for this role.")
                    break

                for card in new_cards:
                    seen_job_ids.add(card.get("jobId"))
                    if applied >= max_total:
                        break

                    if skip_dups and logger.is_already_applied(
                        card.get("title"), card.get("company"), card.get("href"),
                        applied_urls, applied_pairs
                    ):
                        print(f"Skipped (already applied): {card.get('title')} @ {card.get('company')}")
                        continue

                    ok, reason = passes_filters(card, profile, role)
                    if not ok:
                        record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                       "skipped", reason, url=card.get("href", ""), send_email=False)
                        print(f"Skipped: {card.get('title')} @ {card.get('company')} — {reason}")
                        continue

                    try:
                        page.goto(card["href"])
                        time.sleep(2)

                        stop = page_has_stop_signal(page)
                        if stop:
                            raise StopRun(f"stop signal: {stop}")

                        # Extract real keyskills & shortlist gaps from Naukri job page
                        jd_text, keyskills, mismatches = _extract_naukri_job_signals(page)
                        gap = skill_gap.analyze_and_record(
                            profile=profile,
                            source="naukri",
                            title=card.get("title") or "",
                            company=card.get("company") or "",
                            jd_text=jd_text,
                            keyskills=keyskills,
                            mismatched_criteria=mismatches,
                        )
                        if gap["unlearned_gaps"]:
                            print(f"  [Skill Gap] Match {int(gap['score']*100)}% | Add real skills on Naukri: {', '.join(gap['real_skills_matched'][:6]) or 'none'} | Unlearned gaps: {', '.join(gap['unlearned_gaps'][:6])}")

                        apply_state = check_apply_button(page)
                        if apply_state == "external":
                            if apply_external:
                                ext_status, ext_reason = _try_external_career_page(
                                    context, page, profile, card, applied_urls, applied_pairs
                                )
                                print(f"External [{ext_status.upper()}]: {card.get('title')} @ {card.get('company')} — {ext_reason}")
                                if ext_status == "applied":
                                    applied += 1
                                    applied_jobs.append({
                                        "source": "naukri->career_page",
                                        "title": card.get("title"),
                                        "company": card.get("company"),
                                        "url": card.get("href", ""),
                                    })
                                elif ext_status == "stopped":
                                    raise StopRun(ext_reason)
                                elif ext_status == "skipped":
                                    record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                                   "skipped", f"external apply: {ext_reason}", url=card.get("href", ""), send_email=False)
                            else:
                                record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                               "skipped", "external apply", url=card.get("href", ""), send_email=False)
                                print(f"Skipped: {card.get('title')} @ {card.get('company')} — external apply")
                            continue
                        if apply_state == "none":
                            record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                           "skipped", "no apply button found", url=card.get("href", ""), send_email=False)
                            print(f"Skipped: {card.get('title')} @ {card.get('company')} — no apply button found")
                            continue

                        clicked = click_native_apply(page)
                        if not clicked:
                            record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                           "skipped", "apply button click didn't register", url=card.get("href", ""), send_email=False)
                            print(f"Skipped: {card.get('title')} @ {card.get('company')} — apply click didn't register")
                            continue
                        time.sleep(2)

                        answer_screening_chat(page, profile, f"{card.get('title')} at {card.get('company')}",
                                               human_timeout)
                        time.sleep(1.5)

                        if verify_applied(page):
                            applied += 1
                            record_outcome(
                                profile, "naukri", card.get("title"), card.get("company"),
                                "applied", "", url=card.get("href", ""), location=card.get("location", ""),
                                applied_urls=applied_urls, applied_pairs=applied_pairs,
                            )
                            applied_jobs.append({
                                "source": "naukri",
                                "title": card.get("title"),
                                "company": card.get("company"),
                                "url": card.get("href", ""),
                            })
                            print(f"Applied: {card.get('title')} @ {card.get('company')} ({applied} total)")
                        else:
                            shot_path = _save_debug_screenshot(page, card.get("title"))
                            record_outcome(
                                profile, "naukri", card.get("title"), card.get("company"),
                                "uncertain",
                                f"couldn't confirm submission — screenshot saved to {shot_path}",
                                url=card.get("href", ""), send_email=False,
                            )
                            print(f"UNCERTAIN: {card.get('title')} @ {card.get('company')} — "
                                  f"couldn't confirm the application actually went through. Check it manually.")

                    except SkipJob as e:
                        record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                       "skipped", str(e), url=card.get("href", ""), send_email=False)
                        print(f"Skipped: {card.get('title')} @ {card.get('company')} — {e}")
                        continue

                    except StopRun as e:
                        print(f"STOPPING: {e}")
                        record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                       "stopped", str(e), url=card.get("href", ""), send_email=False)
                        context.close()
                        return applied_jobs

                    except Exception as e:
                        # If the user closed the browser window, stop this portal cleanly
                        # instead of looping through every remaining job card.
                        if "has been closed" in str(e).lower():
                            print("Browser window closed — stopping naukri cleanly.")
                            record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                           "stopped", "browser closed by user", url=card.get("href", ""), send_email=False)
                            return applied_jobs
                        # Anything unexpected (stray Playwright errors, torn-down
                        # page contexts, etc.) -- log it and move to the next
                        # listing instead of crashing the whole run.
                        record_outcome(profile, "naukri", card.get("title"), card.get("company"),
                                       "skipped", f"unexpected error: {e}", url=card.get("href", ""), send_email=False)
                        print(f"Skipped (unexpected error): {card.get('title')} @ {card.get('company')} — {e}")
                        continue

                    time.sleep(profile.pace_seconds_between_actions)

                if stopped_entirely:
                    break

            if stopped_entirely:
                break

        context.close()

    print(f"\nDone. {applied} applications submitted this run. See {LOG_FILE} for the full log.")
    return applied_jobs


if __name__ == "__main__":
    run()
