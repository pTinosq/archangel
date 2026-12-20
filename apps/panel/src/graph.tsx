import {
  Background,
  type Node,
  type OnNodesChange,
  ReactFlow,
  type ReactFlowProps,
  type Rect,
  useNodesState,
  useReactFlow,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { Component, Fragment, type ReactNode, useEffect, useRef } from "react";

/** The panel's graphs (Cockpit, Context twin, Evals, Architecture): React Flow, laid out by the page. */

export type Point = { x: number; y: number };
export type Box = { width: number; height: number };

/** A graph the panel's way: dark, on a dot grid, positions as node centres, nothing dragged, joined, selected or
 * deleted unless a page says so (deleting is a page's own button, never a stray key). `fit`: the box to fit the view
 * to whenever it changes. If drawing fails, it says why and offers to try again, instead of silently vanishing. */
export function Canvas({ fit, padding = 0.1, children, ...props }: ReactFlowProps<any, any> & { fit?: Rect; padding?: number }) {
  return (
    <Redrawn>
      <ReactFlow
        colorMode="dark"
        nodeOrigin={[0.5, 0.5]}
        nodesDraggable={false}
        nodesConnectable={false}
        elementsSelectable={false}
        deleteKeyCode={null}
        minZoom={0.15}
        {...props}
      >
        <Background gap={28} size={1} />
        {fit && <Fit box={fit} padding={padding} />}
        {children}
      </ReactFlow>
    </Redrawn>
  );
}

class Redrawn extends Component<{ children: ReactNode }, { error: Error | null; tries: number }> {
  state = { error: null as Error | null, tries: 0 };
  static getDerivedStateFromError(error: Error) {
    return { error };
  }
  componentDidCatch(error: Error) {
    console.error("Graph failed", error);
  }
  render() {
    const { error, tries } = this.state;
    if (!error) return <Fragment key={tries}>{this.props.children}</Fragment>;
    return (
      <p className="quiet">
        The graph hit a problem: {error.message}{" "}
        <button onClick={() => this.setState({ error: null, tries: tries + 1 })}>Redraw</button>
      </p>
    );
  }
}

/** Fits the view to the layout's own box, not React Flow's measurements: nodes that have just appeared aren't measured
 * yet, and fitting without them zoomed in on the old ones, leaving the rest off-screen. At once when opened, smoothly
 * after. */
function Fit({ box, padding }: { box: Rect; padding: number }) {
  const flow = useReactFlow();
  const fitted = useRef(false);
  const changed = JSON.stringify(box);
  useEffect(() => {
    if (!flow.viewportInitialized) return; // before then, React Flow can't move the view
    flow.fitBounds(box, { padding, duration: fitted.current ? 400 : 0 });
    fitted.current = true;
  }, [flow.viewportInitialized, changed]);
  return null;
}

/** Nodes kept in React Flow's own state, so each keeps what it measured: a fresh node object loses its size, and one
 * React Flow hasn't measured is hidden, its links dropped (rebuilt every tick, the cockpit vanished under steady
 * traffic). `wanted`: the nodes as they should be now. Spread the result into a Canvas. */
export function useKeptNodes<N extends Node>(wanted: N[]): { nodes: N[]; onNodesChange: OnNodesChange<N> } {
  const [nodes, setNodes, onNodesChange] = useNodesState<N>([]);
  const drawn = JSON.stringify(wanted);
  useEffect(() => {
    setNodes((old) => {
      const kept = new Map(old.map((n) => [n.id, n]));
      return wanted.map((n) => ({ ...kept.get(n.id), ...n }));
    });
  }, [drawn]);
  return { nodes, onNodesChange };
}

/** The box around every node as laid out, all `size` (positions are centres); none without nodes. */
export function bounds(spots: Map<string, Point>, size: Box): Rect | undefined {
  if (!spots.size) return undefined;
  const xs = [...spots.values()].map((p) => p.x);
  const ys = [...spots.values()].map((p) => p.y);
  const [left, top] = [Math.min(...xs) - size.width / 2, Math.min(...ys) - size.height / 2];
  return { x: left, y: top, width: Math.max(...xs) + size.width / 2 - left, height: Math.max(...ys) + size.height / 2 - top };
}
