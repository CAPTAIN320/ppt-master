"""Offline tests for the isolated slide sub-agent, llm_utils and history compaction.

Run:  PPT_MASTER_ROOT=<repo> python3 web/tests/test_slide_subagent.py
(also pytest-compatible).  No network: the LLM client is a stub.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[2]
os.environ.setdefault("PPT_MASTER_ROOT", str(REPO))
sys.path.insert(0, str(REPO))

try:  # allow running without the openai package installed (no network used)
    import openai  # noqa: F401
except ImportError:
    import types
    _m = types.ModuleType("openai"); _m.AsyncOpenAI = object; sys.modules["openai"] = _m

if not Path("/app").exists():  # host run: job_store opens /app/data at import time → stub it
    import types as _t
    _js = _t.ModuleType("web.job_store"); _js.JobStore = object; sys.modules["web.job_store"] = _js

from web import agent_runner, llm_utils, slide_subagent as ss  # noqa: E402
from web.tools import ToolContext, dispatch_tool, get_tool_definitions  # noqa: E402

EXAMPLE = REPO / "examples" / "ppt169_cangzhuo"

GOOD_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" width="1280" height="720">'
    '<rect width="1280" height="720" fill="#F5F1E8"/>'
    '<text x="80" y="140" font-family="Arial" font-size="40" fill="#1A1A1A">Title</text></svg>'
)
BAD_SVG = GOOD_SVG.replace("<rect", "<style>.a{}</style><rect", 1)


class FakeStore:
    def __init__(self):
        self.events, self.logs, self.project_path, self.cancelled, self.increments = [], [], None, False, 0

    def is_cancelled(self, job_id):
        return self.cancelled

    def set_project_path(self, job_id, p):
        self.project_path = p

    async def push_event(self, job_id, ev):
        self.events.append(ev)

    async def append_log(self, job_id, text):
        self.logs.append(text)

    def get_confirm_result(self, job_id):
        return None

    def increment_slide_count(self, job_id):  # must never be called by the tools
        self.increments += 1


class FakeClient:
    """Streams (or not) scripted replies. replies: list of (text, finish_reason) or Exception."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kw):
        self.calls.append(kw)
        assert "tools" not in kw, "sub-agent calls must be tool-less"
        r = self.replies.pop(0) if self.replies else (GOOD_SVG + "<notes>Hello there.</notes>", "stop")
        if isinstance(r, Exception):
            raise r
        text, fin = r if isinstance(r, tuple) else (r, "stop")
        if kw.get("stream"):
            async def gen():
                half = len(text) // 2
                for piece in (text[:half], text[half:]):
                    yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece), finish_reason=None)])
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=None), finish_reason=fin)])
            return gen()
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=fin)])


def _make_project(tmp: Path, keep_svgs: bool = False) -> Path:
    proj = tmp / "projects" / "demo_ppt169"
    proj.mkdir(parents=True)
    shutil.copy(EXAMPLE / "design_spec.md", proj / "design_spec.md")
    shutil.copy(EXAMPLE / "spec_lock.md", proj / "spec_lock.md")
    (proj / "svg_output").mkdir()
    if keep_svgs:
        for p in sorted((EXAMPLE / "svg_output").glob("*.svg"))[:2]:
            shutil.copy(p, proj / "svg_output" / p.name)
    return proj


def _setup(tmp: Path):
    ss.PROJECTS_DIR = tmp / "projects"


def _run(coro):
    return asyncio.run(coro)


# ── parsing / prompt ──────────────────────────────────────────────────────────


def test_parse_outline_and_lock_and_messages():
    spec = (EXAMPLE / "design_spec.md").read_text(encoding="utf-8")
    outline = ss.parse_outline(spec)
    assert sorted(outline) == list(range(1, 15)), sorted(outline)
    assert outline[3].name == "烧烤摊故事" and "#### Slide 03" in outline[3].text
    assert outline[1].layout.startswith("Full-bleed")
    # variations
    alt = "### Slide 01 - A\n- **Title**: X\n\n#### Page 02: B\n- **Core message**: y\n"
    o2 = ss.parse_outline(alt)
    assert o2[1].name == "A" and o2[1].title == "X" and o2[2].core_message == "y"

    raw, info = ss.read_spec_lock(EXAMPLE)
    assert info["viewBox"] == "0 0 1280 720" and info["page_charts"].get("P11") == "pros_cons_chart"
    assert "cover_bg" in info["images"]

    with tempfile.TemporaryDirectory() as t:
        proj = _make_project(Path(t), keep_svgs=True)
        msgs = ss.build_slide_messages(proj, 3, "03_x.svg", "make it bold", True, {"a": 1})
        assert [m["role"] for m in msgs] == ["system", "user"]
        sysm, user = msgs[0]["content"], msgs[1]["content"]
        assert "Output Contract" in sysm and "Anti-Overlap" in sysm and "Banned" in sysm.replace("banned", "Banned")
        for tag in ("<spec_lock.md>", "<design_spec.md>", "<image_facts>", "<style_anchors>", "<this_page>", "<user_confirmations>"):
            assert tag in user, tag
        assert "#### Slide 03" in user and "make it bold" in user and "Prev: P02" in user and "Next: P04" in user
        assert sum(len(m["content"]) for m in msgs) < ss.MAX_PROMPT_CHARS
        # style anchors exclude the target file itself
        assert ss.style_anchors(proj, "01_cover.svg")[0][0] != "01_cover.svg"


# ── single slide ──────────────────────────────────────────────────────────────


def test_generate_slide_normal_and_regenerate():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store, client = FakeStore(), FakeClient([(GOOD_SVG + "<notes>Welcome everyone. This is the cover.</notes>", "stop")])
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(dispatch_tool("generate_slide_svg", {"project_path": str(proj), "slide_number": 1}, "j", store, ctx=ctx))
        assert res["status"] == "ok", res
        assert len(json.dumps(res)) < 1024 and "<svg" not in json.dumps(res)
        svg_path = Path(res["svg_path"])
        assert svg_path.name.startswith("01_") and svg_path.read_text(encoding="utf-8").startswith("<svg")
        assert (proj / "notes" / f"{svg_path.stem}.md").read_text().startswith("Welcome")
        assert store.project_path == str(proj.resolve())
        assert [e["type"] for e in store.events] == ["slide_ready"] and "regenerated" not in store.events[0]
        assert store.events[0]["slide"] == 1 and store.increments == 0
        assert client.calls[0]["stream"] is True
        # regenerate → flagged
        client.replies = [(GOOD_SVG, "stop")]
        res2 = _run(dispatch_tool("generate_slide_svg", {"project_path": str(proj), "slide_number": 1, "extra_instructions": "bolder"}, "j", store, ctx=ctx))
        assert res2["status"] == "ok" and store.events[-1].get("regenerated") is True


def test_gemini_non_streaming_and_path_guard():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store, client = FakeStore(), FakeClient([(GOOD_SVG, "stop")])
        ctx = ToolContext(client=client, model="gemini-3.1-pro-preview")
        res = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 2, "with_notes": False}, job_id="j", store=store, ctx=ctx))
        assert res["status"] == "ok" and client.calls[0]["stream"] is False
        bad = _run(ss.generate_slide_svg({"project_path": "/etc", "slide_number": 1}, job_id="j", store=store, ctx=ctx))
        assert bad["status"] == "failed"
        bad = _run(ss.generate_slide_svg({"project_path": str(proj / ".." / ".."), "slide_number": 1}, job_id="j", store=store, ctx=ctx))
        assert bad["status"] == "failed"


def test_truncation_recovery_and_double_truncation():
    cut = GOOD_SVG[: len(GOOD_SVG) - 40]
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore()
        client = FakeClient([(cut, "length"), (GOOD_SVG[len(cut):], "stop")])
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 1, "with_notes": False}, job_id="j", store=store, ctx=ctx))
        assert res["status"] == "ok", res
        assert len(client.calls) == 2 and client.calls[1]["messages"][-2]["role"] == "assistant"
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore()
        client = FakeClient([(cut, "length"), (cut, "length"), (cut, "length")])
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 1}, job_id="j", store=store, ctx=ctx))
        assert res["status"] == "failed" and "truncated twice" in res["error"] and not store.events
        assert not list((proj / "svg_output").glob("*.svg"))


def test_self_correction_once():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore()
        client = FakeClient([(BAD_SVG, "stop"), (GOOD_SVG, "stop")])
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 1, "with_notes": False}, job_id="j", store=store, ctx=ctx))
        assert res["corrected"] is True and res["status"] == "ok", res
        assert len(client.calls) == 2 and "Fix ONLY" in client.calls[1]["messages"][-1]["content"]
        assert "<style>" not in Path(res["svg_path"]).read_text()
        # still failing after the single pass → kept, ok_with_errors, exactly 2 calls
        client2 = FakeClient([(BAD_SVG, "stop"), (BAD_SVG, "stop")])
        ctx2 = ToolContext(client=client2, model="claude-test")
        res2 = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 2, "with_notes": False}, job_id="j", store=store, ctx=ctx2))
        assert res2["status"] == "ok_with_errors" and res2["quality"]["errors"] >= 1 and len(client2.calls) == 2


def test_cancellation():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore(); store.cancelled = True
        ctx = ToolContext(client=FakeClient([]), model="claude-test")
        res = _run(ss.generate_slide_svg({"project_path": str(proj), "slide_number": 1}, job_id="j", store=store, ctx=ctx))
        assert res["status"] == "cancelled" and not store.events


# ── batch ─────────────────────────────────────────────────────────────────────


def test_batch_order_anchors_skip_notes():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore()

        class SlowClient(FakeClient):
            inflight = 0
            max_inflight = 0

            async def _create(self, **kw):
                # later slides finish first → exercises ordered emission
                n = len(self.calls)
                SlowClient.inflight += 1
                SlowClient.max_inflight = max(SlowClient.max_inflight, SlowClient.inflight)
                try:
                    await asyncio.sleep(max(0.01, 0.2 - 0.03 * n))
                    return await super()._create(**kw)
                finally:
                    SlowClient.inflight -= 1

        client = SlowClient([])
        client.chat = SimpleNamespace(completions=SimpleNamespace(create=client._create))
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(dispatch_tool("generate_slides_batch", {"project_path": str(proj), "slide_numbers": [1, 2, 3, 4, 5], "max_concurrency": 4}, "j", store, ctx=ctx))
        assert res["status"] == "ok" and [g["slide"] for g in res["generated"]] == [1, 2, 3, 4, 5], res
        assert res["notes_total"] is True and (proj / "notes" / "total.md").is_file()
        assert [e["slide"] for e in store.events] == [1, 2, 3, 4, 5] and store.increments == 0
        # F5: no serial warm-up; every prompt carries the chrome contract and slides run in parallel
        assert all("<chrome_contract>" in c["messages"][-1]["content"] for c in client.calls)
        assert SlowClient.max_inflight == 4, SlowClient.max_inflight
        # lower cap is honoured (ctx semaphore is resized to max_concurrency)
        SlowClient.inflight = SlowClient.max_inflight = 0
        res_b = _run(ss.generate_slides_batch({"project_path": str(proj), "slide_numbers": [1, 2, 3, 4, 5], "max_concurrency": 2, "overwrite": True, "with_notes": False}, job_id="j", store=store, ctx=ToolContext(client=client, model="claude-test")))
        assert res_b["status"] == "ok" and SlowClient.max_inflight == 2, SlowClient.max_inflight
        store.events.clear()
        assert len(json.dumps(res)) < 1500
        # idempotent resume: nothing to do, skipped
        n_calls = len(client.calls)
        res2 = _run(ss.generate_slides_batch({"project_path": str(proj), "slide_numbers": [1, 2, 3]}, job_id="j", store=store, ctx=ctx))
        assert res2["skipped"] == [1, 2, 3] and not res2["generated"] and len(client.calls) == n_calls
        # overwrite → regenerated flagged
        res3 = _run(ss.generate_slides_batch({"project_path": str(proj), "slide_numbers": [2], "overwrite": True}, job_id="j", store=store, ctx=ctx))
        assert res3["generated"][0]["slide"] == 2 and store.events[-1].get("regenerated") is True


def test_batch_partial_failure_all():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp)
        store = FakeStore()
        client = FakeClient([RuntimeError("boom")] + [(GOOD_SVG, "stop")] * 20)
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(ss.generate_slides_batch({"project_path": str(proj), "slide_numbers": [], "max_concurrency": 6, "with_notes": False}, job_id="j", store=store, ctx=ctx))
        assert res["status"] == "partial" and len(res["failed"]) == 1 and len(res["generated"]) == 13, res
        assert res["notes_total"] is False
        # "all" and omitted slide_numbers also mean all slides (skipped since 13/14 exist)
        client2 = FakeClient([(GOOD_SVG, "stop")])
        ctx2 = ToolContext(client=client2, model="claude-test")
        res2 = _run(ss.generate_slides_batch({"project_path": str(proj), "with_notes": False}, job_id="j", store=store, ctx=ctx2))
        assert res2["status"] == "ok" and len(res2["generated"]) == 1 and len(res2["skipped"]) == 13


# ── llm_utils ─────────────────────────────────────────────────────────────────


def test_call_llm_text_retries():
    class Err(Exception):
        def __init__(self, status, body=""):
            self.status_code = status
            self.response = SimpleNamespace(status_code=status, text=body)

    llm_utils._BACKOFF_SECONDS = (0.01, 0.01, 0.01)
    c = FakeClient([Err(400, "max_tokens too large"), ("ok", "stop")])
    text, fin = _run(llm_utils.call_llm_text(c, "claude-x", [{"role": "user", "content": "hi"}]))
    assert text == "ok" and c.calls[0]["max_tokens"] == 32000 and c.calls[1]["max_tokens"] == 16000
    c = FakeClient([Err(429), Err(503), ("ok2", "stop")])
    text, _ = _run(llm_utils.call_llm_text(c, "claude-x", [{"role": "user", "content": "hi"}]))
    assert text == "ok2" and len(c.calls) == 3
    c = FakeClient([Err(401)])
    try:
        _run(llm_utils.call_llm_text(c, "claude-x", []))
        raise AssertionError("should raise")
    except Err:
        pass
    # re-exports preserved
    assert agent_runner._is_gemini_model("Gemini-3") and agent_runner._max_tokens_for("x") == 32000
    assert agent_runner._is_token_limit_error is llm_utils._is_token_limit_error


def test_cancel_during_call():
    async def go():
        class Slow:
            def __init__(self):
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

            async def create(self, **kw):
                await asyncio.sleep(30)

        store = FakeStore()
        task = asyncio.ensure_future(llm_utils.call_llm_text(Slow(), "gemini-x", [], job_id="j", store=store))
        await asyncio.sleep(0.1)
        store.cancelled = True
        try:
            await asyncio.wait_for(task, 5)
            raise AssertionError("expected cancel")
        except llm_utils.LLMCancelled:
            pass

    _run(go())


# ── tools / prompt ────────────────────────────────────────────────────────────


def test_tool_registration_and_flag():
    defs = get_tool_definitions()
    names = [t["function"]["name"] for t in defs]
    assert "generate_slide_svg" in names and "generate_slides_batch" in names
    # Gemini schema compatibility: no oneOf / additionalProperties / default / minimum / maximum
    raw_schema = json.dumps(defs)
    for banned_kw in ('"oneOf"', '"additionalProperties"', '"default"', '"minimum"', '"maximum"'):
        assert banned_kw not in raw_schema, f"Gemini-incompatible keyword in tool schemas: {banned_kw}"
    # write_file of design_spec.md / spec_lock.md sets store.project_path immediately
    with tempfile.TemporaryDirectory() as t:
        st = FakeStore()
        spec_p = Path(t) / "proj" / "design_spec.md"
        _run(dispatch_tool("write_file", {"path": str(spec_p), "content": "# spec"}, "j", st))
        assert st.project_path == str(spec_p.parent)
    assert agent_runner._is_reference_path("skills/ppt-master/templates/foo.svg")
    assert agent_runner._is_reference_path("/app/skills/ppt-master/references/image-guide.md")
    assert not agent_runner._is_reference_path("/app/projects/x/sources/image-notes.md")
    os.environ["SLIDE_SUBAGENT"] = "0"
    try:
        names = [t["function"]["name"] for t in get_tool_definitions()]
        assert "generate_slide_svg" not in names
        from web import skill_prompt as sp
        assert "generate_slides_batch" not in sp.get_system_prompt()
        res = _run(dispatch_tool("generate_slide_svg", {}, "j", FakeStore(), ctx=None))
        assert "error" in res
    finally:
        os.environ.pop("SLIDE_SUBAGENT", None)
    res = _run(dispatch_tool("generate_slide_svg", {"project_path": "x", "slide_number": 1}, "j", FakeStore(), ctx=None))
    assert "error" in res


def test_skill_md_patch():
    from web import skill_prompt as sp
    sp._SKILL_MD_PATH = REPO / "skills" / "ppt-master" / "SKILL.md"
    t = sp.get_skill_md()
    assert "generate_slides_batch" in t and "MUST stay in the current main agent" not in t and "### Step 7" in t
    assert "generate_slides_batch" in sp.get_system_prompt()
    # marker miss → append, no crash
    out = sp._patch_step6("no markers here")
    assert out.startswith("no markers here") and "generate_slides_batch" in out


# ── compaction ────────────────────────────────────────────────────────────────


def _mk_history(model_sig: bool = False):
    def call(cid, name, args, **extra):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}, **extra}

    big_ref = "R" * 90000
    svg = "<svg>" + "x" * 15000 + "</svg>"
    msgs = [
        {"role": "user", "content": "SKILL" * 100},
        {"role": "assistant", "content": "ready"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [call("c1", "read_file", {"path": "/app/skills/ppt-master/references/strategist.md"}, **({"thought_signature": "SIG"} if model_sig else {}))]},
        {"role": "tool", "tool_call_id": "c1", "content": json.dumps({"content": big_ref, "path": "/app/skills/ppt-master/references/strategist.md"})},
        {"role": "assistant", "content": None, "tool_calls": [call("c2", "write_file", {"path": "/app/projects/p/svg_output/01_a.svg", "content": svg}, **({"thought_signature": "SIG2"} if model_sig else {}))]},
        {"role": "tool", "tool_call_id": "c2", "content": json.dumps({"written": "x", "bytes": len(svg)})},
        {"role": "assistant", "content": None, "tool_calls": [call("c3", "read_file", {"path": "/app/projects/p/design_spec.md"})]},
        {"role": "tool", "tool_call_id": "c3", "content": json.dumps({"content": "S" * 5000})},
        {"role": "assistant", "content": None, "tool_calls": [call("c4", "read_file", {"path": "/app/projects/p/design_spec.md"})]},
        {"role": "tool", "tool_call_id": "c4", "content": json.dumps({"content": "S" * 5000})},
        {"role": "assistant", "content": None, "tool_calls": [call("c5", "list_dir", {"path": "/app"})]},
        {"role": "tool", "tool_call_id": "c5", "content": json.dumps({"entries": []})},
    ]
    return msgs


def test_compact_history():
    with tempfile.TemporaryDirectory() as t:
        proj = Path(t) / "p"; proj.mkdir()
        (proj / "design_spec.md").write_text("x"); (proj / "spec_lock.md").write_text("x")
        msgs = _mk_history(model_sig=True)
        before = agent_runner._history_chars(msgs)
        freed = agent_runner._compact_history(msgs, str(proj), "claude-sonnet")
        assert freed > 100000 and agent_runner._history_chars(msgs) == before - freed
        agent_runner._assert_pairing(msgs)
        assert json.loads(msgs[4]["content"])["compacted"] is True
        assert "compacted" in msgs[8]["content"] and "S" * 100 not in msgs[8]["content"]  # superseded read
        assert msgs[10]["content"] == json.dumps({"content": "S" * 5000})  # latest read untouched
        a = json.loads(msgs[5]["tool_calls"][0]["function"]["arguments"])
        assert a["path"].endswith("01_a.svg") and "written to disk" in a["content"]
        assert msgs[5]["tool_calls"][0]["thought_signature"] == "SIG2" and msgs[5]["tool_calls"][0]["id"] == "c2"
        # idempotent
        snap = json.dumps(msgs)
        assert agent_runner._compact_history(msgs, str(proj), "claude-sonnet") == 0 and json.dumps(msgs) == snap
        # spec not ready → strategist read (90K, but too recent vs tail) behaviour: not compacted when spec missing & recent
        msgs2 = _mk_history()
        agent_runner._compact_history(msgs2, str(Path(t) / "missing"), "claude-sonnet")
        # Gemini guard: tool results compacted, tool-call args untouched
        msgs3 = _mk_history(model_sig=True)
        orig_args = msgs3[5]["tool_calls"][0]["function"]["arguments"]
        freed3 = agent_runner._compact_history(msgs3, str(proj), "gemini-3.1-pro-preview")
        assert freed3 > 80000 and msgs3[5]["tool_calls"][0]["function"]["arguments"] == orig_args
        agent_runner._assert_pairing(msgs3)
        # protected tail: last tool-calling turn is never touched
        msgs4 = _mk_history()
        msgs4.append({"role": "assistant", "content": None, "tool_calls": [{"id": "c9", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "/app/skills/ppt-master/references/executor-base.md"})}}]})
        big = json.dumps({"content": "E" * 40000})
        msgs4.append({"role": "tool", "tool_call_id": "c9", "content": big})
        agent_runner._compact_history(msgs4, str(proj), "claude-sonnet")
        assert msgs4[-1]["content"] == big
        agent_runner._assert_pairing(msgs4)


def test_system_prompt_size_realistic():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); proj = _make_project(tmp, keep_svgs=True)
        msgs = ss.build_slide_messages(proj, 5, None, "", True, None)
        total = sum(len(m["content"]) for m in msgs)
        print(f"[info] slide prompt ≈ {total/1000:.0f}K chars (system {len(msgs[0]['content'])/1000:.0f}K)")
        assert len(msgs[0]["content"]) < 22_000, len(msgs[0]["content"])
        assert 15_000 < total < 40_000, total


def test_compact_prompt_has_all_hard_rules():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); proj = _make_project(tmp)
        sysm = ss.build_slide_messages(proj, 5, None, "", True, None)[0]["content"]
        for needle in ("viewBox", "foreignObject", "<mask>", "rgba(", "<g opacity", "font-size", "data-pptx-pattern", "data-icon",
                       "../images/", "chart-plot-area", "&amp;", "tspan", "<g id", 'filter id="shadowSoft"', "chrome_contract"):
            assert needle in sysm or needle.replace("<g opacity", "opacity") in sysm, needle
        os.environ["SLIDE_COMPACT_PROMPT"] = "0"
        try:
            legacy = ss.build_slide_messages(proj, 5, None, "", True, None)
            assert len(legacy[0]["content"]) > len(sysm)
        finally:
            os.environ.pop("SLIDE_COMPACT_PROMPT", None)


def test_chrome_contract():
    c = ss.chrome_contract(5, 12, {"viewBox": "0 0 1280 720"}, "#### Slide 05 - Pricing", False)
    for needle in ("y=48", "y=86", "y1=142", "164", "656", "y1=672", "y=694", "p05-header", "p05-footer"):
        assert needle in c, needle
    c2 = ss.chrome_contract(5, 12, {"viewBox": "0 0 1024 768"}, "#### Slide 05 - Pricing", False)
    assert "y=51" in c2 and "x=51" in c2, c2  # round(48*768/720)=51, round(64*0.8)=51
    assert "free full-bleed" in ss.chrome_contract(1, 12, {}, "#### Slide 01 - Cover", False)
    assert "free full-bleed" in ss.chrome_contract(12, 12, {}, "#### Slide 12 - Closing / Thank you", False)
    assert "layout template" in ss.chrome_contract(5, 12, {}, "x", True)


def test_batch_disk_anchor_and_skip():
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t); _setup(tmp); proj = _make_project(tmp, keep_svgs=True)
        store = FakeStore()
        client = FakeClient([])
        ctx = ToolContext(client=client, model="claude-test")
        res = _run(ss.generate_slides_batch({"project_path": str(proj), "slide_numbers": [1, 2, 3, 4], "with_notes": False}, job_id="j", store=store, ctx=ctx))
        assert res["skipped"] == [1, 2] and [g["slide"] for g in res["generated"]] == [3, 4], res
        for c in client.calls:
            u = c["messages"][-1]["content"]
            assert u.count("<style_anchors>") == 1 and u.count("\n### ") >= 1 and "<chrome_contract>" in u
        anchors = ss.style_anchors(proj, "03_x.svg")
        assert len(anchors) == 1 and not anchors[0][0].startswith("01_") and len(anchors[0][1]) <= 3600


# ── B0 / F1 / F2 / F3 ─────────────────────────────────────────────────────────


def test_log_event_is_stale():
    from web import job_store as js
    f = getattr(js, "log_event_is_stale", None)
    if f is None:  # host run stubs web.job_store; load the real function source-only
        import ast
        src = Path(js.__file__ if hasattr(js, "__file__") else REPO / "web" / "job_store.py").read_text() if hasattr(js, "__file__") else (REPO / "web" / "job_store.py").read_text()
        node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "log_event_is_stale")
        ns: dict = {}
        exec(compile(ast.Module([node], []), "job_store", "exec"), ns)
        f = ns["log_event_is_stale"]
    assert f({"type": "log", "text": "a", "end": 10}, 10) is True
    assert f({"type": "log", "text": "a", "end": 11}, 10) is False
    assert f({"type": "log", "text": "a"}, 10) is False  # legacy event without offset
    assert f({"type": "slide_ready", "end": 1}, 10) is False


def test_resolve_path_and_slugify_and_user_message():
    from web import tools as tl
    R = tl.REPO_ROOT
    assert tl._resolve_path("/projects/x/a.md") == R / "projects" / "x" / "a.md"
    assert tl._resolve_path("/projects") == R / "projects"
    assert tl._resolve_path("/skills/ppt-master/SKILL.md") == R / "skills" / "ppt-master" / "SKILL.md"
    assert tl._resolve_path("/examples/x") == R / "examples" / "x"
    assert tl._resolve_path("projects/x") == R / "projects" / "x"
    assert tl._resolve_path("/app/projects/x") == Path("/app/projects/x")
    assert tl._resolve_path("/projectsfoo") == Path("/projectsfoo")
    assert agent_runner._slugify_topic("Japanese Tea Ceremony!") == "japanese_tea_ceremony"
    assert agent_runner._slugify_topic("!!!") == "deck" and len(agent_runner._slugify_topic("a" * 100)) <= 40
    proj = {"path": "/app/projects/tea_ppt169_20261117", "canvas": "ppt169", "brand": True, "sources": ["a.md"]}
    msg = agent_runner._build_user_message("Tea", "ppt169", "claude", [], project=proj)
    assert "project_path = /app/projects/tea_ppt169_20261117" in msg and "icon_sync.py" in msg and "PROJECT ALREADY INITIALIZED" in msg
    assert "viewBox 0 0 1280 720" in msg and "a.md" in msg and "applied" in msg
    legacy = agent_runner._build_user_message("Tea", "ppt169", "claude", [{"path": "/x/a.md", "type": "text/markdown"}])
    assert "PROJECT ALREADY INITIALIZED" not in legacy and "uploaded" in legacy


def test_patch_step4_and_confirm_ui_guard():
    from web import skill_prompt as sp
    sp._SKILL_MD_PATH = REPO / "skills" / "ppt-master" / "SKILL.md"
    t = sp.get_skill_md()
    assert "confirm_ui/recommendations.json" not in t and "confirm_ui/server.py --daemon" not in t
    assert "confirm_gate" in t and "### Step 7" in t
    out = sp._patch_step4("no markers")
    assert out.startswith("no markers") and "confirm_gate" in out
    assert "confirm_ui/" in sp.get_system_prompt() and "Never read, write or run" in sp.get_system_prompt()
    for tool, a in (("read_file", {"path": "/app/projects/x/confirm_ui/result.json"}), ("write_file", {"path": "/app/x/confirm_ui/recommendations.json", "content": "{}"}),
                    ("list_dir", {"path": "/app/skills/ppt-master/scripts/confirm_ui"}), ("read_file", {"path": "/app/skills/ppt-master/scripts/docs/confirm_ui.md"})):
        res = _run(dispatch_tool(tool, a, "j", FakeStore()))
        assert "error" in res and "confirm_gate" in res["error"], (tool, res)


def test_list_dir_cap_pattern_hint():
    from web import tools as tl
    with tempfile.TemporaryDirectory() as t:
        d = Path(t) / "big"; d.mkdir()
        for i in range(500):
            (d / f"f{i:03d}.txt").write_text("x")
        (d / "chart-bar.svg").write_text("x")
        res = _run(dispatch_tool("list_dir", {"path": str(d)}, "j", FakeStore()))
        assert len(res["entries"]) == tl.MAX_LIST_DIR_ENTRIES == 120 and res["truncated"] is True and res["total_entries"] == 501 and "pattern" in res["hint"]
        res = _run(dispatch_tool("list_dir", {"path": str(d), "pattern": "CHART"}, "j", FakeStore()))
        assert [e["name"] for e in res["entries"]] == ["chart-bar.svg"] and "truncated" not in res
        icons = Path(t) / "templates" / "icons" / "lib"; icons.mkdir(parents=True)
        for i in range(200):
            (icons / f"i{i}.svg").write_text("x")
        res = _run(dispatch_tool("list_dir", {"path": str(icons)}, "j", FakeStore()))
        assert "error" in res and "icon_sync" in res["error"]  # templates/icons is hard-blocked
        assert "error" in _run(dispatch_tool("list_dir", {"path": str(d / "f001.txt")}, "j", FakeStore()))
        assert "error" in _run(dispatch_tool("list_dir", {"path": str(d / "nope")}, "j", FakeStore()))
    props = next(x for x in tl.TOOL_DEFINITIONS if x["function"]["name"] == "list_dir")["function"]["parameters"]["properties"]
    assert props["pattern"]["type"] == "string"


def test_compact_history_list_dir():
    def call(cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    big = json.dumps({"path": "/app/x", "entries": [{"name": f"file_{i:04d}", "type": "file"} for i in range(150)]})
    assert len(big) > 3000
    msgs = [
        {"role": "user", "content": "SKILL"}, {"role": "assistant", "content": "ready"}, {"role": "user", "content": "go"},
        {"role": "assistant", "content": None, "tool_calls": [call("d1", "list_dir", {"path": "/app/x"})]},
        {"role": "tool", "tool_call_id": "d1", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [call("d2", "list_dir", {"path": "/app/y"})]},
        {"role": "tool", "tool_call_id": "d2", "content": big},
        {"role": "assistant", "content": None, "tool_calls": [call("d3", "list_dir", {"path": "/app/z"})]},
        {"role": "tool", "tool_call_id": "d3", "content": big},
    ]
    freed = agent_runner._compact_history(msgs, None, "claude-sonnet")
    assert freed > 0 and json.loads(msgs[4]["content"])["compacted"] is True and "150 entries" in msgs[4]["content"]
    assert msgs[8]["content"] == big  # protected tail untouched
    agent_runner._assert_pairing(msgs)
    snap = json.dumps(msgs)
    assert agent_runner._compact_history(msgs, None, "claude-sonnet") == 0 and json.dumps(msgs) == snap


# ── T20: gemini speed fixes ───────────────────────────────────────────────────


def test_thinking_extra_body_and_call_llm_text():
    def g(level):
        return {"thinking_config": {"thinking_level": level}}

    want = {"google": g("low")}
    old = {k: os.environ.pop(k, None) for k in ("SLIDE_THINKING_LEVEL", "AGENT_THINKING_LEVEL")}
    try:
        fam = llm_utils._detect_model_family
        for m in ("gemini-3.5-flash", "gemini-4-argon", "gemini-4-argon-long", "gemini-4-hydrogen", "gemini-4-hydrogen-long", "gemini-4-neon", "gemini-4-neon-long", "gemini-5.0-pro-preview", "litellm/gemini-5-flash"):
            assert fam(m) == "gemini", m
        for m in ("claude-sonnet-5.5", "claude-haiku-5.5", "claude-opus-6.0", "anthropic/claude-4", "litellm/claude-sonnet-6.0"):
            assert fam(m) == "claude", m
        for m in ("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.4", "gpt-7-turbo", "gpt-7", "o1-pro", "o3-mini", "o3-pro", "o4-high", "o4-mini", "openai/gpt-5.4"):
            assert fam(m) == "openai", m
        for m in ("GLM-5.3", "glm-6"):
            assert fam(m) == "glm", m
        for m in ("dolphin-mistral-24b", "Qwen3-30B-abliterated", "huihui-x", "ollama/orion"):
            assert fam(m) == "other", m
        assert llm_utils._is_gemini_model("Gemini-4-Argon") and not llm_utils._is_gemini_model("gpt-5.4")

        eb = llm_utils._thinking_extra_body
        assert eb("gemini-4-hydrogen") == want and eb("gemini-5.0-pro") == want
        assert eb("gemini-4-argon-long") == {"google": g("low"), "extra_body": {"google": g("low")}}
        assert eb("gemini-4-hydrogen-long") == {"google": g("low"), "extra_body": {"google": g("low")}}
        assert eb("gemini-4-neon-long") == {"google": g("low"), "extra_body": {"google": g("low")}}
        for m in ("claude-sonnet-5.5", "claude-opus-6.0"):
            assert eb(m) == {"output_config": {"effort": "low"}}, m
        for m in ("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.4", "gpt-7.0", "gpt-7-turbo", "o3-mini", "o4-high", "GLM-5.3", "glm-6"):
            assert eb(m) == {"reasoning_effort": "low"}, m
        assert eb("dolphin-mistral-24b") is None
        assert "reasoning_effort" not in str(eb("gemini-4-hydrogen"))
        assert llm_utils._thinking_override_kwargs("gpt-5.4") == {"extra_body": {"reasoning_effort": "low"}}
        assert llm_utils._thinking_override_kwargs("dolphin-mistral-24b") == {}
        for off in ("default", "off", "none", ""):
            os.environ["SLIDE_THINKING_LEVEL"] = off
            for m in ("gemini-4-hydrogen", "claude-sonnet-5.5", "gpt-6.1-sol", "GLM-5.3"):
                assert eb(m) is None, (off, m)
        os.environ["SLIDE_THINKING_LEVEL"] = "medium"
        assert eb("gemini-4-hydrogen")["google"]["thinking_config"]["thinking_level"] == "medium"
        assert eb("claude-sonnet-5.5") == {"output_config": {"effort": "medium"}}
        assert eb("gpt-6.1-sol") == {"reasoning_effort": "medium"}
        assert eb("gemini-4-hydrogen", "agent") == want  # separate env
        os.environ.pop("SLIDE_THINKING_LEVEL")

        msgs = [{"role": "user", "content": "hi"}]
        c = FakeClient([("ok", "stop")])
        _run(llm_utils.call_llm_text(c, "gemini-4-hydrogen", msgs))
        assert c.calls[0]["extra_body"] == want and "reasoning_effort" not in c.calls[0] and c.calls[0]["stream"] is False
        c = FakeClient([("ok", "stop")])
        _run(llm_utils.call_llm_text(c, "claude-sonnet-5.5", msgs))
        assert c.calls[0]["stream"] is True and c.calls[0]["extra_body"] == {"output_config": {"effort": "low"}}
        c = FakeClient([("ok", "stop")])
        _run(llm_utils.call_llm_text(c, "gpt-6.1-sol", msgs))
        assert c.calls[0]["stream"] is True and c.calls[0]["extra_body"] == {"reasoning_effort": "low"}
        c = FakeClient([("ok", "stop")])
        _run(llm_utils.call_llm_text(c, "dolphin-mistral-24b", msgs))
        assert "extra_body" not in c.calls[0]

        class Err(Exception):
            def __init__(self, body, status=400):
                super().__init__(body)
                self.status_code = status
                self.response = SimpleNamespace(status_code=status, text=body)

        assert llm_utils._is_thinking_param_error(Err("Unsupported parameter: reasoning_effort"))
        assert llm_utils._is_thinking_param_error(Err("Extra inputs are not permitted", 422))
        assert not llm_utils._is_thinking_param_error(Err("max_tokens is too large"))
        assert not llm_utils._is_thinking_param_error(Err("Unsupported parameter: reasoning_effort", 500))

        c = FakeClient([Err("Unknown field thinking_config"), ("ok", "stop")])
        text, _ = _run(llm_utils.call_llm_text(c, "gemini-4-hydrogen", msgs))
        assert text == "ok" and "extra_body" in c.calls[0] and "extra_body" not in c.calls[1]
        for m, body in (("gpt-5.4", "Unsupported parameter: reasoning_effort"), ("claude-sonnet-5.5", "Unknown field output_config")):
            c = FakeClient([Err(body), ("ok", "stop")])
            text, _ = _run(llm_utils.call_llm_text(c, m, msgs))
            assert text == "ok" and len(c.calls) == 2, m
            assert c.calls[0]["stream"] and "extra_body" in c.calls[0] and "extra_body" not in c.calls[1], m
        # token-limit 400 still takes the 16000 path, keeping the override
        c = FakeClient([Err("max_tokens is too large"), ("ok", "stop")])
        _run(llm_utils.call_llm_text(c, "gpt-5.4", msgs))
        assert c.calls[1]["max_tokens"] == 16000 and "extra_body" in c.calls[1]
    finally:
        for k, v in old.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


def test_parse_outline_header_variants():
    cases = [
        ("#### P01 \u2014 Slide 01: Cover (Chanoyu: The Way of Tea)", 1, "Cover (Chanoyu: The Way of Tea)"),
        ("#### P02 \u2014 Slide 02: The Four Pillars \u2014 Wa, Kei", 2, "The Four Pillars \u2014 Wa, Kei"),
        ("### Slide 01: Cover \u2014 Chanoyu", 1, "Cover \u2014 Chanoyu"),
        ("#### Page 1 - Intro", 1, "Intro"),
        ("#### P01: Foo", 1, "Foo"),
        ("##### Page 02: B", 2, "B"),
        ("#### \u7b2c3\u9875\uff1a\u5185\u5bb9", 3, "\u5185\u5bb9"),
        ("#### Slide 03", 3, ""),
        ("#### P7 \u2014 Page 7 \u2013 X", 7, "X"),
        ("#### Slide 01: 2024 Plan", 1, "2024 Plan"),
    ]
    for head, num, name in cases:
        o = ss.parse_outline(head + "\n- **Title**: T\n")
        assert list(o) == [num] and o[num].name == name, (head, {k: v.name for k, v in o.items()})
    for bad in ("### Part 1: Chapter", "#### Phase 2", "#### Page Roster"):
        assert ss.parse_outline(bad + "\n") == {}, bad
    # bold / bulleted fallback when no heading matches
    o = ss.parse_outline("## IX. Pages\n**Slide 01: Cover**\n- **Title**: A\n- **Slide 2 \u2014 Intro**\n- **Layout**: grid\n")
    assert sorted(o) == [1, 2] and o[1].name == "Cover" and o[2].name == "Intro" and o[2].layout == "grid", o


def test_icons_block_and_auto_resolve():
    import web.tools as tl
    with tempfile.TemporaryDirectory() as t:
        root = Path(t)
        old_root = tl.REPO_ROOT
        tl.REPO_ROOT = root
        try:
            lib = root / "skills" / "ppt-master" / "templates" / "icons" / "tabler-outline"
            lib.mkdir(parents=True)
            for n in ("cup", "teapot", "chart-bar", "chart-bar-off", "users"):
                (lib / f"{n}.svg").write_text(f"<svg>{n}</svg>")
            res = _run(dispatch_tool("list_dir", {"path": str(lib), "pattern": "cup"}, "j", FakeStore()))
            assert "error" in res and "icon_sync" in res["error"] and "entries" not in res
            proj = root / "projects" / "p"
            proj.mkdir(parents=True)
            resolved, unresolved = tl._resolve_missing_icons(proj, ["tabler-outline/tea", "tabler-outline/chart", "tabler-outline/users", "tabler-outline/zzzz"])
            assert resolved["tabler-outline/tea"] == "tabler-outline/cup"
            assert resolved["tabler-outline/chart"] == "tabler-outline/chart-bar"
            assert "tabler-outline/users" not in resolved and unresolved == ["tabler-outline/zzzz"]
            d = proj / "icons" / "tabler-outline"
            assert (d / "cup.svg").is_file() and (d / "tea.svg").is_file() and (d / "chart-bar.svg").is_file() and (d / "chart.svg").is_file()
            assert (d / "tea.svg").read_text() == "<svg>cup</svg>"
        finally:
            tl.REPO_ROOT = old_root
    block = agent_runner._project_block({"path": "/app/projects/x", "canvas": "ppt169", "sources": []})
    assert "never list_dir templates/icons" in block and 'pattern=\"chart\"' not in block and "STRATEGIST CATALOG" in block


def test_read_file_batch_and_compact_history():
    with tempfile.TemporaryDirectory() as t:
        a, b = Path(t) / "a.txt", Path(t) / "b.txt"
        a.write_text("AAA"); b.write_text("BBB")
        r = _run(dispatch_tool("read_file", {"paths": [str(a), str(b), str(Path(t) / "nope")]}, "j", FakeStore()))
        fs = r["files"]
        assert [f.get("content") for f in fs[:2]] == ["AAA", "BBB"] and "error" in fs[2]
        assert _run(dispatch_tool("read_file", {"path": str(a)}, "j", FakeStore())) == {"content": "AAA", "path": str(a)}
        assert "error" in _run(dispatch_tool("read_file", {}, "j", FakeStore()))
        r = _run(dispatch_tool("read_file", {"path": str(a), "paths": [str(b)]}, "j", FakeStore()))
        assert [f["content"] for f in r["files"]] == ["AAA", "BBB"]
    schema = next(x for x in get_tool_definitions() if x["function"]["name"] == "read_file")["function"]["parameters"]
    assert schema["properties"]["paths"]["items"] == {"type": "string"} and schema["required"] == []

    def call(cid, name, args):
        return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

    with tempfile.TemporaryDirectory() as t:
        proj = Path(t)
        (proj / "design_spec.md").write_text("x"); (proj / "spec_lock.md").write_text("y")
        ref = "/app/skills/ppt-master/references/strategist.md"
        spec = str(proj / "design_spec.md")
        big = json.dumps({"files": [{"path": ref, "content": "R" * 5000}, {"path": spec, "content": "S" * 5000}]})
        msgs = [
            {"role": "user", "content": "SKILL"}, {"role": "assistant", "content": "ready"}, {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [call("r1", "read_file", {"paths": [ref, spec]})]},
            {"role": "tool", "tool_call_id": "r1", "content": big},
            {"role": "assistant", "content": None, "tool_calls": [call("r2", "list_dir", {"path": "/app/y"})]},
            {"role": "tool", "tool_call_id": "r2", "content": "ok"},
            {"role": "assistant", "content": None, "tool_calls": [call("r3", "list_dir", {"path": "/app/z"})]},
            {"role": "tool", "tool_call_id": "r3", "content": "ok"},
        ]
        freed = agent_runner._compact_history(msgs, str(proj), "gemini-4-hydrogen")
        out = json.loads(msgs[4]["content"])
        assert freed > 0 and out["files"][0].get("compacted") and out["files"][1]["content"] == "S" * 5000
        agent_runner._assert_pairing(msgs)
        assert agent_runner._compact_history(msgs, str(proj), "gemini-4-hydrogen") == 0


def test_strategist_catalog_completeness():
    import re as _re
    from web import skill_prompt as sp
    cat = sp.build_strategist_catalog()
    ref = REPO / "skills" / "ppt-master" / "references"
    for d in ("modes", "visual-styles", "image-renderings", "image-palettes"):
        stems = [p.stem for p in (ref / d).glob("*.md") if p.stem != "_index"]
        assert stems, d
        for stem in stems:
            assert stem in cat, (d, stem)
    assert len([p for p in (ref / "modes").glob("*.md") if p.stem != "_index"]) == 5
    skel_heads = set(_re.findall(r"^## (\w+)", sp._SPEC_LOCK_SKELETON, _re.MULTILINE))
    expected_heads = {
        "canvas", "communication", "mode", "visual_style", "colors",
        "typography", "icons", "images", "page_rhythm", "page_visualizations",
        "pptx_structure", "forbidden",
    }
    assert skel_heads == expected_heads, (skel_heads ^ expected_heads)
    assert "DO NOT need to be read" in cat and "BATCH your tool calls" in sp.get_system_prompt()


REMOVED_IMAGE_MODELS = ("gpt-image-1", "gpt-image-1-mini", "gemini-3-pro-image", "gemini-3.1-flash-lite-image")


class _Env:
    """Temporarily set/unset env vars."""

    def __init__(self, **kv):
        self.kv, self.old = kv, {}

    def __enter__(self):
        for k, v in self.kv.items():
            self.old[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def __exit__(self, *a):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_image_models_allowlist_parsing_and_default():
    from web import image_models as im
    with _Env(IMAGE_MODELS_ALLOWED=None, OPENAI_MODEL=None):
        assert im.allowed_models() == ["gpt-image-2.5-sunburst", "gpt-image-2", "gpt-image-2.5-flare", "gemini-3.1-flash-image"]
        assert im.default_model() == "gpt-image-2.5-sunburst"
    with _Env(IMAGE_MODELS_ALLOWED="  a-model ,b-model,, a-model ", OPENAI_MODEL=" b-model "):
        assert im.allowed_models() == ["a-model", "b-model"]
        assert im.default_model() == "b-model"
        assert im.is_allowed("a-model") and not im.is_allowed("gpt-image-1") and not im.is_allowed(None)
    with _Env(IMAGE_MODELS_ALLOWED="   ", OPENAI_MODEL=""):
        assert len(im.allowed_models()) == 4 and im.default_model() == "gpt-image-2.5-sunburst"


def test_image_models_manifest_sanitizing():
    from web import image_models as im
    with _Env(IMAGE_MODELS_ALLOWED=None, OPENAI_MODEL="gpt-image-2"), tempfile.TemporaryDirectory() as t:
        mp = Path(t) / "image_prompts.json"
        items = [
            {"filename": "a.png", "prompt": "p", "aspect_ratio": "16:9", "status": "Pending", "model": "gpt-image-1"},
            {"id": "img2", "filename": "b.png", "prompt": "p", "aspect_ratio": "16:9", "status": "Pending", "model": "gemini-3.1-flash-image"},
            {"filename": "c.png", "prompt": "p", "aspect_ratio": "16:9", "status": "Pending"},
            {"filename": "d.png", "prompt": "p", "aspect_ratio": "16:9", "status": "Pending", "model": "gemini-3-pro-image"},
        ]
        mp.write_text(json.dumps({"deck_style_anchor": "x", "items": items}))
        args, notes = im.sanitize_image_gen_call(["--manifest", str(mp), "-o", t], lambda p: Path(p))
        assert args == ["--manifest", str(mp), "-o", t]
        data = json.loads(mp.read_text())
        assert data["deck_style_anchor"] == "x"
        its = data["items"]
        assert "model" not in its[0] and "model" not in its[3] and "model" not in its[2]
        assert its[1]["model"] == "gemini-3.1-flash-image"
        assert len(notes) == 2
        assert notes[0] == "[image-model-allowlist] item a.png: model 'gpt-image-1' not allowed -> using default 'gpt-image-2'"
        assert "item d.png" in notes[1] and "gemini-3-pro-image" in notes[1]
        assert not list(Path(t).glob("*.tmp"))
        # second pass is a no-op
        assert im.sanitize_manifest(mp) == []
        # --manifest=<path> form
        mp.write_text(json.dumps({"items": [{"filename": "z.png", "model": "gpt-image-1-mini"}]}))
        _, notes = im.sanitize_image_gen_call([f"--manifest={mp}"], lambda p: Path(p))
        assert len(notes) == 1 and "model" not in json.loads(mp.read_text())["items"][0]


def test_image_models_cli_flag_sanitizing():
    from web import image_models as im
    with _Env(IMAGE_MODELS_ALLOWED=None, OPENAI_MODEL=None):
        args, notes = im.sanitize_image_gen_call(["a prompt", "--model", "gpt-image-1", "--aspect_ratio", "16:9"], lambda p: Path(p))
        assert args == ["a prompt", "--aspect_ratio", "16:9"]
        assert notes == ["[image-model-allowlist] cli: model 'gpt-image-1' not allowed -> using default 'gpt-image-2.5-sunburst'"]
        args, notes = im.sanitize_image_gen_call(["p", "-m", "gpt-image-1-mini"], lambda p: Path(p))
        assert args == ["p"] and len(notes) == 1
        args, notes = im.sanitize_image_gen_call(["p", "--model=gemini-3-pro-image", "-f", "x"], lambda p: Path(p))
        assert args == ["p", "-f", "x"] and len(notes) == 1
        for ok in ("gpt-image-2.5-sunburst", "gpt-image-2", "gpt-image-2.5-flare", "gemini-3.1-flash-image"):
            args, notes = im.sanitize_image_gen_call(["p", "--model", ok], lambda p: Path(p))
            assert args == ["p", "--model", ok] and notes == []


def test_image_models_failure_safe():
    from web import image_models as im
    with _Env(IMAGE_MODELS_ALLOWED=None, OPENAI_MODEL=None), tempfile.TemporaryDirectory() as t:
        bad = Path(t) / "bad.json"
        bad.write_text("{not json")
        args, notes = im.sanitize_image_gen_call(["--manifest", str(bad)], lambda p: Path(p))
        assert args == ["--manifest", str(bad)] and notes == [] and bad.read_text() == "{not json"
        for body in ('[1,2]', '{"items": "nope"}', '{"items": [1, null, {"model": 5}]}'):
            bad.write_text(body)
            args, notes = im.sanitize_image_gen_call(["--manifest", str(bad)], lambda p: Path(p))
            assert args == ["--manifest", str(bad)]
        # missing manifest file, and a resolver that raises
        args, notes = im.sanitize_image_gen_call(["--manifest", str(Path(t) / "none.json")], lambda p: Path(p))
        assert notes == []

        def boom(p):
            raise RuntimeError("x")
        args, notes = im.sanitize_image_gen_call(["--manifest", "m.json", "--model", "gpt-image-1"], boom)
        assert args == ["--manifest", "m.json"] and len(notes) == 1  # CLI part still applied
        # dispatch_tool path: a malformed manifest must not break run_script
        import web.tools as tl
        old = tl.REPO_ROOT
        tl.REPO_ROOT = Path(t)
        try:
            sd = Path(t) / "skills" / "ppt-master" / "scripts"
            sd.mkdir(parents=True)
            (sd / "image_gen.py").write_text("import sys; print('ARGS', sys.argv[1:])")
            res = _run(dispatch_tool("run_script", {"script": "skills/ppt-master/scripts/image_gen.py",
                                                    "args": ["--manifest", str(bad), "--model", "gpt-image-1"]}, "j", FakeStore()))
            assert res["returncode"] == 0 and "--model" not in res["output"].split("[image-model-allowlist]")[0]
            assert "[image-model-allowlist] cli: model 'gpt-image-1' not allowed" in res["output"]
        finally:
            tl.REPO_ROOT = old


def test_project_block_lists_image_models():
    with _Env(IMAGE_MODELS_ALLOWED=None, OPENAI_MODEL=None):
        block = agent_runner._project_block({"path": "/app/projects/x", "canvas": "ppt169", "sources": []})
        sec = block.split("IMAGE MODELS", 1)[1].split("STRATEGIST CATALOG", 1)[0]
        assert len(sec) < 950, len(sec)
        assert "default = gpt-image-2.5-sunburst." in sec
        for n in ("gpt-image-2.5-sunburst", "gpt-image-2", "gpt-image-2.5-flare", "gemini-3.1-flash-image"):
            assert n in sec
        import re as _re
        for n in REMOVED_IMAGE_MODELS:  # exact-token check
            assert not _re.search(r"(?<![\w.-])" + _re.escape(n) + r"(?![\w.-])", block), n
        assert "Leave `model` unset" in sec
    with _Env(IMAGE_MODELS_ALLOWED="gpt-image-2,x-model", OPENAI_MODEL="gpt-image-2"):
        sec = agent_runner._project_block({"path": "/p", "sources": []})
        assert "x-model" in sec and "gpt-image-2.5-sunburst" not in sec


def test_v7_spec_lock_and_catalog_and_guards():
    from web import skill_prompt as sp
    cat = sp.build_strategist_catalog()
    assert "<!-- ppt-master-schema: spec-lock/v1 -->" in cat
    assert "## communication" in cat and "## page_visualizations" in cat and "## pptx_structure" in cat
    assert "simple-icons" in cat and "phosphor-duotone" in cat
    # svg_editor/server.py interception
    res = _run(dispatch_tool("run_script", {"script": "skills/ppt-master/scripts/svg_editor/server.py", "args": []}, "j", FakeStore()))
    assert res["returncode"] == 0 and "disabled" in res["output"]
    # v7.1.0 spec_lock parsing with pipe-delimited images + page_visualizations
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "proj"
        p.mkdir()
        (p / "spec_lock.md").write_text(
            "<!-- ppt-master-schema: spec-lock/v1 -->\n# Execution Lock\n"
            "## canvas\n- viewBox: 0 0 1280 720\n"
            "## communication\n- primary_language: ja\n"
            "## images\n- img_hero: images/hero.png | source=ai | crop=no-crop\n"
            "## page_visualizations\n- P03: chart/line_chart\n",
            encoding="utf-8",
        )
        _raw, info = ss.read_spec_lock(p)
        assert info["primary_language"] == "ja"
        assert info["images"]["img_hero"] == "images/hero.png"
        assert info["page_visualizations"]["P03"] == "chart/line_chart"



def test_new_v7_job_options_prompt_and_store():
    # 1. Defaults must not inject optional v7 feature directives
    default_msg = agent_runner._build_user_message("Quarterly Review", "ppt169", "gpt-5", [])
    assert isinstance(default_msg, str)
    for forbidden in (
        "Editable Native PowerPoint Charts & Tables",
        "Native-ready=yes",
        "data-pptx-replace-with",
        "Transparent Cutout / Isolated Illustrations",
        '"background": "transparent"',
        "Native PowerPoint Hyperlinks",
        "**Hyperlinks**",
        "#slide-N",
        "icon library preference",
    ):
        assert forbidden not in default_msg, f"Unexpected default directive: {forbidden}"

    # 2. All toggles enabled + tabler-outline icon library preference
    full_msg = agent_runner._build_user_message(
        "Quarterly Review",
        "ppt169",
        "gpt-5",
        [],
        editable_charts_tables=True,
        cutout_images=True,
        native_hyperlinks=True,
        icon_library_pref="tabler-outline",
    )
    assert "Native-ready=yes" in full_msg
    assert "## page_visualizations" in full_msg
    assert 'data-pptx-replace-with="chart"' in full_msg
    assert 'data-pptx-replace-with="table"' in full_msg
    assert "--native-charts-and-tables" in full_msg
    assert '"background": "transparent"' in full_msg
    assert 'preserveAspectRatio="xMidYMid meet"' in full_msg
    assert "**Hyperlinks**" in full_msg
    assert "#slide-N" in full_msg
    assert '<a href="...">` links' in full_msg
    assert "User's icon library preference: **tabler-outline**." in full_msg
    assert "`icons.library: tabler-outline` (and set `icons.stroke_width: 1.5` or `2`) in `spec_lock.md`" in full_msg
    assert "use only `tabler-outline` icons" in full_msg

    # 3. Remaining icon_library_pref variants
    msg_phosphor = agent_runner._build_user_message(
        "Quarterly Review", "ppt169", "gpt-5", [], icon_library_pref="phosphor-duotone"
    )
    assert "User's icon library preference: **phosphor-duotone**." in msg_phosphor
    assert "`icons.library: phosphor-duotone` in `spec_lock.md`" in msg_phosphor
    assert "icons.stroke_width" not in msg_phosphor
    assert "use only `phosphor-duotone` icons" in msg_phosphor

    msg_simple = agent_runner._build_user_message(
        "Quarterly Review", "ppt169", "gpt-5", [], icon_library_pref="simple-icons"
    )
    assert "User's icon library preference: **simple-icons** (brand/tech marks)." in msg_simple
    assert "`icons.library` to be one of `tabler-outline|tabler-filled|chunk-filled|phosphor-duotone|none`" in msg_simple
    assert "`simple-icons/<brand>`" in msg_simple
    assert "`icons.inventory`" in msg_simple

    msg_none = agent_runner._build_user_message(
        "Quarterly Review", "ppt169", "gpt-5", [], icon_library_pref="none"
    )
    assert "User's icon library preference: **none** (no bundled icons)." in msg_none
    assert "`icons.library: none` and `icons.inventory: none` in `spec_lock.md`, skip `icon_sync.py`" in msg_none

    # 4. JobStore SQLite schema creation, legacy migration, and bool coercion
    import sqlite3
    import web.job_store as js_mod

    if hasattr(js_mod, "_init_db"):
        orig_db = js_mod.DB_PATH
        orig_projects = js_mod.PROJECTS_DIR
        created_ids: list[str] = []
        try:
            with tempfile.TemporaryDirectory() as t:
                tmp_root = Path(t)
                js_mod.PROJECTS_DIR = tmp_root / "projects"
                js_mod.PROJECTS_DIR.mkdir()

                # Fresh DB schema
                fresh_db = tmp_root / "fresh.db"
                js_mod.DB_PATH = fresh_db
                js_mod._init_db()
                with sqlite3.connect(str(fresh_db)) as conn:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                assert "native_charts_tables" in cols

                store = js_mod.JobStore()
                jid_true = store.create_job(topic="Native On", model="gpt-5", native_charts_tables=True)
                jid_false = store.create_job(topic="Native Off", model="gpt-5")
                created_ids.extend([jid_true, jid_false])

                got_true = store.get_job(jid_true)
                got_false = store.get_job(jid_false)
                assert got_true is not None and got_true["native_charts_tables"] is True
                assert got_false is not None and got_false["native_charts_tables"] is False

                store.set_project_path(jid_true, str(js_mod.PROJECTS_DIR / "deck_true"))
                store.set_project_path(jid_false, str(js_mod.PROJECTS_DIR / "deck_false"))
                store.set_status(jid_true, "done")
                store.set_status(jid_false, "done")
                listed = {j["id"]: j for j in store.list_jobs()}
                assert listed[jid_true]["native_charts_tables"] is True
                assert listed[jid_false]["native_charts_tables"] is False

                # Legacy DB without native_charts_tables column migrates cleanly
                legacy_db = tmp_root / "legacy.db"
                with sqlite3.connect(str(legacy_db)) as conn:
                    conn.execute(
                        """
                        CREATE TABLE jobs (
                            id TEXT PRIMARY KEY,
                            status TEXT NOT NULL DEFAULT 'queued',
                            project_path TEXT,
                            log TEXT NOT NULL DEFAULT '',
                            confirm_data TEXT,
                            confirm_result TEXT,
                            error_message TEXT,
                            topic TEXT,
                            model TEXT,
                            slide_count INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        "INSERT INTO jobs (id, status, project_path, topic, model, slide_count, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        ("legacy-1", "done", str(js_mod.PROJECTS_DIR / "deck_legacy"), "Old Deck", "gpt-5", 3,
                         "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
                    )
                    conn.commit()

                js_mod.DB_PATH = legacy_db
                js_mod._init_db()
                with sqlite3.connect(str(legacy_db)) as conn:
                    migrated_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                assert "native_charts_tables" in migrated_cols

                legacy_job = store.get_job("legacy-1")
                assert legacy_job is not None and legacy_job["native_charts_tables"] is False

                jid_migrated = store.create_job(topic="Migrated On", model="gpt-5", native_charts_tables=True)
                created_ids.append(jid_migrated)
                store.set_project_path(jid_migrated, str(js_mod.PROJECTS_DIR / "deck_migrated"))
                store.set_status(jid_migrated, "done")

                migrated_list = {j["id"]: j for j in store.list_jobs()}
                assert migrated_list["legacy-1"]["native_charts_tables"] is False
                assert migrated_list[jid_migrated]["native_charts_tables"] is True
        finally:
            js_mod.DB_PATH = orig_db
            js_mod.PROJECTS_DIR = orig_projects
            for jid in created_ids:
                js_mod._confirm_events.pop(jid, None)
                js_mod._cancel_events.pop(jid, None)
                js_mod._log_queues.pop(jid, None)
                js_mod._log_len.pop(jid, None)


def test_generation_duration_formatting_and_store():
    # 1. Human-readable duration formatting
    assert agent_runner._format_duration(0) == "0s"
    assert agent_runner._format_duration(42) == "42s"
    assert agent_runner._format_duration(135) == "2m 15s"
    assert agent_runner._format_duration(3912) == "1h 05m 12s"

    # 2. JobStore SQLite duration_seconds persistence, non-mutating updated_at, and legacy fallback
    import sqlite3
    import web.job_store as js_mod

    if hasattr(js_mod, "_init_db"):
        orig_db = js_mod.DB_PATH
        orig_projects = js_mod.PROJECTS_DIR
        created_ids: list[str] = []
        try:
            with tempfile.TemporaryDirectory() as t:
                tmp_root = Path(t)
                js_mod.PROJECTS_DIR = tmp_root / "projects"
                js_mod.PROJECTS_DIR.mkdir()

                # Fresh DB schema
                fresh_db = tmp_root / "fresh.db"
                js_mod.DB_PATH = fresh_db
                js_mod._init_db()
                with sqlite3.connect(str(fresh_db)) as conn:
                    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                assert "duration_seconds" in cols

                store = js_mod.JobStore()
                jid = store.create_job(topic="Timed Deck", model="gpt-5")
                created_ids.append(jid)
                store.set_project_path(jid, str(js_mod.PROJECTS_DIR / "timed_deck"))
                store.set_status(jid, "done")

                before = store.get_job(jid)
                assert before is not None
                updated_before = before["updated_at"]

                store.set_duration(jid, 125.43)
                after = store.get_job(jid)
                assert after is not None
                assert after["duration_seconds"] == 125.4
                assert after["updated_at"] == updated_before

                listed = {j["id"]: j for j in store.list_jobs()}
                assert listed[jid]["duration_seconds"] == 125.4

                # Legacy DB without duration_seconds column migrates cleanly
                legacy_db = tmp_root / "legacy.db"
                with sqlite3.connect(str(legacy_db)) as conn:
                    conn.execute(
                        """
                        CREATE TABLE jobs (
                            id TEXT PRIMARY KEY,
                            status TEXT NOT NULL DEFAULT 'queued',
                            project_path TEXT,
                            log TEXT NOT NULL DEFAULT '',
                            confirm_data TEXT,
                            confirm_result TEXT,
                            error_message TEXT,
                            topic TEXT,
                            model TEXT,
                            slide_count INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL,
                            updated_at TEXT NOT NULL
                        )
                        """
                    )
                    legacy_rows = [
                        ("legacy-ok", "done", str(js_mod.PROJECTS_DIR / "deck_ok"), "OK", "gpt-5", 3,
                         "2026-01-01T00:00:00", "2026-01-01T00:03:05.440000"),
                        ("legacy-86400", "done", str(js_mod.PROJECTS_DIR / "deck_86400"), "Long", "gpt-5", 3,
                         "2026-01-01T00:00:00", "2026-01-02T00:00:00"),
                        ("legacy-zero", "done", str(js_mod.PROJECTS_DIR / "deck_zero"), "Zero", "gpt-5", 3,
                         "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
                        ("legacy-neg", "done", str(js_mod.PROJECTS_DIR / "deck_neg"), "Neg", "gpt-5", 3,
                         "2026-01-01T00:01:00", "2026-01-01T00:00:00"),
                    ]
                    conn.executemany(
                        "INSERT INTO jobs (id, status, project_path, topic, model, slide_count, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        legacy_rows,
                    )
                    conn.commit()

                js_mod.DB_PATH = legacy_db
                js_mod._init_db()
                with sqlite3.connect(str(legacy_db)) as conn:
                    migrated_cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
                assert "duration_seconds" in migrated_cols

                assert store.get_job("legacy-ok")["duration_seconds"] == 185.4
                assert store.get_job("legacy-86400")["duration_seconds"] is None
                assert store.get_job("legacy-zero")["duration_seconds"] is None
                assert store.get_job("legacy-neg")["duration_seconds"] is None

                migrated_list = {j["id"]: j for j in store.list_jobs()}
                assert migrated_list["legacy-ok"]["duration_seconds"] == 185.4
                assert migrated_list["legacy-86400"]["duration_seconds"] is None
                assert migrated_list["legacy-zero"]["duration_seconds"] is None
                assert migrated_list["legacy-neg"]["duration_seconds"] is None
        finally:
            js_mod.DB_PATH = orig_db
            js_mod.PROJECTS_DIR = orig_projects
            for jid in created_ids:
                js_mod._confirm_events.pop(jid, None)
                js_mod._cancel_events.pop(jid, None)
                js_mod._log_queues.pop(jid, None)
                js_mod._log_len.pop(jid, None)


def test_v7_native_fallback_stamping_and_image_status_sync():
    # 1. _sync_design_spec_image_statuses updates existing Pending rows by Acquire via,
    #    leaves missing Pending rows untouched, and is idempotent on repeat calls.
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        proj = _make_project(tmp)
        img_dir = proj / "images"
        img_dir.mkdir(exist_ok=True)
        (img_dir / "hero_ai.png").write_bytes(b"png")
        (img_dir / "photo_web.jpg").write_bytes(b"jpg")
        (img_dir / "logo_user.png").write_bytes(b"png")

        spec_content = (
            "# Design Spec\n\n"
            "## VIII. Image Resource List\n\n"
            "| Filename | Acquire via | Target Page | Status |\n"
            "| --- | --- | --- | --- |\n"
            "| `hero_ai.png` | ai | P01 | Pending |\n"
            "| `photo_web.jpg` | web | P02 | Pending |\n"
            "| `logo_user.png` | user | P03 | Pending |\n"
            "| `missing.png` | ai | P04 | Pending |\n\n"
            "## IX. Page-by-Page Outline\n\n"
            "#### Slide 01 - Overview\n"
            "- **Title**: Overview\n"
            "- **Layout**: Clean title\n\n"
            "#### Slide 02 - Sales Comparison\n"
            "- **Title**: Sales Comparison\n"
            "- **Native-ready**: grouped_bar_chart=yes\n"
        )
        (proj / "design_spec.md").write_text(spec_content, encoding="utf-8")

        updated_first = ss._sync_design_spec_image_statuses(proj)
        assert updated_first == 3, updated_first
        synced = (proj / "design_spec.md").read_text(encoding="utf-8")
        assert "| `hero_ai.png` | ai | P01 | Generated |" in synced, synced
        assert "| `photo_web.jpg` | web | P02 | Sourced |" in synced, synced
        assert "| `logo_user.png` | user | P03 | Existing |" in synced, synced
        assert "| `missing.png` | ai | P04 | Pending |" in synced, synced

        updated_second = ss._sync_design_spec_image_statuses(proj)
        assert updated_second == 0, updated_second

        # 2. build_slide_messages injects <native_data_interface> iff Native-ready has =yes
        msgs_plain = ss.build_slide_messages(proj, 1, "01_overview.svg", "", False, None)
        assert "<native_data_interface>" not in msgs_plain[1]["content"]

        msgs_native = ss.build_slide_messages(proj, 2, "02_sales.svg", "", False, None)
        assert "<native_data_interface>" in msgs_native[1]["content"]

        # 3. _stamp_native_fallbacks returns (True, "") on plain SVGs and stamps
        #    data-pptx-fallback-sha256 onto a valid native chart <g> element.
        plain_svg = proj / "svg_output" / "01_plain.svg"
        plain_svg.write_text(GOOD_SVG, encoding="utf-8")
        assert ss._stamp_native_fallbacks(plain_svg) == (True, "")
        assert "data-pptx-fallback-sha256=" not in plain_svg.read_text(encoding="utf-8")

        chart_svg = proj / "svg_output" / "02_chart.svg"
        chart_svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" width="1280" height="720">'
            '<rect width="1280" height="720" fill="#FFFFFF"/>'
            '<g id="grouped_bar_chart" data-pptx-bounds="80 140 1120 460" data-pptx-replace-with="chart">'
            '<metadata type="application/json">'
            '{"name":"grouped_bar_chart","x":80,"y":140,"width":1120,"height":460,"type":"column",'
            '"categories":["Q1","Q2"],"series":[{"name":"2025","values":[10,20]}]}'
            '</metadata>'
            '<rect x="200" y="300" width="80" height="200" fill="#2563EB"/>'
            '<rect x="420" y="200" width="80" height="300" fill="#2563EB"/>'
            '</g></svg>',
            encoding="utf-8",
        )
        ok, msg = ss._stamp_native_fallbacks(chart_svg)
        assert ok is True, msg
        stamped_text = chart_svg.read_text(encoding="utf-8")
        assert 'data-pptx-fallback-sha256="' in stamped_text, stamped_text
        # Verify attribute is on the <g> element itself
        g_open = stamped_text[stamped_text.index("<g "):stamped_text.index(">", stamped_text.index("<g ")) + 1]
        assert "data-pptx-replace-with=\"chart\"" in g_open and "data-pptx-fallback-sha256=\"" in g_open, g_open


def test_native_projection_blocker_promotion_and_checklist():
    with tempfile.TemporaryDirectory() as t:
        table_svg = Path(t) / "02_table.svg"
        table_svg.write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" width="1280" height="720" font-family="Arial">'
            '<rect width="1280" height="720" fill="#FFFFFF"/>'
            '<g id="tea_table" data-pptx-bounds="80 140 1120 300" data-pptx-replace-with="table">'
            '<metadata type="application/json">'
            '{"schema":"ppt-master.semantic-table.v2","name":"tea_table","x":80,"y":140,"width":1120,"height":300,'
            '"columns":["Cultivar","Region"],'
            '"rows":[["Sencha","Shizuoka"],["Gyokuro","Uji"]]}'
            '</metadata>'
            '<rect x="80" y="140" width="1120" height="60" fill="#1F4E3D"/>'
            '<text x="100" y="176" font-size="18" font-weight="700" text-anchor="start" fill="#FFFFFF">Cultivar</text>'
            '<text x="660" y="176" font-size="18" font-weight="700" text-anchor="start" fill="#FFFFFF">Region</text>'
            '<rect x="80" y="200" width="1120" height="120" fill="#F8FAF8"/>'
            '<text x="100" y="250" font-size="16" fill="#1A1A1A">Sencha</text>'
            '<text x="660" y="250" font-size="16" fill="#1A1A1A">Shizuoka</text>'
            '<rect x="80" y="320" width="1120" height="120" fill="#FFFFFF"/>'
            '<text x="100" y="370" font-size="16" fill="#1A1A1A">Gyokuro</text>'
            '<text x="660" y="370" font-size="16" fill="#1A1A1A">Uji</text>'
            '</g></svg>',
            encoding="utf-8",
        )
        ok, msg = ss._stamp_native_fallbacks(table_svg)
        assert ok is True, msg
        qc = ss._run_quality_check(table_svg)
        assert qc["checked"] is True, qc
        assert any(ss._NATIVE_EXPORT_BLOCKER in str(e) for e in qc["errors"]), qc
        assert not any(ss._NATIVE_EXPORT_BLOCKER in str(w) for w in qc["warnings"]), qc

    block = ss._native_data_interface_block()
    for token in ("SVG-FIRST PROJECTION CHECKLIST", "columns[]", "show_legend", "major_unit", "show_value"):
        assert token in block, (token, block)



def test_auto_native_charts_tables_resolution():
    try:
        from web import server as srv
    except (ImportError, OSError):
        return  # host run without fastapi or /app

    class _JobStubStore:
        def __init__(self, jobs):
            self._jobs = jobs

        def get_job(self, job_id):
            return self._jobs.get(job_id)

    with tempfile.TemporaryDirectory() as t:
        root = Path(t)

        empty_dir = root / "empty"
        empty_dir.mkdir()

        plain_dir = root / "plain"
        (plain_dir / "svg_output").mkdir(parents=True)
        (plain_dir / "svg_output" / "01_plain.svg").write_text(GOOD_SVG, encoding="utf-8")

        chart_dir = root / "chart"
        (chart_dir / "svg_output").mkdir(parents=True)
        (chart_dir / "svg_output" / "01_chart.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">'
            '<g id="c1" data-pptx-replace-with="chart"></g></svg>',
            encoding="utf-8",
        )

        table_dir = root / "table"
        (table_dir / "svg_output").mkdir(parents=True)
        (table_dir / "svg_output" / "01_table.svg").write_text(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720">'
            '<g id="t1" data-pptx-replace-with="table"></g></svg>',
            encoding="utf-8",
        )

        assert srv._has_native_chart_or_table_markers(empty_dir) is False
        assert srv._has_native_chart_or_table_markers(plain_dir) is False
        assert srv._has_native_chart_or_table_markers(chart_dir) is True
        assert srv._has_native_chart_or_table_markers(table_dir) is True

        orig_store = srv.store
        srv.store = _JobStubStore({
            "job-native-on": {"id": "job-native-on", "native_charts_tables": True},
            "job-native-off": {"id": "job-native-off", "native_charts_tables": False},
        })
        try:
            # Explicit True/False overrides always win
            assert srv._resolve_native_charts_tables("job-native-off", plain_dir, True) is True
            assert srv._resolve_native_charts_tables("job-native-on", chart_dir, False) is False
            assert srv._resolve_native_charts_tables("orphan-job", plain_dir, True) is True
            assert srv._resolve_native_charts_tables("orphan-job", table_dir, False) is False

            # Tracked job with native_charts_tables=True + chart marker -> True
            assert srv._resolve_native_charts_tables("job-native-on", chart_dir, None) is True
            # Tracked job with native_charts_tables=True + plain SVGs -> False
            assert srv._resolve_native_charts_tables("job-native-on", plain_dir, None) is False
            # Tracked job with native_charts_tables=False + table marker -> False
            assert srv._resolve_native_charts_tables("job-native-off", table_dir, None) is False

            # Orphan directory (store.get_job returns None): marker-driven
            assert srv._resolve_native_charts_tables("orphan-job", table_dir, None) is True
            assert srv._resolve_native_charts_tables("orphan-job", plain_dir, None) is False
        finally:
            srv.store = orig_store


def test_edit_slide_svg_and_messages():
    # 1. build_slide_messages in edit mode (including absent spec_lock.md and native table marker)
    with tempfile.TemporaryDirectory() as t:
        tmp = Path(t)
        proj = _make_project(tmp, keep_svgs=True)
        (proj / "spec_lock.md").unlink()

        svg_1024 = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 768" width="1024" height="768">'
            '<rect width="1024" height="768" fill="#F5F1E8"/>'
            '<text x="80" y="140" font-family="Arial" font-size="40" fill="#1A1A1A">Title</text></svg>'
        )
        msgs = ss.build_slide_messages(
            proj,
            2,
            filename="02_content.svg",
            with_notes=False,
            current_svg=svg_1024,
            edit_prompt="Make title crimson",
        )
        assert [m["role"] for m in msgs] == ["system", "user"]
        user = msgs[1]["content"]
        assert "<current_svg>" in user and svg_1024 in user
        assert "<edit_request>" in user and "Make title crimson" in user
        assert "<style_anchors>" not in user
        assert "canvas: 1024x768" in user, "viewBox should be derived from current_svg when spec_lock.md is absent"
        assert "<native_data_interface>" not in user

        table_svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" width="1280" height="720">'
            '<rect width="1280" height="720" fill="#FFFFFF"/>'
            '<g id="t1" data-pptx-bounds="80 140 1120 300" data-pptx-replace-with="table">'
            '<rect x="80" y="140" width="1120" height="300" fill="#F8FAF8"/></g></svg>'
        )
        msgs_native = ss.build_slide_messages(
            proj,
            2,
            filename="02_content.svg",
            with_notes=False,
            current_svg=table_svg,
            edit_prompt="Make title crimson",
        )
        user_native = msgs_native[1]["content"]
        assert "<native_data_interface>" in user_native
        assert "<style_anchors>" not in user_native

    # 2. edit_slide_svg with mocked _llm: happy path, invalid LLM response, and path guard
    old_projects_dir = ss.PROJECTS_DIR
    old_llm = ss._llm
    try:
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            _setup(tmp)
            proj = _make_project(tmp)
            target = proj / "svg_output" / "02_content.svg"
            target.write_text(GOOD_SVG, encoding="utf-8")

            edited_svg = GOOD_SVG.replace('fill="#1A1A1A"', 'fill="#DC143C"')
            replies: list[tuple[str, str]] = [(edited_svg, "stop")]
            llm_calls: list[list[dict[str, str]]] = []

            async def fake_llm(ctx, messages, *, job_id, store, label, max_tokens=None):
                llm_calls.append(messages)
                return replies.pop(0) if replies else ("no svg here", "stop")

            ss._llm = fake_llm
            store = FakeStore()
            ctx = ToolContext(client=None, model="claude-test")

            # Happy path: atomic update, ok status, silent store untouched
            res = _run(
                ss.edit_slide_svg(
                    proj,
                    2,
                    "Make title crimson",
                    filename="02_content.svg",
                    job_id="j-edit",
                    store=store,
                    ctx=ctx,
                )
            )
            assert res["status"] in ("ok", "ok_with_errors"), res
            assert res["status"] == "ok", res
            assert target.read_text(encoding="utf-8") == edited_svg
            assert not list((proj / "svg_output").glob(".*.tmp"))
            assert store.logs == [] and store.events == [] and store.project_path is None
            assert len(llm_calls) == 1
            assert "<current_svg>" in llm_calls[0][1]["content"]
            assert "Make title crimson" in llm_calls[0][1]["content"]

            # Invalid LLM response (no <svg>): failed status and original SVG preserved on disk
            before_invalid = target.read_text(encoding="utf-8")
            replies = [("Sorry, no SVG returned.", "stop"), ("Still not an SVG.", "stop")]
            res_bad = _run(
                ss.edit_slide_svg(
                    proj,
                    2,
                    "Break it",
                    filename="02_content.svg",
                    job_id="j-edit",
                    store=store,
                    ctx=ctx,
                )
            )
            assert res_bad["status"] == "failed", res_bad
            assert target.read_text(encoding="utf-8") == before_invalid

            # Rejects paths outside PROJECTS_DIR
            for outside in ("/etc", str(proj / ".." / "..")):
                res_out = _run(
                    ss.edit_slide_svg(
                        outside,
                        1,
                        "Make title crimson",
                        filename="01_cover.svg",
                        job_id="j-edit",
                        store=store,
                        ctx=ctx,
                    )
                )
                assert res_out["status"] == "failed", (outside, res_out)
    finally:
        ss._llm = old_llm
        ss.PROJECTS_DIR = old_projects_dir

if __name__ == "__main__":
    tests = [(k, v) for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            failed += 1
            import traceback
            print(f"FAIL {name}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
