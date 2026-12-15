"""
Loads the agent system prompt for web mode.

The system prompt is kept short and neutral to avoid proxy content filters.
The full v7.1.0 generate-pptx workflow document (patched in memory for web mode)
is injected as the first user message in agent_runner.py.
"""

import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

_SKILL_MD_PATH = Path("/app/skills/ppt-master/SKILL.md")


def _skill_dir() -> Path:
    """/app/skills/ppt-master in the container, else the repo checkout next to ``web/``."""
    if _SKILL_MD_PATH.parent.is_dir():
        return _SKILL_MD_PATH.parent
    return Path(__file__).resolve().parent.parent / "skills" / "ppt-master"


_SPEC_LOCK_SKELETON = """\
SPEC_LOCK SKELETON (spec_lock.md - first non-empty line MUST be `<!-- ppt-master-schema: spec-lock/v1 -->`, then `# Execution Lock`, then ONLY `##` sections with `- key: value` lines, no `>` notes):
<!-- ppt-master-schema: spec-lock/v1 -->
# Execution Lock
## canvas          - viewBox: 0 0 1280 720 / - format: PPT 16:9
## communication   - primary_language: <BCP-47 e.g. en|zh-CN|ja> / - audience: <who> / - objective: <one sentence> / - core_message: <one sentence>
## mode            - mode: <mode>   (or `custom` + `mode_behavior` + optional `mode_references`)
## visual_style    - visual_style: <style>   (or `custom` + `visual_style_behavior` + optional `visual_style_references`)
## colors          - bg, surface, primary, accent, text, secondary_text, divider (HEX like #FAF7F2); image_rendering (only if AI images)
## typography      - font_family, title_family, body_family; sizes body:24 title:42 subtitle:28 subheading:26 annotation:18 lead:17 footnote:16 caption:14 compact:13 badge:12 micro:11 tiny:10 (unitless px)
## icons           - library: tabler-outline|tabler-filled|chunk-filled|phosphor-duotone|none / stroke_width: 1.5|2|3 (tabler-outline only) / inventory: <comma-separated lib/name or none>
## images          - img_<slug>: images/<file> | source=<via> | crop=<adaptive|no-crop>   (omit section if no images)
## page_rhythm     - P01: anchor|dense|breathing  (one line per page)
## page_visualizations - P03: chart/<key> or table/<key>   (optional; only pages with a templates/charts or templates/tables match)
## pptx_structure  - mode: flat
## forbidden
- `mask`, `<style>`, `class`, external CSS, `<foreignObject>`, `textPath`, `@font-face`, `<animate*>`, `<set>`, `<script>` / event attributes, `<iframe>`
- HTML named entities in text; write typography as raw Unicode and escape XML reserved characters
"""


def build_strategist_catalog() -> str:
    """Pre-injected Strategist cheat-sheet: choice names + spec_lock skeleton.

    Names are read from the references/ directories at call time so the catalog
    never drifts from disk.
    """
    ref = _skill_dir() / "references"

    def names(d: str) -> str:
        folder = ref / d
        if not folder.is_dir():
            return "(see references/" + d + "/)"
        return ", ".join(sorted(p.stem for p in folder.glob("*.md") if p.stem != "_index"))

    return (
        "STRATEGIST CATALOG (pick names from here; templates/spec_lock_reference.md, modes/_index.md, visual-styles/_index.md, "
        "image-renderings/_index.md and image-palettes/_index.md are already summarized here and DO NOT need to be read)\n"
        f"modes: {names('modes')}  (pyramid=persuade/decision; narrative=story/pitch; instructional=teach/how-to; "
        "showcase=launch/impress; briefing=neutral status/reference)\n"
        f"visual_style: {names('visual-styles')}\n"
        f"image_rendering: {names('image-renderings')}\n"
        f"image_palette: {names('image-palettes')}\n"
        "icon libraries (5 bundled, 12,027 icons): tabler-outline (stroke_width 1.5|2|3), tabler-filled, chunk-filled, phosphor-duotone, simple-icons (real brand marks). "
        "Use `icon_sync.py search <term> --library <lib>` to discover exact `<lib>/<name>` IDs before syncing.\n"
        "(hint) formal/analytic->swiss-minimal|editorial|data-journalism; tech->dark-tech|blueprint|glassmorphism; "
        "warm/cultural->ink-wash|paper-cut|soft-rounded|vintage-poster; playful->memphis|zine|pixel-art\n\n"
        + _SPEC_LOCK_SKELETON
    )


def _subagent_on() -> bool:
    return os.environ.get("SLIDE_SUBAGENT", "1").lower() not in ("0", "false", "no")


_SLIDE_RULE_LEGACY = "After writing each SVG slide file, call the slide_ready tool to notify the UI."

_SLIDE_RULE_SUBAGENT = """\
SLIDE GENERATION (Step 6 override for web mode):
- Do NOT read executor-base.md, shared-standards-core.md, shared-standards.md, modes/*.md or visual-styles/*.md, and do NOT write slide SVGs with write_file.
- Never start svg_editor/server.py (no live-preview daemon in Docker).
- After Step 4 (spec confirmed + project_manager.py validate) and Step 5 (images) finish:
  1. Optional fast calibration: run `python3 ${SKILL_DIR}/scripts/text_measure.py calibrate <project_path> --outline` (writes `validation/text_calibration.json`, automatically injected into slide sub-agents).
  2. Call `generate_slides_batch(project_path, slide_numbers=[], max_concurrency=4)`.
     Use `generate_slide_svg` only to regenerate or repair a single page (pass `extra_instructions`). Both tools write `svg_output/`, auto-stamp `data-pptx-fallback-sha256`, auto-run the final quality check (returning `quality_report_written` and any `quality_blocking_errors`), write speaker notes, and notify the UI (`slide_ready`) automatically — do not call `slide_ready` for those pages.
  3. If a result lists failed slides, call `generate_slide_svg` for each. NEVER end the run while `quality_report_written` is `false` or `quality_blocking_errors` is non-empty — fix every blocking error (update `design_spec.md` §VIII/§IX or regenerate the affected slide with `generate_slide_svg`) and re-run `svg_quality_checker.py <project_path> --canonical-authoring --stage final --json` until it exits `0`, then run `finalize_svg.py <project_path>`.
- The Step 6 rule "page SVG authoring stays with the main agent" is superseded in web mode: the tools above ARE the Executor."""


_STEP6_WEB_BLOCK = """\
### Step 6: Executor Phase (web mode)

🚧 **GATE**: Step 4 (and Step 5 if triggered) complete; all prerequisite deliverables are ready.

In web mode the Executor runs as isolated per-slide sub-agents exposed as tools. Do NOT read the 20-file Executor bundle (`executor-base.md` / `shared-standards-core.md` / `modes/` / `visual-styles/`) yourself, do NOT write SVG files with `write_file`, and do NOT start `svg_editor/server.py`.

1. (Recommended) Calibrate typography widths once before batch generation:
   ```bash
   python3 ${SKILL_DIR}/scripts/text_measure.py calibrate <project_path> --outline
   ```
2. Call `generate_slides_batch(project_path, slide_numbers=[], max_concurrency=4)`. Each slide is generated in its own context from `design_spec.md` + `spec_lock.md` + `validation/text_calibration.json`, quality-checked, self-corrected once, given speaker notes (`notes/<stem>.md`, and `notes/total.md` when complete), and announced to the UI automatically. Both `generate_slides_batch` and `generate_slide_svg` auto-stamp `data-pptx-fallback-sha256` and auto-run the final quality check, returning `quality_report_written` and any `quality_blocking_errors`.
3. For any slide listed under `failed` (or to apply user feedback), call `generate_slide_svg(project_path, slide_number, extra_instructions=...)`.
4. Final Quality Gate (Mandatory) — after all SVGs exist (writes `validation/svg_quality_report.json` required by PPTX export):
   ```bash
   python3 ${SKILL_DIR}/scripts/svg_quality_checker.py <project_path> --canonical-authoring --stage final --json
   ```
   - NEVER end the run while `quality_report_written` is `false` or `quality_blocking_errors` is non-empty — fix every blocking error (update `design_spec.md` §VIII/§IX or regenerate the affected slide with `generate_slide_svg`) and re-run `svg_quality_checker.py <project_path> --canonical-authoring --stage final --json` until it exits `0`. Warnings: fix when straightforward.
   - Run against `svg_output/` (not after `finalize_svg.py`).

"""


def _patch_step6(text: str) -> str:
    start = text.find("### Step 6: Executor Phase")
    step7 = text.find("### Step 7: Post-processing", start) if start != -1 else -1
    if start != -1 and step7 != -1:
        return text[:start] + _STEP6_WEB_BLOCK + text[step7:]
    logger.warning("generate-pptx.md Step 6 markers not found; appending web-mode override instead")
    return text + "\n\n---\n\n## WEB MODE OVERRIDE\n\n" + _STEP6_WEB_BLOCK + _SLIDE_RULE_SUBAGENT + "\n"


_STEP4_START = "⛔ **BLOCKING — two-stage confirmation**"
_STEP4_END = "**Production outcomes**"

_STEP4_WEB_BLOCK = """\
⛔ **BLOCKING — Eight Confirmations (web mode - Confirm UI files are NOT used)**
- NEVER read or write anything under `confirm_ui/` (`confirm_ui.md`, `confirm_ui/server.py`, `recommendations.stage1.json`, `recommendations.stage2.json`, `result.json`, `template_selection.json`) and never run `confirm_ui` scripts. The browser UI is driven by the `confirm_gate` tool.
- If a brand/template workspace was pre-installed into `templates/design_spec.brand.<id>.md` (or `templates/`), read it first and honor its palette, typography, icon style, and layout rules.
- Do the Strategist thinking, then make ONE call: `confirm_gate(recommendations={...})`. Use a flat JSON object with these keys (values = your recommendation, plain strings / short lists, matching the user's language):
  `canvas`, `page_count` (e.g. "12-15"), `audience`, `core_message`, `delivery_purpose`, `mode`, `visual_style`, `color` (HEX list/roles), `icons` (library + stroke), `typography`, `formula_policy`, `image_usage` (one of `ai|web|provided|placeholder|none`), `notes`.
- It blocks until the user confirms (or returns immediately when auto-approve is on). The returned `user_choices` is authoritative: it overrides your own recommendations when you write `design_spec.md` / `spec_lock.md`.
- Skip the split-mode and spec-refinement chat notes and the chat summary of the Eight Confirmations — the UI shows them. After the gate returns, write `design_spec.md` (`<!-- ppt-master-schema: design-spec/v1 -->` header) and `spec_lock.md` (`<!-- ppt-master-schema: spec-lock/v1 -->` header) immediately, then run `python3 ${SKILL_DIR}/scripts/project_manager.py validate <project_path>`.
- Auto-approve: if the job says auto-confirm is on, the gate returns your recommendations unchanged — still make the call (it also drives the progress bar), then continue without waiting.

"""


def _patch_step4(text: str) -> str:
    s = text.find(_STEP4_START)
    e = text.find(_STEP4_END, s) if s != -1 else -1
    if s != -1 and e != -1:
        return text[:s] + _STEP4_WEB_BLOCK + text[e:]
    logger.warning("generate-pptx.md Step 4 markers not found; appending web-mode Step 4 override")
    return text + "\n\n---\n\n## WEB MODE STEP 4 OVERRIDE\n\n" + _STEP4_WEB_BLOCK


def _patch_step7(text: str) -> str:
    s = text.find("#### Step 7.3 — Export Native PPTX")
    rev = text.find("### Revision Round", s) if s != -1 else -1
    if s != -1 and rev != -1:
        note = (
            "#### Step 7.3 — Export Native PPTX (web mode)\n\n"
            "Do NOT run `svg_to_pptx.py` — PPTX export is handled on demand by the web server when the user clicks Download.\n\n"
        )
        return text[:s] + note + text[rev:]
    return text


_WEB_HEADER = """\
# PPT Master v7.1.0 — Web Mode Pipeline
SKILL_DIR={skill_dir}

> Authored Expression Range (v7.1.0): native editable text & mixed `<tspan>` runs, 187 Office preset shapes (`preset_shape_svg.py`), 6 Boolean shape ops (`shape_boolean_svg.py`), 54 DrawingML preset patterns (`data-pptx-pattern`), native outer shadow/glow `<filter>`, 12,027 icons across 5 libraries (`tabler-outline`, `tabler-filled`, `chunk-filled`, `phosphor-duotone`, `simple-icons`), always-native OMML formulas (`data-pptx-inline-formula` / `data-pptx-replace-with="formula"`), native hyperlinks (`<a href>`), transparent-background AI images (`gpt-image-2.5-sunburst`), and opt-in native editable charts/tables.

"""


def get_system_prompt() -> str:
    """Return a short, neutral system prompt for the agent."""
    slide_rule = _SLIDE_RULE_SUBAGENT if _subagent_on() else _SLIDE_RULE_LEGACY
    return """\
You are PPT Master, an AI assistant that creates professional PowerPoint presentations.
You have access to tools for reading/writing files, running Python scripts, and managing projects.
You follow a structured pipeline to generate high-quality presentations from user topics or documents.

IMPORTANT — Web UI mode:
- Never read, write or run anything under confirm_ui/ (docs, server.py, catalogs.json, recommendations*.json, result.json, template_selection.json) or svg_editor/server.py. At Step 4 call the confirm_gate tool directly with the recommendations object; its result (user_choices) is the confirmation. Do not summarise the Eight Confirmations in chat.

Always use the confirm_gate tool at the design confirmation step to get user approval before generating slides.
- BATCH your tool calls: read_file({"paths":[...]}) for all files you need in ONE call, and emit several independent tool calls in the same turn. Never read one file per turn.
{slide_rule}
Run svg_quality_checker.py <project_path> --canonical-authoring --stage final --json and finalize_svg.py <project_path> when the pipeline is complete. Do NOT run svg_to_pptx.py — \
PPTX export is handled on demand by the server when the user clicks Download.
""".replace("{slide_rule}", slide_rule)


def get_skill_md() -> str:
    """Return the v7.1.0 generate-pptx workflow patched in memory for web mode."""
    skill_dir = _skill_dir()
    workflow_path = skill_dir / "workflows" / "generate-pptx.md"
    if workflow_path.is_file():
        text = workflow_path.read_text(encoding="utf-8")
    else:
        text = _SKILL_MD_PATH.read_text(encoding="utf-8")
    text = _WEB_HEADER.format(skill_dir=skill_dir) + text
    text = _patch_step4(text)
    if _subagent_on():
        text = _patch_step6(text)
    text = _patch_step7(text)
    return text
