"use client";

import { Background, Position, ReactFlow, type Edge, type Node } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useMemo } from "react";

type Health = { service: string; error_ratio: number | null; p95_s: number | null };

function depthMap(edges: [string, string][]) {
  const nodes = Array.from(new Set(edges.flat()));
  const depth: Record<string, number> = {};
  const callers = (n: string) => edges.filter(([, b]) => b === n).map(([a]) => a);
  const visit = (n: string, seen: Set<string>): number => {
    if (depth[n] != null) return depth[n];
    const cs = callers(n).filter((c) => !seen.has(c));
    const d = cs.length ? Math.max(...cs.map((c) => visit(c, new Set([...seen, c])) + 1)) : 0;
    depth[n] = d;
    return d;
  };
  nodes.forEach((n) => visit(n, new Set([n])));
  return depth;
}

export default function DependencyGraph({
  edges,
  health = [],
  highlight = [],
  height = 320,
}: {
  edges: [string, string][];
  health?: Health[];
  highlight?: string[];
  height?: number;
}) {
  const { nodes, flowEdges } = useMemo(() => {
    const depth = depthMap(edges);
    const byDepth: Record<number, string[]> = {};
    Object.entries(depth).forEach(([n, d]) => (byDepth[d] = [...(byDepth[d] ?? []), n].sort()));
    const nodes: Node[] = Object.entries(depth).map(([n, d]) => {
      const h = health.find((x) => x.service === n);
      const bad = (h?.error_ratio ?? 0) > 0.05 || (h?.p95_s ?? 0) > 0.75;
      const idx = byDepth[d].indexOf(n);
      return {
        id: n,
        position: { x: d * 220, y: idx * 90 + (d === 0 ? 90 : 0) },
        sourcePosition: Position.Right,
        targetPosition: Position.Left,
        data: {
          label: (
            <div>
              <b>{n}</b>
              {h && (
                <div style={{ fontSize: 10 }}>
                  {h.error_ratio != null ? `${(h.error_ratio * 100).toFixed(1)}% 5xx` : ""}{" "}
                  {h.p95_s != null ? `p95 ${Math.round(h.p95_s * 1000)}ms` : ""}
                </div>
              )}
            </div>
          ),
        },
        style: {
          background: "#1e2430",
          color: "#e6e9ef",
          border: `2px solid ${highlight.includes(n) ? "#f5b84b" : bad ? "#ff6b6b" : "#3ecf8e"}`,
          width: 150,
        },
      };
    });
    const flowEdges: Edge[] = edges.map(([a, b]) => ({ id: `${a}-${b}`, source: a, target: b, animated: true }));
    return { nodes, flowEdges };
  }, [edges, health, highlight]);

  return (
    <div style={{ height }}>
      <ReactFlow nodes={nodes} edges={flowEdges} fitView proOptions={{ hideAttribution: true }} colorMode="dark">
        <Background />
      </ReactFlow>
    </div>
  );
}
