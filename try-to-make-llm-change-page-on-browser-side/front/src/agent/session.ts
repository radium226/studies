import type { Message } from "@ag-ui/client";
import { z } from "zod";
import { type PageState, PageStateSchema } from "../generated/page-state.ts";

const STORAGE_KEY = "page-agent:session:v2";

export const EMPTY_STATE: PageState = PageStateSchema.parse({});

/**
 * What the front keeps between page loads: the thread, and the page state it owns. The messages are the back's (see
 * `fetchThreadMessages`).
 */
export type Session = {
  threadId: string;
  state: PageState;
};

const SessionSchema = z.object({ threadId: z.string(), state: PageStateSchema });

export function newSession(state: PageState = EMPTY_STATE): Session {
  return { threadId: crypto.randomUUID(), state };
}

export function loadSession(): Session {
  const raw = localStorage.getItem(STORAGE_KEY);
  if (raw === null) return newSession();
  try {
    return SessionSchema.parse(JSON.parse(raw));
  } catch (error) {
    // E.g. a slice whose schema changed since it was saved: better a fresh page than a broken one.
    console.warn("The saved session is invalid, starting a new one.", error);
    return newSession();
  }
}

export function saveSession(session: Session): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
}

/** The thread's messages as the back stored them, or `null` if it doesn't know the thread (none saved yet, or lost). */
export async function fetchThreadMessages(threadId: string): Promise<Message[] | null> {
  const response = await fetch(`/api/threads/${encodeURIComponent(threadId)}/messages`);
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`Loading the conversation failed (${response.status}).`);
  // The back writes them with `AGUIAdapter.dump_messages`, the shapes the AG-UI client itself uses.
  return (await response.json()) as Message[];
}
