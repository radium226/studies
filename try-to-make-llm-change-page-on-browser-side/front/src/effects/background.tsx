import { useEffect } from "react";
import type { Background } from "../generated/page-state.ts";
import type { SliceProps } from "./types.ts";

export function toCss(background: Background): string {
  switch (background.kind) {
    case "solid":
      return background.color;
    case "linear-gradient":
      return `linear-gradient(${background.angle_deg}deg, ${background.colors.join(", ")})`;
    case "radial-gradient":
      return `radial-gradient(${background.shape}, ${background.colors.join(", ")})`;
  }
}

export function BackgroundEffect({ value }: SliceProps<"background">) {
  const css = value ? toCss(value) : null;
  useEffect(() => {
    if (css === null) return;
    document.body.style.background = css;
    document.body.style.backgroundAttachment = "fixed";
    return () => {
      document.body.style.background = "";
      document.body.style.backgroundAttachment = "";
    };
  }, [css]);
  return null;
}
