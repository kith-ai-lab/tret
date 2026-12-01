import { type DayBar, shortModel } from './aggregate'

export const SERIES_COLORS = [
  'var(--chart-1)',
  'var(--chart-2)',
  'var(--chart-3)',
  'var(--chart-4)',
  'var(--chart-5)',
  'var(--chart-6)',
]

/** Horizontal bars: label, bar scaled to the largest value, value text. */
export function HBars({
  rows,
  label,
}: {
  rows: Array<{ key: string; label: string; value: number; text: string }>
  label: string
}) {
  const max = Math.max(0, ...rows.map((r) => r.value))
  return (
    <div className="fp-bars" role="img" aria-label={label}>
      {rows.map((r) => (
        <div className="fp-bar-row" key={r.key}>
          <span className="fp-bar-label" title={r.label}>
            {r.label}
          </span>
          <span className="fp-bar-track">
            <span className="fp-bar-fill" style={{ display: 'block', width: `${max > 0 ? (r.value / max) * 100 : 0}%` }} />
          </span>
          <span className="fp-bar-value">{r.text}</span>
        </div>
      ))}
    </div>
  )
}

const W = 640
const H = 180
const PAD = { l: 8, r: 8, t: 8, b: 22 }

/** Carbon per day as inline SVG. `stacked` splits each day by model (the five
 *  biggest, the rest as "Other"). */
export function DayChart({
  bars,
  stacked,
  models,
  format,
}: {
  bars: DayBar[]
  stacked: boolean
  /** Model ids in colour order; anything not listed is drawn as "Other". */
  models: string[]
  format: (grams: number) => string
}) {
  const max = Math.max(0, ...bars.map((b) => b.total))
  const plotW = W - PAD.l - PAD.r
  const plotH = H - PAD.t - PAD.b
  const slot = bars.length > 0 ? plotW / bars.length : plotW
  const barW = Math.max(2, Math.min(28, slot * 0.7))
  const colorOf = (m: string) => {
    const i = models.indexOf(m)
    return i >= 0 ? SERIES_COLORS[i % SERIES_COLORS.length] : SERIES_COLORS[5]
  }
  const first = bars[0]?.date
  const last = bars[bars.length - 1]?.date
  const summary = `Carbon per day${stacked ? ' by model' : ''}: ${bars.length} days with estimates, busiest day ${format(max)}.`
  return (
    <div>
      <svg className="fp-chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label={summary}>
        <line x1={PAD.l} x2={W - PAD.r} y1={H - PAD.b} y2={H - PAD.b} stroke="var(--border)" />
        {bars.map((b, i) => {
          const x = PAD.l + i * slot + (slot - barW) / 2
          const title = `${b.date}: ${format(b.total)}`
          if (!stacked) {
            const h = max > 0 ? (b.total / max) * plotH : 0
            return (
              <rect key={b.date} x={x} y={H - PAD.b - h} width={barW} height={h} rx={2} fill="var(--chart-1)">
                <title>{title}</title>
              </rect>
            )
          }
          let y = H - PAD.b
          const parts = Object.entries(b.parts).sort((a, c) => c[1] - a[1])
          return (
            <g key={b.date}>
              <title>{title}</title>
              {parts.map(([m, g]) => {
                const h = max > 0 ? (g / max) * plotH : 0
                y -= h
                return <rect key={m} x={x} y={y} width={barW} height={h} fill={colorOf(m)} />
              })}
            </g>
          )
        })}
        {first && (
          <text x={PAD.l} y={H - 6}>
            {first}
          </text>
        )}
        {last && last !== first && (
          <text x={W - PAD.r} y={H - 6} textAnchor="end">
            {last}
          </text>
        )}
      </svg>
      {stacked && (
        <div className="fp-legend">
          {models.map((m) => (
            <span key={m}>
              <span className="fp-swatch" style={{ background: colorOf(m) }} />
              {shortModel(m)}
            </span>
          ))}
          <span>
            <span className="fp-swatch" style={{ background: SERIES_COLORS[5] }} />
            Other
          </span>
        </div>
      )}
    </div>
  )
}
