import { useRef, useState, type ChangeEvent, type FormEvent, type ReactNode } from 'react';
import { Float64, float64 } from '../../../../contracts/generated/typescript/index.ts';
import type { Api } from '../api';
import { hz, utc } from '../components';
import { localNumber, t } from '../i18n';
import type { Sweep } from '../types';
import { encodePathSegment, stringifyJSON } from '../wire';
import {
  analysisPath,
  Metric,
  translator,
  useAnalysis,
  type AnalysisProps,
  type AnalysisTab,
} from './shared';
import './thresholds.css';

const tr = translator({
  'Adaptive threshold': 'Адаптивный порог',
  'Three thresholds': 'Три порога',
  'Sweep mask': 'Маска свипа',
  'Sweep ID': 'Идентификатор свипа',
  'Window (bins, odd 3–101)': 'Окно (отсчёты, нечётное 3–101)',
  'Margin (dB, 0–120)': 'Запас (dB, 0–120)',
  'Line {n} (dBm)': 'Линия {n} (dBm)',
  'Line {n}': 'Линия {n}',
  'Enter the sweep ID.': 'Укажите идентификатор свипа.',
  'The window must be an odd integer from 3 to 101.': 'Окно — нечётное целое число от 3 до 101.',
  'The margin must be a number from 0 to 120 dB.': 'Запас — число от 0 до 120 dB.',
  'Each line must be a number in dBm.': 'Уровень каждой линии должен быть числом в dBm.',
  'Enter the mask JSON, open a file or create an example.':
    'Введите JSON маски, откройте файл или создайте пример.',
  'The mask must not exceed 65536 bytes.': 'Маска должна занимать не более 65536 байт.',
  'The mask file must be UTF-8 text.': 'Файл маски должен быть текстом в UTF-8.',
  'An example needs two distinct frequencies in the safe integer range.':
    'Для примера нужны две различные частоты в диапазоне безопасных целых чисел.',
  'Compute threshold': 'Рассчитать порог',
  'Apply thresholds': 'Применить пороги',
  'Check against mask': 'Проверить по маске',
  'Computing…': 'Расчёт…',
  'Open mask file': 'Открыть файл маски',
  'Example for this sweep': 'Пример для этого свипа',
  'Non-normative example −80 dBm': 'Ненормативный пример −80 dBm',
  'Save mask': 'Сохранить маску',
  'Sweep {id}': 'Свип {id}',
  'Bin {n} of {total}': 'Отсчёт {n} из {total}',
  'All bins share one frequency, so the plot shows them in recorded order.':
    'У всех отсчётов одна частота, поэтому график показывает их в порядке записи.',
  'Sweep and thresholds': 'Свип и пороги',
  'Measured level': 'Измеренный уровень',
  'Local median': 'Локальная медиана',
  Threshold: 'Порог',
  'Mask limit': 'Предел маски',
  'Bins above threshold': 'Отсчёты выше порога',
  Regions: 'Области',
  'Largest excess': 'Наибольшее превышение',
  'Region, MHz': 'Область, МГц',
  Bins: 'Отсчёты',
  'Peak, MHz': 'Максимум, МГц',
  'No bin is above the threshold in this sweep.': 'В этом свипе нет отсчётов выше порога.',
  'Showing the first {shown} of {total} regions. The full list is in the exported JSON.':
    'Показаны первые {shown} из {total} областей. Полный список — в выгруженном JSON.',
  'The threshold is the local median plus the margin. A signal as wide as the window raises the median and may stay below the threshold.':
    'Порог равен локальной медиане плюс запас. Сигнал шириной с окно поднимает медиану и может остаться ниже порога.',
  'Lines are independent, so their counts overlap.':
    'Линии независимы, поэтому их отсчёты пересекаются.',
  'The mask is set by the operator and is not a regulatory limit.':
    'Маску задаёт оператор, она не является нормативом.',
  'A bin counts only when strictly above the line. Region edges are recorded bin frequencies, and an exceedance does not identify a source.':
    'Учитываются только отсчёты строго выше линии. Границы области — частоты записанных отсчётов; превышение не определяет источник.',
});

type Hz = number | bigint;
type Level = number | Float64;
interface Region {
  start_index: number;
  end_index: number;
  start_frequency_hz: Hz;
  end_frequency_hz: Hz;
  peak_frequency_hz: Hz;
  peak_excess_db: Level;
  points: number;
}
interface Exceedance {
  regions: Region[];
  exceedance_points: number;
  region_count: number;
}
interface Source {
  session_id: string;
  sweep: { id: string; interval: { started_at: string; ended_at: string }; levels: Level[] };
  frequencies_hz: Hz[];
  points: number;
}
interface Adaptive extends Source, Exceedance {
  baseline_levels: Level[];
  threshold_levels: Level[];
}
interface Three extends Source {
  lines: (Exceedance & { id: string; level_dbm: Level })[];
}
interface Masked extends Source, Exceedance {
  mask: { name: string };
  threshold_levels: Level[];
}
interface Trace {
  label: string;
  levels: number[];
  color: string;
  dash?: string;
}

const MAX_MASK_BYTES = 65536;
const MAX_ROWS = 100;
const W = 800;
const H = 220;
const LINE_STYLES = [
  { color: 'var(--warn)', dash: '10 5' },
  { color: 'var(--danger)', dash: '4 4' },
  { color: '#c58af9', dash: '10 4 2 4' },
];

const num = (value: Level) => (value instanceof Float64 ? value.value : value);
const nums = (values: Level[]) => values.map(num);
const show = (value: Level) => {
  const n = num(value);
  return Math.abs(n) >= 1e9 || (n !== 0 && Math.abs(n) < 0.01)
    ? n.toExponential(2)
    : localNumber(n, 2);
};
const mhz = (value: Hz) => (typeof value === 'bigint' ? hz(value) : localNumber(value / 1e6, 6));

const wireLevel = (value: number) =>
  Number.isInteger(value) && !Number.isSafeInteger(value) ? float64(value) : value;

function parseNumber(text: string): number {
  const clean = text.trim().replace(',', '.').replace('−', '-');
  return /^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i.test(clean) ? Number(clean) : NaN;
}

function download(filename: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'application/json;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function Plot({ source, traces }: { source: Source; traces: Trace[] }) {
  const grid = source.frequencies_hz.map(Number);
  const all: Trace[] = [
    { label: tr('Measured level'), levels: nums(source.sweep.levels), color: 'var(--signal)' },
    ...traces,
  ];
  let low = Infinity;
  let high = -Infinity;
  for (const trace of all)
    for (const level of trace.levels) {
      low = Math.min(low, level);
      high = Math.max(high, level);
    }
  if (low === high) {
    low -= 1;
    high += 1;
  }
  const span = grid[grid.length - 1] - grid[0];
  const byIndex = span <= 0 && grid.length > 1;
  const x = (i: number) => (span > 0 ? (grid[i] - grid[0]) / span : i / (grid.length - 1)) * W;
  const points = (levels: number[]) =>
    levels.length === 1
      ? `0,${y(levels[0])} ${W},${y(levels[0])}`
      : levels.map((level, i) => `${x(i).toFixed(1)},${y(level).toFixed(1)}`).join(' ');
  const y = (level: number) => H - 4 - ((level / 2 - low / 2) / (high / 2 - low / 2)) * (H - 8);
  return (
    <figure className="threshold-plot">
      <div className="threshold-axis muted mono" aria-hidden="true">
        <span>{show(high)}</span>
        <span>dBm</span>
        <span>{show(low)}</span>
      </div>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        role="img"
        aria-label={tr('Sweep and thresholds')}
      >
        {all.map((trace) => (
          <polyline
            key={trace.label}
            points={points(trace.levels)}
            style={{ stroke: trace.color, strokeDasharray: trace.dash }}
          />
        ))}
      </svg>
      <div className="threshold-range muted mono">
        {byIndex ? (
          <>
            <span>{tr('Bin {n} of {total}', { n: 1, total: grid.length })}</span>
            <span>{hz(source.frequencies_hz[0])}</span>
            <span>{tr('Bin {n} of {total}', { n: grid.length, total: grid.length })}</span>
          </>
        ) : (
          <>
            <span>{hz(source.frequencies_hz[0])}</span>
            <span>{hz(source.frequencies_hz[grid.length - 1])}</span>
          </>
        )}
      </div>
      {byIndex && (
        <p className="threshold-range muted">
          {tr('All bins share one frequency, so the plot shows them in recorded order.')}
        </p>
      )}
      <figcaption>
        {all.map((trace) => (
          <span key={trace.label}>
            <svg width="28" height="8" aria-hidden="true">
              <line
                x1="0"
                x2="28"
                y1="4"
                y2="4"
                style={{ stroke: trace.color, strokeDasharray: trace.dash }}
              />
            </svg>
            {trace.label}
          </span>
        ))}
      </figcaption>
    </figure>
  );
}

function Regions({ data, points }: { data: Exceedance; points: number }) {
  const top = data.regions.reduce<Region | null>(
    (best, region) =>
      !best || num(region.peak_excess_db) > num(best.peak_excess_db) ? region : best,
    null,
  );
  return (
    <>
      <div className="analytics-summary-grid">
        <Metric
          label={tr('Bins above threshold')}
          value={`${data.exceedance_points} / ${points}`}
        />
        <Metric label={tr('Regions')} value={data.region_count} />
        {top && (
          <Metric
            label={tr('Largest excess')}
            value={`+${show(top.peak_excess_db)} dB · ${hz(top.peak_frequency_hz)}`}
          />
        )}
      </div>
      {!top ? (
        <p>{tr('No bin is above the threshold in this sweep.')}</p>
      ) : (
        <div className="original-table threshold-regions">
          <table>
            <thead>
              <tr>
                <th>{tr('Region, MHz')}</th>
                <th>{tr('Bins')}</th>
                <th>{tr('Peak, MHz')}</th>
              </tr>
            </thead>
            <tbody>
              {data.regions.slice(0, MAX_ROWS).map((region) => (
                <tr key={region.start_index} className="mono">
                  <td>
                    {region.start_frequency_hz === region.end_frequency_hz
                      ? mhz(region.start_frequency_hz)
                      : `${mhz(region.start_frequency_hz)} – ${mhz(region.end_frequency_hz)}`}
                  </td>
                  <td>{region.points}</td>
                  <td>
                    {mhz(region.peak_frequency_hz)}
                    <br />+{show(region.peak_excess_db)} dB
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {data.regions.length > MAX_ROWS && (
        <p className="muted">
          {tr(
            'Showing the first {shown} of {total} regions. The full list is in the exported JSON.',
            {
              shown: MAX_ROWS,
              total: data.regions.length,
            },
          )}
        </p>
      )}
    </>
  );
}

type Fields = Record<string, string>;
type Load<T> = (api: Api, path: string, signal: AbortSignal) => Promise<T>;
interface FormContext {
  fields: Fields;
  set: (name: string, value: string) => void;
  field: (name: string, label: string) => ReactNode;
  fail: (message: string) => void;
}

function ThresholdForm<T extends Source>({
  api,
  sessionId,
  sweepId,
  route,
  action,
  initial,
  note,
  prepare,
  controls,
  extra,
  render,
}: AnalysisProps & {
  route: string;
  action: string;
  initial: Fields;
  note: string;
  prepare: (sweep: string, fields: Fields) => Load<T>;
  controls: (context: FormContext) => ReactNode;
  extra?: (result: T) => ReactNode;
  render: (result: T) => ReactNode;
}) {
  const [fields, setFields] = useState<Fields>({ ...initial, sweep: sweepId ?? '' });
  const { result, busy, error, run, reset } = useAnalysis<T>();
  const set = (name: string, value: string) => {
    setFields((current) => ({ ...current, [name]: value }));
    reset();
  };
  const field = (name: string, label: string) => (
    <label key={name}>
      {label}
      <input
        name={name}
        inputMode={name === 'sweep' ? undefined : 'decimal'}
        value={fields[name]}
        onChange={(event) => set(name, event.target.value)}
      />
    </label>
  );
  const submit = (event: FormEvent) => {
    event.preventDefault();
    let load: Load<T>;
    try {
      if (!fields.sweep.trim()) throw Error(tr('Enter the sweep ID.'));
      load = prepare(fields.sweep, fields);
    } catch (cause) {
      reset((cause as Error).message);
      return;
    }
    void run((signal) => load(api, analysisPath(sessionId, route), signal));
  };
  return (
    <div data-testid={`${route}-tab`}>
      <form className="analytics-inline-form" noValidate onSubmit={submit}>
        {field('sweep', tr('Sweep ID'))}
        {controls({ fields, set, field, fail: reset })}
        <button type="submit" className="primary" disabled={busy}>
          {busy ? tr('Computing…') : action}
        </button>
        {result && (
          <button
            type="button"
            onClick={() =>
              download(
                `${route}.json`,
                stringifyJSON({
                  format: `openradioinspector-${route}`,
                  format_version: 1,
                  data: result,
                }),
              )
            }
          >
            {t('Export JSON')}
          </button>
        )}
        {result && extra?.(result)}
      </form>
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
      {result && (
        <div data-testid={`${route}-results`}>
          <p className="muted mono">
            {tr('Sweep {id}', { id: result.sweep.id })} · {utc(result.sweep.interval.started_at)} –{' '}
            {utc(result.sweep.interval.ended_at)}
          </p>
          {render(result)}
          <p className="muted">
            {note}{' '}
            {tr(
              'A bin counts only when strictly above the line. Region edges are recorded bin frequencies, and an exceedance does not identify a source.',
            )}
          </p>
        </div>
      )}
    </div>
  );
}

function AdaptiveTab(props: AnalysisProps) {
  return (
    <ThresholdForm<Adaptive>
      {...props}
      route="sweep-threshold"
      action={tr('Compute threshold')}
      initial={{ window: '21', margin: '6' }}
      note={tr(
        'The threshold is the local median plus the margin. A signal as wide as the window raises the median and may stay below the threshold.',
      )}
      controls={({ field }) => (
        <>
          {field('window', tr('Window (bins, odd 3–101)'))}
          {field('margin', tr('Margin (dB, 0–120)'))}
        </>
      )}
      prepare={(sweep, fields) => {
        const bins = parseNumber(fields.window);
        const margin = parseNumber(fields.margin);
        if (!Number.isInteger(bins) || bins < 3 || bins > 101 || bins % 2 !== 1)
          throw Error(tr('The window must be an odd integer from 3 to 101.'));
        if (!(margin >= 0 && margin <= 120))
          throw Error(tr('The margin must be a number from 0 to 120 dB.'));
        const query = new URLSearchParams({
          sweep_id: sweep,
          window_points: String(bins),
          margin_db: String(margin),
        });
        return (api, path, signal) => api.get<Adaptive>(`${path}?${query}`, signal);
      }}
      render={(result) => (
        <>
          <Plot
            source={result}
            traces={[
              {
                label: tr('Local median'),
                levels: nums(result.baseline_levels),
                color: 'var(--muted)',
                dash: '2 3',
              },
              { label: tr('Threshold'), levels: nums(result.threshold_levels), ...LINE_STYLES[0] },
            ]}
          />
          <Regions data={result} points={result.points} />
        </>
      )}
    />
  );
}

const LINES = ['line1', 'line2', 'line3'];

function ThreeTab(props: AnalysisProps) {
  return (
    <ThresholdForm<Three>
      {...props}
      route="sweep-three-thresholds"
      action={tr('Apply thresholds')}
      initial={{ line1: '-90', line2: '-80', line3: '-70' }}
      note={tr('Lines are independent, so their counts overlap.')}
      controls={({ field }) =>
        LINES.map((name, i) => field(name, tr('Line {n} (dBm)', { n: i + 1 })))
      }
      prepare={(sweep, fields) => {
        const levels = LINES.map((name) => parseNumber(fields[name]));
        if (!levels.every(Number.isFinite)) throw Error(tr('Each line must be a number in dBm.'));
        const body = { sweep_id: sweep, levels_dbm: levels.map(wireLevel) };
        return (api, path, signal) => api.post<Three>(path, body, signal);
      }}
      render={(result) => (
        <>
          <Plot
            source={result}
            traces={result.lines.map((line, i) => ({
              label: `${tr('Line {n}', { n: i + 1 })} · ${show(line.level_dbm)} dBm`,
              levels: result.frequencies_hz.map(() => num(line.level_dbm)),
              ...LINE_STYLES[i],
            }))}
          />
          {result.lines.map((line, i) => (
            <section key={line.id}>
              <h4>
                {tr('Line {n}', { n: i + 1 })} · {show(line.level_dbm)} dBm
              </h4>
              <Regions data={line} points={result.points} />
            </section>
          ))}
        </>
      )}
    />
  );
}

function MaskControls({ api, sessionId, fields, set, fail }: AnalysisProps & FormContext) {
  const latest = useRef(0);
  const [loading, setLoading] = useState(false);
  const attempt = async (read: () => Promise<string>) => {
    const ticket = ++latest.current;
    setLoading(true);
    try {
      const text = await read();
      if (ticket === latest.current) set('mask', text);
    } catch (cause) {
      if (ticket === latest.current) fail(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (ticket === latest.current) setLoading(false);
    }
  };
  const open = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = '';
    if (!file) return;
    void attempt(async () => {
      if (file.size > MAX_MASK_BYTES) throw Error(tr('The mask must not exceed 65536 bytes.'));
      const bytes = await file.arrayBuffer();
      try {
        return new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
      } catch {
        throw Error(tr('The mask file must be UTF-8 text.'));
      }
    });
  };
  const example = () =>
    attempt(async () => {
      if (!fields.sweep.trim()) throw Error(tr('Enter the sweep ID.'));
      const source = await api.get<Sweep>(
        analysisPath(sessionId, `sweeps/${encodePathSegment(fields.sweep)}`),
      );
      const first = source.frequencies_hz[0];
      const last = source.frequencies_hz[source.frequencies_hz.length - 1];
      if (typeof first !== 'number' || typeof last !== 'number' || first >= last)
        throw Error(tr('An example needs two distinct frequencies in the safe integer range.'));
      return JSON.stringify(
        {
          format: 'openradioinspector-spectral-mask',
          format_version: 1,
          name: tr('Non-normative example −80 dBm'),
          frequency_unit: 'Hz',
          level_unit: 'dBm',
          interpolation: 'linear_dbm',
          vertices: [
            { frequency_hz: first, limit_dbm: -80 },
            { frequency_hz: last, limit_dbm: -80 },
          ],
        },
        null,
        2,
      );
    });
  return (
    <>
      <label>
        {tr('Open mask file')}
        <input name="maskFile" type="file" accept=".json,application/json" onChange={open} />
      </label>
      <button type="button" disabled={loading} onClick={() => void example()}>
        {tr('Example for this sweep')}
      </button>
      <label className="threshold-mask">
        {t('Mask JSON')}
        <textarea
          name="mask"
          rows={10}
          spellCheck={false}
          className="mono"
          value={fields.mask}
          onChange={(event) => {
            latest.current++;
            setLoading(false);
            set('mask', event.target.value);
          }}
        />
      </label>
    </>
  );
}

function MaskTab(props: AnalysisProps) {
  return (
    <ThresholdForm<Masked>
      {...props}
      route="sweep-mask-analysis"
      action={tr('Check against mask')}
      initial={{ mask: '' }}
      note={tr('The mask is set by the operator and is not a regulatory limit.')}
      controls={(context) => <MaskControls {...props} {...context} />}
      prepare={(sweep, fields) => {
        if (!fields.mask.trim())
          throw Error(tr('Enter the mask JSON, open a file or create an example.'));
        if (new TextEncoder().encode(fields.mask).length > MAX_MASK_BYTES)
          throw Error(tr('The mask must not exceed 65536 bytes.'));
        // The raw text goes to the core, which rejects duplicate keys.
        const body = { sweep_id: sweep, mask_json: fields.mask };
        return (api, path, signal) => api.post<Masked>(path, body, signal);
      }}
      extra={(result) => (
        <button
          type="button"
          onClick={() => download('spectral-mask.json', stringifyJSON(result.mask) + '\n')}
        >
          {tr('Save mask')}
        </button>
      )}
      render={(result) => (
        <>
          <h4>{result.mask.name}</h4>
          <Plot
            source={result}
            traces={[
              { label: tr('Mask limit'), levels: nums(result.threshold_levels), ...LINE_STYLES[1] },
            ]}
          />
          <Regions data={result} points={result.points} />
        </>
      )}
    />
  );
}

export const tabs: readonly AnalysisTab[] = [
  {
    id: 'sweep-threshold',
    feature: 'adaptive_sweep_threshold',
    title: () => tr('Adaptive threshold'),
    Component: AdaptiveTab,
  },
  {
    id: 'sweep-three-thresholds',
    feature: 'three_sweep_thresholds',
    title: () => tr('Three thresholds'),
    Component: ThreeTab,
  },
  {
    id: 'sweep-mask-analysis',
    feature: 'spectral_mask_analysis',
    title: () => tr('Sweep mask'),
    Component: MaskTab,
  },
];
