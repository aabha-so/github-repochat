"""RepoChat Streamlit User Interface.

Provides a clean chat interface for public GitHub repository Q&A.
Maintains repo URL, chat history, and index path in st.session_state across reruns.
A login gate (auth.py) guards the app: users must sign up or log in first.
"""

from pathlib import Path
import json
import re
import shutil

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

# Page configuration MUST be the very first Streamlit command executed
st.set_page_config(page_title="RepoChat", page_icon=":material/code:", layout="wide")

# Load Custom CSS
with open("assets/style.css", encoding="utf-8") as f:
    st.markdown(f"<style>{f.read()}</style>", unsafe_allow_html=True)

import config  # Ensures telemetry mutes and global settings load first
from auth import create_user, verify_user, delete_conversation, load_chat_history, save_chat_turn
from indexer import get_index_path, index_repository
from loader import RepoTooLargeError, load_repository
from graph import build_repo_graph
from retriever import ask_groq
import semantic_cache


def init_session_state() -> None:
    """Initialize persistent session variables if not already present."""
    defaults = {
        "messages": [], "repo_url": "", "index_path": None, "owner": "", "repo": "",
        "commit_sha": "", "files": [], "collection": None, "logged_in_user": None,
        "auth_screen": "welcome", "view": "chat", "answer_style": "Concise", "top_k": 5,
        "show_sources": True, "build_prompt_cache": {},
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val


init_session_state()

# ──────────────────────────────────────────────
# Agent workflow (LangGraph)
# ──────────────────────────────────────────────
def run_agent(
    query: str,
    chat_history: list[dict[str, str]],
    index_path: str,
    top_k: int = 5,
    answer_style: str = "Concise",
) -> dict:
    """Run graph.py and return the UI shape: answer, sources, best_effort, steps."""
    graph, _ = build_repo_graph()
    inputs = {
        "query": query,
        "original_query": query,
        "index_path": str(index_path),
        "chat_history": chat_history,
        "chunks": [],
        "is_direct": False,
        "rewrite_count": 0,
        "answer": "",
        "top_k": top_k,
        "answer_style": answer_style,
    }
    state = dict(inputs)
    steps: list[tuple[str, dict]] = []
    config = {"configurable": {"thread_id": "repochat-session"}}
    for update in graph.stream(inputs, config=config, stream_mode="updates"):
        for node, values in update.items():
            state.update(values or {})
            steps.append((node, values or {}))
    return {
        "answer": state.get("answer", ""),
        "sources": state.get("chunks", []),
        "best_effort": False,
        "steps": steps,
    }


# ──────────────────────────────────────────────
# Login / Sign-up Gate (retro horror menu flow)
# ──────────────────────────────────────────────
if st.session_state.logged_in_user is None:
    from auth_ui import render_auth

    render_auth()
    st.stop()

# ──────────────────────────────────────────────
# Sidebar
# Contains only: title, repo URL input, index button, status & stat cards
# ──────────────────────────────────────────────
with st.sidebar:
    st.markdown(
        '<div style="padding: 0 0 12px; text-align: center;">'
        '<div style="font-weight: 800; font-size: 20px; letter-spacing: -0.04em; color: var(--ink);">RepoChat</div>'
        '<div style="font-size: 12px; color: var(--ink-tertiary); margin-top: 4px; letter-spacing: 0.04em; text-transform: uppercase;">Codebase Intelligence</div>'
        '</div>',
        unsafe_allow_html=True
    )
    st.markdown('<div style="font-size: 11px; font-weight: 700; color: var(--ink-tertiary); letter-spacing: 0.1em; margin-bottom: 8px; text-transform: uppercase;">Repository</div>', unsafe_allow_html=True)

    repo_input = st.text_input(
        "GitHub Repository URL", value=st.session_state.repo_url, placeholder="https://github.com/psf/requests",
        help="Paste a public GitHub repo URL.", label_visibility="collapsed", key="repo_url_input"
    )
    if "repo_url_input" in st.session_state:
        new_url = st.session_state.repo_url_input.strip()
        if new_url and new_url != st.session_state.repo_url:
            st.session_state.repo_url = new_url
            st.session_state.index_path = None
            st.session_state.collection = None
            st.rerun()

    if st.button("Index Repository", type="primary", use_container_width=True):
        if not repo_input.strip():
            st.error("Please enter a valid GitHub repository URL.")
        else:
            with st.status("Indexing repository...", expanded=True) as status:
                status.update(label="Downloading repository...", state="running")
                try:
                    files, owner, repo, commit_sha = load_repository(repo_input.strip())
                    status.update(label=f"Indexing {len(files)} files...", state="running")
                    collection, index_path, is_cached = index_repository(files, owner, repo, commit_sha)
                    st.session_state.repo_url = repo_input.strip()
                    st.session_state.owner, st.session_state.repo = owner, repo
                    st.session_state.commit_sha = commit_sha
                    st.session_state.files, st.session_state.collection = files, collection
                    st.session_state.index_path = index_path
                    st.session_state.messages = []
                    if collection.count() == 0:
                        status.update(label="No valid text chunks found.", state="error")
                        st.session_state.collection = None
                    else:
                        label = "Reusing cached index" if is_cached else "Indexed successfully"
                        status.update(label=f"{label} — {len(files)} files", state="complete")
                        st.session_state.just_indexed = True
                except RepoTooLargeError as exc:
                    status.update(label=f"Repository too large: {exc}", state="error")
                except Exception as exc:
                    status.update(label=f"Failed: {exc}", state="error")

    if st.session_state.index_path:
        st.markdown('<div style="margin: 12px 0 8px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)
        def render_status_card(label: str, value: str) -> str:
            return (f'<div class="glass-card" style="margin-bottom: 6px;">'
                    f'<div style="font-size: 10px; font-weight: 700; color: var(--ink-tertiary); text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 2px;">{label}</div>'
                    f'<div style="font-family: \'JetBrains Mono\', monospace; font-size: 13px; color: var(--ink);">{value}</div></div>')

        st.markdown(render_status_card("Repository", f"{st.session_state.owner}/{st.session_state.repo}"), unsafe_allow_html=True)
        st.markdown(render_status_card("Files", str(len(st.session_state.files)) if st.session_state.files else "cached"), unsafe_allow_html=True)
        if st.button("New chat", icon=":material/add:", use_container_width=True, key="btn_sidebar_new_chat"):
            st.session_state.messages = []
            st.session_state.scroll_to_top = True
            st.rerun()

    # ── Saved conversations for the logged-in user ──
    history = load_chat_history(st.session_state.logged_in_user)
    if history:
        st.markdown('<div style="margin: 14px 0 8px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)
        st.markdown('<div style="font-size: 11px; font-weight: 700; color: var(--ink-tertiary); letter-spacing: 0.1em; margin-bottom: 8px; text-transform: uppercase;">History</div>', unsafe_allow_html=True)

        groups: dict[str, dict] = {}
        for row in history:  # newest first from auth.load_chat_history
            group = groups.setdefault(row["repo_key"], {"repo_url": row["repo_url"], "rows": []})
            group["rows"].append(row)

        for i, (repo_key, group) in enumerate(groups.items()):
            repo_label = repo_key.split("@", 1)[0]
            count = len(group["rows"])
            if st.button(f"{repo_label} · {count}", key=f"hist_open_{i}", use_container_width=True,
                         help="Reload this conversation"):
                rows = list(reversed(group["rows"]))  # oldest first
                st.session_state.messages = [
                    message
                    for row in rows
                    for message in (
                        {"role": "user", "content": row["question"]},
                        {"role": "assistant", "content": row["answer"],
                         "citations": json.loads(row["sources"] or "[]")},
                    )
                ]
                st.session_state.repo_url = group["repo_url"]
                base, _, sha = repo_key.partition("@")
                owner, _, repo = base.partition("/")
                st.session_state.owner, st.session_state.repo = owner, repo
                st.session_state.commit_sha = sha
                # Re-open the cached Chroma collection so follow-ups work without re-embedding.
                collection, cached_path = None, get_index_path(owner, repo, sha)
                try:
                    cached, cached_path, _ = index_repository([], owner, repo, sha)
                    collection = cached if cached.count() > 0 else None
                except Exception:
                    collection = None
                st.session_state.collection, st.session_state.index_path = collection, cached_path
                st.session_state.files = []
                st.rerun()
            if st.button("Delete this conversation", key=f"hist_del_{i}"):
                delete_conversation(st.session_state.logged_in_user, repo_key)
                st.rerun()

    # ── Vector DB viewer ──
    with st.expander("Vector DB", expanded=False):
        try:
            v_collection = semantic_cache.get_collection()
            v_total = v_collection.count()
            v_rows = semantic_cache.list_entries(st.session_state.logged_in_user)
        except Exception as exc:
            st.caption(f"query_history unavailable: {exc}")
            v_total, v_rows = 0, []
        st.caption(f"query_history — {v_total} entries ({len(v_rows)} yours)")
        if st.session_state.collection:
            st.caption(f"repo_chunks — {st.session_state.collection.count()} chunks")
        if v_rows:
            st.dataframe(
                pd.DataFrame(
                    [{"question": r["question"], "repo": r["repo_key"], "timestamp": r["timestamp"]}
                     for r in v_rows]
                ),
                use_container_width=True, height=160, hide_index=True,
            )
        test_query = st.text_input(
            "Test a question", key="vdb_test_query",
            placeholder="Type a question, see similar past ones",
        )
        if test_query.strip():
            for match in semantic_cache.top_similar(st.session_state.logged_in_user, test_query, k=3):
                st.markdown(f"**{match['similarity']:.3f}** — {match['question']}")

# ──────────────────────────────────────────────
# Dialogs: About & Settings
# ──────────────────────────────────────────────
@st.dialog("How to use RepoChat", width="small")
def show_about_dialog() -> None:
    """User guide explaining how to use RepoChat in 6 simple steps."""
    st.markdown(
        "1. **Paste a repository link**: Copy the URL of any public GitHub repository into the box in the left panel.\n"
        "2. **Index the repository**: Click \"Index Repository\" and wait until you see the confirmation. Large repositories take longer.\n"
        "3. **Ask your question**: Type a question in the chat box or click one of the suggested cards.\n"
        "4. **Read the answer**: Answers come from the repository's real code and documentation.\n"
        "5. **Ask follow-ups**: Keep asking in the same chat to go deeper into a file or feature.\n"
        "6. **Adjust your preferences**: Open Settings to change answer style (concise or detailed), how much code is searched, and to re-index a repository.\n\n"
        "**Tips**\n"
        "- Be specific, for example \"What does login.py do?\" works better than \"Explain the code\".\n"
        "- Only public repositories are supported.\n"
        "- If an answer seems incomplete, re-index the repository from Settings and try again."
    )


@st.dialog("Settings", width="small")
def show_settings_dialog() -> None:
    """Settings modal with retrieval configurations and account logout."""
    st.markdown("**Answer style**")
    st.caption("Choose how detailed the AI's answers should be.")
    st.session_state.answer_style = st.radio(
        "Answer style", options=["Concise", "Detailed"],
        index=0 if st.session_state.answer_style == "Concise" else 1,
        horizontal=True, label_visibility="collapsed", key="settings_answer_style",
    )
    st.markdown('<div style="margin: 16px 0 4px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)

    st.markdown("**Code chunks retrieved (top-k)**")
    st.caption("How many code snippets the retriever fetches per question.")
    st.session_state.top_k = st.slider("top_k", min_value=3, max_value=10, value=st.session_state.top_k, step=1, label_visibility="collapsed", key="settings_top_k")
    st.markdown('<div style="margin: 16px 0 4px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)

    st.markdown("**Show sources**")
    st.caption("Display the source file chips below each answer.")
    st.session_state.show_sources = st.toggle("Show sources", value=st.session_state.show_sources, label_visibility="collapsed", key="settings_show_sources")
    st.markdown('<div style="margin: 16px 0 4px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)

    st.markdown("**Re-index repository**")
    st.caption("Delete the cached index for the current repo and rebuild it from scratch.")
    if st.session_state.index_path:
        if st.button("Re-index now", type="primary", key="btn_reindex"):
            try:
                shutil.rmtree(str(st.session_state.index_path))
            except Exception:
                pass
            with st.spinner("Re-indexing repository..."):
                try:
                    files = st.session_state.files
                    if not files and st.session_state.repo_url:
                        files, owner, repo, commit_sha = load_repository(st.session_state.repo_url)
                        st.session_state.files = files
                        st.session_state.owner, st.session_state.repo = owner, repo
                        st.session_state.commit_sha = commit_sha
                    collection, index_path, _ = index_repository(
                        st.session_state.files, st.session_state.owner, st.session_state.repo, st.session_state.commit_sha
                    )
                    st.session_state.collection, st.session_state.index_path = collection, index_path
                    st.session_state.messages = []
                    st.success("Repository re-indexed successfully!")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Re-indexing failed: {exc}")
    else:
        st.info("No repository is indexed yet.")
    st.markdown('<div style="margin: 16px 0 4px; border-bottom: 1px solid var(--surface-border);"></div>', unsafe_allow_html=True)

    st.markdown("**Account**")
    st.markdown(f'Signed in as <strong>{st.session_state.logged_in_user}</strong>', unsafe_allow_html=True)
    if st.button("Log Out", key="btn_settings_logout"):
        st.session_state.clear()
        st.rerun()

# ──────────────────────────────────────────────
# Build prompt (reverse-engineer an indexed repo)
# ──────────────────────────────────────────────
_PROMPT_INSTRUCTION = """You are a senior software architect.
Reverse-engineer the GitHub repository described below into ONE self-contained prompt that another AI coding agent can use to rebuild the project from scratch.

Rules:
- Output only the prompt text, ready to copy. No preamble such as "here is the prompt".
- Start with a short product summary: what it is, who it is for, and its core features.
- Then the technical specification: languages, frameworks, libraries, architecture, and how the pieces fit together.
- Then a file-by-file blueprint: directories and important files, with one line on each file's responsibility.
- Then the required behaviour: features, key algorithms, data flow, and edge cases.
- Then setup and run instructions, including environment variables.
- Be concrete and grounded in the evidence below. Do not invent files or features.
- Use Markdown headings and bullet points. Aim for 400-800 words.

REPOSITORY EVIDENCE:
"""

_PROMPT_KEY_FILES = {
    "readme.md", "readme.rst", "readme.txt", "readme", "package.json",
    "requirements.txt", "pyproject.toml", "setup.py", "setup.cfg",
    "cargo.toml", "go.mod", "pom.xml", "build.gradle", "composer.json",
    "gemfile", "dockerfile", "docker-compose.yml", "makefile", ".env.example",
    "main.py", "app.py", "index.js", "index.ts", "server.js", "server.ts",
    "manage.py", "main.go", "main.rs", "src/main.py", "src/app.py",
}


def _file_field(item, name: str) -> str:
    """Read a field from a LoadedFile dataclass or a plain dict."""
    if isinstance(item, dict):
        return item.get(name, "") or ""
    return getattr(item, name, "") or ""


def _files_from_collection(collection) -> list[dict[str, str]]:
    """Reconstruct approximate file contents from indexed chunks (cached indexes)."""
    result = collection.get(include=["documents", "metadatas"])
    grouped: dict[str, list[str]] = {}
    for doc, meta in zip(result.get("documents") or [], result.get("metadatas") or []):
        path = (meta or {}).get("file_path")
        if path:
            grouped.setdefault(path, []).append(doc or "")
    return [{"path": path, "content": "\n\n".join(chunks)} for path, chunks in grouped.items()]


def build_repo_context(files: list, repo_label: str, max_chars: int = 12000) -> str:
    """Compact repo evidence: file tree plus README, config, and entry-point files."""
    paths = sorted(p for p in (_file_field(f, "path") for f in files) if p)
    tree = "\n".join(paths[:500])
    if len(paths) > 500:
        tree += f"\n... and {len(paths) - 500} more files"
    parts = [f"REPOSITORY: {repo_label}", f"FILE TREE ({len(paths)} files):\n{tree}"]

    def priority(path: str) -> tuple[int, int, str]:
        name = path.lower()
        base = name.rsplit("/", 1)[-1]
        if base.startswith("readme"):
            return (0, len(path), name)
        if name in _PROMPT_KEY_FILES:
            return (1, len(path), name)
        return (2, len(path), name)

    budget = max_chars - len(parts[0]) - len(parts[1])
    for item in sorted(files, key=lambda f: priority(_file_field(f, "path"))):
        path = _file_field(item, "path")
        content = _file_field(item, "content").strip()
        if not path or not content or path.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf")):
            continue
        if len(content) > 4000:
            content = content[:4000] + "\n... [truncated]"
        block = f"\n\n===== FILE: {path} =====\n{content}"
        if len(block) > budget:
            continue
        parts.append(block)
        budget -= len(block)
    return "".join(parts)


def generate_build_prompt(files: list, repo_label: str) -> str:
    """One LLM call: turn repo evidence into a copy-ready rebuild prompt."""
    context = build_repo_context(files, repo_label)
    return ask_groq(_PROMPT_INSTRUCTION + context).strip()


def _clear_cached_prompt(repo_key: str) -> None:
    """Drop the cached prompt so the dialog regenerates it on the next run."""
    st.session_state.setdefault("build_prompt_cache", {}).pop(repo_key, None)


@st.dialog("Build prompt", width="large")
def show_build_prompt_dialog() -> None:
    """Reverse-engineer the indexed repository into a prompt for rebuilding it."""
    if not st.session_state.index_path:
        st.info("Index a repository first, then I can reverse-engineer it into a prompt.")
        return

    repo_label = f"{st.session_state.owner}/{st.session_state.repo}"
    repo_key = f"{repo_label}@{st.session_state.commit_sha}"
    cache = st.session_state.setdefault("build_prompt_cache", {})

    files = st.session_state.get("files") or []
    if not files and st.session_state.get("collection") is not None:
        try:
            files = _files_from_collection(st.session_state.collection)
        except Exception:
            files = []
    if not files:
        st.warning("File contents aren't available for this repository. Re-index it from Settings, then try again.")
        return

    if repo_key not in cache:
        with st.spinner("Reading the codebase and drafting a rebuild prompt..."):
            try:
                cache[repo_key] = generate_build_prompt(files, repo_label)
            except Exception as exc:
                st.error(f"Could not build the prompt: {exc}")
                return

    st.caption(
        f"Reverse-engineered from {repo_label}. Paste it into any AI coding tool to rebuild the project."
    )
    st.code(cache[repo_key], language="markdown")

    st.button(
        "Regenerate", key="btn_regen_build_prompt",
        on_click=_clear_cached_prompt, args=(repo_key,),
    )

# ──────────────────────────────────────────────
# Fixed Top Action Bar (How to use, Settings & Build prompt)
# ──────────────────────────────────────────────
with st.container(key="topbar"):
    bar_about, bar_settings, bar_prompt = st.columns(3, gap="small")
    with bar_about:
        if st.button("", icon=":material/info:", key="btn_about"):
            show_about_dialog()
    with bar_settings:
        if st.button("", icon=":material/settings:", key="btn_settings"):
            show_settings_dialog()
    with bar_prompt:
        if st.button("", icon=":material/auto_awesome:", key="btn_build_prompt"):
            show_build_prompt_dialog()

# Scroll to top after indexing completes or New chat
_SCROLL_JS = (
    '<script>'
    'var m=window.parent.document.querySelector(\'[data-testid="stMain"]\')'
    '||window.parent.document.querySelector("section.main");'
    'if(m){m.scrollTop=0;setTimeout(function(){m.scrollTop=0;},150);}'
    '</script>'
)

# Smooth scroll to keep latest question and answer positioned above the input section
_SCROLL_BOTTOM_JS = (
    '<script>'
    'var m=window.parent.document.querySelector(\'[data-testid="stMain"]\')'
    '||window.parent.document.querySelector("section.main");'
    'if(m){m.scrollTo({top: m.scrollHeight, behavior: "smooth"});}'
    '</script>'
)
if st.session_state.get("just_indexed"):
    st.session_state.just_indexed = False
    components.html(_SCROLL_JS, height=0, width=0)
elif st.session_state.get("scroll_to_top"):
    st.session_state.scroll_to_top = False
    components.html(_SCROLL_JS, height=0, width=0)

# ──────────────────────────────────────────────
# Main Area (Welcome hero / Chat view)
# ──────────────────────────────────────────────
if not st.session_state.index_path:
    st.markdown(
        '<div class="hero-welcome">'
        '<div class="hero-orb hero-orb-idle"><div class="hero-orb-inner"></div></div>'
        '<div class="hero-title">RepoChat</div>'
        '<div class="hero-subtitle">Ask anything about a public GitHub repository. Answers grounded in real code and documentation.</div>'
        '<div class="hero-hint">Paste a repository URL in the sidebar to begin</div>'
        '</div>',
        unsafe_allow_html=True
    )
else:
    if not st.session_state.messages:
        _welcome = st.container()
        _welcome.markdown('<div style="height: calc(45vh - 210px); min-height: 20px;"></div>', unsafe_allow_html=True)
        _welcome.markdown(
            f'<div style="text-align: center;">'
            f'<div class="hero-orb hero-orb-active"><div class="hero-orb-inner"></div></div>'
            f'<div class="hero-title">Ready to explore</div>'
            f'<div class="hero-subtitle">{st.session_state.owner}/{st.session_state.repo}</div></div>',
            unsafe_allow_html=True
        )
        suggestions = [
            ("Overview", "High-level summary of the project's purpose and goals."),
            ("How to run", "Setup instructions and how to execute the project locally."),
            ("Project structure", "Organization of files, directories, and modules."),
            ("Dependencies", "Key libraries and frameworks the project relies on."),
            ("Entry point", "The main starting point of the application."),
            ("Configuration", "How the project is configured and its settings."),
        ]
        cols = st.columns(3)
        for i, (title, desc) in enumerate(suggestions):
            if cols[i % 3].button(f"{title}\n\n{desc}", key=f"sug_{i}", use_container_width=True, help=desc):
                st.session_state.messages.append({"role": "user", "content": f"{title}: {desc}", "best_effort": True})
                st.rerun()

# ──────────────────────────────────────────────
# Chat History & Input
# ──────────────────────────────────────────────
prompt = None
if st.session_state.index_path:
    for i, msg in enumerate(st.session_state.messages):
        with st.chat_message(msg["role"]):
            content = re.sub(r'【([^】]+)】', r'<span class="inline-citation">\1</span>', msg["content"])
            st.markdown(content, unsafe_allow_html=True)
            if msg.get("citations") and st.session_state.get("show_sources", True):
                chips_html = "".join([f'<span class="source-chip">{path}</span>' for path in msg["citations"]])
                st.markdown(
                    f'<div style="margin-top: 14px;"><div style="font-size: 11px; font-weight: 600; color: var(--ink-tertiary); text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 8px;">Sources</div>{chips_html}</div>',
                    unsafe_allow_html=True
                )
            if msg["role"] == "assistant":
                st.feedback("thumbs", key=f"fb_{i}")
    prompt = st.chat_input("Ask about this repository...")

# ──────────────────────────────────────────────
# Process Query
# ──────────────────────────────────────────────
if prompt:
    st.session_state.messages.append({"role": "user", "content": prompt})
    st.rerun()

current_prompt = None
if len(st.session_state.messages) > 0 and st.session_state.messages[-1]["role"] == "user":
    current_prompt = st.session_state.messages[-1]["content"]

if current_prompt:
    if not st.session_state.collection:
        st.warning("Please index a GitHub repository first.")
    elif not config.GROQ_API_KEY:
        st.error("Missing required secret: 'GROQ_API_KEY'. Please configure GROQ_API_KEY in your environment variables or secrets.")
    else:
        components.html(_SCROLL_BOTTOM_JS, height=0, width=0)
        repo_key = f"{st.session_state.owner}/{st.session_state.repo}@{st.session_state.commit_sha}"
        cached = None
        if not st.session_state.get("force_regen"):
            try:
                cached = semantic_cache.find_similar(
                    st.session_state.logged_in_user, repo_key, current_prompt
                )
            except Exception:
                cached = None
            if cached and cached["similarity"] < config.SEMANTIC_CACHE_THRESHOLD:
                cached = None
        with st.chat_message("assistant"):
            if cached:
                # Semantic cache hit — reuse the stored answer, skip the LLM call.
                answer = cached["answer"]
                citations = json.loads(cached["sources"] or "[]")
                st.caption(f"From your history (similarity {cached['similarity']:.2f})")
                st.markdown(answer, unsafe_allow_html=True)
                if st.button("Regenerate", key="btn_regenerate"):
                    st.session_state.force_regen = True
                    st.rerun()
            else:
                st.session_state.force_regen = False
                with st.status("Searching codebase...", expanded=False) as status:
                    status.update(label="Running the agent workflow...", state="running")
                    chat_history = [m for m in st.session_state.messages[:-1]]
                    result = run_agent(
                        current_prompt,
                        chat_history,
                        st.session_state.index_path,
                        top_k=st.session_state.top_k,
                        answer_style=st.session_state.answer_style,
                    )
                    citations = list(dict.fromkeys(c["file_path"] for c in result["sources"]))
                    status.update(label=f"Found {len(result['sources'])} relevant sections", state="complete")

                # graph.py returns the whole answer from a single LLM call — no token stream.
                answer = result["answer"]
                st.markdown(answer, unsafe_allow_html=True)

                try:
                    semantic_cache.store(
                        st.session_state.logged_in_user, repo_key,
                        current_prompt, answer, citations,
                    )
                except Exception:
                    pass

            if citations and st.session_state.get("show_sources", True):
                chips_html = "".join([f'<span class="source-chip">{path}</span>' for path in citations])
                st.markdown(
                    f'<div style="margin-top: 14px;"><div style="font-size: 11px; font-weight: 600; color: var(--ink-tertiary); text-transform: uppercase; letter-spacing: 0.1em; margin-bottom: 8px;">Sources</div>{chips_html}</div>',
                    unsafe_allow_html=True
                )

        st.session_state.messages.append({"role": "assistant", "content": answer, "citations": citations})
        save_chat_turn(
            st.session_state.logged_in_user,
            repo_key,
            st.session_state.repo_url,
            current_prompt,
            answer,
            citations,
        )
        st.rerun()
