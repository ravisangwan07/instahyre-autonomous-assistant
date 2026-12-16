"""Playwright Instahyre automation worker (--login-only, --dry-run, --live, --resume)."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import random
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from playwright.sync_api import BrowserContext, Page, TimeoutError as PlaywrightTimeoutError, sync_playwright

from src.database import InstahyreDatabase
from src.gemini_brain import GeminiBrain
from src.notifier import Notifier

logger = logging.getLogger("instahyre_worker")
INSTAHYRE_LOGIN_URL = "https://www.instahyre.com/login/"
INSTAHYRE_OPPS_URL = "https://www.instahyre.com/candidate/opportunities/"
INSTAHYRE_PROFILE_URL = "https://www.instahyre.com/candidate/profile/"
DEFAULT_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


class SecurityGateTriggered(RuntimeError):
    pass


class CircuitBreakerTripped(RuntimeError):
    pass


def human_delay(min_s: float = 4.0, max_s: float = 9.0) -> None:
    time.sleep(random.uniform(min_s, max_s))


def load_profile(path: str | Path = "profile.json") -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


class InstahyreWorker:
    def __init__(
        self,
        profile: dict[str, Any],
        db: InstahyreDatabase,
        brain: GeminiBrain | None,
        notifier: Notifier,
        chrome_profile_dir: str | Path = "data/chrome_profile",
        headless: bool = True,
    ) -> None:
        self.profile = profile
        self.db = db
        self.brain = brain
        self.notifier = notifier
        self.chrome_profile_dir = Path(chrome_profile_dir)
        self.chrome_profile_dir.mkdir(parents=True, exist_ok=True)
        self.headless = headless
        limits = profile.get("limits", {})
        self.daily_cap = int(limits.get("instahyre_daily_cap", 20))
        self.min_delay = float(limits.get("min_action_delay_seconds", 4.0))
        self.max_delay = float(limits.get("max_action_delay_seconds", 9.0))
        self.max_selector_failures = int(limits.get("max_consecutive_selector_failures", 3))

    def _launch_context(self, playwright: Any, headless: bool) -> BrowserContext:
        kwargs: dict[str, Any] = {
            "user_data_dir": str(self.chrome_profile_dir),
            "channel": "chromium",
            "headless": headless,
            "user_agent": DEFAULT_USER_AGENT,
            "viewport": {"width": 1366, "height": 860},
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if not Path(playwright.chromium.executable_path).exists():
            cands = sorted(Path.home().glob(".cache/ms-playwright/chromium-*/chrome-linux*/chrome"))
            if cands:
                kwargs["executable_path"] = str(cands[-1])
        return playwright.chromium.launch_persistent_context(**kwargs)

    @staticmethod
    def _first_visible(root: Any, selectors: list[str], timeout_ms: int = 2500) -> Any | None:
        for sel in selectors:
            try:
                loc = root.locator(sel).first
                if loc.count() > 0:
                    loc.wait_for(state="visible", timeout=timeout_ms)
                    return loc
            except Exception:
                continue
        return None

    @staticmethod
    def _get_tailored_resume_path(title: str, company: str, jd_text: str) -> Path | None:
        career_dir = Path(__file__).resolve().parents[2] / "career-ops-assistant"
        py_bin = career_dir / ".venv/bin/python"
        cli = career_dir / "resume_cli.py"
        if not py_bin.exists() or not cli.exists():
            return None
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as tf:
                tf.write(jd_text or title)
                tmp_path = Path(tf.name)
            proc = subprocess.run([str(py_bin), str(cli), "--title", title, "--company", company, "--jd-file", str(tmp_path)], capture_output=True, text=True, timeout=45, check=False)
            if proc.returncode == 0:
                out = Path((proc.stdout or "").strip().splitlines()[-1])
                if out.exists():
                    return out
        except Exception:
            pass
        finally:
            if tmp_path and tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return None

    def _check_gate(self, page: Page) -> None:
        url = (page.url or "").lower()
        title = (page.title() or "").lower()
        if "/login" in url or "verify you are human" in title or "just a moment" in title:
            msg = f"Instahyre login/security gate detected at {page.url}. Run --login-only then --resume."
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("Login / Security Gate", msg)
            raise SecurityGateTriggered(msg)

    def _record_selector_failure(self, reason: str) -> None:
        cnt = self.db.increment_selector_failures(reason)
        if cnt >= self.max_selector_failures:
            msg = f"Paused after {cnt} consecutive selector failures: {reason}"
            self.db.pause_worker(msg)
            self.notifier.send_urgent_alert("Selectors Failed 3x", msg)
            raise CircuitBreakerTripped(msg)

    def login_only(self, timeout_seconds: int = 600) -> None:
        logger.info("Opening Instahyre login at %s", INSTAHYRE_LOGIN_URL)
        with sync_playwright() as p:
            ctx = self._launch_context(p, headless=False)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(INSTAHYRE_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
            print("\n=== MANUAL INSTAHYRE LOGIN ===")
            print("1. Log in manually in the browser window.")
            print("2. Close the browser window once your Instahyre Opportunities page loads.")
            deadline = time.time() + timeout_seconds
            try:
                while time.time() < deadline and not page.is_closed():
                    time.sleep(2)
            except KeyboardInterrupt:
                pass
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass

    def run(self, mode: str = "dry-run", max_jobs: int | None = None) -> dict[str, Any]:
        assert self.brain is not None
        paused, reason = self.db.is_worker_paused()
        if paused:
            return {"status": "paused", "reason": reason}

        limit = max_jobs if max_jobs is not None else (5 if mode == "dry-run" else 30)
        results: list[dict[str, Any]] = []
        evaluated = 0
        applied = 0

        with sync_playwright() as p:
            ctx = self._launch_context(p, headless=self.headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(INSTAHYRE_OPPS_URL, wait_until="domcontentloaded", timeout=45000)
                human_delay(self.min_delay, self.max_delay)
                self._check_gate(page)

                cards = None
                for sel in (".employer-block", "div[ng-repeat*='opp']", ".opportunity-card", "div.card"):
                    try:
                        page.wait_for_selector(sel, timeout=7000)
                        loc = page.locator(sel)
                        if loc.count() > 0:
                            cards = loc
                            break
                    except PlaywrightTimeoutError:
                        continue
                if cards is None:
                    self._record_selector_failure(f"No Instahyre opportunity cards matched at {page.url}")
                    return {"status": "failed", "evaluated": 0, "applied": 0}
                self.db.reset_selector_failures()

                for idx in range(min(cards.count(), 40)):
                    if evaluated >= limit:
                        break
                    can_apply, _ = self.db.can_apply_today(self.daily_cap)
                    if mode == "live" and not can_apply:
                        break

                    card = cards.nth(idx)
                    card_text = (card.inner_text(timeout=2000) or "").strip()
                    lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
                    if not lines:
                        continue
                    title = lines[0][:120]
                    company = lines[1][:100] if len(lines) > 1 else "Company"
                    job_id = hashlib.sha1(f"{company}|{title}".encode("utf-8")).hexdigest()[:16]
                    if self.db.is_job_seen(job_id, ignore_statuses=() if mode == "dry-run" else ("dry_run",)):
                        continue

                    view_btn = self._first_visible(card, ["button:has-text('View')", "a:has-text('View')", "button:has-text('Apply')"], timeout_ms=1500)
                    jd_text = card_text
                    if view_btn is not None:
                        try:
                            view_btn.click(timeout=4000)
                            human_delay(1.5, 3.0)
                            detail = self._first_visible(page, [".job-description", ".opportunity-details", "div[role='dialog']", "main"], timeout_ms=3000)
                            if detail is not None:
                                jd_text = (detail.inner_text(timeout=2000) or card_text).strip()
                        except Exception:
                            pass

                    job_url = page.url or INSTAHYRE_OPPS_URL
                    try:
                        ev = self.brain.evaluate_jd(title, company, "", jd_text, self.profile)
                    except Exception as exc:
                        self.db.log_error("instahyre_gemini", "eval_error", str(exc), job_url)
                        continue
                    evaluated += 1

                    if mode == "dry-run":
                        self.db.record_job(job_id, title, company, job_url, "dry_run", "", ev.match_score, ev.reason, jd_text)
                        results.append({"title": title, "company": company, "score": ev.match_score, "should_apply": ev.should_apply})
                        continue

                    if not ev.should_apply:
                        self.db.record_job(job_id, title, company, job_url, "skipped_score", "", ev.match_score, ev.reason, jd_text)
                        continue

                    tailored_pdf = self._get_tailored_resume_path(title, company, jd_text)
                    f_inp = page.locator("input[type='file']").first
                    if tailored_pdf and tailored_pdf.exists() and f_inp.count() > 0:
                        try:
                            f_inp.set_input_files(str(tailored_pdf))
                            human_delay(1.0, 2.0)
                        except Exception:
                            pass

                    apply_btn = self._first_visible(page, ["button:has-text('Apply')", "button.btn-primary:has-text('Apply')", "a:has-text('Apply')"], timeout_ms=2500)
                    if apply_btn is not None:
                        apply_btn.click()
                        human_delay(2.0, 4.0)
                        self.db.record_job(job_id, title, company, job_url, "applied", "", ev.match_score, ev.reason, jd_text)
                        applied += 1
                    else:
                        self.db.record_job(job_id, title, company, job_url, "skipped_external", "", ev.match_score, ev.reason, jd_text)

                return {"status": "completed", "evaluated": evaluated, "applied": applied, "results": results}
            except (SecurityGateTriggered, CircuitBreakerTripped) as exc:
                return {"status": "paused", "reason": str(exc)}
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Instahyre Autonomous Worker")
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--login-only", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--live", action="store_true")
    g.add_argument("--resume", action="store_true")
    parser.add_argument("--max-jobs", type=int, default=None)
    parser.add_argument("--headed", action="store_true", help="Run visible Chromium window (helpful for Cloudflare)")
    args = parser.parse_args()

    profile = load_profile(os.getenv("PROFILE_PATH", "profile.json"))
    db = InstahyreDatabase(os.getenv("DB_PATH", "data/instahyre.db"))
    notifier = Notifier()
    headless = False if args.headed else (os.getenv("INSTAHYRE_HEADLESS", "true").lower() != "false")

    if args.resume:
        db.resume_worker()
        print("Instahyre worker pause cleared.")
        return
    if args.login_only:
        InstahyreWorker(profile, db, None, notifier, headless=False).login_only()
        return
    w = InstahyreWorker(profile, db, GeminiBrain(), notifier, headless=headless)
    print(json.dumps(w.run("dry-run" if args.dry_run else "live", max_jobs=args.max_jobs), indent=2))


if __name__ == "__main__":
    main()
