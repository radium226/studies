import { useEffect } from "react";
import type { Font } from "../generated/page-state.ts";
import type { SliceProps } from "./types.ts";

const STACKS = {
  system: 'system-ui, -apple-system, "Segoe UI", sans-serif',
  serif: 'Charter, "Bitstream Charter", Georgia, "Times New Roman", serif',
  mono: 'ui-monospace, "Cascadia Code", "JetBrains Mono", Menlo, monospace',
  rounded: 'ui-rounded, "SF Pro Rounded", Nunito, Quicksand, system-ui, sans-serif',
  handwritten: '"Segoe Print", "Bradley Hand", "Comic Sans MS", "Comic Neue", cursive',
} satisfies Record<Font["family"], string>;

export function FontEffect({ value }: SliceProps<"font">) {
  const family = value ? STACKS[value.family] : null;
  const size = value ? `${value.size_px}px` : null;

  useEffect(() => {
    if (family === null || size === null) return;
    const { style } = document.documentElement;
    // On <html>: Tailwind's sizes are in rem, so the whole page (chat panel included) scales with it.
    style.fontFamily = family;
    style.fontSize = size;
    return () => {
      style.fontFamily = "";
      style.fontSize = "";
    };
  }, [family, size]);

  return null;
}
