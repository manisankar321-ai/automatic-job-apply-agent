"""
LinkedIn Easy Apply — clean rewrite using native Playwright interactions.

Design goals:
- Works on BOTH classic LinkedIn (`jobs/search/`) and the new AI-powered UI
  (`jobs/search-results/` + `/jobs/view/<id>/apply/`).
- Uses native Playwright `.fill()`, `.select_option()`, `.click()` so LinkedIn's
  React state always registers every value.
- Strictly scoped to the Easy Apply modal (NEVER touches header/search inputs
  like "Describe the job you want").
- Handles text, number (INR/LPA/days/years), textarea, <select>, radio buttons
  (Yes/No), and Location autocomplete dropdowns.
- Detects stuck steps immediately (logs exact validation error & moves on).
- Always recovers back to the search results page after `/apply/` so the next
  job card is always clickable.
- Stops immediately on CAPTCHA, login/authwall redirect, or Easy Apply limit.

Usage:
    python linkedin_apply.py
    python apply_all.py --portals linkedin --per-portal 5
"""
import re
import time
from urllib.parse import quote_plus

from playwright.sync_api import sync_playwright

import career_page_apply
from common import learned_answers, llm, logger
from common.browser import (
    SkipJob,
    TRIGGER_PHRASES,
    is_browser_closed_error,
    is_sensitive_field,
    open_portal_context,
    page_has_stop_signal,
    passes_filters,
    portal_has_saved_session,
    safe_evaluate,
    save_debug_screenshot,
)
from common.human_input import ask_user
from common.profile import Profile
from portals.base_portal import record_outcome

SESSION_FILE = "session_linkedin.json"
SOURCE = "linkedin"
LOGIN_HINTS = ("linkedin.com/login", "linkedin.com/uas/login", "/checkpoint/", "/authwall")
CLASSIC_CARD_SEL = ".jobs-search-results__list-item, li.scaffold-layout__list-item, .job-card-container, [data-occludable-job-id], [data-job-id]"

# Inputs belonging to LinkedIn's global header/search UI — never fill these.
_IGNORED_LABEL_HINTS = (
    "describe the job you want",
    "search by title",
    "search jobs",
    "city, state, or zip",
)

# Finds ONLY the active Easy Apply modal (ignores cookie banners, messaging, header).
_MODAL_JS = """
const findApplyModal = () => {
    const direct = document.querySelector('.jobs-easy-apply-modal, .artdeco-modal[role="dialog"]');
    if (direct) return direct;
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], .artdeco-modal'));
    for (const d of dialogs) {
        const txt = (d.innerText || '').toLowerCase();
        if (txt.includes('apply to ') || txt.includes('submit application') || txt.includes('review your application') || txt.includes('contact info')) {
            return d;
        }
        const btns = Array.from(d.querySelectorAll('button')).map(b => (b.innerText || '').trim().toLowerCase());
        if (btns.some(t => t === 'next' || t === 'review' || t === 'submit application' || t === 'done')) {
            return d;
        }
    }
    if (window.location.pathname.includes('/apply')) {
        return document.querySelector('main form, main .jobs-easy-apply-content, [data-test-modal-container]') || null;
    }
    return null;
};
"""


def _parse_lpa_number(value) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)", str(value or "0"))
    return float(m.group(1)) if m else 0.0


def _format_answer_for_field(label: str, matched_key: str | None, value: str, profile: Profile, field_type: str = "") -> str:
    """Formats CTC (INR/LPA), notice period (days), and experience (years) as valid numbers."""
    low_lbl = (label or "").lower()
    low_val = str(value or "").strip().lower()
    d = profile.data

    if matched_key == "notice_period" or "notice period" in low_lbl:
        if "day" in low_lbl or field_type == "number" or "example:" in low_lbl or len(low_val) > 20:
            return str(int(d.get("notice_period_days", 0) or 0))
        return value

    is_ctc = matched_key in ("current_ctc", "expected_ctc") or any(
        k in low_lbl for k in ("ctc", "salary", "compensation")
    )
    if is_ctc:
        is_current = matched_key == "current_ctc" or any(k in low_lbl for k in ("current", "present"))
        lpa = _parse_lpa_number(d.get("current_ctc_lpa", 0) if is_current else d.get("expected_ctc_lpa", 0))
        wants_inr = any(k in low_lbl for k in ("inr", "rupee", "rs.", "example: 200000", "example: 350000", "annual compensation")) or field_type == "number"
        wants_lpa = any(k in low_lbl for k in ("lpa", "lakh", "lac"))
        if wants_inr and not wants_lpa:
            return str(int(round(lpa * 100000)))
        if wants_lpa or field_type == "number":
            return str(int(lpa)) if lpa.is_integer() else str(lpa)
        return value

    is_years = matched_key == "years_experience" or any(
        p in low_lbl for p in ("how many years", "years of experience", "total experience", "work experience", "experience in years")
    )
    if (field_type == "number" or is_years) and not any(ch.isdigit() for ch in low_val):
        if low_val in ("fresher", "no experience", "none", "n/a", "na", "nil", "zero"):
            return str(d.get("total_experience_years", 0))

    return value


def _auto_yes_no_for_question(question: str, profile: Profile) -> str | None:
    """Answers unambiguous Yes/No screening questions strictly from profile.yaml."""
    q = (question or "").lower()
    d = profile.data
    if any(p in q for p in ("relocate", "relocation", "willing to commute", "work from office", "on-site", "onsite", "hybrid")):
        return "Yes" if d.get("relocate_cities") else "No"
    if "night shift" in q:
        return "Yes" if d.get("night_shift_ok") else "No"
    if "weekend" in q:
        return "Yes" if d.get("weekend_ok") else "No"
    if any(p in q for p in ("immediately available", "immediate joiner", "join immediately")):
        return "Yes" if d.get("immediately_available") else "No"
    if any(p in q for p in ("legally authorized", "authorized to work", "work authorization")) and "sponsorship" not in q:
        return "Yes"
    if "require sponsorship" in q or "visa sponsorship" in q:
        return "No"
    if "bachelor" in q or "completed" in q and "degree" in q:
        qual = str(d.get("highest_qualification") or "").lower()
        return "Yes" if ("b.tech" in qual or "bachelor" in qual or "b.e" in qual) else None
    if any(p in q for p in ("currently employed", "currently working")):
        return "Yes" if d.get("current_employer") else "No"
    return None


def _get_modal_state(page) -> dict:
    return safe_evaluate(page, f"""
        () => {{
            {_MODAL_JS}
            const modal = findApplyModal();
            if (!modal) return {{error: 'no modal'}};
            const text = (modal.innerText || '').trim();
            const heading = (modal.querySelector('h1, h2, h3')?.innerText || '').trim();
            const buttons = Array.from(modal.querySelectorAll('button'))
                .filter(b => !b.disabled)
                .map(b => (b.innerText || b.getAttribute('aria-label') || '').trim())
                .filter(Boolean);

            const fields = [];
            modal.querySelectorAll('input, textarea, select').forEach((el, idx) => {{
                if (el.type === 'hidden' || el.type === 'file') return;
                const r = el.getBoundingClientRect();
                if (r.width === 0 && r.height === 0 && el.type !== 'radio' && el.type !== 'checkbox') return;
                let label = '';
                // For radio buttons, the question is on <fieldset><legend>; <label for="..."> is just "Yes"/"No".
                if (el.type === 'radio') {{
                    const fs = el.closest('fieldset');
                    if (fs) {{
                        const leg = fs.querySelector('legend, [class*="legend"], [class*="title"]');
                        if (leg) label = (leg.innerText || '').trim();
                    }}
                }}
                if (!label && el.id) {{
                    const lbl = modal.querySelector(`label[for="${{CSS.escape(el.id)}}"]`);
                    if (lbl) label = (lbl.innerText || '').trim();
                }}
                if (!label) {{
                    const fs = el.closest('fieldset');
                    if (fs) {{
                        const leg = fs.querySelector('legend, span[aria-hidden="true"]');
                        if (leg) label = (leg.innerText || '').trim();
                    }}
                }}
                if (!label) {{
                    const parentLbl = el.closest('label');
                    if (parentLbl) label = (parentLbl.innerText || '').trim();
                }}
                if (!label) label = el.getAttribute('aria-label') || el.placeholder || el.name || '';
                const options = el.tagName === 'SELECT'
                    ? Array.from(el.options).map(o => ({{value: o.value, text: (o.innerText || '').trim()}}))
                    : [];
                fields.push({{
                    idx,
                    tag: el.tagName,
                    type: (el.type || '').toLowerCase(),
                    id: el.id || '',
                    name: el.name || '',
                    role: (el.getAttribute('role') || '').toLowerCase(),
                    autocomplete: (el.getAttribute('aria-autocomplete') || '').toLowerCase(),
                    label: label.replace(/\\s+/g, ' ').slice(0, 180),
                    value: el.value || '',
                    checked: !!el.checked,
                    required: !!(el.required || el.getAttribute('aria-required') === 'true'),
                    options,
                }});
            }});

            const errors = Array.from(modal.querySelectorAll('[class*="error"], [role="alert"], .artdeco-inline-feedback__message'))
                .map(e => (e.innerText || '').trim())
                .filter(Boolean);

            const pageMatch = text.match(/\\b(\\d+\\/\\d+)\\s*pages?\\b/i);
            return {{
                heading,
                pageStep: pageMatch ? pageMatch[1] : '',
                buttons,
                fields,
                errors,
                hasInvalid: text.toLowerCase().includes('invalid input') || text.toLowerCase().includes('this field is required') || errors.length > 0,
            }};
        }}
    """, default={"error": "eval failed"}) or {"error": "empty"}


def _get_modal_element_locator(page, field: dict):
    """Returns a Playwright Locator for a field strictly inside the Easy Apply modal."""
    fid = field.get("id", "")
    if fid:
        loc = page.locator(f'[id="{fid}"]').first
        try:
            if loc.count() > 0:
                return loc
        except Exception:
            pass
    # Fallback by modal-scoped tag + index
    return None


def _select_autocomplete_option(page, value: str) -> bool:
    for _ in range(6):
        picked = safe_evaluate(page, """
            (desired) => {
                const want = desired.toLowerCase();
                const opts = Array.from(document.querySelectorAll(
                    '[role="option"], [role="listbox"] li, .basic-typeahead__selectable, [class*="typeahead"] [role="option"]'
                )).filter(el => {
                    const txt = (el.innerText || '').trim();
                    const r = el.getBoundingClientRect();
                    return txt.length > 0 && r.width > 0 && r.height > 0;
                });
                if (!opts.length) return false;
                const best = opts.find(el => (el.innerText || '').toLowerCase().includes(want)) || opts[0];
                best.scrollIntoView({block: 'nearest'});
                best.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
                best.click();
                return true;
            }
        """, arg=value, default=False)
        if picked:
            time.sleep(0.35)
            return True
        time.sleep(0.35)
    try:
        page.keyboard.press("ArrowDown")
        time.sleep(0.2)
        page.keyboard.press("Enter")
        time.sleep(0.35)
        return True
    except Exception:
        return False


def _fill_native_field(page, field: dict, value: str) -> bool:
    """Uses native Playwright fill/select_option so React registers the update."""
    tag = field.get("tag", "INPUT")
    loc = _get_modal_element_locator(page, field)

    if tag == "SELECT":
        opts = field.get("options") or []
        want = value.strip().lower()
        match = next(
            (o for o in opts if o["text"].lower() == want or o["value"].lower() == want),
            None,
        ) or next((o for o in opts if want in o["text"].lower() and o["value"]), None)
        if not match:
            return False
        if loc:
            try:
                loc.select_option(value=match["value"], timeout=4000)
                return True
            except Exception:
                pass
        return bool(safe_evaluate(page, f"""
            ([fid, val]) => {{
                {_MODAL_JS}
                const el = fid ? document.getElementById(fid) : null;
                if (!el) return false;
                el.value = val;
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                return true;
            }}
        """, arg=[field.get("id", ""), match["value"]], default=False))

    # Text / number / textarea
    filled = False
    if loc:
        try:
            loc.click(timeout=3000)
            loc.fill(value, timeout=4000)
            filled = True
        except Exception:
            filled = False

    if not filled:
        filled = bool(safe_evaluate(page, f"""
            ([fid, val]) => {{
                {_MODAL_JS}
                const el = fid ? document.getElementById(fid) : null;
                if (!el) return false;
                el.focus();
                const proto = el.tagName === 'TEXTAREA'
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter) setter.call(el, val);
                else el.value = val;
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                return true;
            }}
        """, arg=[field.get("id", ""), value], default=False))

    if filled and (field.get("role") == "combobox" or bool(field.get("autocomplete"))):
        _select_autocomplete_option(page, value)
    return filled


def _handle_radio_groups(page, fields: list[dict], profile: Profile, job_context: str, timeout_s: int) -> None:
    """Groups radio buttons by name/label and auto-clicks Yes/No when unambiguous."""
    groups: dict[str, list[dict]] = {}
    for f in fields:
        if f.get("type") != "radio":
            continue
        key = f.get("name") or f.get("label") or f"radio_{f.get('idx')}"
        groups.setdefault(key, []).append(f)

    for grp_key, items in groups.items():
        if any(i.get("checked") for i in items):
            continue
        question = items[0].get("label") or grp_key
        desired = _auto_yes_no_for_question(question, profile) or learned_answers.get_answer(question)
        if not desired:
            # Read each radio's visible option text before prompting
            opts_text = []
            for idx, it in enumerate(items):
                val = it.get("value") or ""
                opts_text.append(f"{idx}: {val}")
            ans = ask_user(
                f"LinkedIn radio question ({job_context}):\n{question}\nOptions: {', '.join(opts_text)}",
                timeout_seconds=timeout_s,
            )
            if not ans:
                raise SkipJob(f"unanswered radio question: {question[:80]}")
            if ans.isdigit() and int(ans) < len(items):
                desired = items[int(ans)].get("value") or ""
            else:
                desired = ans
            if desired:
                learned_answers.save_answer(question, desired)

        want = desired.strip().lower()
        target_item = next(
            (it for it in items if (it.get("value") or "").strip().lower() == want),
            None,
        ) or next(
            (it for it in items if want in (it.get("value") or "").strip().lower()),
            None,
        )
        if target_item and target_item.get("id"):
            safe_evaluate(page, """
                (fid) => {
                    const el = document.getElementById(fid);
                    if (!el) return false;
                    const lbl = document.querySelector(`label[for="${CSS.escape(fid)}"]`);
                    if (lbl) lbl.click();
                    else el.click();
                    return true;
                }
            """, arg=target_item["id"], default=False)
            time.sleep(0.25)


def _fill_step(page, state: dict, profile: Profile, job_context: str, timeout_s: int) -> None:
    fields = state.get("fields", [])
    has_invalid = bool(state.get("hasInvalid", False))
    answers = profile.answer_library()

    _handle_radio_groups(page, fields, profile, job_context, timeout_s)

    for field in fields:
        ftype = field.get("type", "")
        if ftype in ("radio", "checkbox", "file"):
            continue
        label = (field.get("label") or "").strip()
        low = label.lower()
        if not label or any(h in low for h in _IGNORED_LABEL_HINTS):
            continue

        val_now = (field.get("value") or "").strip()
        is_combo = field.get("role") == "combobox" or bool(field.get("autocomplete")) or "location" in low
        is_bad_text = has_invalid and val_now.lower() in (
            "prefer to discuss", "negotiable", "immediately available", "fresher", "no experience"
        )
        if val_now and not is_bad_text and not (is_combo and has_invalid):
            continue
        if is_combo and val_now and has_invalid:
            _select_autocomplete_option(page, val_now)
            continue

        matched = None
        matched_key = None
        for key, phrases in TRIGGER_PHRASES.items():
            if key == "country" and "phone" in low:
                continue
            if key in answers and answers[key] and any(p in low for p in phrases):
                matched = str(answers[key])
                matched_key = key
                break
        if matched is None:
            matched = learned_answers.get_answer(label)

        if matched is None and field.get("tag") == "SELECT":
            # Try auto-answering Yes/No dropdowns from profile
            auto = _auto_yes_no_for_question(label, profile)
            if auto:
                matched = auto
            elif field.get("required"):
                opts = ", ".join(o["text"] for o in (field.get("options") or [])[:12] if o["text"])
                matched = ask_user(
                    f"LinkedIn dropdown ({job_context}):\n{label}\nOptions: {opts}",
                    timeout_seconds=timeout_s,
                )
                if not matched:
                    raise SkipJob(f"missing required dropdown: {label[:80]}")
                learned_answers.save_answer(label, matched)
        elif matched is None and field.get("tag") in ("INPUT", "TEXTAREA") and ftype in ("text", "number", "tel", "email", ""):
            if not field.get("required") and not has_invalid:
                continue
            if is_sensitive_field(label):
                matched = ask_user(f"LinkedIn personal field ({job_context}):\n{label}", timeout_seconds=timeout_s)
                if not matched:
                    raise SkipJob(f"missing sensitive field: {label[:80]}")
                learned_answers.save_answer(label, matched)
            else:
                try:
                    draft = llm.draft_answer(label, profile.data, job_context)
                except Exception:
                    draft = "[NEEDS_HUMAN_INPUT: LLM unavailable]"
                if draft.startswith("[NEEDS_HUMAN_INPUT"):
                    matched = ask_user(f"LinkedIn question ({job_context}):\n{label}", timeout_seconds=timeout_s)
                    if not matched:
                        raise SkipJob(f"profile gap on '{label[:80]}'")
                    learned_answers.save_answer(label, matched)
                else:
                    matched = draft

        if matched:
            formatted = _format_answer_for_field(label, matched_key, str(matched), profile, ftype)
            if is_bad_text and formatted.lower() in ("prefer to discuss", "negotiable"):
                is_curr = matched_key == "current_ctc" or "current" in low or "present" in low
                lpa = _parse_lpa_number(profile.data.get("current_ctc_lpa", 0) if is_curr else profile.data.get("expected_ctc_lpa", 0))
                formatted = str(int(round(lpa * 100000)))
            _fill_native_field(page, field, formatted)


def _click_modal_button(page, text: str) -> bool:
    return bool(safe_evaluate(page, f"""
        (text) => {{
            {_MODAL_JS}
            const modal = findApplyModal();
            if (!modal) return false;
            const target = text.trim().toLowerCase();
            const btn = Array.from(modal.querySelectorAll('button')).find(b => {{
                if (b.disabled) return false;
                const t = (b.innerText || '').trim().toLowerCase();
                const aria = (b.getAttribute('aria-label') || '').trim().toLowerCase();
                return t === target || t.includes(target) || aria.includes(target);
            }});
            if (!btn) return false;
            btn.scrollIntoView({{block: 'center'}});
            btn.click();
            return true;
        }}
    """, arg=text, default=False))


def _click_easy_apply_button(page) -> bool:
    return bool(safe_evaluate(page, """
        () => {
            const direct = document.querySelector(
                'button.jobs-apply-button, button[aria-label*="Easy Apply" i], .jobs-apply-button--top-card button'
            );
            if (direct && !direct.disabled) {
                const txt = (direct.innerText || direct.getAttribute('aria-label') || '').toLowerCase();
                if (txt.includes('easy apply') || txt.includes('apply')) {
                    direct.click();
                    return true;
                }
            }
            const btn = Array.from(document.querySelectorAll('main button, button')).find(b => {
                if (b.disabled) return false;
                const t = (b.innerText || '').trim().toLowerCase();
                const aria = (b.getAttribute('aria-label') || '').toLowerCase();
                return t === 'easy apply' || t.startsWith('easy apply') || aria.startsWith('easy apply');
            });
            if (btn) { btn.click(); return true; }
            return false;
        }
    """, default=False))


def _dismiss_modal(page) -> None:
    safe_evaluate(page, f"""
        () => {{
            {_MODAL_JS}
            const modal = findApplyModal();
            if (!modal) return;
            const btn = modal.querySelector('button[aria-label*="Dismiss" i], button[aria-label*="Close" i]');
            if (btn) btn.click();
        }}
    """, default=None)
    time.sleep(0.5)
    safe_evaluate(page, """
        () => {
            const b = Array.from(document.querySelectorAll('button')).find(x => (x.innerText || '').trim().toLowerCase() === 'discard');
            if (b) b.click();
        }
    """, default=None)


def _wait_for_apply_button(page, timeout_ms: int = 7000) -> bool:
    waited = 0
    while waited <= timeout_ms:
        ok = safe_evaluate(page, """
            () => {
                if (document.querySelector('button.jobs-apply-button, button[aria-label*="Easy Apply" i]')) return true;
                return Array.from(document.querySelectorAll('button')).some(b =>
                    (b.innerText || '').trim().toLowerCase().startsWith('easy apply')
                );
            }
        """, default=False)
        if ok:
            return True
        time.sleep(0.4)
        waited += 400
    return False


def run_one_application(page, profile: Profile, job_title: str, company: str, timeout_s: int) -> str:
    """Returns 'applied' or 'no_button', or raises SkipJob / RuntimeError."""
    job_context = f"{job_title} at {company}"
    if "/apply" not in (page.url or "").lower():
        if not _click_easy_apply_button(page):
            return "no_button"
        time.sleep(2.0)

    last_sig = None
    stuck_count = 0

    for step in range(14):
        stop = page_has_stop_signal(page, login_url_hints=LOGIN_HINTS)
        if stop:
            raise RuntimeError(f"stop signal mid-application: {stop}")

        state = _get_modal_state(page)
        if state.get("error"):
            time.sleep(1.2)
            state = _get_modal_state(page)
        if state.get("error"):
            raise SkipJob("Easy Apply modal did not open")

        buttons_low = [b.lower() for b in state.get("buttons", [])]
        sig = (state.get("pageStep", ""), tuple(buttons_low), tuple(f.get("label", "") for f in state.get("fields", [])))
        if sig == last_sig:
            stuck_count += 1
        else:
            last_sig = sig
            stuck_count = 0

        if stuck_count >= 2:
            errs = "; ".join(state.get("errors", [])[:3]) or "form did not advance"
            _dismiss_modal(page)
            raise SkipJob(f"stuck on step {state.get('pageStep') or step + 1}: {errs[:120]}")

        _fill_step(page, state, profile, job_context, timeout_s)
        time.sleep(0.6)

        if any("submit application" in b for b in buttons_low):
            for attempt in range(2):
                print(f"  [linkedin] Clicking Submit application (attempt {attempt + 1}/2)...")
                _click_modal_button(page, "Submit application")
                outcome = "pending"
                for _ in range(12):
                    time.sleep(0.5)
                    body = (safe_evaluate(page, "() => document.body.innerText.toLowerCase()", default="") or "")
                    if any(p in body for p in ("application was sent", "your application was sent", "application submitted")):
                        outcome = "applied"
                        break
                    if any(p in body for p in ("couldn't submit your application", "could not submit your application", "please try again")):
                        outcome = "error"
                        break
                if outcome == "applied":
                    _click_modal_button(page, "Done")
                    return "applied"
                if outcome == "error":
                    if attempt == 0:
                        print("  [linkedin] LinkedIn returned 'couldn't submit' — retrying once in 3s...")
                        time.sleep(3.0)
                        continue
                    _dismiss_modal(page)
                    raise SkipJob("LinkedIn submit failed: We couldn't submit your application. Please try again.")
            _dismiss_modal(page)
            raise SkipJob("LinkedIn submit did not confirm after retry")
        elif any("review" in b for b in buttons_low):
            print(f"  [linkedin] Step {step + 1}: clicking Review...")
            _click_modal_button(page, "Review")
        elif any("next" in b for b in buttons_low):
            print(f"  [linkedin] Step {step + 1}: clicking Next...")
            _click_modal_button(page, "Next")
        else:
            _dismiss_modal(page)
            raise SkipJob(f"unrecognized modal buttons: {state.get('buttons', [])}")
        time.sleep(1.5)

    _dismiss_modal(page)
    raise SkipJob("exceeded step cap without reaching submit")


def _enumerate_cards(page) -> list[dict]:
    """Extracts clean job cards from both classic and new AI-powered LinkedIn UIs."""
    return safe_evaluate(page, f"""
        () => {{
            const cleanLine = (s) => (s || '').trim().split('\\n')[0].trim();
            const junkRe = /^(viewed|applied|posted|easy apply|promoted|actively reviewing|\\d+\\s+(day|week|month|year|hour)|·)/i;

            // Tier 1: Classic selectors
            const classic = Array.from(document.querySelectorAll({CLASSIC_CARD_SEL!r}));
            if (classic.length) {{
                const out = [];
                const seen = new Set();
                classic.forEach((c, idx) => {{
                    const a = c.querySelector('a[href*="/jobs/view/"], a[class*="job-card-list__title"]');
                    const titleEl = c.querySelector('[class*="job-card-list__title"], a[href*="/jobs/view/"], strong');
                    const compEl = c.querySelector('[class*="job-card-container__company-name"], .artdeco-entity-lockup__subtitle');
                    const locEl = c.querySelector('[class*="job-card-container__metadata-item"], .artdeco-entity-lockup__caption');
                    const title = cleanLine(titleEl ? titleEl.innerText : '');
                    const href = a && a.href ? a.href : '';
                    const jobId = c.getAttribute('data-occludable-job-id') || c.getAttribute('data-job-id') || '';
                    const key = jobId || href || title;
                    if (!title || junkRe.test(title) || seen.has(key)) return;
                    seen.add(key);
                    out.push({{
                        idx, strategy: 'classic', jobId, title,
                        company: cleanLine(compEl ? compEl.innerText : ''),
                        location: cleanLine(locEl ? locEl.innerText : ''),
                        href,
                    }});
                }});
                if (out.length) return out;
            }}

            // Tier 2: Direct /jobs/view/ links
            const viewLinks = Array.from(document.querySelectorAll('a[href*="/jobs/view/"]'));
            if (viewLinks.length) {{
                const out = [];
                const seen = new Set();
                viewLinks.forEach((a, idx) => {{
                    const href = a.href || '';
                    const m = href.match(/\\/jobs\\/view\\/(\\d+)/);
                    const jobId = m ? m[1] : '';
                    const key = jobId || href;
                    if (!key || seen.has(key)) return;
                    const card = a.closest('li, [role="listitem"], article') || a.parentElement?.parentElement;
                    const lines = card ? (card.innerText || '').split('\\n').map(s => s.trim()).filter(s => s && !junkRe.test(s)) : [];
                    const title = cleanLine(a.innerText) || lines[0] || '';
                    if (!title || junkRe.test(title) || title.length < 3 || title.length > 120) return;
                    seen.add(key);
                    out.push({{
                        idx, strategy: 'link', jobId, title,
                        company: lines.length >= 2 ? lines[1] : '',
                        location: lines.length >= 3 ? lines[2] : '',
                        href,
                    }});
                }});
                if (out.length) return out;
            }}

            // Tier 3: New AI-powered search UI ("Easy Apply" badge in left column)
            const leftMaxX = window.innerWidth * 0.45;
            const badges = Array.from(document.querySelectorAll('span, div, p')).filter(el => {{
                if ((el.innerText || '').trim() !== 'Easy Apply') return false;
                const r = el.getBoundingClientRect();
                return r.left < leftMaxX && r.top > 120 && r.width > 0;
            }});
            const out = [];
            const seen = new Set();
            badges.forEach((badge, idx) => {{
                let card = badge;
                for (let s = 0; s < 6 && card.parentElement; s++) {{
                    card = card.parentElement;
                    const lines = (card.innerText || '').split('\\n').map(x => x.trim()).filter(x => x && !junkRe.test(x));
                    const r = card.getBoundingClientRect();
                    if (lines.length >= 2 && r.height < 260 && r.width < leftMaxX) {{
                        const title = lines[0];
                        if (title && !junkRe.test(title) && !seen.has(title) && !title.startsWith('99+')) {{
                            seen.add(title);
                            const a = card.querySelector('a[href]');
                            out.push({{
                                idx, strategy: 'ai_card', jobId: '', title,
                                company: lines[1] || '', location: lines[2] || '',
                                href: a ? a.href : '',
                            }});
                        }}
                        break;
                    }}
                }}
            }});
            return out;
        }}
    """, default=[]) or []


def _open_job(page, card: dict, search_url: str) -> bool:
    """Opens a job posting reliably — recovers back to search_url if stuck on /apply/."""
    href = card.get("href", "")
    job_id = card.get("jobId", "")

    # Prefer direct job view URL when available — never breaks when previous job navigated to /apply/
    if href and "/jobs/view/" in href:
        try:
            page.goto(href, wait_until="domcontentloaded", timeout=20000)
            return True
        except Exception:
            pass

    if job_id:
        try:
            page.goto(f"https://www.linkedin.com/jobs/view/{job_id}/", wait_until="domcontentloaded", timeout=20000)
            return True
        except Exception:
            pass

    # If the previous job navigated away to /apply/, return to search_url first!
    if "/apply" in (page.url or "").lower() or "/jobs/search" not in (page.url or "").lower():
        try:
            page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
            time.sleep(2.5)
        except Exception:
            return False

    title = card.get("title", "")
    if title:
        return bool(safe_evaluate(page, """
            (title) => {
                const target = title.trim().toLowerCase();
                const els = Array.from(document.querySelectorAll('a, [role="button"], strong, span, div'))
                    .filter(el => {
                        const r = el.getBoundingClientRect();
                        return r.width > 40 && r.height > 12 && r.left < window.innerWidth * 0.45;
                    });
                const match = els.find(el => (el.innerText || '').trim().split('\\n')[0].trim().toLowerCase() === target);
                if (match) { match.scrollIntoView({block: 'center'}); match.click(); return true; }
                return false;
            }
        """, arg=title, default=False))
    return False


def run(
    profile: Profile | None = None,
    limit: int | None = None,
    applied_urls: set[str] | None = None,
    applied_pairs: set[tuple[str, str]] | None = None,
) -> list[dict]:
    profile = profile or Profile.load()
    if not portal_has_saved_session(profile, SOURCE, SESSION_FILE):
        print(f"\n[{SOURCE}] No saved session found. Run: python login_capture.py linkedin")
        return []

    if applied_urls is None or applied_pairs is None:
        applied_urls, applied_pairs = logger.load_applied_keys()

    portals_cfg = profile.data.get("portals", {}) or {}
    apply_external = bool(portals_cfg.get("apply_external_career_pages", True))
    skip_dups = bool(portals_cfg.get("skip_already_applied", True))
    max_total = limit if limit is not None else int(profile.stop_after_n_applications)
    timeout_s = int(profile.data.get("human_input_timeout_seconds", 120))
    country_only = str(profile.data.get("country_only") or "").strip()

    applied = 0
    applied_jobs: list[dict] = []
    with sync_playwright() as p:
        context = open_portal_context(p, profile, SOURCE, session_file=SESSION_FILE, slow_mo=150)
        page = context.pages[0] if context.pages else context.new_page()

        for role in profile.target_roles:
            if applied >= max_total:
                break
            loc_param = f"&location={quote_plus(country_only)}" if country_only else ""
            # f_AL=true (Easy Apply), f_E=1,2 (Internship + Entry Level)
            search_url = (
                "https://www.linkedin.com/jobs/search/?keywords="
                + quote_plus(role)
                + loc_param
                + "&f_AL=true&f_E=1%2C2"
            )
            print(f"\n--- Searching LinkedIn: {role} ---")
            try:
                page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                time.sleep(3.5)
            except Exception as e:
                if is_browser_closed_error(e):
                    print(f"Browser window closed — stopping {SOURCE} cleanly.")
                    context.close()
                    return applied_jobs
                print(f"  (navigation error: {e})")
                continue

            stop = page_has_stop_signal(page, login_url_hints=LOGIN_HINTS)
            if stop:
                print(f"STOPPING [{SOURCE}]: {stop}")
                print("  Fix: run `python login_capture.py --fresh linkedin` and sign in inside the Chromium window.")
                record_outcome(profile, SOURCE, "-", "-", "stopped", stop, url=search_url, send_email=False)
                context.close()
                return applied_jobs

            cards = _enumerate_cards(page)
            print(f"Found {len(cards)} LinkedIn job card(s) for '{role}'.")
            if not cards:
                shot = save_debug_screenshot(page, f"linkedin_0cards_{role}", prefix="linkedin")
                print(f"  (Saved debug screenshot + HTML to {shot})")
                continue

            for card in cards:
                if applied >= max_total:
                    break
                title = card.get("title", "")
                company = card.get("company", "")
                location = card.get("location", "")
                href = card.get("href", "")
                if skip_dups and logger.is_already_applied(title, company, href, applied_urls, applied_pairs):
                    continue
                ok, reason = passes_filters(card, profile, role)
                if not ok:
                    record_outcome(profile, SOURCE, title, company, "skipped", reason, url=href, location=location, send_email=False)
                    continue

                try:
                    if not _open_job(page, card, search_url):
                        record_outcome(profile, SOURCE, title, company, "skipped", "could not open job card", url=href, location=location, send_email=False)
                        continue
                    _wait_for_apply_button(page, timeout_ms=7000)

                    result = run_one_application(page, profile, title, company, timeout_s)
                    if result == "applied":
                        applied += 1
                        record_outcome(
                            profile, SOURCE, title, company, "applied", "LinkedIn Easy Apply",
                            url=href or page.url, location=location,
                            applied_urls=applied_urls, applied_pairs=applied_pairs,
                        )
                        applied_jobs.append({"source": SOURCE, "title": title, "company": company, "url": href or page.url})
                        print(f"Applied [linkedin]: {title} @ {company} ({applied} total)")
                    elif apply_external:
                        ext_href = safe_evaluate(page, """
                            () => {
                                const a = document.querySelector('a.jobs-apply-button, a[data-control-name*="apply"]');
                                return a && a.href && !a.href.includes('linkedin.com') ? a.href : '';
                            }
                        """, default="")
                        if ext_href:
                            status, _ = career_page_apply.apply_to_career_url(
                                page, ext_href, profile, title=title, company=company,
                                source="linkedin->career_page", location=location,
                                applied_urls=applied_urls, applied_pairs=applied_pairs,
                            )
                            if status == "applied":
                                applied += 1
                                applied_jobs.append({"source": "linkedin->career_page", "title": title, "company": company, "url": ext_href})
                        else:
                            record_outcome(profile, SOURCE, title, company, "skipped", "no Easy Apply button", url=href, location=location, send_email=False)
                    else:
                        record_outcome(profile, SOURCE, title, company, "skipped", "no Easy Apply button", url=href, location=location, send_email=False)
                except SkipJob as e:
                    record_outcome(profile, SOURCE, title, company, "skipped", str(e), url=href, location=location, send_email=False)
                    print(f"Skipped [linkedin]: {title} @ {company} — {e}")
                except RuntimeError as e:
                    print(f"STOPPING [linkedin]: {e}")
                    record_outcome(profile, SOURCE, title, company, "stopped", str(e), url=href, location=location, send_email=False)
                    context.close()
                    return applied_jobs
                except Exception as e:
                    if is_browser_closed_error(e):
                        print(f"Browser window closed — stopping {SOURCE} cleanly.")
                        context.close()
                        return applied_jobs
                    record_outcome(profile, SOURCE, title, company, "skipped", f"unexpected error: {e}", url=href, location=location, send_email=False)

                time.sleep(profile.pace_seconds_between_actions)

        context.close()

    print(f"\nDone [linkedin]. {applied} applications submitted this run.")
    return applied_jobs


if __name__ == "__main__":
    run()
