import { useState } from 'react';
import { hz, titleCase, utc } from './components';
import { getLocale, localNumber, t, useLocale } from './i18n';
import { Qualification } from './StationPanels';
import type { Sweep } from './types';
import {
  extractZs407Details,
  mergeZs407Details,
  type Zs407Detail,
  type Zs407DetailRecord,
  type Zs407DetailScan,
  type Zs407DetailShape,
} from './zs407-detail';
import './Zs407Detail.css';

// Feature-local copy keeps this panel independent of the shared catalogs.
const en = {
  title: 'Fine scans of ZS407 peaks',
  note: 'A separate measurement with its own RBW. Guard decisions use the overview values; levels at different RBW are not compared.',
  pick: 'Fine scan',
  overview: 'Overview measurement',
  fine: 'Fine scan',
  peak: 'Peak on recheck',
  not_seen: 'No peak seen on recheck',
  ambiguous: 'Recheck could not isolate a single peak',
  unavailable: 'Recheck measurement unavailable',
  compact: 'Narrow peak',
  band: 'Band',
  broad: 'Wide band',
  width: 'visible width ≈',
  noWidth: 'Peak width could not be estimated',
  step: 'Step',
  khz: 'kHz',
  rbwUnknown: 'actual RBW not read back',
  noTrace: 'The original fine-scan trace is missing or failed validation.',
  plot: 'Fine scan spectrum',
  target: 'Dashed line: overview frequency',
  sample: 'Trace point',
  hint: 'After training, the analyzer rechecks up to three peaks per pass on a finer grid. A pass may take slightly longer.',
  new: 'New signal',
  repeat: 'Repeated signal',
  confirmed: 'Confirmed signal',
  persistent: 'Persistent signal',
  changed: 'Change in a watched band',
  rule: 'Rule alarm',
  resolved: 'Rule alarm cleared',
  ended: 'Signal ended',
  gone: 'Signal gone',
  returned: 'Signal returned',
  reception: 'Reception change',
  masked: 'Peak masked by noise',
};
type Copy = Record<keyof typeof en, string>;
const ru: Copy = {
  title: 'Уточняющие сканы пиков ZS407',
  note: 'Отдельный замер со своей RBW. Охрана решает по значениям обзора; уровни при разной RBW не сравниваются.',
  pick: 'Уточняющий скан',
  overview: 'Замер обзора',
  fine: 'Уточняющий замер',
  peak: 'Пик при повторе',
  not_seen: 'При повторной проверке пик не виден',
  ambiguous: 'При повторе не удалось выделить один пик',
  unavailable: 'Повторный замер недоступен',
  compact: 'Узкий пик',
  band: 'Полоса',
  broad: 'Широкая полоса',
  width: 'видимая ширина ≈',
  noWidth: 'Оценить ширину пика не удалось',
  step: 'Шаг',
  khz: 'кГц',
  rbwUnknown: 'фактическая RBW не считывается',
  noTrace: 'Исходная трасса уточняющего скана отсутствует или не прошла проверку.',
  plot: 'Спектр уточняющего скана',
  target: 'Пунктир — частота обзора',
  sample: 'Точка трассы',
  hint: 'После обучения прибор перепроверит до трёх пиков за проход на мелкой сетке. Обзор может занять чуть дольше.',
  new: 'Новый сигнал',
  repeat: 'Повтор сигнала',
  confirmed: 'Подтверждённый сигнал',
  persistent: 'Постоянный сигнал',
  changed: 'Изменение в контролируемой полосе',
  rule: 'Тревога по правилу',
  resolved: 'Тревога по правилу снята',
  ended: 'Сигнал закончился',
  gone: 'Сигнал пропал',
  returned: 'Сигнал вернулся',
  reception: 'Изменение условий приёма',
  masked: 'Пик скрыт шумом',
};
const useCopy = () => (useLocale() === 'ru' ? ru : en);
const mhz = (v: number) => `${localNumber(v / 1e6, 6)} ${t('MHz')}`;
const khz = (v: number, c: Copy) => `${localNumber(v / 1e3, 3)} ${c.khz}`;
const dbm = (v: number) => `${localNumber(v, 1)} ${t('dBm')}`;
const kinds = [
  'new',
  'repeat',
  'confirmed',
  'persistent',
  'changed',
  'rule',
  'resolved',
  'ended',
  'gone',
  'returned',
  'reception',
  'masked',
] as const;
const kindLabel = (kind: string, c: Copy) => {
  const known = kinds.find((k) => k === kind);
  return known ? c[known] : titleCase(kind);
};

export const zs407KindLabel = (kind: string) => kindLabel(kind, getLocale() === 'ru' ? ru : en);

function summary(d: Zs407Detail, c: Copy) {
  switch (d.status) {
    case 'peak':
      return `${c.peak} · ${mhz(d.peakHz)} · ${dbm(d.peakDbm)}`;
    case 'not_seen':
    case 'ambiguous':
    case 'unavailable':
      return c[d.status];
    default: {
      const never: never = d;
      return never;
    }
  }
}

function shapeLabel(shape: Zs407DetailShape, c: Copy) {
  switch (shape) {
    case 'compact':
    case 'band':
    case 'broad':
      return c[shape];
    default: {
      const never: never = shape;
      return never;
    }
  }
}

export function zs407DetailText(d: Zs407Detail) {
  const c = getLocale() === 'ru' ? ru : en;
  const span =
    d.status === 'peak' && d.span
      ? ` · ${shapeLabel(d.span.shape, c)} · ${c.width} ${khz(d.span.widthHz, c)}`
      : '';
  return summary(d, c) + span;
}

export function Zs407DetailHint() {
  const c = useCopy();
  return (
    <p className="muted" data-testid="zs407-detail-hint">
      {c.hint}
    </p>
  );
}

const W = 640,
  H = 180,
  PAD = 6;

function Trace({ scan, detail, c }: { scan: Zs407DetailScan; detail: Zs407Detail; c: Copy }) {
  const { frequenciesHz: f, levels } = scan;
  const low = f[0],
    high = f[f.length - 1];
  const peakIndex = detail.status === 'peak' ? f.indexOf(detail.peakHz) : -1;
  const nearest = Math.round((scan.targetHz - low) / detail.stepHz);
  const [index, setIndex] = useState(peakIndex >= 0 ? peakIndex : nearest);
  const floor = Math.floor(Math.min(...levels) / 10) * 10;
  const ceil = Math.max(floor + 10, Math.ceil(Math.max(...levels) / 10) * 10);
  const x = (v: number) => PAD + ((v - low) / (high - low)) * (W - 2 * PAD);
  const y = (v: number) => PAD + ((ceil - v) / (ceil - floor)) * (H - 2 * PAD);
  const points = f.map((v, i) => `${x(v).toFixed(1)},${y(levels[i]).toFixed(1)}`).join(' ');
  return (
    <figure className="zs407-detail-trace">
      <div className="zs407-detail-plot">
        <div className="zs407-detail-axis muted mono" aria-hidden="true">
          <span>{dbm(ceil)}</span>
          <span>{dbm(floor)}</span>
        </div>
        <svg
          viewBox={`0 0 ${W} ${H}`}
          preserveAspectRatio="none"
          role="img"
          aria-label={`${c.plot}: ${mhz(low)} – ${mhz(high)}`}
          onPointerDown={(e) => {
            const box = e.currentTarget.getBoundingClientRect();
            const at = (((e.clientX - box.left) / box.width) * W - PAD) / (W - 2 * PAD);
            setIndex(Math.min(f.length - 1, Math.max(0, Math.round(at * (f.length - 1)))));
          }}
        >
          <line
            className="zs407-detail-target"
            x1={x(scan.targetHz)}
            x2={x(scan.targetHz)}
            y1={0}
            y2={H}
          />
          <line className="zs407-detail-cursor" x1={x(f[index])} x2={x(f[index])} y1={0} y2={H} />
          <polyline points={points} />
          {peakIndex >= 0 && (
            <line
              className="zs407-detail-peak"
              x1={x(f[peakIndex])}
              x2={x(f[peakIndex])}
              y1={y(levels[peakIndex])}
              y2={y(levels[peakIndex])}
            />
          )}
        </svg>
      </div>
      <div className="zs407-detail-range muted mono">
        <span>{mhz(low)}</span>
        <span>{c.target}</span>
        <span>{mhz(high)}</span>
      </div>
      <label>
        {c.sample}
        <input
          type="range"
          min={0}
          max={f.length - 1}
          value={index}
          aria-valuetext={`${hz(f[index])}, ${dbm(levels[index])}`}
          onChange={(e) => setIndex(Number(e.target.value))}
        />
      </label>
      <figcaption className="mono" data-testid="zs407-detail-sample">
        {hz(f[index])} · {localNumber(levels[index], 2)} {scan.levelUnit}
      </figcaption>
    </figure>
  );
}

export function Zs407DetailPanel({ sweeps }: { sweeps: Sweep[] }) {
  const c = useCopy();
  const [kept, setKept] = useState<Zs407DetailRecord[]>([]);
  const [picked, setPicked] = useState<string>();
  const records = mergeZs407Details(kept, extractZs407Details(sweeps));
  if (records !== kept) setKept(records);
  if (!records.length) return null;
  const record = records.find((r) => r.key === picked) ?? records[0];
  const { event, detail, scan } = record;
  const heading = (r: Zs407DetailRecord) =>
    [
      r.pass != null ? `${t('Pass')} #${r.pass}` : '',
      r.event.rule ?? kindLabel(r.event.kind, c),
      mhz(r.event.hz),
    ]
      .filter(Boolean)
      .join(' · ');
  return (
    <section className="zs407-detail" aria-label={c.title} data-testid="zs407-detail">
      <h3>{c.title}</h3>
      {records.length > 1 && (
        <label>
          {c.pick}
          <select value={record.key} onChange={(e) => setPicked(e.target.value)}>
            {records.map((r) => (
              <option key={r.key} value={r.key}>
                {heading(r)}
              </option>
            ))}
          </select>
        </label>
      )}
      <div>
        <strong>{c.overview}</strong> · {heading(record)}
        {event.rule ? ` · ${kindLabel(event.kind, c)}` : ''}
        <div className="mono muted">
          {hz(event.hz)}
          {event.levelDbm != null ? ` · ${dbm(event.levelDbm)}` : ''} · {utc(event.endedAt)}
        </div>
      </div>
      <div>
        <strong>{c.fine}</strong> ·{' '}
        <span data-testid="zs407-detail-summary">{summary(detail, c)}</span>
        {detail.status === 'peak' && (
          <div>
            {detail.span
              ? `${shapeLabel(detail.span.shape, c)} · ${c.width} ${khz(detail.span.widthHz, c)}`
              : c.noWidth}
          </div>
        )}
        {detail.status !== 'unavailable' && (
          <div className="mono muted">
            {c.step} {khz(detail.stepHz, c)}
            {scan
              ? ` · ${t('Requested RBW')} ${khz(scan.rbwRequestedHz, c)} (${c.rbwUnknown}) · ${utc(scan.interval.started_at)} – ${utc(scan.interval.ended_at)}`
              : detail.endedAt
                ? ` · ${utc(detail.endedAt)}`
                : ''}
          </div>
        )}
      </div>
      {scan ? (
        <>
          <Trace key={record.key} scan={scan} detail={detail} c={c} />
          <Qualification label="Source qualification" value={scan.qualification} />
        </>
      ) : (
        detail.status !== 'unavailable' && <p className="muted">{c.noTrace}</p>
      )}
      {event.source && (
        <p>
          <strong>{event.source}</strong>
          {event.reason ? ` · ${event.reason}` : ''}
        </p>
      )}
      <p className="muted">{c.note}</p>
    </section>
  );
}
