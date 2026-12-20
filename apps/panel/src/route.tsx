import { useSyncExternalStore } from "react";
import { useNarrow } from "./narrow";

/** The panel's pages are real paths (/tasks/12, /connectors), so links, reloads and the back button just work: the
 * agent answers a browser asking for a path it has no route for with the app (apps/agent/src/agent/web.py). */

const moved = "archangel:navigate";

export function useRoute(): { page: string | null; id: number | undefined } {
  const path = useSyncExternalStore(
    (changed) => {
      addEventListener("popstate", changed);
      addEventListener(moved, changed);
      return () => {
        removeEventListener("popstate", changed);
        removeEventListener(moved, changed);
      };
    },
    () => location.pathname,
  );
  const [page, id] = path.split("/").slice(1);
  return { page: page || null, id: id ? Number(id) : undefined };
}

export function go(path: string): void {
  if (path === location.pathname) return;
  history.pushState(null, "", path);
  dispatchEvent(new Event(moved));
}

/** A plain link that changes page in place; a modified click (new tab) still works as a browser link would. */
export function Link({ to, className, children }: { to: string; className?: string; children: React.ReactNode }) {
  return (
    <a
      href={to}
      className={className}
      onClick={(e) => {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.button !== 0) return;
        e.preventDefault();
        go(to);
      }}
    >
      {children}
    </a>
  );
}

/** A list and the one shown from it (Tasks, Threads), by the id in the address (/tasks/12): a desktop always shows
 * one beside the list, the first if none is chosen; a phone shows the list, or the one chosen from it. `blank`: the
 * empty space where one would be. */
export function useShown<T extends { id: number }>(items: T[] | undefined) {
  const { id } = useRoute();
  const narrow = useNarrow();
  const shown = items?.find((item) => item.id === id) ?? (narrow ? undefined : items?.[0]);
  return { shown, list: !(narrow && shown), blank: !(narrow || shown) };
}

/** On a phone, from the one shown back to its list. */
export function Back({ to, children }: { to: string; children: React.ReactNode }) {
  if (!useNarrow()) return null;
  return (
    <button className="bare back" onClick={() => go(to)}>
      ‹ {children}
    </button>
  );
}
