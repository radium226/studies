import { confirmEvent } from "../agent/events.ts";
import type { SliceProps } from "./types.ts";

/**
 * The swirls already played. Another tool of the same reply sends the whole state while the back still holds the
 * swirl, so it can come back after it was cleared here: it must not play twice.
 */
const played = new Set<string>();

/**
 * Plays the swirl once, then tells the back, whose `swirl_emoji` tool waits for it to return. The slice is cleared here
 * too, so a reload doesn't replay it (the back clears it as well, with the tool's result).
 */
export function SwirlEffect({ value, onChange }: SliceProps<"swirl">) {
  if (!value || played.has(value.id)) return null;

  const onAnimationEnd = () => {
    played.add(value.id);
    // The swirl's id is the token the tool waits on.
    void confirmEvent(value.id, { played: true });
    onChange(null);
  };

  return (
    <div aria-hidden className="pointer-events-none fixed inset-0 z-30 grid place-items-center">
      <span
        // A new swirl (new id) is a new element, so the animation plays again, even for the same emoji.
        key={value.id}
        className="animate-swirl text-[min(14rem,40vw)] leading-none drop-shadow-2xl"
        // The agent picks the duration: it overrides the one in `--animate-swirl`, the keyframes stay the same.
        style={{ animationDuration: `${value.duration_ms}ms` }}
        onAnimationEnd={onAnimationEnd}
      >
        {value.emoji}
      </span>
    </div>
  );
}
