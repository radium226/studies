import type { Message } from "@ag-ui/client";
import { useCallback, useEffect, useRef, useState } from "react";
import type { SliceKey } from "../effects/types.ts";
import { type PageState, PageStateSchema } from "../generated/page-state.ts";
import { PageHttpAgent } from "./PageHttpAgent.ts";
import { EMPTY_STATE, fetchThreadMessages, loadSession, newSession, saveSession } from "./session.ts";

const AGENT_URL = "/api/agent";

function createAgent(): PageHttpAgent {
  const session = loadSession();
  return new PageHttpAgent({ url: AGENT_URL, threadId: session.threadId, initialState: session.state });
}

/** Parses the state the back sent: an invalid snapshot is logged and dropped, so the page never renders it. */
function parseState(raw: unknown): PageState | null {
  const result = PageStateSchema.safeParse(raw);
  if (result.success) return result.data;
  console.error("The agent sent an invalid page state, ignoring it.", result.error);
  return null;
}

function messageOf(cause: unknown): string {
  return cause instanceof Error ? cause.message : String(cause);
}

export type PageAgent = {
  messages: readonly Message[];
  state: PageState;
  /** Loading the conversation from the back, after a page load or a failed run. */
  isLoading: boolean;
  isRunning: boolean;
  error: string | null;
  send: (text: string) => Promise<void>;
  stop: () => void;
  reset: () => void;
  setSlice: <K extends SliceKey>(key: K, value: PageState[K]) => void;
};

export function usePageAgent(): PageAgent {
  const [agent] = useState(createAgent);
  const [messages, setMessages] = useState<readonly Message[]>([]);
  const [state, setState] = useState<PageState>(() => parseState(agent.state) ?? EMPTY_STATE);
  const [isLoading, setIsLoading] = useState(true);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const runFailed = useRef(false);

  useEffect(() => {
    const { unsubscribe } = agent.subscribe({
      onMessagesChanged: ({ messages }) => setMessages([...messages]),
      onStateChanged: ({ state }) => {
        const parsed = parseState(state);
        if (parsed) setState(parsed);
      },
      onRunErrorEvent: ({ event }) => {
        runFailed.current = true;
        setError(event.message);
      },
    });
    return unsubscribe;
  }, [agent]);

  /** Shows the conversation as the back stored it: the back is the source of truth for messages. */
  const syncMessages = useCallback(async () => {
    const threadId = agent.threadId;
    setIsLoading(true);
    try {
      const stored = await fetchThreadMessages(threadId);
      // A reset while loading moved to another thread: these messages are stale.
      if (agent.threadId !== threadId) return;
      // `null`: nothing was saved under this thread yet (or the back lost it), so it starts empty.
      agent.setMessages(stored ?? []);
      setMessages([...agent.messages]);
    } catch (cause) {
      setError(messageOf(cause));
    } finally {
      setIsLoading(false);
    }
  }, [agent]);

  useEffect(() => {
    void syncMessages();
  }, [syncMessages]);

  useEffect(() => {
    saveSession({ threadId: agent.threadId, state });
  }, [agent, state]);

  const send = useCallback(
    async (text: string) => {
      setError(null);
      runFailed.current = false;
      agent.addMessage({ id: crypto.randomUUID(), role: "user", content: text });
      setMessages([...agent.messages]);
      setIsRunning(true);
      try {
        // `PageHttpAgent` sends this new message and the page state; the back adds the stored history.
        await agent.runAgent();
      } catch (cause) {
        runFailed.current = true;
        if (!(cause instanceof DOMException && cause.name === "AbortError")) setError(messageOf(cause));
      } finally {
        setIsRunning(false);
      }
      // The back doesn't save a stopped or failed run: show what it kept, so the next turn starts from the same history.
      if (runFailed.current) await syncMessages();
    },
    [agent, syncMessages],
  );

  const stop = useCallback(() => {
    runFailed.current = true;
    agent.abortRun();
  }, [agent]);

  const reset = useCallback(() => {
    // A new thread: the old conversation stays in the back's database, the front just stops pointing at it.
    const session = newSession();
    agent.abortRun();
    agent.threadId = session.threadId;
    agent.setMessages([]);
    agent.setState(session.state);
    saveSession(session);
    setMessages([]);
    setState(session.state);
    setError(null);
  }, [agent]);

  const setSlice = useCallback(
    <K extends SliceKey>(key: K, value: PageState[K]) => {
      const next = { ...state, [key]: value };
      agent.setState(next);
      setState(next);
    },
    [agent, state],
  );

  return { messages, state, isLoading, isRunning, error, send, stop, reset, setSlice };
}
