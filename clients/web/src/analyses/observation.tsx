import { useState, type FormEvent, type ReactNode } from 'react';
import { hz, utc } from '../components';
import { getLocale, localNumber, t } from '../i18n';
import {
  analysisPath,
  exportArtifact,
  Metric,
  translator,
  useAnalysis,
  type AnalysisProps,
  type AnalysisTab,
} from './shared';

const tr = translator({
  'Intercept bounds': 'Границы перехвата',
  'Window conclusion': 'Заключение по окну',
  'Anchor sweep': 'Опорный свип',
  'Sweeps before': 'Свипов до',
  'Sweeps after': 'Свипов после',
  'Transmission durations (s)': 'Длительности передачи (с)',
  'Threshold (dBm, optional)': 'Порог (dBm, необязательно)',
  'Enter the anchor sweep ID.': 'Укажите идентификатор опорного свипа.',
  'Neighbour counts must be integers from 0 to 16.': 'Число соседних свипов — целое от 0 до 16.',
  'Enter 1–16 distinct durations above 0 and up to 86400 s, separated by commas.':
    'Укажите через запятую от 1 до 16 различных длительностей больше 0 и не более 86400 с.',
  'The threshold must be a number.': 'Порог должен быть числом.',
  'Compute bounds': 'Рассчитать границы',
  'Build conclusion': 'Составить заключение',
  'Computing…': 'Расчёт…',
  s: 'с',
  'Incomplete window: {before} sweeps missing before the anchor and {after} after it.':
    'Окно неполное: не хватает свипов до опорного — {before}, после — {after}.',
  Sweeps: 'Свипы',
  Cycles: 'Циклы обзора',
  'Median revisit': 'Медиана возврата',
  'Covered time': 'Время под свипами',
  'Blind time, median / max': 'Слепое время, медиана / макс.',
  'Covered at any start': 'Совпадает при любом начале',
  Duration: 'Длительность',
  'At least': 'Не менее',
  'Sequential scan': 'Последовательный обзор',
  'At most': 'Не более',
  'The window has one sweep and no scan cycles, so timing bounds are not estimated.':
    'В окне один свип, циклов обзора нет: границы по времени не оцениваются.',
  'All sweeps started together, so timing bounds are not estimated.':
    'Все свипы начались одновременно: границы по времени не оцениваются.',
  'Share of start moments at which a continuous transmission on one grid frequency coincides in time with a sample of that frequency. The lower bound holds for any scan order; the upper bound treats the whole sweep as time on the frequency.':
    'Доля моментов начала, при которых непрерывная передача на одной частоте сетки совпадает по времени с отсчётом этой частоты. Нижняя граница верна при любом порядке обзора, верхняя — если весь свип считать временем на частоте.',
  'A shorter transmission could pass between samples. Coinciding in time is not detection, and the probability of detection is not estimated.':
    'Более короткая передача могла пройти между отсчётами. Совпадение по времени не означает обнаружения; вероятность обнаружения не оценивается.',
  'Conditions of the observation and what was registered in them. This is not a finding that no devices are present.':
    'Условия наблюдения и то, что в них зарегистрировано. Это не заключение об отсутствии устройств.',
  Period: 'Период наблюдения',
  Range: 'Диапазон',
  '{points} bins': 'отсчётов: {points}',
  'Window peak': 'Наибольший уровень',
  'Above {threshold} dBm': 'Выше {threshold} dBm',
  'Bins above threshold': 'Частоты с превышением',
  'No threshold was set, so levels were not compared.':
    'Порог не задан: уровни с порогом не сравнивались.',
  'No exceedances were registered. This does not mean that no devices are present.':
    'Превышений не зарегистрировано. Это не означает отсутствия устройств.',
  'The full list is in the exported JSON.': 'Полный список — в выгруженном JSON.',
  'What this does not establish': 'Что этим не доказано',
});

const englishLimits: Record<string, string> = {
  absence:
    '“Not detected” does not mean “absent”: a silent or rarely transmitting device, a wired, optical or infrared link and shielded equipment may have produced no measurable event.',
  probability:
    'The probability of detection was not estimated: the calculation uses only sweep intervals, without signal level, signal-to-noise ratio or a detector.',
  missed_transmitter:
    'An active transmitter may have gone unnoticed because of the antenna, polarization, distance, insufficient dynamic range or a strong neighbouring signal.',
  one_frequency:
    'The estimates apply to one grid frequency: dwell time, frequency hopping and signals wider than the grid step were not modelled.',
  identification:
    'Exceeding the threshold does not identify a source: a registered signal may be legitimate or foreign, and no identification is made here.',
  incomplete_window:
    'The window is incomplete: observation outside the included sweeps was not assessed.',
};

type Maybe = number | null;
interface Sides {
  before: number;
  after: number;
}
interface Stats {
  min: Maybe;
  median: Maybe;
  max: Maybe;
}
interface Bounds {
  lower: Maybe;
  sequential: Maybe;
  upper: Maybe;
}
interface InterceptWindow {
  complete: boolean;
  missing: Sides;
  items: unknown[];
  intercept: {
    cycle_count: number;
    covered_fraction: Maybe;
    revisit_seconds: Stats;
    blind_seconds: Stats;
    guaranteed_seconds: Bounds;
    intercept: (Bounds & { seconds: number })[];
  };
}
interface WindowConclusion {
  window: InterceptWindow;
  conclusion: {
    conditions: {
      started_at: string;
      ended_at: string;
      duration_seconds: number;
      min_hz: number;
      max_hz: number;
      points: number;
      level_unit: string;
      sweeps: number;
    };
    peak: { level: number; frequency_hz: number; sweep_id: string };
    registered: {
      threshold_dbm: number;
      exceeding_samples: number;
      sample_count: number;
      bins_with_exceedance: number;
      bins: number;
      top_bins: { frequency_hz: number; exceeding: number; samples: number }[];
    } | null;
    timing: {
      cycle_count: number;
      bounds: { seconds: number; at_least: Maybe; at_most: Maybe }[];
      shortest_covering_seconds: Maybe;
      blind_median_seconds: Maybe;
      blind_max_seconds: Maybe;
    };
    not_established: { code: string; text: string }[];
  };
}
interface WindowRequest {
  sweep_id: string;
  before: number;
  after: number;
  durations_seconds: number[];
  threshold_dbm?: number;
}

const seconds = (value: Maybe) => (value == null ? '—' : `${localNumber(value, 6)} ${tr('s')}`);

/** Bounds round outward so that the shown interval never narrows the computed one. */
function share(value: Maybe, rounding: 'down' | 'up' | 'nearest' = 'nearest') {
  if (value == null) return '—';
  const scaled = value * 10000;
  const snapped = Math.abs(scaled - Math.round(scaled)) < 1e-7 ? Math.round(scaled) : scaled;
  const rounded =
    rounding === 'down'
      ? Math.floor(snapped)
      : rounding === 'up'
        ? Math.ceil(snapped)
        : Math.round(snapped);
  return `${localNumber(rounded / 100, 2)} %`;
}

function parseNumber(text: string): number {
  return text.trim() === '' ? NaN : Number(text.trim());
}

function parseRequest(fields: {
  sweep: string;
  before: string;
  after: string;
  durations: string;
  threshold: string;
}): WindowRequest {
  if (!fields.sweep.trim()) throw Error(tr('Enter the anchor sweep ID.'));
  const before = parseNumber(fields.before);
  const after = parseNumber(fields.after);
  if (![before, after].every((n) => Number.isInteger(n) && n >= 0 && n <= 16))
    throw Error(tr('Neighbour counts must be integers from 0 to 16.'));
  const durations = fields.durations.split(',').map(parseNumber);
  if (
    durations.length > 16 ||
    new Set(durations).size !== durations.length ||
    !durations.every((n) => n > 0 && n <= 86400)
  )
    throw Error(
      tr('Enter 1–16 distinct durations above 0 and up to 86400 s, separated by commas.'),
    );
  const request: WindowRequest = {
    sweep_id: fields.sweep,
    before,
    after,
    durations_seconds: durations,
  };
  if (fields.threshold.trim()) {
    const threshold = parseNumber(fields.threshold.replace(',', '.'));
    if (!Number.isFinite(threshold)) throw Error(tr('The threshold must be a number.'));
    request.threshold_dbm = threshold;
  }
  return request;
}

function WindowForm<T>({
  api,
  sessionId,
  sweepId,
  route,
  action,
  withThreshold = false,
  render,
}: AnalysisProps & {
  route: string;
  action: string;
  withThreshold?: boolean;
  render: (result: T) => ReactNode;
}) {
  const [fields, setFields] = useState({
    sweep: sweepId ?? '',
    before: '4',
    after: '4',
    durations: '1, 5, 30',
    threshold: '',
  });
  const { result, busy, error, run, reset } = useAnalysis<T>();
  const field = (name: keyof typeof fields, label: string, numeric = false) => (
    <label>
      {label}
      <input
        name={name}
        type={numeric ? 'number' : 'text'}
        min={numeric ? 0 : undefined}
        max={numeric ? 16 : undefined}
        step={numeric ? 1 : undefined}
        value={fields[name]}
        onChange={(event) => {
          setFields({ ...fields, [name]: event.target.value });
          reset();
        }}
      />
    </label>
  );
  const submit = (event: FormEvent) => {
    event.preventDefault();
    let request: WindowRequest;
    try {
      request = parseRequest(fields);
    } catch (cause) {
      reset((cause as Error).message);
      return;
    }
    void run((signal) => api.post<T>(analysisPath(sessionId, route), request, signal));
  };
  return (
    <div data-testid={`${route}-tab`}>
      <form className="analytics-inline-form" noValidate onSubmit={submit}>
        {field('sweep', tr('Anchor sweep'))}
        {field('before', tr('Sweeps before'), true)}
        {field('after', tr('Sweeps after'), true)}
        {field('durations', tr('Transmission durations (s)'))}
        {withThreshold && field('threshold', tr('Threshold (dBm, optional)'))}
        <button type="submit" className="primary" disabled={busy}>
          {busy ? tr('Computing…') : action}
        </button>
        {result && (
          <button type="button" onClick={() => exportArtifact(route, result)}>
            {t('Export JSON')}
          </button>
        )}
      </form>
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}
      {result && <div data-testid={`${route}-results`}>{render(result)}</div>}
    </div>
  );
}

function Incomplete({ window }: { window: InterceptWindow }) {
  if (window.complete) return null;
  return (
    <p className="muted">
      {tr('Incomplete window: {before} sweeps missing before the anchor and {after} after it.', {
        ...window.missing,
      })}
    </p>
  );
}

function TimingTable({
  cycles,
  shortest,
  rows,
}: {
  cycles: number;
  shortest: Maybe;
  rows: { seconds: number; lower: Maybe; sequential?: Maybe; upper: Maybe }[];
}) {
  if (shortest == null)
    return (
      <p className="muted">
        {cycles
          ? tr('All sweeps started together, so timing bounds are not estimated.')
          : tr('The window has one sweep and no scan cycles, so timing bounds are not estimated.')}
      </p>
    );
  const sequential = rows.some((row) => row.sequential !== undefined);
  return (
    <>
      <p className="muted">
        {tr(
          'Share of start moments at which a continuous transmission on one grid frequency coincides in time with a sample of that frequency. The lower bound holds for any scan order; the upper bound treats the whole sweep as time on the frequency.',
        )}
      </p>
      <div className="original-table">
        <table>
          <thead>
            <tr>
              <th>{tr('Duration')}</th>
              <th>{tr('At least')}</th>
              {sequential && <th>{tr('Sequential scan')}</th>}
              <th>{tr('At most')}</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const exact = row.lower === row.upper;
              return (
                <tr key={row.seconds} className="mono">
                  <td>{seconds(row.seconds)}</td>
                  <td>{share(row.lower, exact ? 'nearest' : 'down')}</td>
                  {sequential && <td>{share(row.sequential ?? null)}</td>}
                  <td>{share(row.upper, exact ? 'nearest' : 'up')}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="muted">
        {tr(
          'A shorter transmission could pass between samples. Coinciding in time is not detection, and the probability of detection is not estimated.',
        )}
      </p>
    </>
  );
}

function InterceptTab(props: AnalysisProps) {
  return (
    <WindowForm<InterceptWindow>
      {...props}
      route="sweep-intercept"
      action={tr('Compute bounds')}
      render={(result) => {
        const summary = result.intercept;
        return (
          <>
            <Incomplete window={result} />
            <div className="analytics-summary-grid">
              <Metric label={tr('Sweeps')} value={result.items.length} />
              <Metric label={tr('Cycles')} value={summary.cycle_count} />
              <Metric
                label={tr('Median revisit')}
                value={seconds(summary.revisit_seconds.median)}
              />
              <Metric label={tr('Covered time')} value={share(summary.covered_fraction)} />
              <Metric
                label={tr('Blind time, median / max')}
                value={`${seconds(summary.blind_seconds.median)} / ${seconds(summary.blind_seconds.max)}`}
              />
              <Metric
                label={tr('Covered at any start')}
                value={seconds(summary.guaranteed_seconds.lower)}
              />
            </div>
            <TimingTable
              cycles={summary.cycle_count}
              shortest={summary.guaranteed_seconds.lower}
              rows={summary.intercept}
            />
          </>
        );
      }}
    />
  );
}

function ConclusionTab(props: AnalysisProps) {
  return (
    <WindowForm<WindowConclusion>
      {...props}
      route="observation-conclusion"
      action={tr('Build conclusion')}
      withThreshold
      render={({ window, conclusion }) => {
        const { conditions, peak, registered, timing } = conclusion;
        return (
          <>
            <p className="muted">
              {tr(
                'Conditions of the observation and what was registered in them. This is not a finding that no devices are present.',
              )}
            </p>
            <Incomplete window={window} />
            <p className="mono">
              {tr('Period')}: {utc(conditions.started_at)} → {utc(conditions.ended_at)} (
              {seconds(conditions.duration_seconds)})
              <br />
              {tr('Range')}: {hz(conditions.min_hz)} – {hz(conditions.max_hz)} (
              {tr('{points} bins', { points: conditions.points })})
            </p>
            <div className="analytics-summary-grid">
              <Metric label={tr('Sweeps')} value={conditions.sweeps} />
              <Metric
                label={tr('Window peak')}
                value={`${localNumber(peak.level, 2)} ${conditions.level_unit} · ${hz(peak.frequency_hz)}`}
              />
              {registered && (
                <>
                  <Metric
                    label={tr('Above {threshold} dBm', {
                      threshold: localNumber(registered.threshold_dbm, 6),
                    })}
                    value={`${registered.exceeding_samples} / ${registered.sample_count * registered.bins}`}
                  />
                  <Metric
                    label={tr('Bins above threshold')}
                    value={`${registered.bins_with_exceedance} / ${registered.bins}`}
                  />
                </>
              )}
              <Metric
                label={tr('Blind time, median / max')}
                value={`${seconds(timing.blind_median_seconds)} / ${seconds(timing.blind_max_seconds)}`}
              />
              <Metric
                label={tr('Covered at any start')}
                value={seconds(timing.shortest_covering_seconds)}
              />
            </div>
            {!registered ? (
              <p className="muted">{tr('No threshold was set, so levels were not compared.')}</p>
            ) : registered.exceeding_samples === 0 ? (
              <p>
                {tr(
                  'No exceedances were registered. This does not mean that no devices are present.',
                )}
              </p>
            ) : (
              <>
                <ul className="marks">
                  {registered.top_bins.map((bin) => (
                    <li key={bin.frequency_hz} className="mono">
                      {hz(bin.frequency_hz)} — {bin.exceeding} / {bin.samples}
                    </li>
                  ))}
                </ul>
                {registered.bins_with_exceedance > registered.top_bins.length && (
                  <p className="muted">{tr('The full list is in the exported JSON.')}</p>
                )}
              </>
            )}
            <TimingTable
              cycles={timing.cycle_count}
              shortest={timing.shortest_covering_seconds}
              rows={timing.bounds.map((row) => ({
                seconds: row.seconds,
                lower: row.at_least,
                upper: row.at_most,
              }))}
            />
            <h4>{tr('What this does not establish')}</h4>
            <ul>
              {conclusion.not_established.map((limit) => (
                <li key={limit.code}>
                  {getLocale() === 'en' ? (englishLimits[limit.code] ?? limit.text) : limit.text}
                </li>
              ))}
            </ul>
          </>
        );
      }}
    />
  );
}

export const tabs: readonly AnalysisTab[] = [
  {
    id: 'sweep-intercept',
    feature: 'sweep_intercept',
    title: () => tr('Intercept bounds'),
    Component: InterceptTab,
  },
  {
    id: 'observation-conclusion',
    feature: 'observation_conclusion',
    title: () => tr('Window conclusion'),
    Component: ConclusionTab,
  },
];
