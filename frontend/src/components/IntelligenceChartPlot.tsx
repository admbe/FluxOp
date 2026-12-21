import {
  Area,
  AreaChart,
  Bar,
  BarChart,
  CartesianGrid,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";

import { useChartColors } from "../theme";
import type { IntelligenceChartBlock } from "../types";

/** The Recharts body of an Ask Flux chart block. It lives in its own module so
 *  the app shell (which always mounts the Ask Flux panel) does not pull the
 *  Recharts vendor chunk onto first paint; it loads when an answer has a chart. */
export default function IntelligenceChartPlot({ block }: { block: IntelligenceChartBlock }) {
  const chart = useChartColors();
  const colors = chart.series;
  const common = (
    <>
      <CartesianGrid stroke="rgb(var(--border))" vertical={false} />
      <XAxis dataKey={block.xKey} stroke="rgb(var(--text-muted))" tick={{ fontSize: 10 }} />
      <YAxis stroke="rgb(var(--text-muted))" tick={{ fontSize: 10 }} width={55} />
      <Tooltip
        contentStyle={{
          background: "rgb(var(--surface-raised))",
          border: "1px solid rgb(var(--border-bright))",
          borderRadius: 8,
          color: "rgb(var(--text))",
          fontSize: 11,
        }}
      />
    </>
  );
  return (
    <ResponsiveContainer width="100%" height="100%">
      {block.chartType === "line" ? (
        <LineChart data={block.data}>
          {common}
          {block.yKeys.map((key, index) => (
            <Line key={key} dataKey={key} stroke={colors[index % colors.length]} strokeWidth={2} dot={false} />
          ))}
        </LineChart>
      ) : block.chartType === "area" ? (
        <AreaChart data={block.data}>
          {common}
          {block.yKeys.map((key, index) => (
            <Area key={key} dataKey={key} stroke={colors[index % colors.length]} fill={colors[index % colors.length]} fillOpacity={0.12} />
          ))}
        </AreaChart>
      ) : (
        <BarChart data={block.data}>
          {common}
          {block.yKeys.map((key, index) => (
            <Bar key={key} dataKey={key} fill={colors[index % colors.length]} radius={[4, 4, 0, 0]} maxBarSize={24} />
          ))}
        </BarChart>
      )}
    </ResponsiveContainer>
  );
}
