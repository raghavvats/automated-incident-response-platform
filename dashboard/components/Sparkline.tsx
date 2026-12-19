"use client";

type Props = {
  points: [number, number | string][];
  width?: number;
  height?: number;
  color?: string;
  markers?: { t: number; label: string; color?: string }[];
};

export default function Sparkline({ points, width = 320, height = 60, color = "#6aa7ff", markers = [] }: Props) {
  if (!points || points.length < 2) return <div className="muted small">no data</div>;
  const xs = points.map((p) => Number(p[0]));
  const ys = points.map((p) => Number(p[1]));
  const [x0, x1] = [Math.min(...xs), Math.max(...xs)];
  const yMax = Math.max(...ys, 1e-9);
  const sx = (x: number) => ((x - x0) / (x1 - x0 || 1)) * (width - 4) + 2;
  const sy = (y: number) => height - 2 - (y / yMax) * (height - 6);
  const d = points.map((p, i) => `${i ? "L" : "M"}${sx(Number(p[0])).toFixed(1)},${sy(Number(p[1])).toFixed(1)}`).join(" ");
  return (
    <svg width={width} height={height} style={{ display: "block" }}>
      <path d={d} fill="none" stroke={color} strokeWidth={1.5} />
      {markers
        .filter((m) => m.t >= x0 && m.t <= x1)
        .map((m, i) => (
          <g key={i}>
            <line x1={sx(m.t)} x2={sx(m.t)} y1={0} y2={height} stroke={m.color ?? "#f5b84b"} strokeDasharray="3 3" />
            <title>{m.label}</title>
          </g>
        ))}
      <text x={width - 2} y={10} textAnchor="end" fontSize={10} fill="#8b93a7">
        max {yMax.toPrecision(3)}
      </text>
    </svg>
  );
}
