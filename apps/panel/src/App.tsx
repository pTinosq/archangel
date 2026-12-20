import { useEffect, useRef, useSyncExternalStore } from "react";
import { api } from "./api";
import { Architecture } from "./Architecture";
import { Chat } from "./Chat";
import { Cockpit } from "./Cockpit";
import { Evals } from "./Evals";
import { Connectors } from "./Connectors";
import { useNarrow } from "./narrow";
import { usePoll } from "./poll";
import { Prompts } from "./Prompts";
import { Roadmap } from "./Roadmap";
import { play, setSoundOn, soundOn, subscribeSound } from "./sounds";
import { Link, useRoute } from "./route";
import { Tasks } from "./Tasks";
import { Threads } from "./Threads";
import { fromNow } from "./time";
import { Twin } from "./Twin";

/** The pages, in the tabs' order. The conversation is beside them (below), so its own page is empty. */
const PAGES = {
  chat: null,
  tasks: <Tasks />,
  threads: <Threads />,
  cockpit: <Cockpit />,
  twin: <Twin />,
  architecture: <Architecture />,
  evals: <Evals />,
  prompts: <Prompts />,
  connectors: <Connectors />,
  roadmap: <Roadmap />,
};
type Page = keyof typeof PAGES;

/** A tab's label, where it isn't just its page's name. */
const LABELS: Partial<Record<Page, string>> = { twin: "Context twin" };

/** Served by the agent on the internet, behind GitHub sign-in; locally there's no one to sign out. */
const PUBLIC = !["localhost", "127.0.0.1"].includes(location.hostname);

export function App() {
  const narrow = useNarrow();
  const route = useRoute();
  // On a phone the conversation is a page of its own, and the one it opens on; on a desktop it's beside every page
  // but Connectors, whose three columns are its own, and Roadmap, a page to read.
  // Evals only locally: they're for working on the twin, run on this machine, and the agent serves them nowhere else.
  const pages = (Object.keys(PAGES) as Page[]).filter((page) => (page !== "chat" || narrow) && (page !== "evals" || !PUBLIC));
  const home = narrow ? "chat" : "tasks";
  const shown = pages.find((page) => page === route.page) ?? home;
  useEffect(() => {
    if (shown !== route.page) history.replaceState(null, "", `/${shown}`);
  }, [shown, route.page]);

  useTaskSounds();

  return (
    <div className="app">
      <header>
        <Brand home={home} />
        <nav>
          {pages.map((name) => (
            <Link key={name} to={`/${name}`} className={shown === name ? "active" : ""}>
              {LABELS[name] ?? name[0].toUpperCase() + name.slice(1)}
            </Link>
          ))}
        </nav>
        <SoundSwitch />
        {PUBLIC && (
          <a className="sign-out" href="/auth/logout">
            Sign out
          </a>
        )}
      </header>
      <main className={shown}>
        {PAGES[shown]}
        <Chat visible={narrow ? shown === "chat" : shown !== "connectors" && shown !== "roadmap"} />
      </main>
    </div>
  );
}

function SoundSwitch() {
  const on = useSyncExternalStore(subscribeSound, soundOn);
  return (
    <button
      className="bare sound-switch"
      data-sound=""
      aria-pressed={on}
      onClick={() => {
        // Heard either way: the switch going off, then silence; or the sound coming back on.
        if (on) play("toggleOff").then(() => setSoundOn(false));
        else (setSoundOn(true), play("toggleOn"));
      }}
    >
      Sound {on ? "on" : "off"}
    </button>
  );
}

/** A ding when a task starts waiting on the owner, a softer one when one finishes; nothing for what was already so. */
function useTaskSounds() {
  const tasks = usePoll(api.tasks);
  const seen = useRef<Map<number, string>>(undefined);
  useEffect(() => {
    if (!tasks) return;
    const before = seen.current;
    seen.current = new Map(tasks.map((t) => [t.id, t.status]));
    if (!before) return;
    const changed = tasks.filter((t) => before.get(t.id) !== t.status);
    if (changed.some((t) => t.status.startsWith("needs"))) play("needs");
    else if (changed.some((t) => t.status === "done")) play("done");
  }, [tasks]);
}

/** The name; hovered, it moves up to show what's running and since when, so a deploy can be seen landing (lit while
 * it's fresh). */
function Brand({ home }: { home: Page }) {
  const version = usePoll(api.version);
  return (
    <Link to={`/${home}`} className="brand">
      <span className="name" title={version ? `Deployed ${fromNow(version.started)}: ${version.message || "not from GitHub"}` : undefined}>
        Archangel
      </span>
      {version && (
        <span className={Date.now() / 1000 - version.started < FRESH ? "version fresh" : "version"}>
          {version.commit || "local"} · {fromNow(version.started)}
        </span>
      )}
    </Link>
  );
}

const FRESH = 10 * 60;
