// A daily bar chart, drawn as SVG on the server (no chart library; `recharts` could replace it
// for more polished charts). Each bar stacks its series; hovering a bar shows its values.

import { cn } from "@/lib/utils";

export type Series = { name: string; className: string }; // a Tailwind fill class
export type Bar = { label: string; values: number[] }; // one value per series

const HEIGHT = 120;
const WIDTH = 10; // per bar, of which 2 is the gap

export function BarChart({
  title,
  series,
  bars,
  format = (value) => String(value),
}: {
  title: string;
  series: Series[];
  bars: Bar[];
  format?: (value: number) => string;
}) {
  const max = Math.max(0, ...bars.map((bar) => bar.values.reduce((sum, v) => sum + v, 0)));
  const scale = max > 0 ? HEIGHT / max : 0;
  return (
    <figure className="rounded-lg border bg-white p-4" data-slot="chart">
      <figcaption className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-semibold">{title}</span>
        <span className="flex gap-3 text-xs text-muted-foreground">
          {series.length > 1 &&
            series.map((s) => (
              <span key={s.name} className="flex items-center gap-1">
                <svg width="10" height="10" aria-hidden="true">
                  <rect width="10" height="10" className={s.className} />
                </svg>
                {s.name}
              </span>
            ))}
          <span>max {format(max)}</span>
        </span>
      </figcaption>
      <svg
        viewBox={`0 0 ${bars.length * WIDTH} ${HEIGHT}`}
        preserveAspectRatio="none"
        className="h-32 w-full"
        role="img"
        aria-label={title}
      >
        {bars.map((bar, i) => {
          let top = HEIGHT;
          return (
            <g key={bar.label}>
              <title>
                {`${bar.label}: ${series.map((s, j) => `${s.name} ${format(bar.values[j])}`).join(", ")}`}
              </title>
              <rect x={i * WIDTH} y={0} width={WIDTH} height={HEIGHT} className="fill-transparent" />
              {bar.values.map((value, j) => {
                const height = value * scale;
                top -= height;
                return (
                  <rect
                    key={series[j].name}
                    x={i * WIDTH + 1}
                    y={top}
                    width={WIDTH - 2}
                    height={height}
                    className={cn(series[j].className)}
                  />
                );
              })}
            </g>
          );
        })}
      </svg>
      <div className="mt-1 flex justify-between text-xs text-muted-foreground">
        <span>{bars[0]?.label}</span>
        <span>{bars.at(-1)?.label}</span>
      </div>
    </figure>
  );
}
