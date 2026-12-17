import type { ComponentType } from "react";
import type { PageState } from "../generated/page-state.ts";

export type SliceKey = keyof PageState;

export type SliceProps<K extends SliceKey> = {
  /** The slice, as the agent last set it: `null` means the page's default. */
  value: PageState[K];
  /** Changes the slice from the front (e.g. dismissing a banner). The agent sees it on its next run. */
  onChange: (value: PageState[K]) => void;
};

/**
 * One renderer per slice of `PageState`. The mapped type makes it exhaustive: once a slice is added to `PageState`
 * on the back and the schemas are generated again, TypeScript fails until it has a renderer.
 */
export type EffectRenderers = { [K in SliceKey]: ComponentType<SliceProps<K>> };
