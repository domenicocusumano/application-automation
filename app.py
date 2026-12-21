"""
Application Automation — local web UI
Run: uvicorn app:app --reload --port 8000
Then open: http://localhost:8000
"""

import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import List
from docx import Document
from pypdf import PdfReader
from fastapi import FastAPI, HTTPException, UploadFile, File
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse
from pydantic import BaseModel

app = FastAPI()
SCRIPT_DIR = Path(__file__).parent
PROMPT_FILES = {
    "background": "background_prompt.txt",
}
RESUME_EXTENSIONS = (".pdf", ".docx")
BASE_RESUME_DIR = SCRIPT_DIR / "base_resume"
CONFIG_FILE = SCRIPT_DIR / "config.json"
_run_lock = asyncio.Lock()


def find_resume_file():
    """Returns the first .pdf or .docx found in base_resume/, or None."""
    BASE_RESUME_DIR.mkdir(exist_ok=True)
    for ext in RESUME_EXTENSIONS:
        matches = list(BASE_RESUME_DIR.glob(f"*{ext}"))
        if matches:
            return matches[0]
    return None


def extract_docx_text(path):
    doc = Document(path)
    return "\n".join(p.text for p in doc.paragraphs)


def extract_pdf_text(path):
    reader = PdfReader(path)
    return "\n".join(page.extract_text(extraction_mode="layout") or "" for page in reader.pages)


@app.get("/", response_class=HTMLResponse)
async def index():
    return (SCRIPT_DIR / "ui.html").read_text(encoding="utf-8")


@app.get("/prompts/{key}")
async def get_prompt(key: str):
    if key not in PROMPT_FILES:
        raise HTTPException(status_code=404, detail="Unknown prompt key")
    content = (SCRIPT_DIR / PROMPT_FILES[key]).read_text(encoding="utf-8")
    return JSONResponse({"content": content})


class PromptBody(BaseModel):
    content: str


@app.post("/prompts/{key}")
async def save_prompt(key: str, body: PromptBody):
    if key not in PROMPT_FILES:
        raise HTTPException(status_code=404, detail="Unknown prompt key")
    (SCRIPT_DIR / PROMPT_FILES[key]).write_text(body.content, encoding="utf-8")
    return JSONResponse({"ok": True})


@app.get("/resume")
async def get_resume():
    path = find_resume_file()
    if path is None:
        return JSONResponse({"filename": None, "text": ""})
    if path.suffix.lower() == ".docx":
        text = extract_docx_text(path)
    else:
        text = extract_pdf_text(path)
    return JSONResponse({"filename": path.name, "text": text})


@app.post("/resume")
async def upload_resume(file: UploadFile = File(...)):
    ext = Path(file.filename).suffix.lower()
    if ext not in RESUME_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Resume must be a .pdf or .docx file")
    BASE_RESUME_DIR.mkdir(exist_ok=True)
    existing = find_resume_file()
    if existing is not None:
        existing.unlink()
    content = await file.read()
    (BASE_RESUME_DIR / file.filename).write_bytes(content)
    return JSONResponse({"ok": True})


def _read_config():
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


_DEFAULT_SENIORITY_TIERS = [
    "vp", "vice president", "head of", "director",
    "principal", "staff", "lead", "senior", "group",
]
_DEFAULT_TITLE_KEYWORDS: list = []
_DEFAULT_EXCLUDED_TITLES: list = []
_DEFAULT_EXCLUDED_TITLE_WORDS: list = []


@app.get("/config")
async def get_config():
    config = _read_config()
    return JSONResponse({
        "first_name":             config.get("first_name", ""),
        "last_name":              config.get("last_name", ""),
        "score_threshold":        config.get("score_threshold", 5.0),
        "top_applicant":          config.get("top_applicant", False),
        "linkedin_enabled":       config.get("linkedin_enabled", True),
        "linkedin_search_term":   config.get("linkedin_search_term", ""),
        "linkedin_url":           config.get("linkedin_url", ""),
        "builtin_enabled":        config.get("builtin_enabled", False),
        "builtin_url":            config.get("builtin_url", ""),
        "dynamite_enabled":       config.get("dynamite_enabled", False),
        "dynamite_url":           config.get("dynamite_url", ""),
        "indeed_enabled":         config.get("indeed_enabled", False),
        "indeed_url":             config.get("indeed_url", ""),
        "ziprecruiter_enabled":   config.get("ziprecruiter_enabled", False),
        "ziprecruiter_url":       config.get("ziprecruiter_url", ""),
        "title_keywords":         config.get("title_keywords",        _DEFAULT_TITLE_KEYWORDS),
        "excluded_titles":        config.get("excluded_titles",        _DEFAULT_EXCLUDED_TITLES),
        "excluded_title_words":   config.get("excluded_title_words",   _DEFAULT_EXCLUDED_TITLE_WORDS),
        "seniority_tiers":        config.get("seniority_tiers",        _DEFAULT_SENIORITY_TIERS),
        "preferred_locations":    config.get("preferred_locations",    ["remote", "miami"]),
        "salary_minimum":         config.get("salary_minimum", 0),
        "max_candidates":         config.get("max_candidates", 10),
        "google_sheet_url":       config.get("google_sheet_url", ""),
        "scoring_model":          config.get("scoring_model",         "claude-sonnet-5"),
        "resume_model":           config.get("resume_model",          "claude-sonnet-5"),
        "resume_output_format":   config.get("resume_output_format",  "docx"),
    })


class ConfigBody(BaseModel):
    first_name: str = ""
    last_name: str = ""
    score_threshold: float
    top_applicant: bool = False
    linkedin_enabled: bool = True
    linkedin_search_term: str = ""
    linkedin_url: str = ""
    builtin_enabled: bool = False
    builtin_url: str = ""
    dynamite_enabled: bool = False
    dynamite_url: str = ""
    indeed_enabled: bool = False
    indeed_url: str = ""
    ziprecruiter_enabled: bool = False
    ziprecruiter_url: str = ""
    title_keywords: List[str] = []
    excluded_titles: List[str] = []
    excluded_title_words: List[str] = []
    seniority_tiers: List[str] = []
    preferred_locations: List[str] = ["remote", "miami"]
    salary_minimum: float = 0
    max_candidates: int = 10
    google_sheet_url: str = ""
    scoring_model: str = "claude-sonnet-5"
    resume_model: str = "claude-sonnet-5"
    resume_output_format: str = "docx"


@app.post("/config")
async def save_config(body: ConfigBody):
    config = _read_config()
    config["first_name"]           = body.first_name
    config["last_name"]            = body.last_name
    config["score_threshold"]      = body.score_threshold
    config["top_applicant"]        = body.top_applicant
    config["linkedin_enabled"]     = body.linkedin_enabled
    config["linkedin_search_term"] = body.linkedin_search_term
    config["linkedin_url"]         = body.linkedin_url
    config["builtin_enabled"]      = body.builtin_enabled
    config["builtin_url"]          = body.builtin_url
    config["dynamite_enabled"]     = body.dynamite_enabled
    config["dynamite_url"]         = body.dynamite_url
    config["indeed_enabled"]       = body.indeed_enabled
    config["indeed_url"]           = body.indeed_url
    config["ziprecruiter_enabled"] = body.ziprecruiter_enabled
    config["ziprecruiter_url"]     = body.ziprecruiter_url
    config["title_keywords"]       = body.title_keywords
    config["excluded_titles"]      = body.excluded_titles
    config["excluded_title_words"] = body.excluded_title_words
    config["seniority_tiers"]      = body.seniority_tiers
    config["preferred_locations"]  = body.preferred_locations
    config["salary_minimum"]       = body.salary_minimum
    config["max_candidates"]       = body.max_candidates
    config["google_sheet_url"]     = body.google_sheet_url
    config["scoring_model"]        = body.scoring_model
    config["resume_model"]         = body.resume_model
    config["resume_output_format"] = body.resume_output_format
    CONFIG_FILE.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return JSONResponse({"ok": True})


@app.get("/check-session")
async def check_session():
    from job_scraper import check_linkedin_session
    valid, reason = check_linkedin_session()
    return JSONResponse({"valid": valid, "reason": reason})


@app.get("/check-builtin-session")
async def check_builtin_session():
    from builtin_scraper import check_builtin_session as _check
    valid, reason = _check()
    return JSONResponse({"valid": valid, "reason": reason})


@app.get("/check-indeed-session")
async def check_indeed_session():
    from indeed_scraper import check_indeed_session as _check
    valid, reason = _check()
    return JSONResponse({"valid": valid, "reason": reason})


@app.get("/check-ziprecruiter-session")
async def check_ziprecruiter_session():
    from ziprecruiter_scraper import check_ziprecruiter_session as _check
    valid, reason = _check()
    return JSONResponse({"valid": valid, "reason": reason})


_relogin_lock = asyncio.Lock()
_relogin_builtin_lock = asyncio.Lock()
_relogin_indeed_lock = asyncio.Lock()
_relogin_ziprecruiter_lock = asyncio.Lock()
_verify_builtin_lock = asyncio.Lock()


def _relogin_stream(script_name: str, lock: asyncio.Lock):
    async def stream():
        if lock.locked():
            yield "data: Re-login already in progress.\n\n"
            return
        async with lock:
            proc = await asyncio.create_subprocess_exec(
                "python3", "-u", script_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(SCRIPT_DIR),
            )
            async for line in proc.stdout:
                text = line.decode(errors="replace").rstrip()
                yield f"data: {text}\n\n"
            await proc.wait()
            yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/relogin")
async def relogin():
    return _relogin_stream("relogin.py", _relogin_lock)


@app.get("/relogin-builtin")
async def relogin_builtin():
    return _relogin_stream("relogin_builtin.py", _relogin_builtin_lock)


@app.get("/relogin-indeed")
async def relogin_indeed():
    return _relogin_stream("relogin_indeed.py", _relogin_indeed_lock)


@app.get("/relogin-ziprecruiter")
async def relogin_ziprecruiter():
    return _relogin_stream("relogin_ziprecruiter.py", _relogin_ziprecruiter_lock)


@app.get("/verify-builtin")
async def verify_builtin():
    # Reuses the same visible-browser subprocess+SSE plumbing as relogin — it
    # opens a window, streams progress, and saves builtin_session.json on exit.
    return _relogin_stream("verify_builtin.py", _verify_builtin_lock)


_pipeline_proc = None


@app.post("/cancel")
async def cancel_pipeline():
    global _pipeline_proc
    if _pipeline_proc and _pipeline_proc.returncode is None:
        _pipeline_proc.terminate()
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "reason": "No pipeline running"})


@app.get("/run")
async def run_pipeline():
    global _pipeline_proc

    async def stream():
        global _pipeline_proc
        if _run_lock.locked():
            yield "data: Pipeline is already running.\n\n"
            return
        async with _run_lock:
            config = _read_config()
            # Every enabled source runs in turn. Each one's candidates count
            # against the shared max_candidates budget, so later sources only
            # run (and only ask for) whatever the earlier ones left over.
            sources = []
            if config.get("linkedin_enabled", True):
                sources.append(("LinkedIn", ["python3", "-u", "job_scraper.py", "--resume"]))
            if config.get("builtin_enabled", False):
                sources.append(("Built-in", ["python3", "-u", "builtin_scraper.py"]))
            if config.get("dynamite_enabled", False):
                sources.append(("Dynamite", ["python3", "-u", "dynamite_scraper.py"]))
            if config.get("indeed_enabled", False):
                sources.append(("Indeed", ["python3", "-u", "indeed_scraper.py"]))
            if config.get("ziprecruiter_enabled", False):
                sources.append(("ZipRecruiter", ["python3", "-u", "ziprecruiter_scraper.py"]))
            if not sources:
                sources.append(("LinkedIn", ["python3", "-u", "job_scraper.py", "--resume"]))

            total_target = int(config.get("max_candidates") or 10)
            remaining = total_target
            code = 0
            run_id = os.getpid() * 1000 + int(time.time()) % 1000
            out_files = []
            try:
                for idx, (name, cmd) in enumerate(sources):
                    if remaining <= 0:
                        yield f"data: Target of {total_target} candidates reached — skipping {name} and any remaining sources.\n\n"
                        break
                    if len(sources) > 1:
                        yield f"data: ══ Source {idx + 1}/{len(sources)}: {name} (up to {remaining} more candidates) ══\n\n"
                    out_file = str(Path(tempfile.gettempdir()) / f"candidates_{run_id}_{idx}.json")
                    out_files.append(out_file)
                    env = {**os.environ, "MAX_CANDIDATES_OVERRIDE": str(remaining),
                           "COLLECT_ONLY_FILE": out_file}
                    # start_new_session=True puts this subprocess (and everything it
                    # spawns, e.g. Playwright's browser) in its own process group,
                    # detached from uvicorn's — so /cancel's terminate() below reliably
                    # kills the whole scraper run without depending on signal
                    # propagation through the server process.
                    _pipeline_proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=str(SCRIPT_DIR),
                        env=env,
                        start_new_session=True,
                    )
                    collected = 0
                    async for line in _pipeline_proc.stdout:
                        text = line.decode(errors="replace").rstrip()
                        m = re.search(r"(?:Candidates collected|Total filtered candidates):\s*(\d+)", text)
                        if m:
                            collected = int(m.group(1))
                        yield f"data: {text}\n\n"
                    await _pipeline_proc.wait()
                    code = _pipeline_proc.returncode
                    remaining -= collected
                    if code != 0:
                        # Cancelled or crashed — don't carry on to other sources.
                        if len(sources) > 1:
                            yield f"data: {name} exited with code {code} — stopping.\n\n"
                        break
                if code == 0 and out_files:
                    yield "data: \n\n"
                    yield "data: ══ All sources scraped — scoring and building resumes for the combined list ══\n\n"
                    _pipeline_proc = await asyncio.create_subprocess_exec(
                        "python3", "-u", "run_collected.py", *out_files,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.STDOUT,
                        cwd=str(SCRIPT_DIR),
                        start_new_session=True,
                    )
                    async for line in _pipeline_proc.stdout:
                        yield f"data: {line.decode(errors='replace').rstrip()}\n\n"
                    await _pipeline_proc.wait()
                    code = _pipeline_proc.returncode
                yield f"data: \n\n"
                yield f"data: ── Process exited with code {code} ──\n\n"
                yield "data: [DONE]\n\n"
            finally:
                # If the client disconnects mid-run, this generator is torn down
                # via GeneratorExit right here, before the subprocess finishes on
                # its own. Without this, the scraper kept running as an orphan
                # (still scoring/writing to the sheet) while _run_lock was
                # released — letting a second Run click start an overlapping
                # pass over the same candidates and write duplicate rows.
                if _pipeline_proc is not None and _pipeline_proc.returncode is None:
                    _pipeline_proc.terminate()
                _pipeline_proc = None
                for f in out_files:
                    try:
                        os.remove(f)
                    except OSError:
                        pass

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/manual-upload")
async def manual_upload(url: str, skip_scoring: bool = False):
    global _pipeline_proc

    async def stream():
        global _pipeline_proc
        # One URL per line, or comma/whitespace separated.
        urls = [u for u in re.split(r"[\s,]+", url) if u]
        if not urls:
            yield "data: [Manual] ERROR: No URL provided.\n\n"
            yield "data: [DONE]\n\n"
            return
        if _run_lock.locked():
            yield "data: Pipeline is already running.\n\n"
            return
        # Shares _run_lock/_pipeline_proc with /run — a manual upload and a
        # full scraper pass both end up in resume_pipeline.run_pipeline(),
        # writing to the same sheet with the same already-applied dedup
        # check, so they can't safely run concurrently either.
        async with _run_lock:
            # All URLs go to one manual_scraper run: it reads each in order,
            # then hands the whole list to a single pipeline pass, so the log
            # numbers jobs [1/N]..[N/N] and ends with one summary table.
            _pipeline_proc = await asyncio.create_subprocess_exec(
                "python3", "-u", "manual_scraper.py", *urls,
                *(["--skip-scoring"] if skip_scoring else []),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=str(SCRIPT_DIR),
                start_new_session=True,
            )
            try:
                async for line in _pipeline_proc.stdout:
                    text = line.decode(errors="replace").rstrip()
                    yield f"data: {text}\n\n"
                await _pipeline_proc.wait()
                code = _pipeline_proc.returncode
                yield f"data: \n\n"
                yield f"data: ── Process exited with code {code} ──\n\n"
                yield "data: [DONE]\n\n"
            finally:
                if _pipeline_proc and _pipeline_proc.returncode is None:
                    _pipeline_proc.terminate()
                _pipeline_proc = None

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
