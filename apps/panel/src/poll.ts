import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";

const EVERY_MS = 1000;

type Load<A extends unknown[], T> = ((...args: A) => Promise<T>) & { done?: (value: T) => boolean };
type Poll = { value: unknown; watchers: Set<() => void>; timer: number };
/** By loader, then arguments: everything polling the same thing (the task list, for the Tasks page and the panel's
 * sounds) shares one request a second. */
const polls = new Map<unknown, Map<string, Poll>>();

/** A loader whose result can become final (an eval run that has finished): polling it stops once `done` says so. */
export function until<A extends unknown[], T>(load: (...args: A) => Promise<T>, done: (value: T) => boolean): Load<A, T> {
  return Object.assign((...args: A) => load(...args), { done });
}

/** `load(...args)` now and every second after; the latest result, or undefined until the first arrives. New arguments
 * poll afresh; a missing one (null, undefined) polls nothing. */
export function usePoll<A extends unknown[], T>(
  load: Load<A, T>,
  ...args: { [K in keyof A]: A[K] | null | undefined }
): T | undefined {
  const key = JSON.stringify(args);
  const ready = args.every((arg) => arg != null);
  const subscribe = useCallback(
    (changed: () => void) => {
      if (!ready) return () => {};
      const mine = polls.get(load) ?? new Map<string, Poll>();
      polls.set(load, mine);
      let poll = mine.get(key);
      if (!poll) {
        const fresh: Poll = { value: undefined, watchers: new Set(), timer: 0 };
        const run = () =>
          load(...(args as A)).then((value) => {
            fresh.value = value;
            if (load.done?.(value)) clearInterval(fresh.timer);
            fresh.watchers.forEach((watch) => watch());
          }, () => {}); // the agent is restarting or stopped; the next tick tries again
        fresh.timer = setInterval(run, EVERY_MS);
        run();
        mine.set(key, (poll = fresh));
      }
      const watched = poll;
      watched.watchers.add(changed);
      return () => {
        watched.watchers.delete(changed);
        if (watched.watchers.size) return;
        clearInterval(watched.timer);
        mine.delete(key);
      };
    },
    [load, key],
  );
  return useSyncExternalStore(subscribe, () => polls.get(load)?.get(key)?.value as T | undefined);
}

/** An append-only list (steps, chat lines): fetches only what's newer than the last item it has. */
export function useFeed<T extends { id: number }>(load: (after: number) => Promise<T[]>, key: unknown = null): T[] {
  const [items, setItems] = useState<T[]>([]);
  const last = useRef(0);
  useEffect(() => {
    let live = true;
    let busy = false;
    setItems([]);
    last.current = 0;
    const run = async () => {
      if (busy) return;
      busy = true;
      try {
        const fresh = await load(last.current);
        if (live && fresh.length) {
          last.current = fresh[fresh.length - 1].id;
          setItems((old) => [...old, ...fresh]);
        }
      } catch {
        // The agent is restarting or stopped; the next tick tries again.
      } finally {
        busy = false;
      }
    };
    run();
    const timer = setInterval(run, EVERY_MS);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [key]);
  return items;
}
