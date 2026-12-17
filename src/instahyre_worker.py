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

    @staticmethod
    def _close_apply_modal(page: Page) -> None:
        """Close any open Instahyre opportunity, bulk-apply, or go-premium modal."""
        for _ in range(3):
            closed_any = False
            for sel in (
                "#go-premium-modal a:has-text('No thanks')",
                "#go-premium-modal button:has-text('No thanks')",
                "#go-premium-modal :text('No thanks')",
                "#go-premium-modal .application-modal-close",
                ".application-modal button:has-text('No thanks')",
                ".application-modal button:has-text('Skip')",
                ".application-modal.candidate-apply-modal .application-modal-close",
                ".application-modal .application-modal-close",
                ".back-button-modal-close",
            ):
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible():
                        loc.click(timeout=1500)
                        closed_any = True
                        time.sleep(0.4)
                except Exception:
                    continue
            try:
                page.keyboard.press("Escape")
                time.sleep(0.3)
            except Exception:
                pass
            if not closed_any:
                break

    @staticmethod
    def _wait_for_apply_modal_text(page: Page, timeout_seconds: float = 12.0) -> str:
        """Wait for .candidate-apply-modal to finish loading Angular details and return its JD text."""
        deadline = time.time() + timeout_seconds
        modal = page.locator(".application-modal.candidate-apply-modal").first
        while time.time() < deadline:
            try:
                if modal.count() > 0 and modal.is_visible():
                    txt = (modal.inner_text(timeout=1500) or "").strip()
                    if txt and "hold on, loading" not in txt.lower():
                        return txt
            except Exception:
                pass
            time.sleep(0.5)
        return ""

    def run(self, mode: str = "dry-run", max_jobs: int | None = None) -> dict[str, Any]:
        assert mode in ("dry-run", "live")
        assert self.brain is not None
        paused, reason = self.db.is_worker_paused()
        if paused:
            return {"status": "paused", "reason": reason, "evaluated": 0, "applied": 0}

        limit = max_jobs if max_jobs is not None else (5 if mode == "dry-run" else 30)
        results: list[dict[str, Any]] = []
        evaluated = 0
        applied = 0
        checked_ids_this_run: set[str] = set()

        with sync_playwright() as p:
            ctx = self._launch_context(p, headless=self.headless)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            try:
                page.goto(INSTAHYRE_OPPS_URL, wait_until="load", timeout=45000)
                human_delay(self.min_delay, self.max_delay)
                self._check_gate(page)

                matched_sel = None
                for sel in (".employer-block", "div[ng-repeat*='opp']", ".opportunity-card", "div.card"):
                    try:
                        page.wait_for_selector(sel, state="visible", timeout=22000)
                        if page.locator(sel).count() > 0:
                            matched_sel = sel
                            break
                    except PlaywrightTimeoutError:
                        continue
                if matched_sel is None:
                    self._record_selector_failure(f"No Instahyre opportunity cards matched at {page.url}")
                    return {"status": "failed", "evaluated": 0, "applied": 0}
                self.db.reset_selector_failures()

                # Dynamically re-scan visible cards because Angular removes each card after Apply
                while evaluated < limit:
                    can_apply, _ = self.db.can_apply_today(self.daily_cap)
                    if mode == "live" and not can_apply:
                        break

                    self._close_apply_modal(page)
                    cards = page.locator(matched_sel)
                    cur_count = cards.count()
                    next_target: tuple[Any, str, str, str, str] | None = None

                    for idx in range(min(cur_count, 40)):
                        card = cards.nth(idx)
                        try:
                            card_text = (card.inner_text(timeout=2000) or "").strip()
                        except Exception:
                            continue
                        lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
                        if not lines:
                            continue
                        title = lines[0][:120]
                        company = lines[1][:100] if len(lines) > 1 else "Company"
                        job_id = hashlib.sha1(f"{company}|{title}".encode("utf-8")).hexdigest()[:16]
                        if job_id in checked_ids_this_run:
                            continue
                        if self.db.is_job_seen(job_id, ignore_statuses=() if mode == "dry-run" else ("dry_run",)):
                            checked_ids_this_run.add(job_id)
                            continue
                        next_target = (card, job_id, title, company, card_text)
                        break

                    if next_target is None:
                        break

                    card, job_id, title, company, card_text = next_target
                    checked_ids_this_run.add(job_id)
                    try:
                        card.scroll_into_view_if_needed(timeout=3000)
                    except Exception:
                        pass

                    view_btn = self._first_visible(
                        card,
                        ["button.btn-interested", "a#employer-profile-opportunity", "button:has-text('View job')", "button:has-text('View')", "a:has-text('View')"],
                        timeout_ms=2500,
                    )
                    jd_text = card_text
                    modal_opened = False
                    if view_btn is not None:
                        for click_try in range(2):
                            try:
                                if click_try == 0:
                                    view_btn.click(timeout=5000)
                                else:
                                    alt_link = card.locator("a#employer-profile-opportunity").first
                                    if alt_link.count() > 0:
                                        alt_link.evaluate("el => el.click()")
                                    else:
                                        view_btn.evaluate("el => el.click()")
                                modal_text = self._wait_for_apply_modal_text(page, timeout_seconds=12.0)
                                if modal_text:
                                    jd_text = modal_text
                                    modal_opened = True
                                    break
                            except Exception as exc:
                                logger.debug("Click attempt %d for %s failed: %s", click_try + 1, title, exc)
                                self._close_apply_modal(page)

                    if not modal_opened and view_btn is not None:
                        logger.warning("Could not open .candidate-apply-modal for %s; reloading opportunities page cleanly.", title)
                        page.goto(INSTAHYRE_OPPS_URL, wait_until="load", timeout=45000)
                        try:
                            page.wait_for_selector(matched_sel, state="visible", timeout=22000)
                        except PlaywrightTimeoutError:
                            pass
                        human_delay(2.0, 4.0)
                        continue

                    job_url = page.url or INSTAHYRE_OPPS_URL
                    try:
                        ev = self.brain.evaluate_jd(title, company, "", jd_text, self.profile)
                    except Exception as exc:
                        self.db.log_error("instahyre_gemini", "eval_error", str(exc), job_url)
                        self._close_apply_modal(page)
                        continue
                    evaluated += 1

                    if mode == "dry-run":
                        modal_apply_visible = self._first_visible(
                            page,
                            [
                                ".application-modal.candidate-apply-modal button.btn-primary:has-text('Apply')",
                                ".application-modal.candidate-apply-modal button:has-text('Apply')",
                            ],
                            timeout_ms=1500,
                        ) is not None
                        self.db.record_job(job_id, title, company, job_url, "dry_run", "", ev.match_score, ev.reason, jd_text)
                        results.append({"title": title, "company": company, "score": ev.match_score, "should_apply": ev.should_apply, "apply_btn_ready": modal_apply_visible})
                        self._close_apply_modal(page)
                        continue

                    if not ev.should_apply:
                        self.db.record_job(job_id, title, company, job_url, "skipped_score", "", ev.match_score, ev.reason, jd_text)
                        self._close_apply_modal(page)
                        continue

                    f_inp = page.locator(".application-modal.candidate-apply-modal input[type='file']").first
                    if f_inp.count() > 0:
                        tailored_pdf = self._get_tailored_resume_path(title, company, jd_text)
                        if tailored_pdf and tailored_pdf.exists():
                            try:
                                f_inp.set_input_files(str(tailored_pdf))
                                human_delay(1.0, 2.0)
                            except Exception:
                                pass

                    apply_btn = self._first_visible(
                        page,
                        [
                            ".application-modal.candidate-apply-modal button.btn-primary:has-text('Apply')",
                            ".application-modal.candidate-apply-modal button:has-text('Apply')",
                            "button.new-btn.btn-primary:has-text('Apply')",
                        ],
                        timeout_ms=4000,
                    )
                    if apply_btn is not None:
                        apply_btn.click(timeout=5000)
                        human_delay(2.5, 4.5)
                        self.db.record_job(job_id, title, company, job_url, "applied", "", ev.match_score, ev.reason, jd_text)
                        applied += 1
                        results.append({"title": title, "company": company, "score": ev.match_score, "status": "applied"})
                    else:
                        ext_link = self._first_visible(page, [".application-modal.candidate-apply-modal a:has-text('Apply')"], timeout_ms=800)
                        status_val = "skipped_external" if ext_link is not None else "failed"
                        self.db.record_job(job_id, title, company, job_url, status_val, "", ev.match_score, ev.reason, jd_text)
                        results.append({"title": title, "company": company, "score": ev.match_score, "status": status_val})
                    self._close_apply_modal(page)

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
