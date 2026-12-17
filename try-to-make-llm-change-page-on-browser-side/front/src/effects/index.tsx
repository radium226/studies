import type { ComponentType } from "react";
import type { PageState } from "../generated/page-state.ts";
import { BackgroundEffect } from "./background.tsx";
import { BannerEffect } from "./banner.tsx";
import { FontEffect } from "./font.tsx";
import { SwirlEffect } from "./swirl.tsx";
import { ThemeEffect } from "./theme.tsx";
import type { EffectRenderers, SliceKey, SliceProps } from "./types.ts";

/** Add the renderer of a new slice here (TypeScript fails until you do). */
const RENDERERS: EffectRenderers = {
  background: BackgroundEffect,
  theme: ThemeEffect,
  font: FontEffect,
  banner: BannerEffect,
  swirl: SwirlEffect,
};

type PageEffectsProps = {
  state: PageState;
  onSliceChange: <K extends SliceKey>(key: K, value: PageState[K]) => void;
};

/** Renders every slice of the page state. Most renderers only touch the DOM, and render nothing themselves. */
export function PageEffects({ state, onSliceChange }: PageEffectsProps) {
  const render = <K extends SliceKey>(key: K) => {
    // Typed through the mapped type, so the renderer and `state[key]` agree on K.
    const Renderer: ComponentType<SliceProps<K>> = RENDERERS[key];
    return <Renderer key={key} value={state[key]} onChange={(value) => onSliceChange(key, value)} />;
  };
  return <>{(Object.keys(RENDERERS) as SliceKey[]).map(render)}</>;
}
