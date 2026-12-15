"""
PPT Master Web Server — FastAPI REST + WebSocket.

Endpoints:
  GET    /                          Serve the SPA (web/static/index.html)
  GET    /jobs                      List all completed jobs (Library tab)
  POST   /jobs                      Create a new generation job
  GET    /jobs/{job_id}             Get job status + metadata
  DELETE /jobs/{job_id}             Delete a job and its project directory
  WS     /ws/{job_id}               Real-time log + event stream
  POST   /jobs/{job_id}/confirm     Submit Eight Confirmations result
  GET    /jobs/{job_id}/slides/{n}  Serve SVG thumbnail for slide N
  GET    /jobs/{job_id}/download    On-demand PPTX export (runs svg_to_pptx.py, then streams)
  POST   /jobs/{job_id}/export      Generate PPTX on-demand from SVG files
  GET    /static/{path}             Serve static files
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

import aiofiles
from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import slide_subagent
from .agent_runner import run_job
from .job_store import JobStore, log_event_is_stale
from .tools import ToolContext

app = FastAPI(title="PPT Master", version="1.0.0")

REPO_ROOT = Path("/app")
STATIC_DIR = Path(__file__).parent / "static"
UPLOADS_DIR = REPO_ROOT / "projects" / "uploads"
EXAMPLES_DIR = REPO_ROOT / "examples"

UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

store = JobStore()

# Serve static files
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ── SPA root ──────────────────────────────────────────────────────────────────


@app.get("/", response_class=HTMLResponse)
async def serve_spa():
    index = STATIC_DIR / "index.html"
    return HTMLResponse(content=index.read_text(encoding="utf-8"))


# ── Job creation ──────────────────────────────────────────────────────────────


@app.get("/jobs")
async def list_jobs():
    """Return all completed jobs with metadata for the Library tab."""
    jobs = store.list_jobs()
    return JSONResponse(jobs)


@app.get("/examples")
async def list_examples():
    """Return synthetic job entries for all example decks in /app/examples/."""
    examples = store.list_examples()
    return JSONResponse(examples)


_ALLOWED_ICON_LIBRARY_PREFS: set[str] = {
    "",
    "tabler-outline",
    "tabler-filled",
    "chunk-filled",
    "phosphor-duotone",
    "simple-icons",
    "none",
}


@app.post("/jobs")
async def create_job(
    topic: str = Form(...),
    canvas_format: str = Form(default="ppt169"),
    model: str = Form(default="gemini-4-hydrogen-long"),
    files: list[UploadFile] = File(default=[]),
    theme: str = Form(default="none"),
    slide_count_pref: str = Form(default=""),
    image_usage_pref: str = Form(default=""),
    auto_confirm: str = Form(default="false"),
    editable_charts_tables: str = Form(default="false"),
    cutout_images: str = Form(default="false"),
    native_hyperlinks: str = Form(default="false"),
    icon_library_pref: str = Form(default=""),
):
    """Create a new PPT generation job."""
    editable_ct_bool = editable_charts_tables.strip().lower() == "true"
    cutout_images_bool = cutout_images.strip().lower() == "true"
    native_hyperlinks_bool = native_hyperlinks.strip().lower() == "true"
    icon_pref = icon_library_pref.strip()
    if icon_pref not in _ALLOWED_ICON_LIBRARY_PREFS:
        icon_pref = ""

    job_id = store.create_job(topic=topic, model=model, native_charts_tables=editable_ct_bool)

    # Save uploaded files
    uploaded_files = []
    for upload in files:
        if upload.filename:
            dest = UPLOADS_DIR / job_id / upload.filename
            dest.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(dest, "wb") as f:
                content = await upload.read()
                await f.write(content)
            uploaded_files.append(
                {
                    "path": str(dest),
                    "type": upload.content_type or "application/octet-stream",
                    "name": upload.filename,
                }
            )

    # Launch agent as background task
    asyncio.create_task(
        run_job(
            job_id=job_id,
            topic=topic,
            canvas_format=canvas_format,
            model=model,
            uploaded_files=uploaded_files,
            store=store,
            theme=theme,
            slide_count_pref=slide_count_pref,
            image_usage_pref=image_usage_pref,
            auto_confirm=auto_confirm.strip().lower() == "true",
            editable_charts_tables=editable_ct_bool,
            cutout_images=cutout_images_bool,
            native_hyperlinks=native_hyperlinks_bool,
            icon_library_pref=icon_pref,
        )
    )

    return JSONResponse({"job_id": job_id, "status": "queued"})


# ── Job deletion ──────────────────────────────────────────────────────────────


@app.delete("/jobs/{job_id}")
async def delete_job(job_id: str):
    """Delete a job: remove project directory from disk (if present) and DB row."""
    job = store.get_job(job_id)
    if job is None:
        # Try treating job_id as a project directory name (synthetic orphan entry).
        # Signal cancellation even for orphan entries — the cancel event may exist
        # if the job was recently running before the DB row was cleaned up.
        store.cancel_job(job_id)
        orphan_dir = REPO_ROOT / "projects" / job_id
        if orphan_dir.is_dir():
            shutil.rmtree(orphan_dir, ignore_errors=True)
            return JSONResponse({"ok": True})
        raise HTTPException(status_code=404, detail="Job not found")

    # Signal the agent loop to stop on its next iteration before touching disk.
    store.cancel_job(job_id)

    # Remove project directory if it exists
    project_path = job.get("project_path")
    if project_path:
        proj_dir = Path(project_path)
        # Remap Docker-internal /app/projects/... to the actual mount point when
        # running outside Docker (e.g. tests on host).
        if not proj_dir.exists() and proj_dir.parts[:3] == ("/", "app", "projects"):
            proj_dir = REPO_ROOT / "projects" / proj_dir.name
        if proj_dir.exists():
            shutil.rmtree(proj_dir, ignore_errors=True)

    store.delete_job(job_id)
    store.cleanup(job_id)
    return JSONResponse({"ok": True})


# ── Job status ────────────────────────────────────────────────────────────────


@app.get("/jobs/{job_id}")
async def get_job(job_id: str):
    job = store.get_job(job_id)
    if job is not None:
        # Don't return the full log in the status endpoint (can be huge)
        job_summary = {k: v for k, v in job.items() if k != "log"}
        if job_summary.get("status") == "done" and "download_url" not in job_summary:
            job_summary["download_url"] = f"/jobs/{job_id}/download"
        job_summary["is_example"] = False
        return JSONResponse(job_summary)

    # Fallback 1: orphan project directory (synthetic entry, not in DB)
    is_example = False
    proj_dir = REPO_ROOT / "projects" / job_id
    if not proj_dir.is_dir():
        # Fallback 2: example directory
        proj_dir = EXAMPLES_DIR / job_id
        is_example = True
    if not proj_dir.is_dir():
        raise HTTPException(status_code=404, detail="Job not found")

    # Build a synthetic job summary from the directory
    svg_dir = proj_dir / "svg_output"
    if not svg_dir.is_dir():
        svg_dir = proj_dir / "svg_final"
    slide_count = len(list(svg_dir.glob("*.svg"))) if svg_dir.is_dir() else 0

    name = proj_dir.name
    name = re.sub(r"^ppt\d+_", "", name)
    topic = name.replace("_", " ")

    return JSONResponse(
        {
            "id": job_id,
            "status": "done",
            "topic": topic,
            "model": None,
            "project_path": str(proj_dir),
            "slide_count": slide_count,
            "native_charts_tables": False,
            "duration_seconds": None,
            "download_url": f"/jobs/{job_id}/download",
            "synthetic": True,
            "is_example": is_example,
        }
    )


# ── WebSocket log stream ──────────────────────────────────────────────────────


@app.websocket("/ws/{job_id}")
async def websocket_endpoint(websocket: WebSocket, job_id: str):
    await websocket.accept()
    job = store.get_job(job_id)
    if job is None:
        await websocket.send_text(json.dumps({"type": "error", "message": "Job not found"}))
        await websocket.close()
        return

    # Send existing log first (catch-up for reconnects)
    snapshot_len = 0
    if job["log"]:
        snapshot_len = len(job["log"])  # take len BEFORE the await below
        await websocket.send_text(json.dumps({"type": "log", "text": job["log"]}))

    # Stream new events
    try:
        while True:
            event = await store.get_next_event(job_id)
            if event is None:
                # Timeout — check if job is done
                current = store.get_job(job_id)
                if current and current["status"] in ("done", "error"):
                    break
                continue
            # Skip log events already contained in the snapshot (fixes duplicate initial lines)
            if log_event_is_stale(event, snapshot_len):
                continue
            # Track slide count for the Library tab
            if event.get("type") == "slide_ready" and not event.get("regenerated"):
                store.increment_slide_count(job_id)
            await websocket.send_text(json.dumps(event))
            if event.get("type") in ("job_done", "error"):
                break
    except WebSocketDisconnect:
        pass
    finally:
        await websocket.close()


# ── Eight Confirmations submit ────────────────────────────────────────────────


@app.post("/jobs/{job_id}/confirm")
async def submit_confirm(job_id: str, body: dict):
    job = store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] != "confirm_pending":
        raise HTTPException(status_code=409, detail=f"Job is not awaiting confirmation (status: {job['status']})")
    store.submit_confirm(job_id, body)
    return JSONResponse({"ok": True})


# ── SVG slide thumbnail ───────────────────────────────────────────────────────


_MIME_BY_EXT: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}

# Matches href="..." or xlink:href="..." where the value is a local path
_HREF_RE = re.compile(
    r'((?:xlink:)?href=")([^"]+)(")',
    re.IGNORECASE,
)


def _inline_svg_images(svg_text: str, svg_dir: Path) -> str:
    """Replace local file href/xlink:href references with base64 data URIs."""

    def _replace(m: re.Match) -> str:
        prefix, path_val, suffix = m.group(1), m.group(2), m.group(3)
        # Skip already-inlined or remote references
        if path_val.startswith(("data:", "http://", "https://", "#")):
            return m.group(0)
        # Resolve relative to the SVG's own directory
        resolved = (svg_dir / path_val).resolve()
        if not resolved.exists():
            return m.group(0)
        ext = resolved.suffix.lower()
        mime = _MIME_BY_EXT.get(ext) or (mimetypes.guess_type(str(resolved))[0] or "application/octet-stream")
        encoded = base64.b64encode(resolved.read_bytes()).decode("ascii")
        return f"{prefix}data:{mime};base64,{encoded}{suffix}"

    return _HREF_RE.sub(_replace, svg_text)


@app.get("/jobs/{job_id}/slides/{slide_number}")
async def get_slide(job_id: str, slide_number: int):
    """Serve the SVG file for a given slide number, with images inlined as data URIs.

    Falls back to treating job_id as a project directory name under /app/projects/,
    then under /app/examples/, when the job is not found in the DB.
    """
    job = store.get_job(job_id)

    if job is not None:
        project_path = job.get("project_path")
        if not project_path:
            raise HTTPException(status_code=404, detail="Project path not set yet")
        proj_dir = Path(project_path)
    else:
        # Fallback 1: orphan project directory
        proj_dir = REPO_ROOT / "projects" / job_id
        if not proj_dir.is_dir():
            # Fallback 2: example directory
            proj_dir = EXAMPLES_DIR / job_id
        if not proj_dir.is_dir():
            raise HTTPException(status_code=404, detail="Job not found")

    svg_dir = proj_dir / "svg_output"
    if not svg_dir.exists():
        svg_dir = proj_dir / "svg_final"
    if not svg_dir.exists():
        raise HTTPException(status_code=404, detail="No SVG slides found for this job")

    # Find the Nth SVG (sorted alphabetically)
    svgs = sorted(svg_dir.glob("*.svg"))
    if slide_number < 1 or slide_number > len(svgs):
        raise HTTPException(status_code=404, detail=f"Slide {slide_number} not found")

    svg_file = svgs[slide_number - 1]
    svg_text = svg_file.read_text(encoding="utf-8")
    svg_text = _inline_svg_images(svg_text, svg_file.parent)
    return Response(content=svg_text, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


# ── Per-slide prompt editing ──────────────────────────────────────────────────


class _SilentEditStore:
    """No-op store adapter for post-generation slide edits so generation logs/WS are untouched."""

    def __init__(self, inner: Any):
        self._inner = inner

    def is_cancelled(self, job_id: str) -> bool:
        return False

    def get_confirm_result(self, job_id: str) -> Any:
        return self._inner.get_confirm_result(job_id)

    def set_project_path(self, job_id: str, p: str) -> None:
        return None

    async def append_log(self, job_id: str, text: str) -> None:
        return None

    async def push_event(self, job_id: str, event: dict) -> None:
        return None


_slide_edit_locks: dict[tuple[str, int], asyncio.Lock] = {}


class SlideEditRequest(BaseModel):
    prompt: str
    model: Optional[str] = None


@app.post("/jobs/{job_id}/slides/{slide_number}/edit")
async def edit_slide(job_id: str, slide_number: int, body: SlideEditRequest):
    """Apply a surgical user prompt edit to a single slide SVG."""
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Edit prompt cannot be empty")
    if len(prompt) > 4000:
        raise HTTPException(status_code=400, detail="Edit prompt is too long (max 4000 chars)")

    job = store.get_job(job_id)
    proj_dir = _resolve_proj_dir(job_id)

    resolved_proj = proj_dir.resolve()
    examples_root = EXAMPLES_DIR.resolve()
    projects_root = (REPO_ROOT / "projects").resolve()
    if resolved_proj.is_relative_to(examples_root) or not resolved_proj.is_relative_to(projects_root):
        raise HTTPException(status_code=403, detail="Example decks are read-only and cannot be edited")

    if job is not None and job.get("status") != "done":
        raise HTTPException(
            status_code=409,
            detail="Slide editing is only available after the presentation finishes generating",
        )

    svg_dir = proj_dir / "svg_output"
    if not svg_dir.exists():
        svg_dir = proj_dir / "svg_final"
    if not svg_dir.exists():
        raise HTTPException(status_code=404, detail="No SVG slides found for this job")

    svgs = sorted(svg_dir.glob("*.svg"))
    if slide_number < 1 or slide_number > len(svgs):
        raise HTTPException(status_code=404, detail=f"Slide {slide_number} not found")
    svg_file = svgs[slide_number - 1]

    lock = _slide_edit_locks.setdefault((job_id, slide_number), asyncio.Lock())
    if lock.locked():
        raise HTTPException(status_code=409, detail="An edit is already in progress for this slide")

    from openai import AsyncOpenAI

    async with lock:
        agent_api_key = os.environ.get("AGENT_API_KEY") or os.environ.get("OPENAI_API_KEY", "")
        agent_base_url = os.environ.get("AGENT_BASE_URL") or os.environ.get("OPENAI_BASE_URL", "")
        client = AsyncOpenAI(
            api_key=agent_api_key,
            base_url=agent_base_url,
            default_headers={"User-Agent": "ppt-master/1.0"},
        )
        model = (
            body.model
            or (job.get("model") if job else None)
            or os.environ.get("AGENT_MODEL", "gemini-4-hydrogen-long")
        )
        ctx = ToolContext(
            client=client,
            model=model,
            slide_model=os.environ.get("SLIDE_SUBAGENT_MODEL") or None,
        )
        res = await slide_subagent.edit_slide_svg(
            proj_dir,
            slide_number,
            prompt,
            filename=svg_file.name,
            job_id=job_id,
            store=_SilentEditStore(store),
            ctx=ctx,
        )

    if res.get("status") == "failed":
        raise HTTPException(status_code=500, detail=res.get("error", "Slide edit failed"))

    ts = int(time.time() * 1000)
    return {
        "status": res["status"],
        "slide_number": slide_number,
        "url": f"/jobs/{job_id}/slides/{slide_number}?t={ts}",
        "updated_at": ts,
        "quality": res.get("quality", {"errors": 0, "warnings": 0}),
        "corrected": bool(res.get("corrected")),
        **({"errors": res["errors"]} if res.get("errors") else {}),
    }


# ── Debug endpoint ────────────────────────────────────────────────────────────


@app.get("/debug/test-llm")
async def debug_test_llm():
    """
    Test the LLM connection with a minimal request (no tools, no system prompt).
    Returns the raw response or error for debugging.
    """
    import traceback
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        api_key=os.environ.get("OPENAI_API_KEY", ""),
        base_url=os.environ.get("AGENT_BASE_URL", os.environ.get("OPENAI_BASE_URL", "")),
    )
    model = os.environ.get("AGENT_MODEL", "gemini-4-hydrogen-long")

    results = {}

    # Test 1: Minimal call — no tools, no system, just one user message
    try:
        resp = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say hello in one word."}],
            max_tokens=10,
        )
        results["test1_no_tools"] = {
            "status": "ok",
            "content": resp.choices[0].message.content,
        }
    except Exception as exc:
        results["test1_no_tools"] = {
            "status": "error",
            "error": str(exc),
            "type": type(exc).__name__,
            "traceback": traceback.format_exc()[-500:],
        }

    # Test 2: With tools
    try:
        resp2 = await client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "Say hello in one word."}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "say_hello",
                        "description": "Say hello",
                        "parameters": {"type": "object", "properties": {}, "required": []},
                    },
                }
            ],
            tool_choice="none",
            max_tokens=10,
        )
        results["test2_with_tools"] = {
            "status": "ok",
            "content": resp2.choices[0].message.content,
        }
    except Exception as exc:
        results["test2_with_tools"] = {
            "status": "error",
            "error": str(exc),
            "type": type(exc).__name__,
        }

    # Test 3: With system prompt
    try:
        resp3 = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": "You are a helpful assistant."},
                {"role": "user", "content": "Say hello in one word."},
            ],
            max_tokens=10,
        )
        results["test3_with_system"] = {
            "status": "ok",
            "content": resp3.choices[0].message.content,
        }
    except Exception as exc:
        results["test3_with_system"] = {
            "status": "error",
            "error": str(exc),
            "type": type(exc).__name__,
        }

    # Config info (mask key)
    api_key = os.environ.get("OPENAI_API_KEY", "")
    results["config"] = {
        "model": model,
        "base_url": os.environ.get("AGENT_BASE_URL", os.environ.get("OPENAI_BASE_URL", "")),
        "api_key_prefix": api_key[:8] + "..." if len(api_key) > 8 else "(empty)",
        "api_key_length": len(api_key),
    }

    return JSONResponse(results)


# ── PPTX download (on-demand) ─────────────────────────────────────────────────


def _resolve_proj_dir(job_id: str) -> Path:
    """Resolve the project directory for a job, raising HTTPException on failure.

    Resolution order:
    1. DB job row → project_path (with Docker-internal path remap)
    2. /app/projects/{job_id}  (orphan project directories)
    3. /app/examples/{job_id}  (example decks)
    """
    job = store.get_job(job_id)
    if job is not None:
        project_path_str = job.get("project_path")
        if not project_path_str:
            raise HTTPException(status_code=404, detail="Project path not set for this job")
        proj_dir = Path(project_path_str)
        # Remap Docker-internal /app/projects/... to the actual mount point when
        # running outside Docker (e.g. tests on host).
        if not proj_dir.exists() and proj_dir.parts[:3] == ("/", "app", "projects"):
            proj_dir = REPO_ROOT / "projects" / proj_dir.name
    else:
        # Fallback 1: orphan project directory
        proj_dir = REPO_ROOT / "projects" / job_id
        if not proj_dir.is_dir():
            # Fallback 2: example directory
            proj_dir = EXAMPLES_DIR / job_id

    if not proj_dir.is_dir():
        raise HTTPException(status_code=404, detail=f"Project directory not found: {proj_dir}")
    return proj_dir


def _is_legacy_pre_v7_project(proj_dir: Path) -> bool:
    """Detect pre-v7.1.0 projects (no spec-lock/v1 header or no spec_lock.md)."""
    lock_file = proj_dir / "spec_lock.md"
    if not lock_file.is_file():
        return True
    try:
        head = lock_file.read_text(encoding="utf-8", errors="replace")[:300]
    except OSError:
        return True
    return "ppt-master-schema: spec-lock/v1" not in head


def _reconcile_pending_image_statuses(proj_dir: Path) -> None:
    """Update stale `Pending` rows in design_spec.md §VIII when image files exist on disk."""
    spec_path = proj_dir / "design_spec.md"
    images_dir = proj_dir / "images"
    if not spec_path.is_file() or not images_dir.is_dir():
        return
    text = spec_path.read_text(encoding="utf-8", errors="replace")
    section_match = re.search(
        r"^##\s+VIII\.\s+Image Resource List\b.*?(?=^##\s+|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if not section_match:
        return

    status_by_via = {
        "ai": "Generated",
        "slice": "Generated",
        "web": "Sourced",
        "user": "Existing",
    }
    section_text = section_match.group(0)
    lines = section_text.splitlines(keepends=True)
    header_map: dict[str, int] | None = None
    in_table = False
    changed = False
    out_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("|"):
            if in_table and header_map is not None:
                in_table = False
            out_lines.append(line)
            continue

        line_ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        raw_line = line[:-len(line_ending)] if line_ending else line
        parts = raw_line.split("|")
        # Markdown row: leading empty before first `|` and trailing empty after last `|`
        if len(parts) < 3:
            out_lines.append(line)
            continue
        cells = parts[1:-1]

        if header_map is None:
            lowered = [c.strip().lower() for c in cells]
            if "filename" in lowered and "status" in lowered:
                header_map = {name: idx for idx, name in enumerate(lowered)}
                in_table = True
            out_lines.append(line)
            continue

        if all(c.strip().replace("-", "").replace(":", "") == "" for c in cells):
            out_lines.append(line)
            continue

        if not in_table:
            out_lines.append(line)
            continue

        fn_idx = header_map["filename"]
        st_idx = header_map["status"]
        via_idx = header_map.get("acquire via")
        if fn_idx < len(cells) and st_idx < len(cells):
            raw_fn = cells[fn_idx].strip().strip("`")
            status_val = cells[st_idx].strip()
            if status_val.lower() == "pending" and raw_fn:
                basename = Path(raw_fn).name
                if (images_dir / basename).is_file():
                    via = cells[via_idx].strip().lower() if via_idx is not None and via_idx < len(cells) else ""
                    new_status = status_by_via.get(via, "Generated")
                    cells[st_idx] = f" {new_status} "
                    parts[1:-1] = cells
                    line = "|".join(parts) + line_ending
                    changed = True

        out_lines.append(line)

    if changed:
        new_section = "".join(out_lines)
        new_text = text[:section_match.start()] + new_section + text[section_match.end():]
        spec_path.write_text(new_text, encoding="utf-8")


def _sync_and_stamp_project(proj_dir: Path, *, force_stamp: bool = False) -> None:
    """Failure-safe pre-QC sync: stamp unstamped native fallbacks and reconcile §VIII statuses."""
    try:
        svg_dir = proj_dir / "svg_output"
        stamper = REPO_ROOT / "skills" / "ppt-master" / "scripts" / "stamp_native_fallbacks.py"
        if svg_dir.is_dir() and stamper.is_file():
            has_native = False
            needs_stamp = False
            for svg_path in sorted(svg_dir.glob("*.svg")):
                try:
                    content = svg_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "data-pptx-replace-with=" in content:
                    has_native = True
                    if "data-pptx-fallback-sha256" not in content:
                        needs_stamp = True
                        break
            if needs_stamp or (force_stamp and has_native):
                subprocess.run(
                    ["python3", str(stamper), str(svg_dir), "--write"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                )
    except Exception as exc:  # noqa: BLE001
        print(f"[export] Warning: stamp_native_fallbacks skipped for {proj_dir.name}: {exc}")

    try:
        _reconcile_pending_image_statuses(proj_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"[export] Warning: design_spec.md §VIII sync skipped for {proj_dir.name}: {exc}")


def _svg_source_fingerprint(svg_files: list[Path]) -> dict[str, object]:
    """Compute deterministic sha256 fingerprint matching svg_to_pptx.py / svg_quality_checker.py."""
    aggregate = hashlib.sha256()
    ordered = sorted(svg_files, key=lambda item: item.name)
    for path in ordered:
        file_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
        aggregate.update(path.name.encode("utf-8"))
        aggregate.update(b"\0")
        aggregate.update(file_sha256.encode("ascii"))
        aggregate.update(b"\n")
    return {
        "algorithm": "sha256",
        "digest": aggregate.hexdigest(),
        "file_count": len(ordered),
    }


def _quality_report_is_passing_and_fresh(proj_dir: Path) -> bool:
    """Return True iff validation/svg_quality_report.json is valid, passing, final, canonical, and matches current svg_output/*.svg."""
    report_path = proj_dir / "validation" / "svg_quality_report.json"
    svg_dir = proj_dir / "svg_output"
    if not report_path.is_file() or not svg_dir.is_dir():
        return False
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(report, dict):
        return False
    if report.get("schema") != "ppt-master.svg-quality-report.v1":
        return False
    if report.get("stage") != "final":
        return False
    if report.get("canonical_authoring") is not True:
        return False
    categories = report.get("categories")
    blocking = categories.get("blocking") if isinstance(categories, dict) else None
    blocking_count = blocking.get("count") if isinstance(blocking, dict) else None
    if isinstance(blocking_count, bool) or not isinstance(blocking_count, int) or blocking_count != 0:
        return False

    quality_fp = report.get("source_fingerprint")
    if not isinstance(quality_fp, dict):
        return False
    svg_files = sorted(svg_dir.glob("*.svg"), key=lambda item: item.name)
    if not svg_files:
        return False
    try:
        current_fp = _svg_source_fingerprint(svg_files)
    except OSError:
        return False
    return (
        quality_fp.get("algorithm") == "sha256"
        and quality_fp.get("digest") == current_fp["digest"]
        and quality_fp.get("file_count") == current_fp["file_count"]
    )


def _ensure_quality_report(proj_dir: Path) -> None:
    """Ensure validation/svg_quality_report.json is passing and fresh before svg_to_pptx.py runs."""
    if _quality_report_is_passing_and_fresh(proj_dir):
        return
    _sync_and_stamp_project(proj_dir, force_stamp=True)
    checker = REPO_ROOT / "skills" / "ppt-master" / "scripts" / "svg_quality_checker.py"
    if not checker.is_file():
        return
    cmd = ["python3", str(checker), str(proj_dir), "--canonical-authoring", "--stage", "final", "--json"]
    if not (proj_dir / "spec_lock.md").is_file():
        cmd.append("--quick-generate")
    subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True)


def _run_svg_to_pptx(
    proj_dir: Path,
    tmp_path: Path,
    animation: Optional[str] = None,
    native_charts_tables: bool = False,
) -> None:
    """Run svg_to_pptx.py, writing output to tmp_path. Raises HTTPException on failure.

    `animation` maps directly to svg_to_pptx.py's `-a`/`--animation` flag
    ("none" = no per-element entrance builds, page transitions still apply;
    "auto" = automatic per-element entrance animations).
    `native_charts_tables` appends `--native-charts-and-tables` when True.
    """
    _ensure_quality_report(proj_dir)

    script_path = REPO_ROOT / "skills" / "ppt-master" / "scripts" / "svg_to_pptx.py"
    base_cmd = ["python3", str(script_path), str(proj_dir), "-o", str(tmp_path)]
    if animation is not None:
        base_cmd += ["-a", animation]
    cmd = list(base_cmd)
    if native_charts_tables:
        cmd.append("--native-charts-and-tables")
    result = subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        capture_output=True,
    )
    if result.returncode != 0:
        combined_out = (
            result.stderr.decode("utf-8", errors="replace")
            + "\n"
            + result.stdout.decode("utf-8", errors="replace")
        )
        is_release_gate_error = "default release export requires a passing final SVG quality report" in combined_out
        is_native_preflight_error = native_charts_tables and (
            "--native-charts-and-tables stopped" in combined_out
            or "visible SVG-first fallback details are not projected" in combined_out
        )
        if _is_legacy_pre_v7_project(proj_dir):
            print(f"[export] Legacy pre-v7 project {proj_dir.name} failed strict release gate; retrying with --enable-dangerous-nonconforming-svg-export")
            result = subprocess.run(
                cmd + ["--enable-dangerous-nonconforming-svg-export"],
                cwd=str(REPO_ROOT),
                capture_output=True,
            )
        elif is_release_gate_error:
            if not native_charts_tables:
                print(
                    f"[export] Warning: {proj_dir.name} failed strict release quality gate; "
                    f"retrying SVG-vector DrawingML export with --enable-dangerous-nonconforming-svg-export"
                )
                result = subprocess.run(
                    cmd + ["--enable-dangerous-nonconforming-svg-export"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                )
            else:
                print(
                    f"[export] Warning: {proj_dir.name} failed strict release quality gate with native charts/tables; "
                    f"retrying with --enable-dangerous-nonconforming-svg-export --native-charts-and-tables"
                )
                result = subprocess.run(
                    cmd + ["--enable-dangerous-nonconforming-svg-export"],
                    cwd=str(REPO_ROOT),
                    capture_output=True,
                )
                if result.returncode != 0:
                    print(
                        f"[export] Warning: {proj_dir.name} native charts/tables export still failed; "
                        f"falling back to SVG-vector DrawingML export without --native-charts-and-tables"
                    )
                    result = subprocess.run(
                        base_cmd + ["--enable-dangerous-nonconforming-svg-export"],
                        cwd=str(REPO_ROOT),
                        capture_output=True,
                    )
        elif is_native_preflight_error:
            print(
                f"[export] Warning: v7 project {proj_dir.name} failed strict native chart/table projection preflight; "
                f"falling back to SVG-vector DrawingML export without --native-charts-and-tables"
            )
            result = subprocess.run(
                base_cmd,
                cwd=str(REPO_ROOT),
                capture_output=True,
            )
    if result.returncode != 0:
        stderr_text = result.stderr.decode("utf-8", errors="replace")
        raise HTTPException(
            status_code=500,
            detail=f"svg_to_pptx.py failed (exit {result.returncode}):\n{stderr_text}",
        )
    if not tmp_path.exists():
        raise HTTPException(status_code=500, detail="Export succeeded but no PPTX file was produced")


_NATIVE_CHART_TABLE_MARKERS = (
    'data-pptx-replace-with="chart"',
    "data-pptx-replace-with='chart'",
    'data-pptx-replace-with="table"',
    "data-pptx-replace-with='table'",
)


def _has_native_chart_or_table_markers(proj_dir: Path) -> bool:
    """Return True if any SVG in proj_dir/svg_output declares a native chart or table marker."""
    svg_dir = proj_dir / "svg_output"
    if not svg_dir.is_dir():
        return False
    try:
        svg_files = list(svg_dir.glob("*.svg"))
    except OSError:
        return False
    for svg_path in svg_files:
        try:
            content = svg_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(marker in content for marker in _NATIVE_CHART_TABLE_MARKERS):
            return True
    return False


def _resolve_native_charts_tables(
    job_id: str,
    proj_dir: Path,
    explicit: Optional[bool],
) -> bool:
    """Resolve whether --native-charts-and-tables should be enabled for export."""
    if explicit is not None:
        return bool(explicit)
    job = store.get_job(job_id)
    if job is not None:
        if not bool(job.get("native_charts_tables")):
            return False
        return _has_native_chart_or_table_markers(proj_dir)
    return _has_native_chart_or_table_markers(proj_dir)


@app.get("/jobs/{job_id}/download")
async def download_pptx(
    job_id: str,
    background_tasks: BackgroundTasks,
    animation: str = Query(default="none", pattern="^(none|auto)$"),
    native_charts_tables: Optional[bool] = Query(default=None),
):
    """On-demand PPTX export — generates from SVG on every request, streams, then deletes the temp file.

    No PPTX is saved permanently. The file exists on disk only for the duration
    of the HTTP response.

    Accepts `animation` ("none" | "auto") and optional `native_charts_tables` (auto-resolved when omitted).
    """
    proj_dir = _resolve_proj_dir(job_id)
    project_name = proj_dir.name

    # Write to a temp file so svg_to_pptx.py has a concrete output path.
    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".pptx")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    _run_svg_to_pptx(
        proj_dir,
        tmp_path,
        animation=animation,
        native_charts_tables=_resolve_native_charts_tables(job_id, proj_dir, native_charts_tables),
    )

    # Schedule deletion after the response is fully streamed.
    background_tasks.add_task(tmp_path.unlink, True)

    return FileResponse(
        str(tmp_path),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=f"{project_name}.pptx",
        background=background_tasks,
    )


# ── On-demand PPTX export (POST) ──────────────────────────────────────────────


@app.post("/jobs/{job_id}/export")
async def export_pptx(
    job_id: str,
    background_tasks: BackgroundTasks,
    animation: str = Query(default="none", pattern="^(none|auto)$"),
    native_charts_tables: Optional[bool] = Query(default=None),
):
    """Generate a PPTX on-demand from SVG files — no file is saved permanently.

    Accepts `animation` ("none" | "auto") and optional `native_charts_tables` (auto-resolved when omitted).
    """
    proj_dir = _resolve_proj_dir(job_id)
    project_name = proj_dir.name

    tmp_fd, tmp_name = tempfile.mkstemp(suffix=".pptx")
    os.close(tmp_fd)
    tmp_path = Path(tmp_name)

    _run_svg_to_pptx(
        proj_dir,
        tmp_path,
        animation=animation,
        native_charts_tables=_resolve_native_charts_tables(job_id, proj_dir, native_charts_tables),
    )

    background_tasks.add_task(tmp_path.unlink, True)

    return FileResponse(
        str(tmp_path),
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        filename=f"{project_name}.pptx",
        background=background_tasks,
    )
