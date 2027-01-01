import { useEffect, useRef, useState } from 'react';
import type { Api } from './api';
import { hz, utc } from './components';
import { getLocale, localNumber, t, useLocale } from './i18n';
import { useArchiveRead } from './RfExplorerOriginals';
import type { Session, Sweep } from './types';
import { message } from './useDesk';
import type { Zs407Watch } from './useZs407Watch';
import './Zs407Detail.css';
import './Zs407Guard.css';
import { Zs407DetailPanel, zs407DetailText, zs407KindLabel } from './Zs407Detail';
import {
  ZS407_FULL_GRID,
  parseZs407Priority,
  readZs407Journal,
  zs407Evidence,
  zs407Pending,
  zs407Presented,
  zs407PriorityPoint,
  zs407PrioritySupported,
  zs407Scope,
  zs407SweepPath,
  zs407Watermark,
  type Zs407Change,
  type Zs407Journal,
  type Zs407PriorityCheck,
  type Zs407Trace,
} from './zs407-guard';

const en = {
  alerts: 'Guard alerts',
  noAlerts: 'No alerts in the recent history.',
  ack: 'Acknowledge',
  ackAll: 'Acknowledge all',
  acked: 'Acknowledged',
  now: 'Now',
  pending: 'unreviewed',
  more: 'Show all',
  less: 'Show fewer',
  local: 'Acknowledgements apply to this window only. The archive is not changed.',
  stopped: 'The session has stopped.',
  sound: 'Sound',
  notify: 'System notifications',
  notifyHint: 'Notifications appear only while this window is in the background.',
  denied: 'The browser did not allow notifications.',
  noNotify: 'System notifications are unavailable in this browser.',
  watchError: 'Cannot follow guard alerts',
  gap: 'Some alerts may have been skipped. Check the journal.',
  skipped: 'Unreadable journal entries skipped',
  info: 'Info',
  review: 'Review',
  alarm: 'Alarm',
  notice: 'ZS407 guard',
  hits: 'hits',
  threshold: 'threshold',
  rise: 'background rise threshold',
  eventLimit: 'event threshold',
  reference: 'reference',
  measured: 'measured',
  window: 'Window',
  priority: 'Priority check',
  priorityField: 'Priority frequency (MHz, optional)',
  priorityHint:
    'After training the device checks this point three extra times per pass. Leave empty to disable.',
  priorityNeedsFull: 'Priority checks need the full 0.1–6000 MHz overview.',
  priorityInvalid: 'Enter a frequency from 0.1 to 6000 MHz.',
  nearest: 'Nearest grid point',
  waiting: 'Waiting for the first priority check after training.',
  exceeded: 'Above threshold',
  below: 'Below threshold',
  unstable: 'Unstable window: comparison with the reference is unreliable',
  requested: 'Requested',
  journal: 'Guard journal',
  kindOfJournal: 'Journal type',
  smart: 'Site events',
  guard: 'Raw changes',
  reload: 'Refresh journal',
  older: 'Search older entries',
  loading: 'Reading the journal…',
  empty: 'No entries in the part of the archive read so far.',
  none: 'No entries for this session.',
  open: 'Open sweep',
  hide: 'Hide sweep',
  evidence: 'Original measurement',
  plot: 'Original spectrum',
  marker: 'Dashed line: event frequency',
  sample: 'Sweep point',
};
type Copy = typeof en;
const ru: Copy = {
  alerts: 'Тревоги охраны',
  noAlerts: 'В недавней истории тревог нет.',
  ack: 'Подтвердить',
  ackAll: 'Подтвердить все',
  acked: 'Просмотрено',
  now: 'Сейчас',
  pending: 'не просмотрено',
  more: 'Показать все',
  less: 'Свернуть',
  local: 'Подтверждение действует только в этом окне. Архив не меняется.',
  stopped: 'Сеанс остановлен.',
  sound: 'Звук',
  notify: 'Системные уведомления',
  notifyHint: 'Уведомления приходят, только когда это окно неактивно.',
  denied: 'Браузер не разрешил уведомления.',
  noNotify: 'Системные уведомления в этом браузере недоступны.',
  watchError: 'Не удаётся следить за тревогами',
  gap: 'Часть тревог могла быть пропущена. Проверьте журнал.',
  skipped: 'Пропущено нечитаемых записей журнала',
  info: 'Инфо',
  review: 'Проверить',
  alarm: 'Тревога',
  notice: 'Охрана ZS407',
  hits: 'совпадений',
  threshold: 'порог',
  rise: 'порог роста над фоном',
  eventLimit: 'порог события',
  reference: 'эталон',
  measured: 'замер',
  window: 'Окно',
  priority: 'Приоритетная проверка',
  priorityField: 'Приоритетная частота (МГц, необязательно)',
  priorityHint:
    'После обучения прибор трижды за проход дополнительно проверит эту точку. Оставьте поле пустым, чтобы отключить.',
  priorityNeedsFull: 'Приоритетная проверка доступна только в полном обзоре 0,1–6000 МГц.',
  priorityInvalid: 'Введите частоту от 0,1 до 6000 МГц.',
  nearest: 'Ближайшая точка сетки',
  waiting: 'Ожидается первая приоритетная проверка после обучения.',
  exceeded: 'Выше порога',
  below: 'Ниже порога',
  unstable: 'Нестабильное окно: сравнение с эталоном ненадёжно',
  requested: 'Задано',
  journal: 'Журнал охраны',
  kindOfJournal: 'Тип журнала',
  smart: 'События места',
  guard: 'Исходные изменения',
  reload: 'Обновить журнал',
  older: 'Искать более ранние записи',
  loading: 'Чтение журнала…',
  empty: 'В прочитанной части архива записей нет.',
  none: 'Для этого сеанса записей нет.',
  open: 'Открыть замер',
  hide: 'Скрыть замер',
  evidence: 'Исходное измерение',
  plot: 'Исходный спектр',
  marker: 'Пунктир — частота события',
  sample: 'Точка замера',
};
const copy = () => (getLocale() === 'ru' ? ru : en);
const useCopy = () => (useLocale() === 'ru' ? ru : en);
const mhz = (v: number) => `${localNumber(v / 1e6, 3)} ${t('MHz')}`;
const dbm = (v: number) => `${localNumber(v, 1)} ${t('dBm')}`;

/** Notifications carry no site, rule or measurement details. */
export function zs407Notice(c: Zs407Change) {
  const text = copy();
  return { title: text.notice, body: `${text[c.severity]}: ${zs407KindLabel(c.kind)}` };
}
export const zs407PendingText = (n: number) => `${copy().pending}: ${n}`;

export function Zs407PriorityField({
  form,
  onChange,
}: {
  form: { startHz: number; stopHz: number; stepHz: number; priorityHz?: number };
  onChange: (hz: number | undefined) => void;
}) {
  const c = useCopy();
  const [draft, setDraft] = useState(form.priorityHz ? String(form.priorityHz / 1e6) : '');
  if (!zs407PrioritySupported(form)) return <p className="muted">{c.priorityNeedsFull}</p>;
  const value = form.priorityHz;
  const valid =
    value !== undefined && value >= ZS407_FULL_GRID.startHz && value <= ZS407_FULL_GRID.stopHz;
  return (
    <div className="zs407-guard-field">
      <label>
        {c.priorityField}
        <input
          type="number"
          min={0.1}
          max={6000}
          step="any"
          value={draft}
          onChange={(e) => {
            const raw = e.target.value;
            setDraft(raw);
            onChange(raw === '' ? undefined : Math.round(Number(raw) * 1e6));
          }}
        />
      </label>
      <p className="muted">{c.priorityHint}</p>
      {value !== undefined &&
        (valid ? (
          <p className="mono" data-testid="zs407-priority-point">
            {c.nearest}: {hz(zs407PriorityPoint(value))}
          </p>
        ) : (
          <p className="error-text">{c.priorityInvalid}</p>
        ))}
    </div>
  );
}

const W = 640,
  H = 180,
  PAD = 6;

function Trace({ trace, mark, c }: { trace: Zs407Trace; mark: number; c: Copy }) {
  const { frequenciesHz: f, levels, reference, thresholds, eventThreshold } = trace;
  const [index, setIndex] = useState(Math.max(0, f.indexOf(mark)));
  const all = [...levels, ...(reference ?? []), ...(thresholds ?? [])];
  if (eventThreshold !== undefined) all.push(eventThreshold);
  const floor = Math.floor(all.reduce((a, b) => Math.min(a, b)) / 10) * 10;
  const ceil = Math.max(floor + 10, Math.ceil(all.reduce((a, b) => Math.max(a, b)) / 10) * 10);
  const low = f[0],
    high = f[f.length - 1];
  const x = (v: number) => PAD + ((v - low) / (high - low || 1)) * (W - 2 * PAD);
  const y = (v: number) => PAD + ((ceil - v) / (ceil - floor)) * (H - 2 * PAD);
  const line = (values: number[]) =>
    values.map((v, i) => `${x(f[i]).toFixed(1)},${y(v).toFixed(1)}`).join(' ');
  const reading = `${hz(f[index])} · ${localNumber(levels[index], 2)} dBm`;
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
          {reference && <polyline className="zs407-guard-ref" points={line(reference)} />}
          {thresholds && <polyline className="zs407-guard-limit" points={line(thresholds)} />}
          {eventThreshold !== undefined && (
            <line
              className="zs407-guard-event"
              x1={0}
              x2={W}
              y1={y(eventThreshold)}
              y2={y(eventThreshold)}
            />
          )}
          <line className="zs407-detail-target" x1={x(mark)} x2={x(mark)} y1={0} y2={H} />
          <line className="zs407-detail-cursor" x1={x(f[index])} x2={x(f[index])} y1={0} y2={H} />
          <polyline points={line(levels)} />
        </svg>
      </div>
      <div className="zs407-detail-range muted mono">
        <span>{mhz(low)}</span>
        <span>{c.marker}</span>
        <span>{mhz(high)}</span>
      </div>
      <div className="zs407-guard-legend">
        <span className="zs407-guard-key">{c.measured}</span>
        {reference && <span className="zs407-guard-key zs407-guard-key-ref">{c.reference}</span>}
        {thresholds && <span className="zs407-guard-key zs407-guard-key-limit">{c.rise}</span>}
        {eventThreshold !== undefined && (
          <span className="zs407-guard-key zs407-guard-key-event">
            {c.eventLimit} {dbm(eventThreshold)}
          </span>
        )}
      </div>
      <label>
        {c.sample}
        <input
          type="range"
          min={0}
          max={f.length - 1}
          value={index}
          aria-valuetext={reading}
          onChange={(e) => setIndex(Number(e.target.value))}
        />
      </label>
      <figcaption className="mono" data-testid="zs407-guard-sample">
        {reading}
        {reference ? ` · ${c.reference} ${dbm(reference[index])}` : ''}
        {thresholds ? ` · ${c.rise} ${dbm(thresholds[index])}` : ''}
      </figcaption>
    </figure>
  );
}

function Change({ change, c }: { change: Zs407Change; c: Copy }) {
  return (
    <div className="zs407-guard-change">
      <div>
        <span className={`zs407-guard-sev zs407-guard-${change.severity}`}>
          {c[change.severity]}
        </span>{' '}
        <strong>
          {change.rule ? `${change.rule}: ` : ''}
          {zs407KindLabel(change.kind)}
        </strong>{' '}
        · <span className="mono">{mhz(change.hz)}</span>
        {change.priorityScan && <span className="zs407-guard-tag"> · {c.priority}</span>}
      </div>
      <div className="mono muted">
        {dbm(change.levelDbm)} · {c.reference} {dbm(change.referenceDbm)} · {c.threshold}{' '}
        {dbm(change.thresholdDbm)}
        {change.hits !== undefined && change.visits !== undefined
          ? ` · ${c.hits} ${change.hits}/${change.visits}`
          : ''}
      </div>
      <div className="mono muted">
        {t('Pass')} #{change.pass} · {c.window} {change.window} · {utc(change.endedAt)}
      </div>
      {change.detail && <div>{zs407DetailText(change.detail)}</div>}
      {change.source && (
        <div>
          {change.source}
          {change.reason ? <span className="muted"> · {change.reason}</span> : null}
        </div>
      )}
    </div>
  );
}

function Evidence({
  api,
  session,
  change,
  c,
}: {
  api: Api;
  session: Session;
  change: Zs407Change;
  c: Copy;
}) {
  const scope = zs407Scope(session);
  const read = useArchiveRead<Sweep>(api, zs407SweepPath(scope, change.sweepId));
  let trace: Zs407Trace | undefined,
    error = read?.error;
  if (read?.value !== undefined) {
    try {
      trace = zs407Evidence(read.value, scope, change);
    } catch (e) {
      error = message(e);
    }
  }
  return (
    <div className="zs407-guard-evidence" data-testid="zs407-guard-evidence">
      <strong>
        {c.evidence}
        {change.priorityScan ? ` · ${c.priority}` : ''} · {c.window} {change.window} ·{' '}
        {utc(change.endedAt)}
      </strong>
      {error ? (
        <p role="alert" className="error-text">
          {t(error)}
        </p>
      ) : trace ? (
        <>
          <Trace trace={trace} mark={change.hz} c={c} />
          {change.detail && read?.value && <Zs407DetailPanel sweeps={[read.value]} />}
        </>
      ) : (
        <p className="muted">…</p>
      )}
    </div>
  );
}

function Alerts({
  api,
  session,
  watch,
  c,
}: {
  api: Api;
  session: Session;
  watch: Zs407Watch;
  c: Copy;
}) {
  const [all, setAll] = useState(false);
  const [opened, setOpened] = useState<Zs407Change>();
  const cards = watch.episodes.filter((e) => e.peak.severity !== 'info' || e.peak.sound);
  const pending = cards.filter(zs407Pending);
  const shown = all ? cards : cards.slice(0, 5);
  return (
    <section className="zs407-detail" aria-label={c.alerts} data-testid="zs407-alerts">
      <div className="zs407-guard-head">
        <h3 aria-live="polite">
          {c.alerts}
          {pending.length > 0 && ` · ${c.pending}: ${pending.length}`}
        </h3>
        {pending.length > 1 && (
          <button type="button" onClick={() => watch.acknowledge(pending)}>
            {c.ackAll}
          </button>
        )}
      </div>
      <div className="zs407-guard-head">
        <button
          type="button"
          aria-pressed={watch.sound}
          onClick={() => watch.setSound(!watch.sound)}
        >
          <span aria-hidden="true">{watch.sound ? '☑ ' : '☐ '}</span>
          {c.sound}
        </button>
        {watch.notifyAvailable ? (
          <button
            type="button"
            aria-pressed={watch.notify}
            onClick={() => watch.setNotify(!watch.notify)}
          >
            <span aria-hidden="true">{watch.notify ? '☑ ' : '☐ '}</span>
            {c.notify}
          </button>
        ) : (
          <span className="muted">{c.noNotify}</span>
        )}
      </div>
      {watch.notify && <p className="muted">{c.notifyHint}</p>}
      {watch.notifyDenied && <p className="error-text">{c.denied}</p>}
      {!watch.live && <p className="muted">{c.stopped}</p>}
      {watch.error && (
        <p role="alert" className="error-text">
          {c.watchError}: {t(watch.error)}
        </p>
      )}
      {watch.gap && <p className="error-text">{c.gap}</p>}
      {watch.skipped > 0 && (
        <p className="muted">
          {c.skipped}: {watch.skipped}
        </p>
      )}
      {!cards.length && !watch.error && <p className="muted">{c.noAlerts}</p>}
      {shown.map((e) => {
        const change = zs407Presented(e);
        const open = opened?.episode === e.id;
        return (
          <article
            key={e.id}
            className={`zs407-guard-card zs407-guard-card-${e.accepted ? 'done' : change.severity}`}
            data-testid="zs407-alert"
          >
            <Change change={change} c={c} />
            {change !== e.latest && (
              <div>
                {c.now}: {zs407KindLabel(e.latest.kind)} · {utc(e.latest.endedAt)}
              </div>
            )}
            <div className="zs407-guard-head">
              {e.accepted ? (
                <span className="muted">✓ {c.acked}</span>
              ) : (
                <button type="button" onClick={() => watch.acknowledge([e])}>
                  {c.ack}
                </button>
              )}
              <button
                type="button"
                aria-expanded={open}
                onClick={() => setOpened(open ? undefined : change)}
              >
                {open ? c.hide : c.open}
              </button>
            </div>
            {open && opened && (
              <Evidence key={opened.key} api={api} session={session} change={opened} c={c} />
            )}
          </article>
        );
      })}
      {cards.length > 5 && (
        <button type="button" onClick={() => setAll(!all)}>
          {all ? c.less : `${c.more} (${cards.length})`}
        </button>
      )}
      <p className="muted">{c.local}</p>
    </section>
  );
}

function Priority({ sweeps, targetHz, c }: { sweeps: Sweep[]; targetHz: number; c: Copy }) {
  const [kept, setKept] = useState<Zs407PriorityCheck>();
  let check = kept;
  for (let i = sweeps.length - 1; i >= 0; i--) {
    const found = parseZs407Priority(sweeps[i], targetHz);
    if (found) {
      if (!kept || found.trace.endedAt > kept.trace.endedAt) check = found;
      break;
    }
  }
  if (check !== kept) setKept(check);
  return (
    <section className="zs407-detail" aria-label={c.priority} data-testid="zs407-priority">
      <h3>
        {c.priority} · {hz(zs407PriorityPoint(targetHz))}
      </h3>
      <div className="mono muted">
        {c.requested}: {hz(targetHz)}
      </div>
      {check ? (
        <>
          <div data-testid="zs407-priority-summary">
            <span className={`zs407-guard-sev zs407-guard-${check.exceeded ? 'alarm' : 'info'}`}>
              {check.exceeded ? c.exceeded : c.below}
            </span>{' '}
            <span className="mono">
              {dbm(check.levelDbm)} · {c.threshold} {dbm(check.thresholdDbm)} · {c.window}{' '}
              {check.trace.window} · {utc(check.trace.endedAt)}
            </span>
          </div>
          {check.unstable && <p className="error-text">{c.unstable}</p>}
          <Trace trace={check.trace} mark={check.hz} c={c} />
        </>
      ) : (
        <p className="muted">{c.waiting}</p>
      )}
    </section>
  );
}

function Journal({ api, session, c }: { api: Api; session: Session; c: Copy }) {
  const scope = zs407Scope(session);
  const [kind, setKind] = useState<Zs407Journal>(scope.journal);
  const [state, setState] = useState<{ changes: Zs407Change[]; skipped: number; older?: number }>({
    changes: [],
    skipped: 0,
  });
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<string>();
  const [opened, setOpened] = useState<string>();
  const [limit, setLimit] = useState(20);
  const controller = useRef<AbortController | undefined>(undefined);

  async function load(before?: number) {
    controller.current?.abort();
    const own = (controller.current = new AbortController());
    setBusy(true);
    setError(undefined);
    try {
      const through = before ?? (await zs407Watermark(api, own.signal));
      const page = await readZs407Journal(api, scope, through, own.signal);
      if (own.signal.aborted) return;
      if (before === undefined) {
        setState(page);
        setOpened(undefined);
        setLimit(20);
      } else {
        setState((s) => ({
          changes: [...s.changes, ...page.changes],
          skipped: s.skipped + page.skipped,
          older: page.older,
        }));
        setLimit((n) => n + 20);
      }
    } catch (e) {
      if (own.signal.aborted) return;
      setError(message(e));
    }
    setBusy(false);
  }
  useEffect(() => {
    void load();
    return () => controller.current?.abort();
  }, [api, scope.sessionId, scope.streamId]);

  const entries = state.changes.filter((e) => e.journal === kind);
  return (
    <section className="zs407-detail" aria-label={c.journal} data-testid="zs407-journal">
      <div className="zs407-guard-head">
        <h3>{c.journal}</h3>
        <button type="button" disabled={busy} onClick={() => void load()}>
          {c.reload}
        </button>
      </div>
      {scope.journal === 'smart' && (
        <label>
          {c.kindOfJournal}
          <select
            value={kind}
            onChange={(e) => {
              setKind(e.target.value as Zs407Journal);
              setOpened(undefined);
              setLimit(20);
            }}
          >
            <option value="smart">{c.smart}</option>
            <option value="guard">{c.guard}</option>
          </select>
        </label>
      )}
      {error && (
        <p role="alert" className="error-text">
          {t(error)}
        </p>
      )}
      {state.skipped > 0 && (
        <p className="muted">
          {c.skipped}: {state.skipped}
        </p>
      )}
      {!entries.length && !busy && state.older !== undefined && (
        <p className="muted">{state.older > 0 ? c.empty : c.none}</p>
      )}
      {entries.slice(0, limit).map((e) => (
        <article key={e.key} className="zs407-guard-card" data-testid="zs407-entry">
          <Change change={e} c={c} />
          <div>
            <button
              type="button"
              aria-expanded={opened === e.key}
              onClick={() => setOpened(opened === e.key ? undefined : e.key)}
            >
              {opened === e.key ? c.hide : c.open}
            </button>
          </div>
          {opened === e.key && <Evidence api={api} session={session} change={e} c={c} />}
        </article>
      ))}
      {busy && <p className="muted">{c.loading}</p>}
      {entries.length > limit ? (
        <button type="button" onClick={() => setLimit(limit + 20)}>
          {c.older}
        </button>
      ) : (
        !!state.older && (
          <button type="button" disabled={busy} onClick={() => void load(state.older)}>
            {c.older}
          </button>
        )
      )}
    </section>
  );
}

export function Zs407GuardLive({
  api,
  session,
  sweeps,
  watch,
}: {
  api: Api;
  session: Session;
  sweeps: Sweep[];
  watch: Zs407Watch;
}) {
  const c = useCopy();
  const { priorityHz } = zs407Scope(session);
  return (
    <>
      {watch.sessionId === session.id && <Alerts api={api} session={session} watch={watch} c={c} />}
      {priorityHz !== undefined && <Priority sweeps={sweeps} targetHz={priorityHz} c={c} />}
    </>
  );
}

export function Zs407GuardJournal({ api, session }: { api: Api; session: Session }) {
  return <Journal api={api} session={session} c={useCopy()} />;
}
