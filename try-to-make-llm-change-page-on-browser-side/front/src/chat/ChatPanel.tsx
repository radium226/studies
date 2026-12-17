import type { Message } from "@ag-ui/client";
import { type FormEvent, type KeyboardEvent, useEffect, useRef, useState } from "react";
import type { PageAgent } from "../agent/usePageAgent.ts";

const SUGGESTIONS = [
  "Make it feel like a sunset at the beach",
  "Dark mode, with a neon green accent",
  "Make the text bigger and easier to read",
  "Celebrate: I just shipped my project!",
];

type ChatPanelProps = { agent: PageAgent };

export function ChatPanel({ agent }: ChatPanelProps) {
  const [isOpen, setIsOpen] = useState(true);

  if (!isOpen) {
    return (
      <button
        type="button"
        onClick={() => setIsOpen(true)}
        className="fixed right-6 bottom-6 z-50 grid size-14 place-items-center rounded-full bg-(--accent) text-2xl text-white shadow-xl transition hover:scale-105"
        aria-label="Open the chat"
      >
        💬
      </button>
    );
  }

  return (
    <section
      aria-label="Chat with the page"
      className="fixed right-6 bottom-6 z-50 flex h-[34rem] max-h-[calc(100vh-3rem)] w-96 max-w-[calc(100vw-3rem)] flex-col overflow-hidden rounded-2xl border border-black/10 bg-white/85 shadow-2xl backdrop-blur-xl dark:border-white/10 dark:bg-slate-900/85"
    >
      <header className="flex items-center gap-2 border-black/10 border-b px-4 py-3 dark:border-white/10">
        <span className="size-2.5 rounded-full bg-(--accent)" />
        <h2 className="flex-1 font-semibold text-sm">Talk to the page</h2>
        <HeaderButton label="New conversation (resets the page)" onClick={agent.reset}>
          ↺
        </HeaderButton>
        <HeaderButton label="Minimize" onClick={() => setIsOpen(false)}>
          –
        </HeaderButton>
      </header>
      <Messages agent={agent} />
      {agent.error && (
        <p className="border-red-500/30 border-t bg-red-500/10 px-4 py-2 text-red-700 text-xs dark:text-red-300">
          {agent.error}
        </p>
      )}
      <Composer agent={agent} />
    </section>
  );
}

function HeaderButton({ label, onClick, children }: { label: string; onClick: () => void; children: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={label}
      aria-label={label}
      className="grid size-7 place-items-center rounded-md text-slate-500 hover:bg-black/5 hover:text-slate-900 dark:hover:bg-white/10 dark:hover:text-white"
    >
      {children}
    </button>
  );
}

function Messages({ agent }: ChatPanelProps) {
  const end = useRef<HTMLDivElement>(null);
  const visible = agent.messages.filter(isShown);
  const last = agent.messages.at(-1);
  // Between the user's message and the first streamed token, or while a tool runs.
  const isThinking = agent.isRunning && (last?.role !== "assistant" || !last.content);

  // biome-ignore lint/correctness/useExhaustiveDependencies: scroll whenever the conversation grows or streams.
  useEffect(() => end.current?.scrollIntoView({ behavior: "smooth", block: "end" }), [agent.messages, isThinking]);

  return (
    <div className="flex flex-1 flex-col gap-3 overflow-y-auto px-4 py-4">
      {visible.length === 0 && !agent.isLoading && <Suggestions agent={agent} />}
      {visible.map((message) => (
        <MessageView key={message.id} message={message} />
      ))}
      {isThinking && <ThinkingDots />}
      <div ref={end} />
    </div>
  );
}

/** User messages, and assistant messages with text or tool calls. Tool results only matter to the model. */
function isShown(message: Message): boolean {
  if (message.role === "user") return true;
  if (message.role === "assistant") return Boolean(message.content) || Boolean(message.toolCalls?.length);
  return false;
}

function MessageView({ message }: { message: Message }) {
  if (message.role === "user") {
    return (
      <p className="ml-auto max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-(--accent) px-3 py-2 text-sm text-white">
        {typeof message.content === "string" ? message.content : "(attachment)"}
      </p>
    );
  }
  if (message.role !== "assistant") return null;
  return (
    <div className="mr-auto flex max-w-[85%] flex-col items-start gap-1.5">
      {message.toolCalls?.map((call) => (
        <span
          key={call.id}
          title={call.function.arguments}
          className="rounded-full border border-(--accent)/40 bg-(--accent)/10 px-2 py-0.5 font-mono text-[0.7rem] text-slate-600 dark:text-slate-300"
        >
          🎨 {call.function.name}
        </span>
      ))}
      {message.content && (
        <p className="whitespace-pre-wrap rounded-2xl rounded-bl-sm bg-black/5 px-3 py-2 text-sm dark:bg-white/10">
          {message.content}
        </p>
      )}
    </div>
  );
}

function Suggestions({ agent }: ChatPanelProps) {
  return (
    <div className="m-auto flex flex-col items-center gap-3 text-center">
      <p className="text-slate-500 text-sm dark:text-slate-400">Ask me to change how this page looks.</p>
      <div className="flex flex-col gap-2">
        {SUGGESTIONS.map((suggestion) => (
          <button
            key={suggestion}
            type="button"
            onClick={() => agent.send(suggestion)}
            className="rounded-xl border border-black/10 px-3 py-2 text-left text-sm transition hover:border-(--accent) hover:bg-(--accent)/10 dark:border-white/10"
          >
            {suggestion}
          </button>
        ))}
      </div>
    </div>
  );
}

function ThinkingDots() {
  return (
    <div
      className="mr-auto flex gap-1 rounded-2xl bg-black/5 px-3 py-3 dark:bg-white/10"
      role="status"
      aria-label="Thinking"
    >
      {[0, 150, 300].map((delay) => (
        <span
          key={delay}
          className="size-1.5 animate-bounce rounded-full bg-slate-500"
          style={{ animationDelay: `${delay}ms` }}
        />
      ))}
    </div>
  );
}

function Composer({ agent }: ChatPanelProps) {
  const [draft, setDraft] = useState("");

  const submit = (event?: FormEvent) => {
    event?.preventDefault();
    const text = draft.trim();
    if (!text || agent.isRunning || agent.isLoading) return;
    setDraft("");
    void agent.send(text);
  };

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) submit(event);
  };

  return (
    <form onSubmit={submit} className="flex items-end gap-2 border-black/10 border-t p-3 dark:border-white/10">
      <textarea
        value={draft}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={onKeyDown}
        rows={1}
        placeholder="Make it cozy…"
        className="field-sizing-content max-h-32 min-h-9 flex-1 resize-none rounded-xl border border-black/10 bg-white/70 px-3 py-2 text-sm outline-none focus:border-(--accent) dark:border-white/10 dark:bg-slate-950/50"
      />
      {agent.isRunning ? (
        <button
          type="button"
          onClick={agent.stop}
          className="h-9 rounded-xl bg-slate-500 px-3 text-sm text-white hover:bg-slate-600"
        >
          Stop
        </button>
      ) : (
        <button
          type="submit"
          disabled={!draft.trim() || agent.isLoading}
          className="h-9 rounded-xl bg-(--accent) px-3 text-sm text-white transition enabled:hover:brightness-110 disabled:opacity-40"
        >
          Send
        </button>
      )}
    </form>
  );
}
