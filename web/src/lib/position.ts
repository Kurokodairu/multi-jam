import { useState, useSyncExternalStore } from "react";

/**
 * Playback position lives outside React state so the once-a-second server tick
 * re-renders only the progress bar, not the whole page.
 */
export interface PositionStore {
  get: () => number;
  set: (sec: number) => void;
  subscribe: (listener: () => void) => () => void;
}

function createPositionStore(initial: number): PositionStore {
  let value = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => value,
    set: (sec) => {
      if (sec === value) return;
      value = sec;
      listeners.forEach((l) => l());
    },
    subscribe: (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

export function usePositionStore(initial = 0): PositionStore {
  return useState(() => createPositionStore(initial))[0];
}

export function usePosition(store: PositionStore): number {
  return useSyncExternalStore(store.subscribe, store.get);
}
