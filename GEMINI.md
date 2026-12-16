# GEMINI.md — Instahyre Assistant Rules
1. Always use `google-genai` SDK (`from google import genai`, `from google.genai import types`) with Pydantic JSON outputs.
2. Never automate username/password login; reuse `./data/chrome_profile` from `--login-only`.
3. Upload/attach JD-tailored resumes generated via `../career-ops-assistant/resume_cli.py` whenever file upload is supported.
4. Never commit `.env`, `profile.json`, `*.pdf`, `.venv/`, or `data/`.
