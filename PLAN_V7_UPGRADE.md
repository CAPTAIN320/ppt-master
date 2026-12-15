# Plan: Upgrade `ppt-master` (`web-ui`) to Upstream v7.1.0

## Context & Goal

- **Repository**: `/Users/captain/github/ppt-master`
- **Current branch**: `web-ui` (`83fe87b4`, based on upstream `v2.11.0`, plus custom FastAPI Web UI, Docker setup, parallel isolated slide sub-agents, history compaction, thinking-level overrides, image-model allowlist, Rakuten brands, and AI Analyzer integration).
- **Target upstream**: `upstream/main` (`ed319aaf`, `v7.1.0`, 2,407 commits ahead).
- **Goal**: Create a new branch off `web-ui`, upgrade `skills/ppt-master/` to upstream `v7.1.0` (preserving custom Rakuten brands and untouched upstream integrity/attribution gates), and adapt the `web/` harness so all existing speed/cost optimizations remain intact while unlocking `v7.1.0` capabilities (including `gpt-image-2.5-sunburst` as the default image model with transparent backgrounds, OMML native formulas, native hyperlinks, 187 Office presets / Boolean shapes, 54 DrawingML patterns, shadows/glows, 12,027 icons, and opt-in native editable charts/tables).
- **Requested root copy**: When executing in an implementation-capable agent, also copy this plan file to `/Users/captain/github/ppt-master/PLAN_V7_UPGRADE.md` (plan mode only allows writing under the kilo plans directory).

## Key Architectural Decisions (Resolved)

1. **New Branch Off `web-ui`**: Branch name `feat/upgrade-v7.1.0` created from `web-ui` (`83fe87b4`), leaving `web-ui` untouched as a clean rollback point.
2. **Full `skills/ppt-master/` Replacement (Do NOT `git merge upstream/main`)**:
   - Upstream v7.1.0 restructured `skills/ppt-master/` extensively and enforces strict integrity checks via `skills/ppt-master/scripts/attribution_guard.py` (verifies `SKILL.md` frontmatter, `LICENSE` SHA-256, `SPONSORS.md`, `SPONSORS_CN.md`, and integrity gate calls in core scripts).
   - Check out `skills/ppt-master/` cleanly from `upstream/main` (`ed319aaf`) rather than merging, so `attribution_guard.py` passes out of the box and none of `web/`, `integrations/`, `Dockerfile`, or `docker-compose.yml` suffer thousands of merge conflicts.
   - Do **not** delete scripts inside `skills/ppt-master/scripts/` as earlier `web-ui` commits did — keep the official `skills/ppt-master/` distribution complete, and only add the two custom Rakuten brand workspaces (`rakuten_crimson`, `rakuten_mobile`).
   - Drop the old local `<use>` expansion patch in `drawingml_converter.py` / `use_expander.py`: upstream v7.1.0 already implements full `expand_local_use_references` + `expand_use_data_icons` natively.
3. **Keep Fast Single-Step `confirm_gate` + Compact Parallel Sub-Agent**:
   - Retain `web/agent_runner.py` pre-init, Strategist catalog pre-injection, `confirm_gate` single-step UI, history compaction, universal `thinking_level` overrides, `list_dir` block on `templates/icons`, and isolated parallel `slide_subagent.py` batching.
   - Do **not** rewrite the SPA to v7.1.0's two-stage `confirm_ui` or add Image-to-PPTX / Edit-Native UI routes in this pass.
4. **Image Model & Export Defaults**:
   - Default `OPENAI_MODEL=gpt-image-2.5-sunburst` with `IMAGE_MODELS_ALLOWED=gpt-image-2.5-sunburst,gpt-image-2,gpt-image-2.5-flare,gemini-3.1-flash-image`.
   - Enable v7.1.0 native formulas (OMML), hyperlinks, patterns, shadows/glows, and improved DrawingML automatically; expose `--native-charts-and-tables` as an opt-in query flag / toggle on PPTX download & export.
     ˝

## Critical Compatibility Findings (Must Handle Explicitly)

1. **`attribution_guard.py` Integrity Gate**:
   - Every core CLI (`project_manager.py`, `svg_quality_checker.py`, `svg_to_pptx.py`, `apply_template.py`) calls `require_skill_integrity()` on startup.
   - `skills/ppt-master/SKILL.md`, `LICENSE`, `SPONSORS.md`, `SPONSORS_CN.md`, and all `_REQUIRED_GATE_FILES` must remain unmodified on disk. Web-mode prompt patching must happen **in memory** inside `web/skill_prompt.py` (never edit `SKILL.md` on disk).
2. **`svg_to_pptx.py` Mandatory Final Quality Report Gate**:
   - In v7.1.0, `svg_to_pptx.py` refuses to export (`release_quality_gate`) unless `<project>/validation/svg_quality_report.json` exists with `schema: "ppt-master.svg-quality-report.v1"`, `stage: "final"`, `canonical_authoring: true`, `blocking.count == 0`, and a `sha256` source fingerprint matching current `svg_output/*.svg`.
   - **Impact on legacy projects & on-demand export (`web/server.py`)**:
     - New jobs must run `svg_quality_checker.py <project_path> --canonical-authoring --stage final --json` at the end of Step 6.
     - Existing v2.11.0 projects in `projects/` or `examples/` lack `validation/svg_quality_report.json` and would 500 on download unless handled.
     - Solution in `web/server.py` (`_run_svg_to_pptx`): before running `svg_to_pptx.py`, check whether a valid matching `validation/svg_quality_report.json` exists; if missing/stale, auto-run `svg_quality_checker.py <proj_dir> --canonical-authoring --stage final --json` (or `--quick-generate` when `spec_lock.md` is absent). If a legacy v2.11.0 project fails strict v7.1.0 canonical validation on download, fall back to `--enable-dangerous-nonconforming-svg-export` only for pre-v7 projects (detected via missing `<!-- ppt-master-schema: spec-lock/v1 -->` or missing `validation/svg_quality_report.json`) and log a clear warning.
3. **v7.1.0 Brand Workspace Directory Layout**:
   - Upstream v7.1.0 moved brand specs from `templates/brands/<id>/design_spec.md` to `templates/brands/<id>/templates/design_spec.md` (with assets under `templates/brands/<id>/images/`).
   - Migrate `rakuten_crimson` and `rakuten_mobile` to that exact layout and update `brands_index.json` + `_preinit_project()` in `web/agent_runner.py` to install brands via `apply_template.py <project_path> --root <brand_dir>` (or matching copy to `templates/design_spec.brand.<id>.md`).
4. **v7.1.0 `design_spec.md` & `spec_lock.md` Schema v1**:
   - `design_spec.md` requires header `<!-- ppt-master-schema: design-spec/v1 -->`.
   - `spec_lock.md` requires header `<!-- ppt-master-schema: spec-lock/v1 -->` and new required sections: `## communication` (`primary_language`, `audience`, `objective`, `core_message`), `## pptx_structure` (`mode: flat`), updated `## typography` (`font_family`, `title_family`, `body_family`, unitless sizes), and `## page_visualizations` (replacing deprecated `## page_charts`).
   - `web/slide_subagent.py` must support both `page_visualizations` (new: `P03: chart/line_chart` or `table/record_table`) and legacy `page_charts` (for regenerating older projects).
5. **New Python Dependencies in `Dockerfile`**:
   - Upstream `skills/ppt-master/requirements.txt` added `PyYAML>=6.0`, `XlsxWriter>=3.0.0`, `skia-pathops>=0.9.2`, `uharfbuzz>=0.50.0`, and `google-genai>=3.8.0`.
   - `Dockerfile` copies `skills/ppt-master/requirements.txt` and installs it via `pip` on `python:3.11-slim` — verify binary wheels exist for `skia-pathops` and `uharfbuzz` on the target container arch (`linux/arm64` on Apple Silicon) and keep Cairo/Pango/Noto fonts intact.
6. **Legacy SVG Preview Endpoint (`web/server.py`)**:
   - `web/server.py` serves `svg_output/*.svg` (or `svg_final/*.svg`). Note that `finalize_svg.py` still exists in v7.1.0 for self-contained SVG preview, while `svg_to_pptx.py` reads `svg_output/` directly. Keep `finalize_svg.py` optional/end-of-pipeline so browser preview works seamlessly.

---

## Ordered Implementation Plan

### Step 1: Create New Branch & Save Plan to Repo Root

1. In `/Users/captain/github/ppt-master`, verify clean working tree on `web-ui` (`83fe87b4`).
2. Create and switch to branch: `git checkout -b feat/upgrade-v7.1.0`.
3. Copy this finalized plan to `/Users/captain/github/ppt-master/PLAN_V7_UPGRADE.md` (as requested).
4. Extract the two custom Rakuten brand specs (`rakuten_crimson/design_spec.md`, `rakuten_mobile/design_spec.md`) from `web-ui` before replacing `skills/ppt-master/`.

### Step 2: Upgrade `skills/ppt-master/` to Upstream v7.1.0

1. Replace `skills/ppt-master/` cleanly from `upstream/main` (`ed319aaf`):
   - `git rm -r skills/ppt-master && git checkout upstream/main -- skills/ppt-master`
   - Also sync root `requirements.txt` from `upstream/main` (`-r skills/ppt-master/requirements.txt`).
2. Restore custom Rakuten brands in v7.1.0 workspace shape:
   - Create `skills/ppt-master/templates/brands/rakuten_crimson/templates/design_spec.md` (keep v7.1.0 frontmatter `brand_id`, `kind: brand`, `summary`, `primary_color`; note no logo files are bundled unless added under `images/`).
   - Create `skills/ppt-master/templates/brands/rakuten_mobile/templates/design_spec.md` (update icon preference note from `tabler or lucide` to `tabler-outline` to match v7.1.0 bundled libraries).
   - Add `rakuten_crimson` and `rakuten_mobile` entries into `skills/ppt-master/templates/brands/brands_index.json` (preserving all 21 upstream brand presets).
3. Verify `python3 skills/ppt-master/scripts/attribution_guard.py` exits `0`.
4. Verify `python3 skills/ppt-master/scripts/apply_template.py <tmp_proj> --root skills/ppt-master/templates/brands/rakuten_crimson --dry-run` succeeds.

### Step 3: Adapt `web/skill_prompt.py` for v7.1.0 Routing & Schema

1. Update `get_skill_md()`:
   - Load `skills/ppt-master/workflows/generate-pptx.md` directly as the web-mode pipeline document (prepending a short header pointing to `SKILL_DIR=/app/skills/ppt-master` and summarizing v7.1.0's Authored Expression Range from `SKILL.md`), keeping `SKILL.md` untouched on disk.
   - Replace v7.1.0's two-stage `confirm_ui/server.py` block in Step 4 with the single-step `confirm_gate(recommendations={...})` web-mode override (mapping fields cleanly to v7.1.0's `design_spec.md` §I including `primary_language`, `audience`, `core_message`, `delivery_context`, `mode`, `visual_style`, `color`, `icons`, `typography`, `image_usage`, `speaker_notes`, `custom_animations`).
   - Replace Step 6 (20-file Executor read + `svg_editor/server.py --live --daemon`) with the web-mode isolated sub-agent block:
     - Optional `text_measure.py calibrate <project_path> --outline` (fast deterministic calibration before batch)
     - `generate_slides_batch(project_path, slide_numbers=[], max_concurrency=4)`
     - Single-slide repair via `generate_slide_svg`
     - Mandatory final gate: `svg_quality_checker.py <project_path> --canonical-authoring --stage final --json` (writes `validation/svg_quality_report.json` required by `svg_to_pptx.py`).
   - Remove the Step 7.3 `svg_to_pptx.py` instruction (server still exports on demand on Download).
2. Update `_SPEC_LOCK_SKELETON` and `build_strategist_catalog()`:
   - Emit v7.1.0-valid `spec_lock.md` skeleton starting with `<!-- ppt-master-schema: spec-lock/v1 -->`, including `## canvas`, `## communication`, `## mode`, `## visual_style`, `## colors`, `## typography` (`font_family`, `title_family`, `body_family`, sizes), `## icons`, `## images`, `## page_rhythm`, `## page_visualizations`, `## pptx_structure` (`mode: flat`), and `## forbidden`.
   - Read catalog lists dynamically from `references/modes`, `references/visual-styles`, `references/image-renderings` (keep graceful fallback if `image-palettes` is absent).
   - Document the 5 bundled icon libraries (`tabler-outline`, `tabler-filled`, `chunk-filled`, `phosphor-duotone`, `simple-icons`) and `icon_sync.py search`.
3. Update `get_system_prompt()` so it forbids `confirm_ui/` and `svg_editor/server.py` (no background Flask server inside Docker), keeps batched `read_file`, and enforces running `svg_quality_checker.py ... --canonical-authoring --stage final --json` + `finalize_svg.py` at completion.

### Step 4: Adapt `web/agent_runner.py` & `web/tools.py`

1. **`web/agent_runner.py`**:
   - Update `_preinit_project()` brand installation to invoke `apply_template.py <project_path> --root <brand_path>` (installing `templates/design_spec.brand.<id>.md` + copying `images/` per v7.1.0 contract) and update `_project_block()` to tell the Strategist the exact installed brand spec path (`templates/design_spec.brand.<id>.md`).
   - Update `_project_block()` command cheat-sheet:
     - Add `source_to_md`: `skills/ppt-master/scripts/source_to_md.py [<file_or_url>]`
     - Add `icon search`: `skills/ppt-master/scripts/icon_sync.py ["search", "<term>", "--library", "tabler-outline"]`
     - Update `qc`: `skills/ppt-master/scripts/svg_quality_checker.py [<project_path>, "--canonical-authoring", "--stage", "final", "--json"]`
     - Update initial read batch to v7.1.0 files: `read_file(paths=[references/strategist.md, references/plan-core.md, templates/design_spec_reference.md])` (keeping `build_strategist_catalog()` to avoid reading the `_index.md` files).
     - Add `project_manager.py validate <project_path>` right after writing `design_spec.md` + `spec_lock.md` (fast deterministic schema check before spending image/slide tokens).
   - Update `_REF_MARKERS` / `_is_reference_path()` so v7.1.0 reference docs (`plan-core.md`, `shared-standards-core.md`, `strategist-*.md`, `executor-*.md`, `native-*.md`, `semantic-svg.md`, `svg-effects.md`) are compacted once `design_spec.md` + `spec_lock.md` exist.
2. **`web/tools.py`**:
   - Intercept `svg_editor/server.py` (like `confirm_ui/server.py`) so the agent never spawns a stray live-preview daemon inside Docker.
   - Update `_resolve_missing_icons()` in `icon_sync.py` auto-resolve fallback so it searches across all 5 v7.1.0 icon libraries (`tabler-outline`, `tabler-filled`, `chunk-filled`, `phosphor-duotone`, `simple-icons`) and does **not** trigger when the agent invokes `icon_sync.py search ...` (`script_args[0] == "search"`).
   - Keep `sanitize_image_gen_call` compatible with v7.1.0's extended `image_prompts.json` fields (`background`, `reference_image`, `gif_frames`, `gif_frame_ms`) without stripping valid new fields.

### Step 5: Upgrade `web/image_models.py` & `.env.example` for `gpt-image-2.5-sunburst`

1. In `web/image_models.py`:
   - Set `DEFAULT_MODEL = "gpt-image-2.5-sunburst"`.
   - Set `DEFAULT_ALLOWED = ("gpt-image-2.5-sunburst", "gpt-image-2", "gpt-image-2.5-flare", "gemini-3.1-flash-image")`.
   - Update `_NOTES` to reflect `gpt-image-2.5-sunburst` as the default (supports transparent backgrounds, flexible aspect ratios, `xhigh`/`max` quality, and reference-image edits).
   - Note in `image_models_block()` that per-item `"background": "transparent"` is supported on `gpt-image-2.5-sunburst` (and `gpt-image-2.5-flare`) for isolated illustrations/cutouts.
2. In `.env.example`:
   - Update commented defaults to `OPENAI_MODEL=gpt-image-2.5-sunburst` and `IMAGE_MODELS_ALLOWED=gpt-image-2.5-sunburst,gpt-image-2,gpt-image-2.5-flare,gemini-3.1-flash-image`.
   - Document v7.1.0 OpenAI image options (`OPENAI_QUALITY=low|medium|high|xhigh|max`, `OPENAI_BACKGROUND=auto|opaque|transparent`, `OPENAI_INPUT_FIDELITY`).

### Step 6: Upgrade `web/slide_subagent.py` & `web/prompts/slide_executor_system.md`

1. **`web/slide_subagent.py`**:
   - Update `read_spec_lock()` to parse v7.1.0 sections: `communication` (`primary_language`), `page_visualizations` (with fallback to legacy `page_charts`), `pptx_structure`, and pipe-delimited `images` values (`images/<file> | source=... | crop=...`).
   - Update visualization template lookup in `build_slide_messages()`:
     - For `page_visualizations` entries like `chart/line_chart` -> `templates/charts/line_chart.svg`; `table/record_table` -> `templates/tables/record_table.svg`.
     - Keep legacy `page_charts` fallback for older projects.
   - Inject `validation/text_calibration.json` (if generated by `text_measure.py calibrate`) into the slide user prompt as `<text_calibration>` so sub-agents use exact glyph-measured wrap widths.
   - Pass `lang="<primary_language>"` hint in `<this_page>` so root `<svg lang="...">` matches `spec_lock.md`.
   - Update `_system_prompt()` non-compact fallback to read `shared-standards-core.md` (with fallback to `shared-standards.md`) so `SLIDE_COMPACT_PROMPT=0` works on v7.1.0.
   - Update `_run_quality_check(svg_path)` to call `SVGQualityChecker().check_file(str(svg_path), expected_viewbox=...)` matching v7.1.0's `svg_quality.checker.SVGQualityChecker` API.
   - In `generate_slides_batch()`, after all slides complete with 0 errors, automatically run `svg_quality_checker.py <project_path> --canonical-authoring --stage final --json` and report `quality_report_written: true` in the batch tool result (saves a full LLM round-trip while guaranteeing `validation/svg_quality_report.json` exists).
2. **`web/prompts/slide_executor_system.md`** (compact prompt):
   - Keep it tight (~90-110 lines, preserving token savings) while aligning it with v7.1.0 authoring contracts:
     - Root `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 W H" width="W" height="H" lang="..." data-pptx-page-role="...">`.
     - Allow static local `<use href="#id">` / `<symbol>` reuse where valid, while keeping all v7.1.0 blocking rules (HEX colors, no `<style>`/`class`/`<foreignObject>`/`<mask>`/`rgba()`/`<g opacity>`).
     - Document concise syntax for v7.1.0 high-value native features:
       - **Native OMML formulas**: inline `<tspan data-pptx-inline-formula="...">` and block `<g data-pptx-replace-with="formula" data-pptx-formula="...">` (never rasterize LaTeX).
       - **Native hyperlinks**: `<a href="https://...">` and same-deck `<a href="#slide-N">`.
       - **Native shadows/glows & 54 DrawingML patterns**: `<filter>` outer shadow/glow and `data-pptx-pattern`.
       - **5 icon libraries**: `tabler-outline`, `tabler-filled`, `chunk-filled`, `phosphor-duotone`, `simple-icons` (always `<lib>/<name>`).
       - **Transparent PNG images** from `gpt-image-2.5-sunburst`.
       - **Opt-in native chart/table markers**: brief note for `data-pptx-replace-with` when `design_spec.md` marks an object `Native-ready=yes`.

### Step 7: Upgrade `web/server.py` & `web/static/index.html` for v7.1.0 Export

1. **`web/server.py`**:
   - Add optional `native_charts_tables: bool = Query(default=False)` to `GET /jobs/{job_id}/download` and `POST /jobs/{job_id}/export`, passing `--native-charts-and-tables` to `svg_to_pptx.py` when `True`.
   - Update `_run_svg_to_pptx()`:
     - Ensure `validation/svg_quality_report.json` exists and matches current `svg_output/` by running `svg_quality_checker.py <proj_dir> --canonical-authoring --stage final --json` (adding `--quick-generate` if `spec_lock.md` is missing) when the report is absent or stale.
     - If `svg_to_pptx.py` fails the release quality gate on a legacy (pre-v7) project, retry once with `--enable-dangerous-nonconforming-svg-export` so old decks in the Library tab remain downloadable.
     - Preserve `-a none` / `-a auto` animation flag handling.
2. **`web/static/index.html`** (minimal, surgical UI update):
   - Add a compact opt-in toggle ("Native Charts/Tables") next to the existing Animations toggle on the download bar / export card, passing `&native_charts_tables=true` when enabled (default `false` to preserve pixel-fidelity cross-renderer behavior).

### Step 8: Update `Dockerfile`, `docker-compose.yml`, and Tests

1. **`Dockerfile`**:
   - Confirm `COPY skills/ppt-master/requirements.txt` installs v7.1.0 deps cleanly (`PyYAML`, `XlsxWriter`, `skia-pathops`, `uharfbuzz`, `google-genai>=3.8.0`).
   - Add any minimal system package only if `skia-pathops`/`uharfbuzz` wheel installation needs it (verify during Docker build first; keep image slim).
   - Ensure `/app/skills/ppt-master` keeps full upstream files (`LICENSE`, `SPONSORS.md`, `SPONSORS_CN.md`, `SKILL.md`) so `attribution_guard.py` passes inside the container.
2. **`web/tests/test_slide_subagent.py`**:
   - Update tests for v7.1.0 `spec_lock.md` (`communication`, `page_visualizations`, `pptx_structure`), `get_skill_md()` patching against `workflows/generate-pptx.md`, `build_strategist_catalog()`, `icon_sync.py search` bypass, `image_models.py` default `gpt-image-2.5-sunburst`, `svg_editor/server.py` interception, and `web/server.py` export gate auto-check + `native_charts_tables` flag.

---

## Verification & Validation Plan

1. **Integrity & Unit Tests (Host / Container)**:
   - `python3 skills/ppt-master/scripts/attribution_guard.py` -> exit `0`.
   - `pytest web/tests/test_slide_subagent.py` -> all tests pass.
   - Run upstream script smoke tests inside the container (`project_manager.py init/validate`, `apply_template.py --dry-run` on `rakuten_crimson` and `rakuten_mobile`, `icon_sync.py search chart --library tabler-outline`, `text_measure.py`, `svg_quality_checker.py`, `svg_to_pptx.py --help`).
2. **Docker Build & Runtime Verification**:
   - `docker compose build` -> clean build on `python:3.11-slim` with `skia-pathops`, `uharfbuzz`, `XlsxWriter`, `PyYAML`, `google-genai>=3.8.0`.
   - `docker compose up -d` -> `http://127.0.0.1:8081/` serves SPA (`200`), `/jobs` returns existing library, `/debug/test-llm` passes.
3. **End-to-End Smoke Tests**:
   - **Backward compatibility**: Download a PPTX from an existing pre-v7 project in `projects/` -> verify `200` and valid `.pptx` output.
   - **New v7.1.0 generation (auto-confirm, 4–5 slides, with AI images + math/hyperlink)**:
     - Verify pre-init + single `confirm_gate` + `design_spec.md` (`design-spec/v1`) + `spec_lock.md` (`spec-lock/v1`) + `project_manager.py validate` pass.
     - Verify `image_gen.py` invokes `gpt-image-2.5-sunburst` via LiteLLM (including a transparent background item if requested).
     - Verify parallel `generate_slides_batch` produces slides with `0` blocking quality errors and writes `validation/svg_quality_report.json`.
     - Verify `GET /jobs/{id}/download?animation=none` and `animation=auto` (and `native_charts_tables=true` when applicable) produce valid `.pptx` files that pass `pptx_delivery_check.py` / `pptx_opc_validation.py`.
   - **Rakuten Brand Smoke Test**: Create a job with `theme=rakuten-crimson` -> verify `apply_template.py` installs `templates/design_spec.brand.rakuten_crimson.md` and generated slides follow `#BF0000` / `#FFFFFF` rules.

## Risks & Mitigations

- **Risk**: `svg_quality_checker.py` in v7.1.0 is stricter (canonical bounds, font stacks, `spec_lock` v1 schema), which could increase sub-agent self-correction retries.
  - **Mitigation**: Inject `text_calibration.json` into `build_slide_messages()`, align `slide_executor_system.md` and `_SPEC_LOCK_SKELETON` strictly with v7.1.0's `schemas/spec_lock.schema.json`, and run `project_manager.py validate` right after Step 4 before slide generation starts.
- **Risk**: `integrations/ppt-master/` (PHP/React AI Analyzer bridge) references older prompt/SVG conventions.
  - **Mitigation**: Keep `integrations/ppt-master/` untouched in this branch (self-contained with its own PHP `SvgFinalizer.php` and JS exporter); out of scope unless explicitly requested later.
- **Risk**: `skia-pathops` or `uharfbuzz` wheel compilation slow/failing on ARM64 Docker.
  - **Mitigation**: Both publish manylinux aarch64/x86_64 wheels for Python 3.11; verify during `docker compose build` and add build deps only if needed.
