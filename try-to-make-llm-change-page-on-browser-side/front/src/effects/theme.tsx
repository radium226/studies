import { useEffect } from "react";
import type { SliceProps } from "./types.ts";

export function ThemeEffect({ value }: SliceProps<"theme">) {
  const mode = value?.mode ?? null;
  const accent = value?.accent ?? null;

  useEffect(() => {
    if (mode === null) return;
    document.documentElement.dataset.theme = mode;
    return () => {
      delete document.documentElement.dataset.theme;
    };
  }, [mode]);

  useEffect(() => {
    if (accent === null) return;
    // `--accent` has a default in index.css: the chat panel and the banner use it.
    document.documentElement.style.setProperty("--accent", accent);
    return () => {
      document.documentElement.style.removeProperty("--accent");
    };
  }, [accent]);

  return null;
}
