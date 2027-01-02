import { useEffect, useMemo, useState, type FormEvent } from 'react';
import { Float64 } from '../../../../contracts/generated/typescript/codec';
import type { Api } from '../api';
import { utc } from '../components';
import { localNumber, t } from '../i18n';
import { encodePathSegment, stringifyJSON } from '../wire';
import './compare.css';
import {
  analysisPath,
  Metric,
  translator,
  useAnalysis,
  type AnalysisProps,
  type AnalysisTab,
} from './shared';

const tr = translator({
  'Sweep comparison': 'Сравнение свипов',
  'Averaged reference': 'Усреднённый эталон',
  'Change detection': 'Поиск изменений',
  'Reference sweep': 'Эталонный свип',
  'Compared sweep': 'Сравниваемый свип',
  'Choose a sweep': 'Выберите свип',
  'Saved references': 'Сохранённые эталоны',
  'Archived sweeps': 'Свипы архива',
  Compare: 'Сравнить',
  'Find changes': 'Найти изменения',
  'Computing…': 'Расчёт…',
  'Loading sweeps…': 'Загрузка свипов…',
  'Load older sweeps': 'Показать более ранние свипы',
  'This session has no archived sweeps.': 'В этом сеансе нет архивных свипов.',
  'Choose a reference and a compared sweep.': 'Выберите эталонный и сравниваемый свипы.',
  'Reference name': 'Имя эталона',
  'Save reference': 'Сохранить эталон',
  'Enter a reference name of 1–80 characters.': 'Укажите имя эталона длиной от 1 до 80 символов.',
  'Reference “{name}” is saved.': 'Эталон «{name}» сохранён.',
  'Saved references are unavailable: {reason}': 'Сохранённые эталоны недоступны: {reason}',
  'Reference sweeps ({count} of 2–16)': 'Эталонные свипы (выбрано {count}, нужно 2–16)',
  'Select up to 8 preceding sweeps': 'Выбрать до 8 предыдущих свипов',
  'Clear selection': 'Снять выбор',
  'No other sweeps with the same range are loaded.':
    'Среди загруженных нет других свипов с тем же диапазоном.',
  'Select 2–16 reference sweeps.': 'Выберите от 2 до 16 эталонных свипов.',
  'Minimum increase (dB)': 'Минимальный прирост (dB)',
  'Minimum bins': 'Минимум отсчётов',
  'The increase must be from 0 to 120 dB and the bin count an integer from 1 to 16384.':
    'Прирост должен быть от 0 до 120 dB, число отсчётов — целым от 1 до 16384.',
  'The core returned a result for other sweeps.': 'Ядро вернуло результат для других свипов.',
  'Largest change': 'Наибольшее изменение',
  'Smallest change': 'Наименьшее изменение',
  Bins: 'Отсчёты',
  Reference: 'Эталон',
  'Mean power of {count} sweeps': 'Средняя мощность {count} свипов',
  Compared: 'Сравниваемый',
  'Levels (dBm)': 'Уровни (dBm)',
  'Difference: compared − reference (dB)': 'Разность: сравниваемый − эталон (dB)',
  'Threshold {value}': 'Порог {value}',
  Regions: 'Области',
  Range: 'Диапазон',
  Peak: 'Пик',
  Increase: 'Прирост',
  'No regions reach this threshold.': 'Нет областей, достигающих этого порога.',
  'The first {count} regions are shown. The full list is in the exported JSON.':
    'Показаны первые {count} областей. Полный список — в выгруженном JSON.',
  Sources: 'Источники',
  'Only recorded settings are checked for compatibility. A difference is not a calibration and does not identify a source.':
    'Совместимость проверяется только по записанным настройкам. Разность не является калибровкой и не определяет источник.',
});

const PAGE = 100;
const MAX_SOURCES = 16;
const SHOWN_REGIONS = 200;

interface Interval {
  started_at: string;
  ended_at: string;
}
interface Summary {
  id: string;
  stream_id: string;
  interval: Interval;
  level_unit: string;
  point_count: number;
  min_frequency_hz: number;
  max_frequency_hz: number;
}
interface SummaryPage {
  items: Summary[];
  next_cursor: string | null;
}
interface Saved {
  id: string;
  sweep_id: string;
  name: string;
  interval: Interval;
}
interface Extreme {
  frequency_hz: number;
  delta_db: number;
}
interface Comparison {
  session_id: string;
  frequencies_hz: number[];
  reference: {
    id?: string;
    count?: number;
    source_ids?: string[];
    sources?: { id: string; interval: Interval }[];
    interval: Interval;
    levels: number[];
  };
  target: { id: string; interval: Interval; levels: number[] };
  delta_levels: number[];
  max_increase: Extreme;
  min_change: Extreme;
  points: number;
}
interface Detection {
  minimum_increase_db: number;
  minimum_bins: number;
  count: number;
  regions: {
    start_index: number;
    end_index: number;
    start_frequency_hz: number;
    end_frequency_hz: number;
    peak_frequency_hz: number;
    peak_increase_db: number;
    bin_count: number;
  }[];
}
interface Outcome {
  route: string;
  raw: unknown;
  comparison: Comparison;
  detection?: Detection;
}

const message = (cause: unknown) => (cause instanceof Error ? cause.message : String(cause));
const db = (value: number) => `${value > 0 ? '+' : ''}${localNumber(value, 2)} dB`;
const mhz = (value: number) => localNumber(value / 1e6, 6);
const short = (stamp: string) => utc(stamp).replace(/(\.\d{3})\d* UTC$/, '$1 UTC');
const label = (item: { id: string; interval: Interval }) =>
  `${short(item.interval.started_at)} · ${item.id.length > 12 ? `${item.id.slice(0, 8)}…` : item.id}`;

/** Plain numbers for display; the raw value is kept for export. */
function plain(value: unknown): unknown {
  if (typeof value === 'bigint') return Number(value);
  if (value instanceof Float64) return value.value;
  if (Array.isArray(value)) return value.map(plain);
  if (value && typeof value === 'object')
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, key === 'settings' ? item : plain(item)]),
    );
  return value;
}

function download({ route, raw }: Outcome) {
  const text = stringifyJSON({
    format: `openradioinspector-${route}`,
    format_version: 1,
    data: raw,
  });
  const url = URL.createObjectURL(new Blob([text], { type: 'application/json;charset=utf-8' }));
  const link = document.createElement('a');
  link.href = url;
  link.download = `${route}.json`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function checked(
  route: string,
  raw: unknown,
  sessionId: string,
  target: string,
  references: string[],
): Outcome {
  const value = plain(raw) as Comparison & { comparison?: Comparison; detection?: Detection };
  const comparison = value?.comparison ?? value;
  const found = comparison?.reference?.source_ids ?? [comparison?.reference?.id];
  if (
    comparison?.session_id !== sessionId ||
    comparison.target?.id !== target ||
    found.length !== references.length ||
    found.some((id, i) => id !== references[i])
  )
    throw Error(tr('The core returned a result for other sweeps.'));
  return { route, raw, comparison, detection: value.detection };
}

function summaryPath(sessionId: string, streamId?: string, after?: string) {
  const query = new URLSearchParams({ limit: String(PAGE) });
  if (streamId) query.set('stream_id', streamId);
  if (after) query.set('after', after);
  return analysisPath(sessionId, `sweep-summaries?${query}`);
}

function savedPath(sessionId: string, streamId?: string) {
  const query = streamId ? `?${new URLSearchParams({ stream_id: streamId })}` : '';
  return analysisPath(sessionId, `sweep-references${query}`);
}

async function loadSaved(
  api: Api,
  sessionId: string,
  streamId: string | undefined,
  signal: AbortSignal,
) {
  try {
    const page = await api.get<{ items: Saved[] }>(savedPath(sessionId, streamId), signal);
    return { saved: page.items, savedError: '' };
  } catch (cause) {
    if (signal.aborted) throw cause;
    return { saved: [] as Saved[], savedError: message(cause) };
  }
}

function useSources({ api, sessionId, streamId, sweepId }: AnalysisProps, withSaved: boolean) {
  const [state, setState] = useState<{
    items: Summary[];
    cursor: string | null;
    saved: Saved[];
    savedError: string;
    error: string;
    loading: boolean;
  }>({ items: [], cursor: null, saved: [], savedError: '', error: '', loading: true });
  const more = useAnalysis<SummaryPage>();

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    void (async () => {
      try {
        const [page, catalog] = await Promise.all([
          api.get<SummaryPage>(summaryPath(sessionId, streamId), signal),
          withSaved ? loadSaved(api, sessionId, streamId, signal) : { saved: [], savedError: '' },
        ]);
        let items = plain(page.items) as Summary[];
        if (sweepId && !items.some((item) => item.id === sweepId)) {
          const sweep = await api.get<Summary & { frequencies_hz: (number | bigint)[] }>(
            analysisPath(sessionId, `sweeps/${encodePathSegment(sweepId)}`),
            signal,
          );
          items = [
            ...items,
            {
              id: sweep.id,
              stream_id: sweep.stream_id,
              interval: sweep.interval,
              level_unit: sweep.level_unit,
              point_count: sweep.frequencies_hz.length,
              min_frequency_hz: Number(sweep.frequencies_hz[0]),
              max_frequency_hz: Number(sweep.frequencies_hz.at(-1)),
            },
          ];
        }
        if (!signal.aborted)
          setState({ items, cursor: page.next_cursor, ...catalog, error: '', loading: false });
      } catch (cause) {
        if (!signal.aborted) setState((s) => ({ ...s, error: message(cause), loading: false }));
      }
    })();
    return () => controller.abort();
  }, [api, sessionId, streamId, sweepId, withSaved]);

  const loadMore = () =>
    more.run(async (signal) => {
      const page = await api.get<SummaryPage>(
        summaryPath(sessionId, streamId, state.cursor ?? undefined),
        signal,
      );
      if (!signal.aborted)
        setState((s) => {
          const merged = new Map(s.items.map((item) => [item.id, item]));
          for (const item of plain(page.items) as Summary[]) merged.set(item.id, item);
          const items = [...merged.values()].sort(
            (a, b) => Date.parse(b.interval.started_at) - Date.parse(a.interval.started_at),
          );
          return { ...s, items, cursor: page.next_cursor };
        });
      return page;
    });
  const remember = (item: Saved) =>
    setState((s) =>
      s.saved.some((known) => known.id === item.id) ? s : { ...s, saved: [...s.saved, item] },
    );
  const status = (
    <>
      {state.loading && <p className="muted">{tr('Loading sweeps…')}</p>}
      {!state.loading && !state.error && !state.items.length && (
        <p className="muted">{tr('This session has no archived sweeps.')}</p>
      )}
      {(state.error || more.error) && (
        <p className="error-text" role="alert">
          {state.error || more.error}
        </p>
      )}
    </>
  );
  const pager = state.cursor && (
    <button type="button" disabled={more.busy} onClick={() => void loadMore()}>
      {tr('Load older sweeps')}
    </button>
  );
  return { ...state, status, pager, remember };
}

const similar = (a: Summary, b: Summary) =>
  a.id !== b.id &&
  a.stream_id === b.stream_id &&
  a.level_unit === b.level_unit &&
  a.point_count === b.point_count &&
  a.min_frequency_hz === b.min_frequency_hz &&
  a.max_frequency_hz === b.max_frequency_hz;

/** Up to `count` look-alike sweeps just before the target, or after it when none precede. */
function preceding(items: Summary[], target: string, count: number): string[] {
  const index = items.findIndex((item) => item.id === target);
  if (index < 0) return [];
  const fits = (item: Summary) => similar(items[index], item);
  const older = items.slice(index + 1).filter(fits);
  const pool = older.length >= Math.min(count, 2) ? older : items.filter(fits);
  return pool
    .slice(0, count)
    .reverse()
    .map((item) => item.id);
}

function SweepSelect({
  name,
  title,
  value,
  items,
  saved = [],
  onChange,
}: {
  name: string;
  title: string;
  value: string;
  items: Summary[];
  saved?: Saved[];
  onChange: (id: string) => void;
}) {
  const named = new Set(saved.map((item) => item.sweep_id));
  const options = items
    .filter((item) => !named.has(item.id))
    .map((item) => (
      <option key={item.id} value={item.id}>
        {label(item)}
      </option>
    ));
  return (
    <label>
      {title}
      <select
        name={name}
        value={value}
        title={value}
        onChange={(event) => onChange(event.target.value)}
      >
        <option value="">{tr('Choose a sweep')}</option>
        {saved.length ? (
          <>
            <optgroup label={tr('Saved references')}>
              {saved.map((item) => (
                <option key={item.id} value={item.sweep_id}>
                  {item.name} · {short(item.interval.started_at)}
                </option>
              ))}
            </optgroup>
            <optgroup label={tr('Archived sweeps')}>{options}</optgroup>
          </>
        ) : (
          options
        )}
      </select>
    </label>
  );
}

function Plot({
  title,
  frequencies,
  lines,
  unit,
  detection,
}: {
  title: string;
  frequencies: number[];
  lines: { values: number[]; color: string; name?: string }[];
  unit: string;
  detection?: Detection;
}) {
  const plot = useMemo(() => {
    let low = detection?.minimum_increase_db ?? Infinity;
    let high = detection?.minimum_increase_db ?? -Infinity;
    for (const { values } of lines)
      for (const value of values) {
        low = Math.min(low, value);
        high = Math.max(high, value);
      }
    low = Math.floor(low);
    high = Math.max(low + 1, Math.ceil(high));
    const first = frequencies[0];
    const span = Math.max(1, frequencies[frequencies.length - 1] - first);
    const x = (i: number) => 2 + ((frequencies[i] - first) * 796) / span;
    const y = (value: number) => 136 - (132 * (value - low)) / (high - low);
    return {
      low,
      high,
      x,
      y,
      paths: lines.map(({ values }) =>
        values.map((value, i) => `${x(i).toFixed(1)},${y(value).toFixed(1)}`).join(' '),
      ),
    };
  }, [frequencies, lines, detection]);
  return (
    <figure className="compare-plot">
      <figcaption>
        <span>{title}</span>
        <span>
          {lines.map(
            (line) =>
              line.name && (
                <span key={line.name} style={{ color: line.color, marginLeft: 12 }}>
                  ■ {line.name}
                </span>
              ),
          )}
          {detection && tr('Threshold {value}', { value: db(detection.minimum_increase_db) })}
        </span>
      </figcaption>
      <svg role="img" aria-label={title} viewBox="0 0 800 140" preserveAspectRatio="none">
        {detection?.regions.slice(0, SHOWN_REGIONS).map((region) => (
          <rect
            key={region.start_index}
            x={plot.x(region.start_index) - 1}
            width={plot.x(region.end_index) - plot.x(region.start_index) + 2}
            y={0}
            height={140}
            fill="rgba(245, 158, 11, 0.25)"
          />
        ))}
        {detection && (
          <line
            x1={0}
            x2={800}
            y1={plot.y(detection.minimum_increase_db)}
            y2={plot.y(detection.minimum_increase_db)}
            stroke="#f59e0b"
            strokeDasharray="5 4"
            vectorEffect="non-scaling-stroke"
          />
        )}
        {lines.map((line, i) => (
          <polyline
            key={i}
            points={plot.paths[i]}
            fill="none"
            stroke={line.color}
            strokeWidth={1.5}
            vectorEffect="non-scaling-stroke"
          />
        ))}
      </svg>
      <div className="compare-axis mono muted">
        <span>{mhz(frequencies[0])} MHz</span>
        <span>
          {localNumber(plot.low)}…{localNumber(plot.high)} {unit}
        </span>
        <span>{mhz(frequencies[frequencies.length - 1])} MHz</span>
      </div>
    </figure>
  );
}

function Result({ outcome }: { outcome: Outcome }) {
  const { comparison: c, detection } = outcome;
  const averaged = c.reference.count !== undefined;
  const referenceName = averaged
    ? tr('Mean power of {count} sweeps', { count: c.reference.count ?? 0 })
    : tr('Reference');
  const targetName = tr('Compared');
  const levels = useMemo(
    () => [
      { values: c.reference.levels, color: '#8b98a5', name: referenceName },
      { values: c.target.levels, color: '#38bdf8', name: targetName },
    ],
    [c, referenceName, targetName],
  );
  const delta = useMemo(() => [{ values: c.delta_levels, color: '#34d399' }], [c]);
  const extreme = (point: Extreme) => `${db(point.delta_db)} · ${mhz(point.frequency_hz)} MHz`;
  return (
    <div data-testid={`${outcome.route}-results`}>
      <div className="analytics-summary-grid">
        <Metric label={tr('Largest change')} value={extreme(c.max_increase)} />
        <Metric label={tr('Smallest change')} value={extreme(c.min_change)} />
        <Metric label={tr('Bins')} value={c.points} />
        {detection && <Metric label={tr('Regions')} value={detection.count} />}
      </div>
      <Plot title={tr('Levels (dBm)')} frequencies={c.frequencies_hz} lines={levels} unit="dBm" />
      <Plot
        title={tr('Difference: compared − reference (dB)')}
        frequencies={c.frequencies_hz}
        lines={delta}
        unit="dB"
        detection={detection}
      />
      {detection &&
        (detection.count === 0 ? (
          <p>{tr('No regions reach this threshold.')}</p>
        ) : (
          <div className="original-table">
            <table>
              <thead>
                <tr>
                  <th>{tr('Range')} (MHz)</th>
                  <th>{tr('Peak')} (MHz)</th>
                  <th>{tr('Increase')}</th>
                  <th>{tr('Bins')}</th>
                </tr>
              </thead>
              <tbody>
                {detection.regions.slice(0, SHOWN_REGIONS).map((region) => (
                  <tr key={region.start_index} className="mono">
                    <td>
                      {mhz(region.start_frequency_hz)}–{mhz(region.end_frequency_hz)}
                    </td>
                    <td>{mhz(region.peak_frequency_hz)}</td>
                    <td>{db(region.peak_increase_db)}</td>
                    <td>{region.bin_count}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ))}
      {detection && detection.count > SHOWN_REGIONS && (
        <p className="muted">
          {tr('The first {count} regions are shown. The full list is in the exported JSON.', {
            count: SHOWN_REGIONS,
          })}
        </p>
      )}
      <details>
        <summary>{tr('Sources')}</summary>
        <ul className="marks mono">
          {(
            c.reference.sources ?? [{ id: c.reference.id ?? '', interval: c.reference.interval }]
          ).map((source) => (
            <li key={source.id}>
              {tr('Reference')}: {source.id} · {utc(source.interval.started_at)} –{' '}
              {utc(source.interval.ended_at)}
            </li>
          ))}
          <li>
            {targetName}: {c.target.id} · {utc(c.target.interval.started_at)} –{' '}
            {utc(c.target.interval.ended_at)}
          </li>
        </ul>
      </details>
      <p className="muted">
        {tr(
          'Only recorded settings are checked for compatibility. A difference is not a calibration and does not identify a source.',
        )}
      </p>
    </div>
  );
}

function Actions({
  analysis,
  action,
}: {
  analysis: ReturnType<typeof useAnalysis<Outcome>>;
  action: string;
}) {
  const { busy, result } = analysis;
  return (
    <>
      <button type="submit" className="primary" disabled={busy}>
        {busy ? tr('Computing…') : action}
      </button>
      {result && (
        <button type="button" onClick={() => download(result)}>
          {t('Export JSON')}
        </button>
      )}
    </>
  );
}

function Failure({ text }: { text: string }) {
  return text ? (
    <p className="error-text" role="alert">
      {text}
    </p>
  ) : null;
}

function PairTab(props: AnalysisProps) {
  const { api, sessionId, sweepId } = props;
  const sources = useSources(props, true);
  const analysis = useAnalysis<Outcome>();
  const saving = useAnalysis<Saved>();
  const [chosenTarget, setTarget] = useState<string>();
  const [chosenReference, setReference] = useState<string>();
  const [name, setName] = useState('');
  const target = chosenTarget ?? sweepId ?? sources.items[0]?.id ?? '';
  const reference = chosenReference ?? preceding(sources.items, target, 1)[0] ?? '';
  const route = 'sweep-comparison';

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (!reference || !target)
      return analysis.reset(tr('Choose a reference and a compared sweep.'));
    // Loading older sweeps must not change the selection behind a result.
    setReference(reference);
    void analysis.run(async (signal) => {
      const query = new URLSearchParams({ reference_id: reference, target_id: target });
      const raw = await api.get(analysisPath(sessionId, `${route}?${query}`), signal);
      return checked(route, raw, sessionId, target, [reference]);
    });
  };
  const save = (event: FormEvent) => {
    event.preventDefault();
    if (!reference) return saving.reset(tr('Choose a reference and a compared sweep.'));
    const length = [...name.trim().normalize('NFC')].length;
    if (length < 1 || length > 80)
      return saving.reset(tr('Enter a reference name of 1–80 characters.'));
    setReference(reference);
    void saving.run(async (signal) => {
      const item = await api.post<Saved>(
        savedPath(sessionId),
        { name: name.trim(), sweep_id: reference },
        signal,
      );
      sources.remember(item);
      if (!signal.aborted) setName('');
      return item;
    });
  };

  return (
    <div className="compare-tab" data-testid={`${route}-tab`}>
      {sources.status}
      {sources.items.length > 0 && (
        <>
          <form className="analytics-inline-form" noValidate onSubmit={submit}>
            <SweepSelect
              name="reference"
              title={tr('Reference sweep')}
              value={reference}
              items={sources.items}
              saved={sources.saved}
              onChange={(id) => {
                setReference(id);
                analysis.reset();
                saving.reset();
              }}
            />
            <SweepSelect
              name="target"
              title={tr('Compared sweep')}
              value={target}
              items={sources.items}
              onChange={(id) => {
                setReference(reference);
                setTarget(id);
                analysis.reset();
              }}
            />
            {sources.pager}
            <Actions analysis={analysis} action={tr('Compare')} />
          </form>
          {sources.savedError ? (
            <p className="muted">
              {tr('Saved references are unavailable: {reason}', { reason: sources.savedError })}
            </p>
          ) : (
            <form className="analytics-inline-form" noValidate onSubmit={save}>
              <label>
                {tr('Reference name')}
                <input
                  name="reference-name"
                  value={name}
                  onChange={(event) => {
                    setName(event.target.value);
                    saving.reset();
                  }}
                />
              </label>
              <button type="submit" disabled={saving.busy || !reference}>
                {tr('Save reference')}
              </button>
            </form>
          )}
          <Failure text={saving.error} />
          {saving.result && (
            <p className="muted" role="status">
              {tr('Reference “{name}” is saved.', { name: saving.result.name })}
            </p>
          )}
        </>
      )}
      <Failure text={analysis.error} />
      {analysis.result && <Result outcome={analysis.result} />}
    </div>
  );
}

const parse = (text: string) => (text.trim() === '' ? NaN : Number(text.trim().replace(',', '.')));

function AverageTab({ detect, ...props }: AnalysisProps & { detect: boolean }) {
  const { api, sessionId, sweepId } = props;
  const sources = useSources(props, false);
  const analysis = useAnalysis<Outcome>();
  const [chosenTarget, setTarget] = useState<string>();
  const [chosen, setChosen] = useState<string[]>();
  const [threshold, setThreshold] = useState('6');
  const [bins, setBins] = useState('2');
  const target = chosenTarget ?? sweepId ?? sources.items[0]?.id ?? '';
  const references = chosen ?? preceding(sources.items, target, 8);
  const current = sources.items.find((item) => item.id === target);
  const candidates = current ? sources.items.filter((item) => similar(current, item)) : [];
  const route = detect ? 'sweep-average-change-detection' : 'sweep-average-comparison';

  const choose = (ids: string[]) => {
    setChosen(ids);
    analysis.reset();
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (references.length < 2 || references.length > MAX_SOURCES)
      return analysis.reset(tr('Select 2–16 reference sweeps.'));
    const body: Record<string, unknown> = { reference_ids: references, target_id: target };
    if (detect) {
      const increase = parse(threshold);
      const minimum = parse(bins);
      if (
        !(increase >= 0 && increase <= 120) ||
        !Number.isInteger(minimum) ||
        minimum < 1 ||
        minimum > 16384
      )
        return analysis.reset(
          tr('The increase must be from 0 to 120 dB and the bin count an integer from 1 to 16384.'),
        );
      body.minimum_increase_db = increase;
      body.minimum_bins = minimum;
    }
    setChosen(references);
    void analysis.run(async (signal) => {
      const raw = await api.post(analysisPath(sessionId, route), body, signal);
      return checked(route, raw, sessionId, target, references);
    });
  };

  return (
    <div className="compare-tab" data-testid={`${route}-tab`}>
      {sources.status}
      {sources.items.length > 0 && (
        <form noValidate onSubmit={submit}>
          <div className="analytics-inline-form">
            <SweepSelect
              name="target"
              title={tr('Compared sweep')}
              value={target}
              items={sources.items}
              onChange={(id) => {
                setTarget(id);
                setChosen(undefined);
                analysis.reset();
              }}
            />
            {sources.pager}
          </div>
          <fieldset className="compare-sources">
            <legend>
              {tr('Reference sweeps ({count} of 2–16)', { count: references.length })}
            </legend>
            {!candidates.length && (
              <p className="muted">{tr('No other sweeps with the same range are loaded.')}</p>
            )}
            {candidates.map((item) => {
              const on = references.includes(item.id);
              return (
                <label key={item.id} className="mono">
                  <input
                    type="checkbox"
                    title={item.id}
                    value={item.id}
                    checked={on}
                    disabled={!on && references.length >= MAX_SOURCES}
                    onChange={() =>
                      choose(
                        on ? references.filter((id) => id !== item.id) : [...references, item.id],
                      )
                    }
                  />
                  {label(item)}
                </label>
              );
            })}
          </fieldset>
          <div className="analytics-inline-form">
            <button type="button" onClick={() => choose(preceding(sources.items, target, 8))}>
              {tr('Select up to 8 preceding sweeps')}
            </button>
            <button type="button" onClick={() => choose([])}>
              {tr('Clear selection')}
            </button>
          </div>
          <div className="analytics-inline-form">
            {detect && (
              <>
                <label>
                  {tr('Minimum increase (dB)')}
                  <input
                    name="threshold"
                    inputMode="decimal"
                    value={threshold}
                    onChange={(event) => {
                      setThreshold(event.target.value);
                      analysis.reset();
                    }}
                  />
                </label>
                <label>
                  {tr('Minimum bins')}
                  <input
                    name="bins"
                    type="number"
                    min={1}
                    max={16384}
                    step={1}
                    value={bins}
                    onChange={(event) => {
                      setBins(event.target.value);
                      analysis.reset();
                    }}
                  />
                </label>
              </>
            )}
            <Actions analysis={analysis} action={detect ? tr('Find changes') : tr('Compare')} />
          </div>
        </form>
      )}
      <Failure text={analysis.error} />
      {analysis.result && <Result outcome={analysis.result} />}
    </div>
  );
}

export const tabs: readonly AnalysisTab[] = [
  {
    id: 'sweep-comparison',
    feature: 'sweep_comparison',
    title: () => tr('Sweep comparison'),
    Component: PairTab,
  },
  {
    id: 'sweep-average-comparison',
    feature: 'averaged_sweep_reference',
    title: () => tr('Averaged reference'),
    Component: (props) => <AverageTab {...props} detect={false} />,
  },
  {
    id: 'sweep-average-change-detection',
    feature: 'averaged_sweep_change_detection',
    title: () => tr('Change detection'),
    Component: (props) => <AverageTab {...props} detect />,
  },
];
