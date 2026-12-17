# try-advanced-pydanticai-patterns

`radium226.chat`: a terminal chatbot built with [PydanticAI](https://ai.pydantic.dev), with a long-term memory stored
in SQLite and shared across conversations, that can also **analyze its own code** from an isolated
[BoxLite](https://github.com/boxlite-ai/boxlite) micro-VM, using
[Pydantic AI Harness](https://github.com/pydantic/pydantic-ai-harness) capabilities (`BoxLiteSandbox`, `Coder`,
`FileSystem`).

It merges two experiments: a memory chatbot PoC and a small self-analyzing chat built on the harness.

## Run

```bash
mise trust                         # once: allow the `chat` task
mise run chat                      # resume the last conversation (or start one)
mise run chat -- --new --name foo  # start a named conversation
mise run chat -- --session foo     # resume one by name or id
mise run chat -- sessions          # list conversations
mise run chat -- memories          # list memories
mise run chat -- --jailer          # also jail BoxLite's shim (see "Known limitations")
```

At startup, the app boots a BoxLite micro-VM (a few seconds; the image is pulled the first time) and destroys it on
exit. BoxLite needs read/write access to `/dev/kvm`, and only one process at a time can use its home directory
(`~/.boxlite`, or `BOXLITE_HOME`): a second `chat` waits for the first one to exit.

`mise run chat` needs `ANTHROPIC_API_KEY` in the environment; the key is never stored in this project. To fetch it
from a secret store, write a git-ignored `mise-tasks/<name>-local` task that injects it, then runs
`uv run --project <root> chat "$@"`.

The app opens a two-pane TUI (Textual):

- **left**: the chat, with answers streamed as Markdown;
- **right, top**: the active memories (📌 = pinned, ⏰ = event close to today). Each line starts with two marks:
  - how it reached the last turn's prompt: `C` core, `R.42` relevant (with its similarity), `N` recent, `T`
    fetched by the agent's `recall` tool, or blank if it wasn't in the prompt;
  - whether its embedding is stored in the database: `✓`, or a red `✗` if semantic search can't find it (only
    keyword search can).

  The title counts the memories, those in the last prompt, and those without a vector;
- **right, bottom**: the activity log. It shows tool calls and their results, every memory write with its source
  and outcome (ADD/UPDATE/DELETE/NOOP, and which memories it was compared with), background extraction (what it
  read, what it found), compaction, token usage and errors.

`Ctrl-Q` saves (waits for extraction) and quits; `Ctrl-L` clears the activity log. `--plain` (or piped stdin) gives
the old `input()`/`print()` REPL instead.

In the chat, type `/help` to list commands: `/new`, `/switch`, `/sessions`, `/memories`, `/remember`, `/forget`,
`/pin`, `/unpin`, `/compact`, `/consolidate`, `/quit`; and `!<command>` to run a shell command in the box (see below).

## How the coding side works

- **The box.** `BoxLiteSandbox` runs the agent's coding tools in a local micro-VM (`python:3.13-slim`: Python but
  no third-party packages, and no network). The app boots one box per run, with its own project folder mounted
  **read-only** at `/workspace/self` (BoxLite `volumes`), passes it to every turn as the run's workspace, and
  destroys it on exit (`src/radium226/chat/box.py`). The mount is live: the agent sees your edits as you make them.
  `/workspace` itself is writable (the box's own disk), so the agent can copy things there to experiment; it must
  stay writable anyway, because Coder spills large tool outputs under `/workspace/.pydantic-ai-harness/`.
- **The tools.** `Coder` gives `read_file`, `write_file`, `edit_file`, `list_files`, `grep`, `shell` and
  `delegate_task`, plus prompt caching, tool-output limits and Coder's own compaction of old tool results. A
  read-only `FileSystem` adds the navigation tools Coder doesn't expose: `list_directory`, `file_info`,
  `find_files`. They sit next to the memory tools (`remember`, `recall`, `forget`, `pin`).
- **`!command`.** Runs a shell command in the same box and shows its output right away. The command, its exit
  code, stdout and stderr (each truncated to 20,000 characters) are sent with your next message, in
  `<shell-output>` blocks, like Claude Code's `!`. They stay in the conversation's history, so the model keeps
  seeing them, but memory extraction skips them (a directory listing is not a fact about you), and the chat pane
  shows only the command.
- **The database lives outside the project.** The project folder is mounted into the box, so the database defaults
  to `~/.local/share/radium226-chat/memory.db` rather than `./memory.db`. To keep the memories of an older
  `./memory.db`, copy it there (the app must not be running).

## How memory works

- **Conversations.** Each conversation keeps two things. One is its *context*: the history sent to the model, which
  can be compacted. The other is an append-only *raw log* of every message, which is never compacted.
- **Memories.** What the bot knows about you, shared by all conversations. There are two kinds:
  - **durable facts:** the current state of things (job, home, people, preferences, projects). A newer fact
    replaces an older one ("Lives in Lyon (moved from Paris)").
  - **notable events:** your history, past or upcoming (health, family, work changes, milestones, losses,
    appointments, trips…), each with an absolute date (`2026-12-17`, or `2027-06` if only the month is known).
    Events are never replaced by facts, nor removed for being old. An event that changes a fact is stored as both:
    a promotion is an event *and* an updated job fact.

  Each memory also has a topic (identity, preference, project, person, other). There are three ways to write one:
  the agent's `remember` tool; your `/remember`, which works out the kind, topic and date itself (`/remember
  dentist next Friday` becomes a dated event); and background extraction. Extraction runs every
  `CHAT_EXTRACT_EVERY` user turns, after `CHAT_EXTRACT_IDLE_SECONDS` without a new message, and when you leave a
  conversation. It reads the raw log, where every message is dated, so "next Thursday" can be resolved, and
  compaction never loses anything.
- **Hybrid search.** Memories are found two ways at once. Full-text search (SQLite FTS5) catches exact words and
  names. Semantic search compares sentence embeddings, so "how do I prepare for the road exam?" finds "Failed their
  driving test", even across languages. Both rankings are merged by reciprocal rank fusion.

  The embedding model is Google's [EmbeddingGemma 2](https://huggingface.co/google/embeddinggemma-2). Only its
  text part is used (270M parameters, 8-bit ONNX, ~315 MB, downloaded into `~/.cache/huggingface` on first run). It
  runs locally on CPU, so nothing is sent anywhere. Searches and memories get the model's query and document
  prefixes. Its similarities are centred on a few generic sentences, because otherwise any two texts score ~0.6.
  Set `CHAT_EMBEDDING_MODEL` to a fastembed model (e.g. the previous default,
  `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) to use that instead. When the model changes,
  every memory is re-embedded at the next start.
- **What goes into each turn.** The instructions hold three groups of memories, shown in the activity pane as a
  `recall` line:
  - **core:** pinned memories, all preferences, and events from 2 weeks ago to a month ahead (so the bot can
    wish you luck before an interview, or ask how it went after);
  - **relevant:** up to `CHAT_RELEVANT_MEMORIES` memories found by searching with your message;
  - **recent:** the `CHAT_RECENT_MEMORIES` memories most recently created or used.

  Facts show when they were noted, events when they happen(ed) and how far that is ("in 7 days", "3 days ago");
  the instructions include today's date. The agent can search the rest with the `recall` tool.
- **Reconcile on write.** A new memory is compared with similar existing memories *of the same kind* (hybrid
  search): facts with facts, events with events, so an event can never be folded into a fact. A small model then
  decides whether to ADD, UPDATE, DELETE (facts only) or NOOP, and fills in the topic or the date if missing. Nothing is deleted for
  real: an update creates a new row and sets `superseded_by` on the old one, and a deletion sets `deleted_at`.
- **Consolidation.** At startup, once `CHAT_CONSOLIDATE_AFTER` memories were written since the last run, a small
  model reviews all memories in the background. It merges duplicates (never across kinds), rewrites vague ones and
  removes facts contradicted by newer ones; pinned memories and events are never removed. Changes are versioned
  like updates.
  `/consolidate` runs it by hand.
- **Compaction.** When a request would exceed `CHAT_COMPACT_TOKENS`, PydanticAI's `CompactionThreshold` triggers
  Anthropic's native compaction (`NativeCompaction`). `/compact` triggers it by hand.

Older databases are upgraded automatically: new columns are added, memories categorised as `event` become events,
and existing memories are embedded on first use.

## Settings (environment variables)

| Variable | Default |
| --- | --- |
| `CHAT_DB` | `$XDG_DATA_HOME/radium226-chat/memory.db` (`~/.local/share/…`) |
| `CHAT_MODEL` | `anthropic:claude-sonnet-5-5` |
| `CHAT_MEMORY_MODEL` (extraction, reconciliation, consolidation) | `anthropic:claude-haiku-5-5` |
| `CHAT_EMBEDDING_MODEL` | `google/embeddinggemma-2` |
| `CHAT_EXTRACT_EVERY` | `5` |
| `CHAT_EXTRACT_IDLE_SECONDS` (`0` disables) | `120` |
| `CHAT_RELEVANT_MEMORIES` | `8` |
| `CHAT_RECENT_MEMORIES` | `10` |
| `CHAT_RELEVANCE_THRESHOLD` (similarity for "relevant") | the model's: `0.26` (Gemma), `0.28` (MiniLM) |
| `CHAT_DUPLICATE_THRESHOLD` (similarity for "maybe a duplicate") | the model's: `0.33` (Gemma), `0.35` (MiniLM) |
| `CHAT_CONSOLIDATE_AFTER` | `10` |
| `CHAT_COMPACT_TOKENS` | `120000` |

Similarities don't mean the same thing from one model to another. Each model comes with its own two thresholds,
calibrated on labelled examples; the variables override them.

## Develop

```bash
uv run pytest     # no API calls (PydanticAI's FunctionModel), no VM (a local folder stands in for the box)
uv run ruff check && uv run ruff format --check
uv run mypy && uv run ty check src
```

## Known limitations

- **BoxLite's jailer is off by default.** It wraps BoxLite's host-side shim in bwrap + seccomp, on top of the VM
  boundary, but fails on this machine with `bwrap: execvp .../boxlite-shim: Permission denied` (plain `bwrap`
  works). The VM remains the isolation boundary; `--jailer` turns it back on.
- **No writable overlay on the mount.** overlayfs can be mounted in the box (with `CAP_SYS_ADMIN`), but can't copy
  a file up from BoxLite's virtiofs mount (`failed to retrieve lower fileattr`, EOPNOTSUPP): reading and creating
  files work, editing existing ones doesn't. Hence the read-only mount.
- **Two upstream bugs are worked around** in `src/radium226/chat/agent.py`, both breaking compaction once Coder is
  in the agent (pydantic-ai 2.82.0, pydantic-ai-harness 0.82.0):
  - `AnthropicModel.compact_messages` sends the stored history without projecting its instruction windows
    (`InstructionDeltaPart`): the chat model is wrapped in a `WrapperModel` that projects them first.
  - Coder's `DetectLoops` watches the stream in an anyio TaskGroup, which wraps the graph's internal `_Compacted`
    signal into an exception group: loop detection is turned off (`Coder(detect_loops=False)`).
- **`pydantic-harness` is deprecated**: it's a shim pinned to `pydantic-ai-harness<0.2`, which has none of these
  capabilities. This project depends on `pydantic-ai-harness[coder,boxlite]`.
- If a compaction fires *in the middle* of a turn, which needs huge tool outputs, the raw log can miss that turn's
  messages that the compaction summarised. Compactions at the start of a turn, the usual case, lose nothing.
