# Try to make an LLM change a page on the browser side

## Goal

Let an agent running on the **server** (Pydantic AI) change the **page** its user chats from: its background, theme,
font, and a banner. Every change is typed end to end, and adding a new one stays cheap.

## Run it

```bash
cp .env.example .env   # then set ANTHROPIC_API_KEY
mise run install
mise run dev           # open http://localhost:5173
```

`mise run test` runs ruff, mypy and pytest on the back, and Biome and `tsc` on the front. The pytest suite needs no API
key: it uses a scripted `FunctionModel`.

The conversations are in `~/.local/share/radium226-page-agent/conversations.db` (`PAGE_AGENT_DATABASE` to change it).

## How it works

```
 front (Vite, React)                                     back (Starlette, Pydantic AI)
┌────────────────────────────┐   POST /api/agent        ┌──────────────────────────────────┐
│ ChatPanel                  │   RunAgentInput:         │ AGUIAdapter.dispatch_request     │
│ usePageAgent               │── new turn + state ─────▶│  history ◀─▶ SQLite, by threadId │
│  (PageHttpAgent)           │                          │  state ─▶ deps.state             │
│                            │                          │  instructions include the state  │
│ PageStateSchema.safeParse ◀│── SSE: AG-UI events ─────│  @page_tool mutates the state,   │
│ PageEffects: one renderer  │   TEXT_MESSAGE_*,        │  returns a STATE_SNAPSHOT        │
│ per slice of the state     │   TOOL_CALL_*,           └──────────────────────────────────┘
│ localStorage: thread, state│   STATE_SNAPSHOT
└────────────────────────────┘   GET /api/threads/{id}/messages (on load)
```

- **Protocol: [AG-UI](https://docs.ag-ui.com).** Pydantic AI serves it with `AGUIAdapter`, and the front speaks it
  with `@ag-ui/client`'s `HttpAgent`. Both sides go through the protocol's shared state: no custom wire format.
- **The page state is the effect.** `PageState` (in `back/.../effects.py`) has one optional slice per effect. A tool
  changes its slice and the `@page_tool` decorator sends the whole state as a `STATE_SNAPSHOT`.
- **Typed tools only.** Colors are `#rrggbb`, fonts are an enum of safe stacks, and so on: the model can't inject CSS.
  An invalid call is rejected by Pydantic and retried by the model before anything reaches the page.
- **One source of truth for types.** `mise run codegen` walks the JSON Schema of `PageState` and writes zod schemas to
  `front/src/generated/page-state.ts` (`back/.../zod.py`, a small emitter that fails on what it doesn't know). The front
  validates every snapshot with them. A pytest test fails when the generated file is stale.
- **The agent sees the page.** The front sends its state with every run, and the agent's instructions include it, so
  "a bit darker" works.
- **A tool can last as long as its effect on the screen.** `until_front_confirms` (in `tools.py`) sends the state at
  once (a `CustomEvent` whose payload is a `STATE_SNAPSHOT`, streamed while the tool runs), then waits on Pydantic AI's
  `wait_for_external_event`. The front posts the token to `POST /api/events/{token}` when it's done, which resolves the
  wait. `swirl_emoji` uses it: the swirl's id is the token, and the tool returns when the animation has ended, or after
  its duration plus 5 s if the tab never confirms (hidden, closed).
- **The back holds the conversation.** It runs the adapter with `manage_message_history="server"` and a
  `ConversationStore` in SQLite (`store.py`, async through `aiosqlite`), keyed by the AG-UI `threadId`. So the front's
  `PageHttpAgent` sends only the new turn: the messages after the last assistant one. On load, the front fetches the
  thread from `GET /api/threads/{id}/messages`; after a stopped or failed run, which the back doesn't save, it fetches
  it again, so both sides continue from the same history.
- **The front owns the page state.** `localStorage` keeps the thread ID and the state, and every run sends the state
  whole. A front-side change (dismissing the banner) goes through `agent.setState`: the agent sees it next run.

## Add an effect

1. **Back, `effects.py`:** define its Pydantic model and add an optional slice to `PageState`.
2. **Back, `tools.py`:** write a `@page_tool` that sets the slice and returns a one-line summary.
3. **`mise run codegen`.**
4. **Front, `src/effects/`:** write its renderer (a component that gets `value` and `onChange`) and add it to
   `RENDERERS` in `index.tsx`. TypeScript fails until you do, because `EffectRenderers` is a mapped type over
   `PageState`.

## Layout

```
back/src/radium226/page_agent/
  effects.py   the Pydantic models of the page state
  tools.py     @page_tool and the tools
  agent.py     the agent and its instructions
  app.py       the Starlette app (POST /api/agent, GET /api/threads/{id}/messages, POST /api/events/{token},
               GET /api/health)
  store.py     the SQLite ConversationStore
  zod.py       Pydantic → zod emitter
  cli.py       page-agent serve | codegen
front/src/
  generated/page-state.ts   zod schemas (generated)
  agent/                    PageHttpAgent (sends the new turn), the hook, the session
  effects/                  one renderer per slice, and the registry
  chat/ChatPanel.tsx        the floating chat
```
