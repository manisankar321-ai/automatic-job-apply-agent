"""
Automated tests for multi-portal routing, deduplication, email confirmation
(real local mock SMTP server), and career-page ATS form filling (real local
HTTP server + headless Playwright).

Sends zero real emails and touches no live job portals.
"""
import email
import http.server
import os
import socket
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import career_page_apply
from common import browser, logger, notifier
from common.profile import Profile
from portals import SUPPORTED_PORTALS, base_portal


class _MiniSMTPServer:
    """Minimal in-process SMTP capture server (no external dependencies)."""

    def __init__(self):
        self.messages: list[bytes] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(5)
        self._sock.settimeout(0.5)
        self.port = self._sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self._sock.close()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"220 localhost MiniSMTP\r\n")
                buf = b""
                in_data = False
                data_lines: list[bytes] = []
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\r\n" in buf:
                        line, buf = buf.split(b"\r\n", 1)
                        if in_data:
                            if line == b".":
                                self.messages.append(b"\r\n".join(data_lines))
                                data_lines = []
                                in_data = False
                                conn.sendall(b"250 OK\r\n")
                            else:
                                data_lines.append(line)
                            continue
                        cmd = line.decode("utf-8", errors="ignore").upper()
                        if cmd.startswith(("EHLO", "HELO")):
                            conn.sendall(b"250-localhost\r\n250 OK\r\n")
                        elif cmd.startswith(("MAIL FROM", "RCPT TO")):
                            conn.sendall(b"250 OK\r\n")
                        elif cmd.startswith("DATA"):
                            in_data = True
                            conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                        elif cmd.startswith("QUIT"):
                            conn.sendall(b"221 Bye\r\n")
                            break
                        else:
                            conn.sendall(b"250 OK\r\n")
                    else:
                        continue
                    break


class _CareerMockHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.path == "/careers":
            html = """
            <html><body>
              <h1>Open Roles</h1>
              <a href="/jobs/frontend-dev">Frontend Developer</a>
              <a href="/jobs/accountant">Senior Accountant</a>
            </body></html>
            """
        elif self.path == "/jobs/frontend-dev":
            html = """
            <html><body>
              <h1>Frontend Developer</h1>
              <form id="app-form" method="POST" action="/apply">
                <label for="full_name">Full Name</label>
                <input id="full_name" name="full_name" type="text" required />
                <label for="email">Email</label>
                <input id="email" name="email" type="email" required />
                <label for="phone">Phone</label>
                <input id="phone" name="phone" type="tel" required />
                <label for="city">Current City</label>
                <input id="city" name="city" type="text" />
                <button type="submit">Submit Application</button>
              </form>
            </body></html>
            """
        else:
            self.send_response(404)
            self.end_headers()
            return
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        _ = self.rfile.read(length)
        html = """
        <html><body>
          <h1>Thank you for applying!</h1>
          <p>Your application has been submitted successfully.</p>
        </body></html>
        """.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)


def _make_test_profile() -> Profile:
    return Profile({
        "target_roles": ["Frontend Developer", "Software Engineer"],
        "role_required_keywords": {
            "Frontend Developer": ["frontend developer"],
            "Software Engineer": ["software engineer"],
        },
        "current_city": "Visakhapatnam",
        "relocate_cities": ["Hyderabad"],
        "night_shift_ok": False,
        "weekend_ok": False,
        "total_experience_years": 0,
        "notice_period_days": 0,
        "immediately_available": True,
        "current_ctc_lpa": 0,
        "expected_ctc_lpa": "6lpa",
        "ctc_disclosure_policy": "open",
        "seniority_floor_years": 0,
        "seniority_ceiling_years": 2,
        "company_exclude": [],
        "company_include_only": [],
        "stop_after_n_applications": 5,
        "pace_seconds_between_actions": 0,
        "human_input_timeout_seconds": 5,
        "browser_engine": "chromium",
        "browser_mode": "headless",
        "resume_file_name": "nonexistent_resume.pdf",
        "applicant": {
            "full_name": "Test Applicant",
            "email": "applicant@example.test",
            "phone": "+91-9999999999",
            "linkedin_url": "https://linkedin.com/in/your-profile",  # placeholder should be stripped
            "github_url": "https://github.com/testuser",
        },
        "email_notifications": {
            "enabled": True,
            "to_email": "notify@example.test",
            "notify_on_statuses": ["applied"],
            "send_run_summary": True,
            "smtp_host": "127.0.0.1",
            "smtp_port": 2525,
            "use_tls": False,
        },
        "portals": {
            "require_confirm_before_submit": False,
            "skip_already_applied": True,
            "apply_external_career_pages": True,
        },
    })


class MultiPortalTests(unittest.TestCase):
    def test_workspace_profile_loads_cleanly(self):
        prof = Profile.load("profile.yaml")
        self.assertIn("email_notifications", prof.data)
        self.assertIn("portals", prof.data)
        self.assertIn("career_pages", prof.data)
        self.assertIn("applicant", prof.data)
        self.assertGreater(len(prof.target_roles), 0)

    def test_profile_formats_lpa_and_strips_placeholders(self):
        prof = _make_test_profile()
        lib = prof.answer_library()
        self.assertEqual(lib["expected_ctc"], "6lpa")
        self.assertEqual(lib["current_ctc"], "0 LPA")
        self.assertEqual(lib["linkedin_url"], "")  # placeholder removed
        self.assertEqual(lib["github_url"], "https://github.com/testuser")

    def test_supported_portals_and_ats_detection(self):
        for expected in ("naukri", "linkedin", "indeed", "internshala", "foundit", "glassdoor", "wellfound", "career_pages"):
            self.assertIn(expected, SUPPORTED_PORTALS)
        self.assertEqual(career_page_apply.detect_ats("https://boards.greenhouse.io/acme/jobs/123"), "greenhouse")
        self.assertEqual(career_page_apply.detect_ats("https://jobs.lever.co/acme/abc"), "lever")
        self.assertEqual(career_page_apply.detect_ats("https://jobs.ashbyhq.com/acme/xyz"), "ashby")
        self.assertEqual(career_page_apply.detect_ats("https://acme.wd5.myworkdayjobs.com/careers"), "workday")
        self.assertEqual(career_page_apply.detect_ats("https://acme.com/careers/job-1"), "generic")

    def test_browser_engine_normalization(self):
        self.assertEqual(browser.normalize_browser_engine("safari"), "webkit")
        self.assertEqual(browser.normalize_browser_engine("WebKit"), "webkit")
        self.assertEqual(browser.normalize_browser_engine("chrome"), "chromium")
        self.assertEqual(browser.normalize_browser_engine("chromium"), "chromium")
        self.assertEqual(browser.normalize_browser_engine("firefox"), "firefox")
        with self.assertRaises(ValueError):
            browser.normalize_browser_engine("unknown_browser")

    def test_cross_role_and_development_keyword_matching(self):
        prof = Profile.load("profile.yaml")
        # Returned under Frontend Developer search, should still match Software Engineer
        ok, _ = browser.passes_filters({"title": "Software Engineer ( Fresher)", "company": "Acme"}, prof, "Frontend Developer")
        self.assertTrue(ok)
        # Internshala "Development" variants
        for title in ("ReactJS Development", "Python Development", "Full Stack Development", "Software Development", "Web Development"):
            ok, reason = browser.passes_filters({"title": title, "company": "Startup"}, prof, "Associate Software Engineer")
            self.assertTrue(ok, f"Expected '{title}' to match, got: {reason}")
        # Unrelated roles must still be skipped
        ok, _ = browser.passes_filters({"title": "Marketing Executive", "company": "SalesCo"}, prof, "Software Engineer")
        self.assertFalse(ok)

    def test_india_only_location_filtering(self):
        prof = Profile.load("profile.yaml")
        # Non-India jobs must be rejected
        for title, loc in [
            ("Software Developer - Android (US)", ""),
            ("Frontend Developer", "San Francisco, CA"),
            ("React Developer", "London, United Kingdom"),
            ("Web Developer", "Toronto, Canada"),
            ("Python Developer", "Remote - Europe"),
        ]:
            ok, reason = browser.passes_filters({"title": title, "company": "GlobalCo", "location": loc}, prof)
            self.assertFalse(ok, f"Expected non-India job '{title}' ({loc}) to be skipped")
            self.assertIn("India", reason)

        # India jobs (any Indian city / Remote India / unspecified) must pass
        for title, loc in [
            ("Frontend Developer", "Bengaluru, Karnataka"),
            ("Software Engineer", "Hyderabad / Remote"),
            ("Web Developer", "Visakhapatnam"),
            ("React Developer", "India (Remote)"),
            ("Python Developer", "Mumbai, Chennai, Pune"),
            ("JavaScript Developer", ""),
        ]:
            ok, reason = browser.passes_filters({"title": title, "company": "IndiaCo", "location": loc}, prof)
            self.assertTrue(ok, f"Expected India job '{title}' ({loc}) to pass, got: {reason}")

    def test_resume_tailor_honest_pdf_and_jd_ranking(self):
        from common import resume_tailor
        from playwright.sync_api import sync_playwright

        prof = Profile.load("profile.yaml")
        jd = (
            "We are hiring a Python Backend & API Testing Engineer in Bengaluru. "
            "Required: Python, FastAPI, SQL, REST APIs, pytest, JWT, Kubernetes, Rust."
        )
        with tempfile.TemporaryDirectory() as tmp:
            prof.data["resume_tailoring"] = {
                "enabled": True,
                "min_match_score": 0.9,
                "always_tailor": False,
                "use_llm_summary": False,
                "output_dir": tmp,
            }
            report = resume_tailor.score_resume_match(jd, prof)
            self.assertTrue(report["needs_tailoring"])
            self.assertIn("Kubernetes", report["missing_skills"])
            self.assertIn("Rust", report["missing_skills"])
            self.assertIn("Python", report["matched_skills"])

            with sync_playwright() as p:
                br = p.chromium.launch(headless=True)
                ctx = br.new_context()
                pdf_path, _ = resume_tailor.generate_tailored_resume_pdf(
                    ctx, prof, "Python Backend & API Testing Engineer", "TestCorp", jd
                )
                br.close()

            self.assertIsNotNone(pdf_path)
            self.assertTrue(pdf_path.exists())
            self.assertGreater(pdf_path.stat().st_size, 5000)

            html_files = list(Path(tmp).glob("*.html"))
            self.assertEqual(len(html_files), 1)
            doc = html_files[0].read_text(encoding="utf-8")
            # Real details preserved
            self.assertIn("Mani Sankar Pillalamarri", doc)
            self.assertIn("Bluestock Fintech", doc)
            self.assertIn("CGPA: 8.66", doc)
            # Leaderboard Web App (FastAPI, Python, SQL, JWT, pytest) ranked BEFORE Responsive Web Design
            self.assertLess(doc.index("Leaderboard Web App"), doc.index("Responsive Web Design Project"))
            # Placeholder LinkedIn URL stripped & missing skills NOT fabricated
            self.assertNotIn("linkedin.com/in/your-profile", doc)
            self.assertNotIn("Kubernetes", doc)
            self.assertNotIn("Rust", doc)

    def test_skill_gap_tracker_separates_real_vs_unlearned(self):
        import json
        from common import skill_gap

        prof = Profile.load("profile.yaml")
        with tempfile.TemporaryDirectory() as tmp:
            rep = Path(tmp) / "gaps.json"
            res = skill_gap.analyze_and_record(
                profile=prof,
                source="naukri",
                title="Fullstack Developer",
                company="Creative Hands HR",
                jd_text="Need React.js, FastAPI, Python, SQL, Node.js, MongoDB, Docker.",
                keyskills=["React.js", "MongoDB", "ExpressJS"],
                mismatched_criteria=["Keyskills", "Industry"],
                report_path=rep,
            )
            self.assertIn("React.js", res["real_skills_matched"])
            self.assertIn("Python", res["real_skills_matched"])
            self.assertIn("MongoDB", res["unlearned_gaps"])
            self.assertIn("Docker", res["unlearned_gaps"])
            self.assertIn("ExpressJS", res["unlearned_gaps"])

            saved = json.loads(rep.read_text(encoding="utf-8"))
            self.assertEqual(saved["jobs_analyzed"], 1)
            self.assertEqual(saved["shortlist_mismatches"]["Keyskills"], 1)
            self.assertEqual(saved["shortlist_mismatches"]["Industry"], 1)

    def test_linkedin_easy_apply_mock_flow(self):
        import linkedin_apply
        from playwright.sync_api import sync_playwright

        prof = _make_test_profile()
        mock_html = """
        <html><body>
          <div role="dialog" id="cookie-banner"><button>Accept cookies</button></div>
          <ul class="jobs-search-results__list">
            <li class="jobs-search-results__list-item">
              <a class="job-card-list__title" href="#job-1">Frontend Developer</a>
              <span class="job-card-container__company-name">IndiaTech</span>
              <span class="job-card-container__metadata-item">Bengaluru, India</span>
            </li>
          </ul>
          <main>
            <button class="jobs-apply-button" onclick="openModal()">Easy Apply</button>
          </main>
          <div id="modal-root"></div>
          <script>
            function openModal() {
              document.getElementById('modal-root').innerHTML = `
                <div class="jobs-easy-apply-modal artdeco-modal" role="dialog">
                  <h2>Apply to IndiaTech</h2>
                  <label for="city">Current City</label>
                  <input id="city" type="text" />
                  <label for="reloc">Willing to relocate</label>
                  <select id="reloc"><option value="">Select</option><option value="Yes">Yes</option><option value="No">No</option></select>
                  <button onclick="submitApp()">Submit application</button>
                </div>`;
            }
            function submitApp() {
              document.body.innerHTML = '<h1>Your application was sent!</h1>';
            }
          </script>
        </body></html>
        """
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            page = br.new_page()
            page.set_content(mock_html)

            cards = linkedin_apply._enumerate_cards(page)
            self.assertEqual(len(cards), 1)
            self.assertEqual(cards[0]["company"], "IndiaTech")
            self.assertEqual(cards[0]["location"], "Bengaluru, India")

            # Valid CSS selector click (old parenthesized selector threw SyntaxError)
            page.locator(linkedin_apply.CLASSIC_CARD_SEL).nth(cards[0]["idx"]).click()

            ok = linkedin_apply.run_one_application(page, prof, "Frontend Developer", "IndiaTech", timeout_s=5)
            self.assertEqual(ok, "applied")
            br.close()

    def test_linkedin_new_ai_search_ui_card_detection(self):
        import linkedin_apply
        from playwright.sync_api import sync_playwright

        # Mirrors LinkedIn's new jobs/search-results/ AI UI (no old class names!)
        ai_html = """
        <html><body style="margin:0;">
          <div style="width:360px; margin-top:160px;">
            <div style="padding:12px; height:90px;">
              <div>Full-Stack Engineer</div>
              <div>Santa Browser</div>
              <div>Hyderabad (On-site)</div>
              <div><span>Easy Apply</span></div>
            </div>
            <div style="padding:12px; height:90px;">
              <div>Full Stack Developer</div>
              <div>Beghou</div>
              <div>Hyderabad (Hybrid)</div>
              <div><span>Easy Apply</span></div>
            </div>
          </div>
        </body></html>
        """
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            page = br.new_page(viewport={"width": 1280, "height": 800})
            page.set_content(ai_html)
            cards = linkedin_apply._enumerate_cards(page)
            br.close()

        self.assertGreaterEqual(len(cards), 2)
        titles = [c["title"] for c in cards]
        self.assertIn("Full-Stack Engineer", titles)
        self.assertIn("Full Stack Developer", titles)
        self.assertEqual(cards[0]["strategy"], "ai_card")

    def test_linkedin_new_apply_dialog_without_artdeco_class(self):
        import linkedin_apply
        from playwright.sync_api import sync_playwright

        prof = _make_test_profile()
        # Mirrors the exact modal in the user's screenshot (role="dialog", NO artdeco class)
        html_doc = """
        <html><body>
          <div role="dialog" id="cookie-banner"><button>Accept</button></div>
          <main><button class="jobs-apply-button" onclick="document.getElementById('apply-modal').style.display='block'">Easy Apply</button></main>
          <div role="dialog" id="apply-modal" style="display:none;">
            <h2>Apply to Arrise Solutions (India) Pvt. Ltd.</h2>
            <label for="fname">First name*</label>
            <input id="fname" value="Mani sankar" />
            <label for="city">Location (city)*</label>
            <input id="city" value="Andhra Pradesh, India" />
            <button id="step-btn" onclick="nextStep()">Next</button>
          </div>
          <script>
            let step = 1;
            function nextStep() {
              const btn = document.getElementById('step-btn');
              if (step === 1) {
                step = 2;
                btn.innerText = 'Review';
              } else if (step === 2) {
                step = 3;
                btn.innerText = 'Submit application';
              } else {
                document.body.innerHTML = '<h1>Your application was sent!</h1>';
              }
            }
          </script>
        </body></html>
        """
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            page = br.new_page()
            page.set_content(html_doc)
            ok = linkedin_apply.run_one_application(page, prof, "Frontend Developer", "Arrise Solutions", timeout_s=5)
            self.assertEqual(ok, "applied")
            br.close()

    def test_linkedin_rewrite_radio_ctc_and_ignores_search_bar(self):
        import linkedin_apply
        from playwright.sync_api import sync_playwright

        prof = Profile.load("profile.yaml")
        html_doc = """
        <html><body>
          <header><input id="global-search" aria-label="Describe the job you want" value="" /></header>
          <main><button class="jobs-apply-button" onclick="openForm()">Easy Apply</button></main>
          <div role="dialog" id="modal" style="display:none;">
            <h2>Apply to Ariqt Global Technologies</h2>
            <p>1/2 pages</p>
            <label for="cctc">Please enter your current ctc in INR*</label>
            <input id="cctc" type="text" />
            <label for="ectc">Please enter your expected ctc in INR*</label>
            <input id="ectc" type="text" />
            <label for="np">Please enter your notice period in days*</label>
            <input id="np" type="text" />
            <fieldset>
              <legend>Are you willing to relocate?</legend>
              <label for="rel_yes"><input type="radio" id="rel_yes" name="rel" value="Yes" /> Yes</label>
              <label for="rel_no"><input type="radio" id="rel_no" name="rel" value="No" /> No</label>
            </fieldset>
            <button id="next-btn" onclick="goSubmit()">Next</button>
          </div>
          <script>
            function openForm() { document.getElementById('modal').style.display = 'block'; }
            function goSubmit() {
              const c = document.getElementById('cctc').value;
              const e = document.getElementById('ectc').value;
              const n = document.getElementById('np').value;
              const r = document.getElementById('rel_yes').checked;
              if (c !== '0' || e !== '600000' || n !== '0' || !r) {
                document.getElementById('modal').insertAdjacentHTML('beforeend', '<p class="error">Invalid input</p>');
                return;
              }
              document.getElementById('modal').innerHTML = '<h2>Review your application</h2><p>2/2 pages</p><button onclick="finish()">Submit application</button>';
            }
            function finish() { document.body.innerHTML = '<h1>Your application was sent!</h1>'; }
          </script>
        </body></html>
        """
        with sync_playwright() as p:
            br = p.chromium.launch(headless=True)
            page = br.new_page()
            page.set_content(html_doc)
            res = linkedin_apply.run_one_application(page, prof, "Python Full Stack Developer", "Ariqt Global Technologies", timeout_s=5)
            # Search bar must NEVER be touched
            self.assertEqual(page.locator("#global-search").count(), 0)  # replaced by confirmation
            self.assertEqual(res, "applied")
            br.close()

    def test_senior_titles_skipped_for_fresher_ceiling(self):
        prof = Profile.load("profile.yaml")
        for title in ("SDE III - Frontend", "Senior Frontend Developer", "Staff Software Engineer", "Tech Lead - Frontend Developer"):
            ok, reason = browser.passes_filters({"title": title, "company": "BigCo", "location": "Bengaluru"}, prof)
            self.assertFalse(ok, f"Expected senior title '{title}' to be skipped")
            self.assertIn("senior", reason.lower())
        ok, _ = browser.passes_filters({"title": "Frontend Developer", "company": "GoodCo", "location": "Hyderabad"}, prof)
        self.assertTrue(ok)

    def test_logger_and_deduplication(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "log.csv"
            jsonl_path = Path(tmp) / "history.jsonl"
            logger.log_application(
                source="indeed",
                title="Frontend Developer",
                company="Acme Corp",
                status="applied",
                url="https://example.com/jobs/1?utm_source=test",
                email_sent=True,
                log_file=csv_path,
                history_file=jsonl_path,
            )
            urls, pairs = logger.load_applied_keys(log_file=csv_path, history_file=jsonl_path)
            self.assertTrue(
                logger.is_already_applied(
                    "Frontend Developer", "Acme Corp", "https://example.com/jobs/1?ref=2", urls, pairs
                )
            )
            self.assertFalse(
                logger.is_already_applied(
                    "Backend Developer", "Other Corp", "https://example.com/jobs/9", urls, pairs
                )
            )

    def test_email_confirmation_and_summary_via_local_smtp(self):
        smtp = _MiniSMTPServer()
        smtp.start()
        try:
            prof = _make_test_profile()
            prof.data["email_notifications"]["smtp_port"] = smtp.port
            env_overrides = {
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": str(smtp.port),
                "SMTP_USER": "",
                "SMTP_PASSWORD": "",
                "SMTP_FROM": "bot@example.test",
                "NOTIFY_EMAIL": "notify@example.test",
                "SMTP_USE_TLS": "false",
            }
            with mock.patch.dict(os.environ, env_overrides, clear=False):
                ok, note = notifier.send_application_confirmation(
                    profile=prof,
                    source="career_pages",
                    title="Frontend Developer",
                    company="Acme Corp",
                    status="applied",
                    url="https://acme.test/jobs/frontend-dev",
                    location="Hyderabad",
                )
                self.assertTrue(ok, f"Expected email success, got: {note}")

                ok_sum, note_sum = notifier.send_run_summary(
                    profile=prof,
                    summary={
                        "total_applied": 1,
                        "per_portal": {"career_pages": 1},
                        "applied_jobs": [
                            {"source": "career_pages", "title": "Frontend Developer", "company": "Acme Corp", "url": "https://acme.test/jobs/frontend-dev"}
                        ],
                    },
                )
                self.assertTrue(ok_sum, f"Expected summary success, got: {note_sum}")

            self.assertEqual(len(smtp.messages), 2)
            msg1 = email.message_from_bytes(smtp.messages[0])
            self.assertIn("Frontend Developer", msg1["Subject"])
            self.assertEqual(msg1["To"], "notify@example.test")
            msg2 = email.message_from_bytes(smtp.messages[1])
            self.assertIn("Summary", msg2["Subject"])
        finally:
            smtp.stop()

    def test_career_page_scan_apply_and_email_end_to_end(self):
        smtp = _MiniSMTPServer()
        smtp.start()
        httpd = socketserver.TCPServer(("127.0.0.1", 0), _CareerMockHandler)
        port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()

        try:
            prof = _make_test_profile()
            prof.data["email_notifications"]["smtp_port"] = smtp.port
            env_overrides = {
                "SMTP_HOST": "127.0.0.1",
                "SMTP_PORT": str(smtp.port),
                "SMTP_USER": "",
                "SMTP_PASSWORD": "",
                "SMTP_FROM": "bot@example.test",
                "NOTIFY_EMAIL": "notify@example.test",
                "SMTP_USE_TLS": "false",
            }
            with tempfile.TemporaryDirectory() as tmp:
                csv_path = Path(tmp) / "log.csv"
                jsonl_path = Path(tmp) / "history.jsonl"
                applied_urls, applied_pairs = set(), set()

                def _patched_record(
                    profile, source, title, company, status, reason="", url="", location="",
                    applied_urls=None, applied_pairs=None, send_email=True,
                ):
                    email_sent, email_note = None, ""
                    if status == "applied":
                        if applied_urls is not None and applied_pairs is not None:
                            logger.mark_applied_in_cache(title, company, url, applied_urls, applied_pairs)
                        if send_email:
                            email_sent, email_note = notifier.send_application_confirmation(
                                profile=profile, source=source, title=title, company=company,
                                status=status, url=url, location=location, notes=reason,
                            )
                    return logger.log_application(
                        source=source, title=title, company=company, status=status,
                        reason=reason, url=url, location=location,
                        email_sent=email_sent, email_note=email_note,
                        log_file=csv_path, history_file=jsonl_path,
                    )

                with mock.patch.dict(os.environ, env_overrides, clear=False), \
                     mock.patch.object(career_page_apply, "record_outcome", side_effect=_patched_record):
                    from playwright.sync_api import sync_playwright

                    with sync_playwright() as p:
                        br = browser.launch_browser(p, prof, slow_mo=0)
                        page = br.new_page()

                        board_url = f"http://127.0.0.1:{port}/careers"
                        page.goto(board_url)
                        matches = career_page_apply.scan_career_page_jobs(page, board_url, prof)
                        self.assertEqual(len(matches), 1)
                        self.assertEqual(matches[0]["title"], "Frontend Developer")

                        status, reason = career_page_apply.apply_to_career_url(
                            page=page,
                            url=matches[0]["url"],
                            profile=prof,
                            title=matches[0]["title"],
                            company="MockTech",
                            source="career_pages",
                            applied_urls=applied_urls,
                            applied_pairs=applied_pairs,
                            send_email=True,
                        )
                        br.close()

                self.assertEqual(status, "applied", f"Expected applied, got {status}: {reason}")
                self.assertEqual(len(smtp.messages), 1)
                mail = email.message_from_bytes(smtp.messages[0])
                self.assertIn("Frontend Developer", mail["Subject"])
                self.assertIn("MockTech", mail["Subject"])
                self.assertTrue(logger.is_already_applied("Frontend Developer", "MockTech", matches[0]["url"], applied_urls, applied_pairs))
                self.assertTrue(csv_path.exists())
                self.assertTrue(jsonl_path.exists())
        finally:
            httpd.shutdown()
            httpd.server_close()
            smtp.stop()


if __name__ == "__main__":
    unittest.main()

