import { HttpAgent, type Message, type RunAgentInput, type RunAgentParameters } from "@ag-ui/client";

/**
 * An `HttpAgent` that sends only the new turn: the back keeps the conversation (in SQLite, under the `threadId`).
 *
 * The agent still holds every message, for the chat to show: only what goes over the wire is trimmed. The page state
 * is still sent whole, as the front owns it.
 */
export class PageHttpAgent extends HttpAgent {
  protected override prepareRunAgentInput(parameters?: RunAgentParameters): RunAgentInput {
    const input = super.prepareRunAgentInput(parameters);
    return { ...input, messages: newTurn(input.messages) };
  }
}

/** The messages after the last assistant response, which is how the back tells the new turn from its history. */
export function newTurn(messages: readonly Message[]): Message[] {
  const lastResponse = messages.findLastIndex((message) => message.role === "assistant");
  return messages.slice(lastResponse + 1);
}
