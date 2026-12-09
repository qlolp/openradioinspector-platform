import { useEffect, useRef, useState } from 'react';
import type { Api } from './api';
import { hz, Modal, utc } from './components';
import { t } from './i18n';
import { encodePathSegment } from './wire';
import { useArchiveRead } from './RfExplorerOriginals';
import type { DutyEvidence } from './three-instrument';
import { message } from './useDesk';

type PeakSource = {
  role: string;
  phase: string;
  kind: 'sweep' | 'observation';
  session_id: string;
  stream_id: string;
  source_id: string;
  level?: number;
  level_unit: string;
  sample_counts?: { sweeps: number; flat: number } | null;
  local_excess_db?: number;
  flat_sweep?: boolean;
  interval: { started_at: string; ended_at: string };
};
type Check = {
  id: string;
  session_id: string;
  state: string;
  frequency_hz: number;
  sources: PeakSource[];
  errors: { role: string; message: string }[];
  changed: string[];
  wide_restored?: boolean;
  rf_restored?: boolean;
  rf_continued?: boolean;
  cancel_requested?: boolean;
  acquisition_timing?: { gap_us: number; midpoint_spread_us: number } | null;
  receiver_restored?: boolean;
  detail?: { session_id: string; stream_id: string; artifact: { id: string } };
};
const root = (sid: string, stream: string) =>
  '/sessions/' + encodePathSegment(sid) + '/streams/' + encodePathSegment(stream);
export function PeakCheck({
  api,
  session,
  evidence,
}: {
  api: Api;
  session: string;
  evidence?: DutyEvidence;
}) {
  const [check, setCheck] = useState<Check>(),
    [pending, setPending] = useState(false),
    [error, setError] = useState(''),
    [original, setOriginal] = useState<string>();
  const scopeGen = useRef(0);
  const raw = useArchiveRead<unknown>(api, original, 0);
  const path = '/sessions/' + encodePathSegment(session) + '/peak-checks';
  useEffect(() => {
    scopeGen.current += 1;
    setCheck(undefined);
    setPending(false);
    setError('');
    setOriginal(undefined);
  }, [api, session]);
  useEffect(() => {
    if (check?.state !== 'running' || check.session_id !== session) return;
    const gen = scopeGen.current;
    const abort = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = await api.get<Check>(path + '/' + encodePathSegment(check.id), abort.signal);
        if (next.session_id !== session || next.id !== check.id)
          throw Error(t('Unexpected peak check'));
        if (!abort.signal.aborted && scopeGen.current === gen) {
          setCheck(next);
          setError('');
        }
      } catch (e) {
        if (!abort.signal.aborted && scopeGen.current === gen) setError(message(e));
      }
      if (!abort.signal.aborted && scopeGen.current === gen)
        timer = setTimeout(() => void poll(), 1200);
    };
    timer = setTimeout(() => void poll(), 500);
    return () => {
      abort.abort();
      clearTimeout(timer);
    };
  }, [api, path, session, check?.id, check?.session_id, check?.state]);
  async function start() {
    if (!evidence?.frequency_hz || pending) return;
    const gen = scopeGen.current;
    setPending(true);
    setError('');
    setOriginal(undefined);
    try {
      const next = await api.post<Check>(path, {
        at: evidence.as_of,
        frequency_hz: evidence.frequency_hz,
      });
      if (scopeGen.current !== gen) return;
      if (next.session_id !== session || next.frequency_hz !== evidence.frequency_hz)
        throw Error(t('Unexpected peak check'));
      setCheck(next);
    } catch (e) {
      if (scopeGen.current === gen) setError(message(e));
    } finally {
      if (scopeGen.current === gen) setPending(false);
    }
  }
  return (
    <div>
      <button
        disabled={pending || check?.state === 'running' || !evidence?.frequency_hz}
        onClick={() => void start()}
      >
        {t('Verify peak')}
      </button>
      {check?.state === 'running' && (
        <button
          disabled={check.cancel_requested}
          onClick={async () => {
            const gen = scopeGen.current;
            try {
              const next = await api.post<Check>(
                path + '/' + encodePathSegment(check.id) + '/cancel',
                {},
              );
              if (scopeGen.current === gen) setCheck(next);
            } catch (e) {
              if (scopeGen.current === gen) setError(message(e));
            }
          }}
        >
          {t('Cancel check')}
        </button>
      )}
      {error && <p role="alert">{error}</p>}
      {check && (
        <section aria-live="polite">
          <strong>
            {hz(check.frequency_hz)} ·{' '}
            {t(
              check.state === 'running'
                ? 'Checking receivers'
                : check.state === 'complete'
                  ? 'Check complete'
                  : check.state === 'cancelled'
                    ? 'Check cancelled'
                    : 'Partial check',
            )}
          </strong>
          <p>
            {t(check.changed.length ? 'Window position changed' : 'Same window')} ·{' '}
            {t('Per-bin time unknown')}
          </p>
          {check.acquisition_timing && (
            <p>
              {t('Gap between acquisition intervals')}{' '}
              {(check.acquisition_timing.gap_us / 1000).toFixed(3)} {t('ms')} ·{' '}
              {t('Spread of interval midpoints')}{' '}
              {(check.acquisition_timing.midpoint_spread_us / 1000).toFixed(3)} {t('ms')}
            </p>
          )}
          {check.rf_continued && <p>{t('RF survey continued')}</p>}
          {check.sources.map((s) => (
            <div key={s.phase + s.source_id}>
              {s.role} · {t(s.phase)} · {utc(s.interval.started_at)} – {utc(s.interval.ended_at)} ·{' '}
              {s.level ?? '—'} {s.level_unit}
              {s.local_excess_db != null && (
                <>
                  {' '}
                  · {t('Above neighbours')} {s.local_excess_db.toFixed(1)} dB
                </>
              )}
              {s.sample_counts && (
                <>
                  {' '}
                  · {t('Sweeps')} {s.sample_counts.sweeps} · {t('Flat sweeps')}{' '}
                  {s.sample_counts.flat}
                </>
              )}
              {s.flat_sweep === true && <> · {t('Flat sweep')}</>}{' '}
              <button
                onClick={() =>
                  setOriginal(
                    root(s.session_id, s.stream_id) +
                      '/duty-source/' +
                      s.kind +
                      '/' +
                      encodePathSegment(s.source_id),
                  )
                }
              >
                {t('Open original')}
              </button>
            </div>
          ))}
          {check.detail && (
            <button
              onClick={() => {
                const d = check.detail!;
                setOriginal(
                  root(d.session_id, d.stream_id) +
                    '/instrument/artifacts/' +
                    encodePathSegment(d.artifact.id) +
                    '/json',
                );
              }}
            >
              {t('Open narrow sweep')}
            </button>
          )}
          {check.errors.map((e, i) => (
            <p key={i}>
              {e.role} · {e.message}
            </p>
          ))}
          {check.state !== 'running' && (
            <p>
              {t('Verified return')} · tinySA {check.wide_restored ? '✓' : '—'} · RF Explorer{' '}
              {check.rf_restored ? '✓' : check.rf_continued ? t('RF survey continued') : '—'} ·
              AR-DV1 {check.receiver_restored ? '✓' : '—'}
            </p>
          )}
        </section>
      )}
      {original && (
        <Modal wide label="Open original" close={() => setOriginal(undefined)}>
          <pre>
            {raw?.error ?? (raw?.value ? JSON.stringify(raw.value, null, 2) : t('Loading'))}
          </pre>
        </Modal>
      )}
    </div>
  );
}
