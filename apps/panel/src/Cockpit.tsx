import dagre from "@dagrejs/dagre";
import { BaseEdge, type Edge, type EdgeProps, getBezierPath, Handle, type Node, type NodeProps, Position } from "@xyflow/react";
import { type CSSProperties, Fragment, useEffect, useMemo, useRef, useState } from "react";
import { CALLS, type Notice, openCalls, type Role, useActivity } from "./activity";
import { bounds, Canvas, type Point, useKeptNodes } from "./graph";
import { useNarrow } from "./narrow";
import { play, throttled } from "./sounds";

const NODE = { width: 120, height: 44 }; // as in styles.css
const PULSE_SECONDS = 1.2;
const TICK_MS = 400;
const SHOWN = 150;
const SAVED = "cockpit-map"; // the parts and who calls whom, kept in the browser: the agent replays only its last few notices

type Follow = number | "live" | null;

export function Cockpit() {
  const notices = useActivity();
  useTrafficSounds(notices);
  const now = useNow();
  const [follow, setFollow] = useState<Follow>("live");
  const [opened, setOpened] = useState<number | null>(null);
  const [drawing, setDrawing] = useState(0); // a new one starts the map afresh
  const request = follow === "live" ? (notices.findLast((n) => n.request !== null)?.request ?? null) : follow;
  const inRequest = (n: Notice) => request === null || n.request === request;

  return (
    <>
      <section className="cockpit graph">
        <Graph key={drawing} notices={notices} now={now} inRequest={inRequest} following={request !== null} />
      </section>
      <section className="timeline">
        <div className="follow">
          <h2>Activity</h2>
          <button className="small" aria-pressed={follow === "live"} onClick={() => setFollow("live")}>
            Latest
          </button>
          <button className="small" aria-pressed={follow === null} onClick={() => setFollow(null)}>
            All
          </button>
          <button
            className="small"
            title="Forget the parts kept from before, and draw only what's happening now"
            onClick={() => {
              localStorage.removeItem(SAVED);
              setDrawing((n) => n + 1);
            }}
          >
            Forget
          </button>
        </div>
        {notices.length === 0 && <p className="quiet">Quiet. Say something to Archangel and watch it travel.</p>}
        <ol>
          {notices
            .slice(-SHOWN)
            .reverse()
            .map((n) => (
              <Fragment key={n.id}>
                <li
                  title={n.text}
                  className={`${n.dir} ${n.ok ? "" : "failed"} ${inRequest(n) ? "" : "dim"} ${opened === n.id ? "open" : ""}`}
                  onClick={() => {
                    // Opening a notice also follows its request; closing it goes back to the latest.
                    const closing = opened === n.id;
                    setOpened(closing ? null : n.id);
                    setFollow(closing || n.request === null ? "live" : n.request);
                  }}
                >
                  <time>{new Date(n.time * 1000).toLocaleTimeString([], { hour12: false })}</time>
                  <span className="hop">
                    {n.source} → {n.target}
                  </span>
                  <span className="text">{n.text}</span>
                  <span className="request">{n.request !== null && `#${n.request}`}</span>
                </li>
                {opened === n.id && (
                  <li className="detail">
                    <p>
                      {n.kind} {n.dir === "tx" ? "sent" : "reply"}
                      {n.task !== null && ` · task #${n.task}`}
                      {!n.ok && " · failed"}
                    </p>
                    {n.text || <span className="quiet">(nothing said)</span>}
                  </li>
                )}
              </Fragment>
            ))}
        </ol>
      </section>
    </>
  );
}

type PartData = { name: string; kind: string; doing?: string; here: boolean; flash: boolean; down: boolean };
type Pulse = { id: number; back: boolean; dir: Notice["dir"]; ok: boolean; dim: boolean };
type HopData = { lit: boolean; pulses: Pulse[] };

const nodeTypes = { part: Part };
const edgeTypes = { hop: Hop };

function Graph({
  notices,
  now,
  inRequest,
  following,
}: {
  notices: Notice[];
  now: number;
  inRequest: (n: Notice) => boolean;
  following: boolean;
}) {
  const { names, links, kindOf } = useTopology(notices);
  // A phone held upright has room down, not across.
  const down = useNarrow();
  const shape = names.join() + "|" + links.map((l) => l.join(">")).join() + (down ? "|down" : "");
  // Laid out again only when a part or a link first appears, so nothing moves while you watch.
  const spots = useMemo(() => layout(names, links, down), [shape]);

  const open = openCalls(notices, now);
  const followed = notices.filter(inRequest);
  const here = following ? followed[followed.length - 1]?.target : undefined;
  const lit = new Set(following ? followed.map((n) => pair(n.source, n.target)) : []);
  const fresh = notices.filter((n) => now - n.time < PULSE_SECONDS);

  const nodes = useKeptNodes<Node<PartData>>(
    names.map((name) => ({
      id: name,
      type: "part",
      position: spots.get(name)!,
      data: {
        name,
        kind: kindOf.get(name) ?? "part",
        doing: open.get(name)?.text,
        here: name === here,
        flash: fresh.some((n) => n.source === name && n.target === name),
        down,
      },
    })),
  );
  const edges: Edge<HopData>[] = links.map(([from, to]) => {
    const key = pair(from, to);
    const pulses = fresh
      .filter((n) => n.source !== n.target && pair(n.source, n.target) === key)
      .map((n) => ({ id: n.id, back: n.source !== from, dir: n.dir, ok: n.ok, dim: !inRequest(n) }));
    return { id: key, source: from, target: to, type: "hop", data: { lit: lit.has(key), pulses } };
  });

  return <Canvas {...nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} fit={bounds(spots, NODE)} padding={0.06} />;
}

function Part({ data }: NodeProps<Node<PartData>>) {
  const classes = ["part", data.kind, data.doing && "busy", data.here && "here", data.flash && "flash"];
  return (
    <div className={classes.filter(Boolean).join(" ")}>
      <Handle type="target" position={data.down ? Position.Top : Position.Left} isConnectable={false} />
      <Handle type="source" position={data.down ? Position.Bottom : Position.Right} isConnectable={false} />
      <span className="name">{data.name}</span>
      <span className="doing">{data.doing ?? " "}</span>
    </div>
  );
}

function Hop({ id, data, ...ends }: EdgeProps<Edge<HopData>>) {
  const [path] = getBezierPath(ends);
  return (
    <>
      <BaseEdge id={id} path={path} className={data?.lit ? "lit" : ""} />
      {data?.pulses.map((p) => (
        <circle
          key={p.id}
          r={5}
          className={["pulse", p.dir, p.back && "back", !p.ok && "failed", p.dim && "dim"].filter(Boolean).join(" ")}
          style={{ offsetPath: `path("${path}")` } as CSSProperties}
        />
      ))}
    </>
  );
}

/** Every part and link seen, kept in the browser across visits, each link pointing from caller to callee, and each
 * part's role (as the agent declared it; the latest word wins, as a part's role becomes known). Calls say who's
 * calling; channels always feed the gateway; for other messages, the first one in a request we saw begin (a page
 * opened mid-request sees replies before what they answer). */
function useTopology(notices: Notice[]): { names: string[]; links: [string, string][]; kindOf: Map<string, Role> } {
  const seen = useRef<{
    kindOf: Map<string, Role>;
    links: Map<string, [string, string]>;
    whole: Map<number, boolean>; // requests, by whether we saw them begin
  } | null>(null);
  if (!seen.current) {
    const saved = load();
    seen.current = {
      kindOf: new Map(Object.entries(saved.roles)),
      links: new Map(saved.links.map(([from, to]) => [pair(from, to), [from, to]])),
      whole: new Map(),
    };
  }
  const { kindOf, links, whole } = seen.current;
  for (const n of notices) {
    if (n.source_role !== "part" || !kindOf.has(n.source)) kindOf.set(n.source, n.source_role);
    if (n.target_role !== "part" || !kindOf.has(n.target)) kindOf.set(n.target, n.target_role);
  }
  for (const n of notices) {
    if (n.request !== null && !whole.has(n.request)) whole.set(n.request, kindOf.get(n.source) === "channel");
    if (n.source === n.target || n.dir !== "tx") continue;
    const key = pair(n.source, n.target);
    if (kindOf.get(n.target) === "channel") links.set(key, [n.target, n.source]);
    else if (CALLS.has(n.kind) || kindOf.get(n.source) === "channel") links.set(key, [n.source, n.target]);
    else if (!links.has(key) && n.request !== null && whole.get(n.request)) links.set(key, [n.source, n.target]);
  }
  // A link with no direction yet still belongs in the picture.
  for (const n of notices) {
    const key = pair(n.source, n.target);
    if (n.source !== n.target && !links.has(key)) links.set(key, [n.source, n.target]);
  }
  const saved = JSON.stringify({ roles: Object.fromEntries(kindOf), links: [...links.values()] });
  useEffect(() => localStorage.setItem(SAVED, saved), [saved]);
  return { names: [...kindOf.keys()].sort(), links: [...links.values()], kindOf };
}

function load(): { roles: Record<string, Role>; links: [string, string][] } {
  try {
    const saved = JSON.parse(localStorage.getItem(SAVED) ?? "");
    if (saved && typeof saved.roles === "object" && Array.isArray(saved.links)) return saved;
  } catch {
    // nothing kept yet, or something unreadable: start afresh
  }
  return { roles: {}, links: [] };
}

/** Left to right (or top to bottom, `down`) in the order things call each other: channels, gateway, orchestrator,
 * tasks, pilot, and each model or helper beside whatever calls it. */
function layout(names: string[], links: [string, string][], down: boolean): Map<string, Point> {
  const graph = new dagre.graphlib.Graph();
  graph.setGraph(down ? { rankdir: "TB", nodesep: 12, ranksep: 28 } : { rankdir: "LR", nodesep: 18, ranksep: 44 });
  graph.setDefaultEdgeLabel(() => ({}));
  for (const name of names) graph.setNode(name, { ...NODE });
  for (const [from, to] of links) graph.setEdge(from, to);
  dagre.layout(graph);
  return new Map(names.map((name) => [name, { x: graph.node(name).x, y: graph.node(name).y }]));
}

const pair = (a: string, b: string) => [a, b].sort().join("|");

/** The time now, in seconds, updated a few times a second so pulses and busy marks come and go. */
function useNow(): number {
  const [now, setNow] = useState(Date.now() / 1000);
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now() / 1000), TICK_MS);
    return () => clearInterval(timer);
  }, []);
  return now;
}

/** A tick for each request out (tx) and reply back (rx) as it happens; not for what's replayed on connecting. */
function useTrafficSounds(notices: Notice[]) {
  const heard = useRef(0);
  const sounds = useMemo(() => ({ tx: throttled(60, () => play("tx")), rx: throttled(60, () => play("rx")) }), []);
  useEffect(() => {
    const fresh = notices.filter((n) => n.id > heard.current);
    if (!fresh.length) return;
    heard.current = fresh[fresh.length - 1].id;
    for (const n of fresh) if (Date.now() / 1000 - n.time < 3) sounds[n.dir]();
  }, [notices, sounds]);
}
