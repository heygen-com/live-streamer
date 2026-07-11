"""Source-code capture (2026-06-01): fetch a few key files' source via
raw.githubusercontent.com so the show reviews CODE, not just the README."""

from __future__ import annotations

import pytest

from showrunner.browser_director import RepoFileTreeEntry
from showrunner.episode_capture import (
    SourceFile,
    _pick_source_candidates,
    fetch_source_files,
)


def _tree(*entries) -> tuple[RepoFileTreeEntry, ...]:
    return tuple(RepoFileTreeEntry(name=n, kind=k) for n, k in entries)


def _fake_fetch(files: dict[str, str]):
    """Build a fetch seam: maps full raw URL → text; 404 (None) otherwise."""
    calls: list[str] = []

    async def fetch(url: str, timeout_sec: float, max_bytes: int) -> str | None:
        calls.append(url)
        return files.get(url)

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


# ─── candidate selection ─────────────────────────────────────────────────

def test_pick_source_candidates_prioritizes_entry_points_then_tests() -> None:
    tree = _tree(
        ("README.md", "file"), ("LICENSE", "file"), ("pyproject.toml", "file"),
        ("helpers.py", "file"), ("test_app.py", "file"), ("main.py", "file"),
        ("docs", "dir"),
    )
    picked = _pick_source_candidates(tree)
    # main.py (entry point) first, a test file present, helpers.py too; non-source skipped.
    assert picked[0] == "main.py"
    assert "test_app.py" in picked
    assert "helpers.py" in picked
    assert "README.md" not in picked and "LICENSE" not in picked and "pyproject.toml" not in picked


def test_pick_source_candidates_empty_when_no_source() -> None:
    assert _pick_source_candidates(_tree(("README.md", "file"), ("src", "dir"))) == []


# ─── fetch_source_files ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fetch_source_files_resolves_main_and_builds_urls() -> None:
    raw = "https://raw.githubusercontent.com/o/r/main/main.py"
    fetch = _fake_fetch({raw: "def main():\n    print('hi')\n"})
    out = await fetch_source_files("o", "r", _tree(("main.py", "file")), fetch=fetch, max_files=3)
    assert len(out) == 1
    sf = out[0]
    assert isinstance(sf, SourceFile)
    assert sf.path == "main.py"
    assert sf.blob_url == "https://github.com/o/r/blob/main/main.py"
    assert sf.lines == 3
    assert "def main()" in sf.text


@pytest.mark.asyncio
async def test_fetch_source_files_falls_back_to_master() -> None:
    # main probe 404s; master serves → branch resolves to master.
    raw_master = "https://raw.githubusercontent.com/o/r/master/app.py"
    fetch = _fake_fetch({raw_master: "x = 1\n"})
    out = await fetch_source_files("o", "r", _tree(("app.py", "file")), fetch=fetch)
    assert len(out) == 1
    assert out[0].blob_url == "https://github.com/o/r/blob/master/app.py"


@pytest.mark.asyncio
async def test_fetch_source_files_caps_at_max_files_in_priority_order() -> None:
    base = "https://raw.githubusercontent.com/o/r/main/"
    files = {base + p: f"# {p}\ncode\n" for p in ("main.py", "helpers.py", "core.py", "util.py")}
    fetch = _fake_fetch(files)
    tree = _tree(("main.py", "file"), ("helpers.py", "file"), ("core.py", "file"), ("util.py", "file"))
    out = await fetch_source_files("o", "r", tree, fetch=fetch, max_files=2)
    assert len(out) == 2
    assert out[0].path == "main.py"  # entry point first


@pytest.mark.asyncio
async def test_fetch_source_files_probes_nested_entry_points() -> None:
    # Top level has only config (no source candidates) → branch probe uses
    # README.md; the real code is in src/ — the speculative nested probe hits it.
    nested = "https://raw.githubusercontent.com/o/r/main/src/index.ts"
    probe = "https://raw.githubusercontent.com/o/r/main/README.md"
    fetch = _fake_fetch({probe: "# readme", nested: "export const x = 1\n"})
    tree = _tree(("package.json", "file"), ("README.md", "file"), ("src", "dir"))
    out = await fetch_source_files("o", "r", tree, fetch=fetch)
    paths = [s.path for s in out]
    assert "src/index.ts" in paths


@pytest.mark.asyncio
async def test_fetch_source_files_returns_empty_when_branch_unresolved() -> None:
    fetch = _fake_fetch({})  # everything 404s → no branch
    out = await fetch_source_files("o", "r", _tree(("main.py", "file")), fetch=fetch)
    assert out == ()


@pytest.mark.asyncio
async def test_fetch_source_files_never_raises_on_fetch_error() -> None:
    async def boom(url, timeout_sec, max_bytes):
        raise RuntimeError("network down")
    out = await fetch_source_files("o", "r", _tree(("main.py", "file")), fetch=boom)
    assert out == ()  # gather(return_exceptions) + branch-probe swallow → empty


# ─── Issue 1 (2026-06-01): recursive-tree candidates from REAL nested paths ──

import json as _json  # noqa: E402

from showrunner.episode_capture import (  # noqa: E402
    _pick_candidates_from_tree,
    _reset_tree_state,
)


def test_pick_candidates_from_tree_real_nested_paths() -> None:
    # godot-like: C++ engine, source in nested dirs; vendored excluded.
    tree = [
        ("README.md", 2000), ("LICENSE", 1000),
        ("core/object.cpp", 90_000), ("core/object.h", 12_000),
        ("scene/main/node.cpp", 40_000), ("main.cpp", 3_000),
        ("tests/test_node.cpp", 8_000),
        ("thirdparty/zlib/zlib.c", 200_000),     # vendored → excluded
        ("modules/.git/junk.cpp", 100),          # vendored → excluded
    ]
    picked = _pick_candidates_from_tree(tree)
    assert "main.cpp" in picked                   # entry point
    assert "core/object.cpp" in picked            # largest non-vendored source
    assert any("test" in p for p in picked)       # a test file
    assert "thirdparty/zlib/zlib.c" not in picked
    assert not any(".git/" in p for p in picked)


def test_pick_candidates_from_tree_notebook_repo_finds_py() -> None:
    # ml-for-trading-like: notebooks in numbered dirs + a few .py utils.
    tree = [
        ("README.md", 24_000),
        ("01_machine_learning/notebook.ipynb", 500_000),  # .ipynb not source
        ("utils.py", 6_000), ("data/load.py", 9_000),
    ]
    picked = _pick_candidates_from_tree(tree)
    assert "data/load.py" in picked or "utils.py" in picked
    assert not any(p.endswith(".ipynb") for p in picked)


@pytest.mark.asyncio
async def test_fetch_source_files_uses_recursive_tree() -> None:
    _reset_tree_state()
    owner, name, branch = "godotengine", "godot", "master"
    tree_url = f"https://api.github.com/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
    tree_json = _json.dumps({"tree": [
        {"path": "README.md", "type": "blob", "size": 2000},
        {"path": "main.cpp", "type": "blob", "size": 3000},
        {"path": "core/object.cpp", "type": "blob", "size": 90000},
    ]})
    raw_main_readme = f"https://raw.githubusercontent.com/{owner}/{name}/main/README.md"
    files = {
        # branch probe: main 404 (no key) → master serves README
        f"https://raw.githubusercontent.com/{owner}/{name}/master/README.md": "# godot",
        tree_url: tree_json,
        f"https://raw.githubusercontent.com/{owner}/{name}/master/main.cpp": "int main(){}\n",
        f"https://raw.githubusercontent.com/{owner}/{name}/master/core/object.cpp": "// 90k of object\n",
    }
    fetch = _fake_fetch(files)
    # No top-level source candidates in file_tree (only README) → probe README.
    out = await fetch_source_files(owner, name, _tree(("README.md", "file"), ("core", "dir")), fetch=fetch)
    paths = [s.path for s in out]
    assert "core/object.cpp" in paths     # nested, from the tree
    assert "main.cpp" in paths            # entry point, from the tree
    assert tree_url in fetch.calls        # the recursive-tree API was called


@pytest.mark.asyncio
async def test_fetch_source_files_falls_back_when_tree_api_unavailable() -> None:
    _reset_tree_state()
    owner, name = "o", "r"
    # README probe (main) succeeds; tree API 404 (not in fake) → fall back to
    # top-level picks + guesses; main.py (top-level) is fetched.
    files = {
        f"https://raw.githubusercontent.com/{owner}/{name}/main/main.py": "def main():\n pass\n",
    }
    fetch = _fake_fetch(files)
    out = await fetch_source_files(owner, name, _tree(("main.py", "file")), fetch=fetch)
    assert [s.path for s in out] == ["main.py"]
    # cooldown is now set — reset so other tests aren't affected.
    _reset_tree_state()


# ─── Smarter candidate selection: junk out, implementation in (2026-06-01) ──

import logging as _logging  # noqa: E402

from showrunner.episode_capture import _is_junk_path  # noqa: E402


def test_is_junk_path_excludes_config_fixtures_generated() -> None:
    for junk in (
        "empty_config.lua", "config.lua", "lua/config.lua",      # fff's actual junk
        "webpack.config.js", "vite.config.ts", "jest.config.js",  # *.config.*
        "examples/demo.py", "test/fixtures/data.py", "src/__mocks__/api.ts",
        "types/index.d.ts", "dist/app.min.js", "api/service_pb2.py",
    ):
        assert _is_junk_path(junk), junk
    for real in (
        "src/main.rs", "crates/fff-core/src/lib.rs", "core/object.cpp",
        "app.py", "internal/server/handler.go", "lib/parser.ts",
        "config.py",  # a real .py module named config is substantive — kept
    ):
        assert not _is_junk_path(real), real


def test_pick_candidates_excludes_empty_config_lua_prefers_real_source() -> None:
    """THE fff case: a tree with empty_config.lua + real Rust source in
    crates/.../src/ must pick the Rust, never the Neovim test config."""
    tree = [
        ("README.md", 8000),
        ("empty_config.lua", 200),                       # the junk we picked last run
        ("crates/fff-core/src/lib.rs", 40_000),
        ("crates/fff-core/src/search.rs", 25_000),
        ("crates/fff-nvim/lua/config.lua", 1_500),       # config → junk
    ]
    picked = _pick_candidates_from_tree(tree)
    assert "empty_config.lua" not in picked
    assert "crates/fff-nvim/lua/config.lua" not in picked
    assert "crates/fff-core/src/lib.rs" in picked
    assert picked[0].endswith(".rs")  # implementation ranks first


def test_pick_candidates_path_centrality_beats_root_size() -> None:
    """An implementation file under src/ outranks a larger root-level script of
    the same kind — centrality, not just size."""
    tree = [
        ("scratch.py", 30_000),          # big but at root, throwaway-ish
        ("src/engine/core.py", 12_000),  # smaller but central
    ]
    picked = _pick_candidates_from_tree(tree)
    assert picked[0] == "src/engine/core.py"


# ─── Observability: source_fetched ALWAYS logs, with a reason ──────────────

@pytest.mark.asyncio
async def test_source_fetched_logs_reason_branch_unresolved(caplog) -> None:
    _reset_tree_state()
    fetch = _fake_fetch({})  # every probe 404s → branch unresolved
    with caplog.at_level(_logging.INFO, logger="showrunner.episode_capture"):
        out = await fetch_source_files("o", "r", _tree(("main.py", "file")), fetch=fetch)
    assert out == ()
    rec = [r.getMessage() for r in caplog.records if "episode.source_fetched" in r.getMessage()]
    assert rec and "reason=branch_unresolved" in rec[-1] and "files=0" in rec[-1]


@pytest.mark.asyncio
async def test_source_fetched_logs_reason_ok(caplog) -> None:
    _reset_tree_state()
    raw = "https://raw.githubusercontent.com/o/r/main/main.py"
    fetch = _fake_fetch({raw: "def main():\n pass\n"})
    with caplog.at_level(_logging.INFO, logger="showrunner.episode_capture"):
        out = await fetch_source_files("o", "r", _tree(("main.py", "file")), fetch=fetch)
    assert len(out) == 1
    rec = [r.getMessage() for r in caplog.records if "episode.source_fetched" in r.getMessage()]
    assert rec and "reason=ok" in rec[-1] and "files=1" in rec[-1]
    _reset_tree_state()


# ─── Density-based package detection: real core, not docs/tests/utils ──────
# Regression fixtures from the 6-repo validation (2026-06-01). The picker must
# choose a real CORE implementation file for each shape.

def test_candidate_fastapi_picks_package_not_docs_or_tests() -> None:
    # FastAPI put docs_src/.../main.py + tests/.../main.py ahead of the real
    # fastapi/ package last time. docs_src/ is now excluded; tests are penalized
    # and don't drive density; the fastapi/ package (most non-test .py) wins.
    tree = [
        ("README.md", 20000),
        ("fastapi/applications.py", 90000), ("fastapi/routing.py", 60000),
        ("fastapi/params.py", 15000),
        ("docs_src/first_steps/tutorial001.py", 300),
        ("docs_src/first_steps/main.py", 300),
        ("tests/test_application.py", 40000), ("tests/main.py", 500),
    ]
    picked = _pick_candidates_from_tree(tree, repo_name="fastapi")
    # The fetched set is the top-3; it must be the real package, no docs/tests.
    # (Tests may trail as a last-resort fallback candidate but aren't fetched.)
    assert picked[0].startswith("fastapi/")
    assert all(p.startswith("fastapi/") for p in picked[:3])
    assert not any(p.startswith(("docs_src/", "tests/")) for p in picked[:3])
    assert "docs_src/first_steps/main.py" not in picked  # docs excluded entirely


def test_candidate_gin_picks_top_level_go_not_internal() -> None:
    # gin is a Go library: its code is top-level .go files; internal/ holds
    # utilities. Density makes root the package → gin.go/context.go win.
    tree = [
        ("README.md", 30000),
        ("gin.go", 18000), ("routergroup.go", 12000), ("context.go", 30000),
        ("tree.go", 26000), ("mode.go", 4000),
        ("internal/bytesconv/bytesconv.go", 2000), ("binding/json.go", 3000),
        ("docs/doc.md", 2000),
    ]
    picked = _pick_candidates_from_tree(tree, repo_name="gin")
    assert all("/" not in p for p in picked[:2])  # top-level package files first
    assert "gin.go" in picked
    assert "internal/bytesconv/bytesconv.go" not in picked[:3]


def test_candidate_repo_name_dir_bonus() -> None:
    # A dir matching the repo name is the package even when another dir ties on
    # file count.
    tree = [
        ("README.md", 5000),
        ("widget/core.py", 9000), ("widget/render.py", 8000),
        ("helpers/io.py", 9000), ("helpers/net.py", 8000),
    ]
    picked = _pick_candidates_from_tree(tree, repo_name="widget")
    assert picked[0].startswith("widget/")


def test_entry_point_in_docs_or_tests_does_not_win() -> None:
    # A main.py inside docs/tests must NOT outrank the real package's modules.
    tree = [
        ("pkg/engine.py", 40000), ("pkg/runtime.py", 30000),
        ("docs/quickstart/main.py", 400),   # docs → excluded entirely
        ("tests/main.py", 500),             # entry bonus suppressed in tests
    ]
    picked = _pick_candidates_from_tree(tree, repo_name="pkg")
    assert picked[0].startswith("pkg/")
    assert "docs/quickstart/main.py" not in picked


# ─── LLM source-file selection (2026-06-01): model picks core, heuristic fallback ──

from showrunner.episode_capture import (  # noqa: E402
    select_source_paths_via_llm,
    _llm_area,
)


def _select_returning(*replies):
    """A stub `complete(system, user)` that returns queued replies in order;
    records the prompts it was given."""
    seq = list(replies)
    calls: list[tuple[str, str]] = []

    async def complete(system: str, user: str) -> str:
        calls.append((system, user))
        return seq.pop(0) if seq else ""

    complete.calls = calls  # type: ignore[attr-defined]
    return complete


@pytest.mark.asyncio
async def test_llm_select_picks_from_filtered_tree() -> None:
    tree = [
        ("README.md", 2000),
        ("src/core/render.ts", 40000), ("src/core/player.ts", 30000),
        ("tests/render.test.ts", 9000),          # test → filtered out
        ("examples/demo/index.ts", 500),          # example → filtered out
    ]
    complete = _select_returning('["src/core/render.ts", "src/core/player.ts"]')
    picked = await select_source_paths_via_llm(tree, "myproj", complete=complete, max_files=3)
    assert picked == ["src/core/render.ts", "src/core/player.ts"]
    # the prompt must NOT have offered tests/examples
    _sys, user = complete.calls[0]
    assert "tests/render.test.ts" not in user
    assert "examples/demo/index.ts" not in user


@pytest.mark.asyncio
async def test_llm_select_validates_against_tree_and_suffix_matches() -> None:
    tree = [("packages/core/src/index.ts", 1000)]
    # model echoes a bare basename / leading slash — still resolves by suffix
    complete = _select_returning('["/packages/core/src/index.ts"]')
    picked = await select_source_paths_via_llm(tree, "core", complete=complete)
    assert picked == ["packages/core/src/index.ts"]


@pytest.mark.asyncio
async def test_llm_select_returns_none_on_garbage() -> None:
    tree = [("src/a.ts", 100)]
    complete = _select_returning("I cannot help with that.")
    assert await select_source_paths_via_llm(tree, "x", complete=complete) is None


@pytest.mark.asyncio
async def test_llm_select_collapses_huge_tree_to_dirs_then_picks() -> None:
    # >EPISODE_LLM_SELECT_MAX_PATHS source files across packages → two-step:
    # first pick the core dir, then the files in it.
    tree = [(f"packages/google-fonts/src/f{i}.ts", 100) for i in range(450)]
    tree += [("packages/core/src/render.ts", 5000), ("packages/core/src/player.ts", 4000)]
    # step 1 reply: the core package; step 2 reply: the two core files
    complete = _select_returning(
        "packages/core",
        '["packages/core/src/render.ts", "packages/core/src/player.ts"]',
    )
    picked = await select_source_paths_via_llm(tree, "remotion", complete=complete, max_files=3)
    assert picked == ["packages/core/src/render.ts", "packages/core/src/player.ts"]
    assert len(complete.calls) == 2                      # collapse + pick
    # step 2's file list is scoped to the chosen dir (not the 450 google-fonts)
    _sys2, user2 = complete.calls[1]
    assert "google-fonts" not in user2


def test_llm_area_groups_by_package_unit() -> None:
    assert _llm_area("packages/core/src/x.ts") == "packages/core"
    assert _llm_area("src/x.ts") == "src"
    assert _llm_area("main.py") == "<root>"


@pytest.mark.asyncio
async def test_fetch_source_files_uses_llm_selection_when_select_given() -> None:
    _reset_tree_state()
    owner, name, branch = "o", "r", "main"
    tree_url = f"https://api.github.com/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
    tree_json = _json.dumps({"tree": [
        {"path": "README.md", "type": "blob", "size": 2000},
        {"path": "src/core.py", "type": "blob", "size": 9000},
        {"path": "src/peripheral.py", "type": "blob", "size": 9000},
    ]})
    files = {
        f"https://raw.githubusercontent.com/{owner}/{name}/main/README.md": "# r",
        tree_url: tree_json,
        f"https://raw.githubusercontent.com/{owner}/{name}/main/src/core.py": "x = 1\n",
    }
    fetch = _fake_fetch(files)
    select = _select_returning('["src/core.py"]')
    out = await fetch_source_files(
        owner, name, _tree(("README.md", "file")), fetch=fetch, select=select,
    )
    assert [s.path for s in out] == ["src/core.py"]   # the LLM's pick, not the heuristic's
    _reset_tree_state()


@pytest.mark.asyncio
async def test_fetch_source_files_falls_back_to_heuristic_when_select_fails() -> None:
    _reset_tree_state()
    owner, name, branch = "o", "r", "main"
    tree_url = f"https://api.github.com/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
    tree_json = _json.dumps({"tree": [
        {"path": "README.md", "type": "blob", "size": 2000},
        {"path": "main.py", "type": "blob", "size": 9000},
    ]})
    files = {
        f"https://raw.githubusercontent.com/{owner}/{name}/main/README.md": "# r",
        tree_url: tree_json,
        f"https://raw.githubusercontent.com/{owner}/{name}/main/main.py": "def main():\n pass\n",
    }
    fetch = _fake_fetch(files)

    async def boom_select(system, user):
        raise RuntimeError("llm down")

    out = await fetch_source_files(
        owner, name, _tree(("README.md", "file")), fetch=fetch, select=boom_select,
    )
    assert [s.path for s in out] == ["main.py"]   # heuristic fallback still produced a file
    _reset_tree_state()


# ─── Doc files as roast material (2026-06-01) ───────────────────────────────

from showrunner.episode_capture import (  # noqa: E402
    _is_tree_doc,
    _pick_doc_candidates_from_tree,
)


def test_is_tree_doc_recognizes_docs_excludes_root_readme_and_license() -> None:
    for doc in (
        "CONTRIBUTING.md", "docs/architecture.md", "ROADMAP.md", "CHANGELOG.rst",
        "ARCHITECTURE", "docs/design.mdx", "notes/decisions.md",
    ):
        assert _is_tree_doc(doc), doc
    for not_doc in (
        "README.md",            # root README is captured as readme_text
        "README_EN.md", "README_ZH.md", "README.zh.md",  # localized READMEs: dup raw-blob noise (2026-06-03)
        "docs/README.md",       # sub-READMEs too
        "LICENSE", "COPYING",   # not roast material
        "src/main.py", "main.go", "config.toml", "package.json",
    ):
        assert not _is_tree_doc(not_doc), not_doc
    assert _is_tree_doc("readmebot-design.md")  # NOT a README-family file


def test_is_tree_doc_excludes_agent_config_files() -> None:
    """2026-06-03: AI-assistant/agent config files (CLAUDE.md, GEMINI.md,
    AGENTS.md, .cursorrules, copilot-instructions) are meta-config, NOT the
    project's docs — opening one is dead air and its cues don't ground (live:
    Open-LLM-VTuber's selector picked CLAUDE.md, the host opened it and did
    nothing). They must NOT be doc candidates."""
    from showrunner.episode_capture import _is_agent_config
    for cfg in (
        "CLAUDE.md", ".gemini/GEMINI.md", "AGENTS.md", "AGENT.md",
        ".cursorrules", ".github/copilot-instructions.md", "docs/GEMINI.md",
    ):
        assert _is_agent_config(cfg), cfg
        assert not _is_tree_doc(cfg), cfg
    # real project docs are NOT agent-config
    for doc in ("CONTRIBUTING.md", "ROADMAP.md", "docs/architecture.md"):
        assert not _is_agent_config(doc), doc


def test_pick_doc_candidates_shallow_first() -> None:
    tree = [
        ("docs/guide/deep.md", 1000),
        ("CONTRIBUTING.md", 2000),
        ("docs/ARCHITECTURE.md", 3000),
        ("node_modules/pkg/readme.md", 50),  # vendored → excluded
    ]
    picked = _pick_doc_candidates_from_tree(tree)
    assert picked[0] == "CONTRIBUTING.md"          # top-level first
    assert "docs/ARCHITECTURE.md" in picked
    assert all("node_modules" not in p for p in picked)


@pytest.mark.asyncio
async def test_llm_select_appends_docs_after_code() -> None:
    tree = [
        ("src/core/app.ts", 40000),
        ("CONTRIBUTING.md", 2000),
        ("docs/ARCHITECTURE.md", 3000),
        ("README.md", 500),  # root README → not offered as a doc
    ]
    # First reply = code pick; second reply = doc picks.
    complete = _select_returning('["src/core/app.ts"]', '["docs/ARCHITECTURE.md"]')
    picked = await select_source_paths_via_llm(tree, "proj", complete=complete, max_files=3, max_docs=2)
    assert picked == ["src/core/app.ts", "docs/ARCHITECTURE.md"]
    # The doc prompt offered docs but NOT the root README.
    _sys_docs, user_docs = complete.calls[1]
    assert "CONTRIBUTING.md" in user_docs and "README.md" not in user_docs


@pytest.mark.asyncio
async def test_fetch_doc_blob_url_gets_plain_param() -> None:
    _reset_tree_state()
    owner, name, branch = "anton-3", "minerva", "main"
    tree_url = f"https://api.github.com/repos/{owner}/{name}/git/trees/{branch}?recursive=1"
    tree_json = _json.dumps({"tree": [
        {"path": "README.md", "type": "blob", "size": 200},
        {"path": "src/hooks/useTutorBrain.ts", "type": "blob", "size": 9000},
        {"path": "docs/ARCHITECTURE.md", "type": "blob", "size": 4000},
    ]})
    files = {
        f"https://raw.githubusercontent.com/{owner}/{name}/main/README.md": "# minerva",
        tree_url: tree_json,
        f"https://raw.githubusercontent.com/{owner}/{name}/main/src/hooks/useTutorBrain.ts": "export const x = 1\n",
        f"https://raw.githubusercontent.com/{owner}/{name}/main/docs/ARCHITECTURE.md": "# Arch\nclaims\n",
    }
    fetch = _fake_fetch(files)
    complete = _select_returning('["src/hooks/useTutorBrain.ts"]', '["docs/ARCHITECTURE.md"]')
    out = await fetch_source_files(
        owner, name, _tree(("README.md", "file")), fetch=fetch, select=complete,
    )
    by_path = {s.path: s for s in out}
    assert "src/hooks/useTutorBrain.ts" in by_path
    assert "docs/ARCHITECTURE.md" in by_path
    # Code blob: no ?plain=1. Doc blob: ?plain=1 so #L line anchors resolve.
    assert by_path["src/hooks/useTutorBrain.ts"].blob_url.endswith("/src/hooks/useTutorBrain.ts")
    assert by_path["docs/ARCHITECTURE.md"].blob_url.endswith("/docs/ARCHITECTURE.md?plain=1")
    _reset_tree_state()
