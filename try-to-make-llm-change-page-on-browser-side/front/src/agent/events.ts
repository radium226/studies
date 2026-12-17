/**
 * Tells the back that the front is done with something a tool showed (see `until_front_confirms` on the back): the
 * tool was waiting for it, and now returns. Best effort: the back gives up waiting on its own after a while.
 */
export async function confirmEvent(token: string, payload: unknown = {}): Promise<void> {
  try {
    const response = await fetch(`/api/events/${encodeURIComponent(token)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    // 404: nothing waits for it anymore (the run was stopped, or the wait timed out). Nothing to do.
    if (!response.ok && response.status !== 404) console.warn(`Confirming ${token} failed (${response.status}).`);
  } catch (error) {
    console.warn(`Confirming ${token} failed.`, error);
  }
}
