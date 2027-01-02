import { useEffect, useRef, useState } from 'react';
import type { Api } from './api';
import { utc } from './components';
import { useLocale } from './i18n';
import {
  POLL_MS,
  message,
  policyPatch,
  policyStatus,
  policyStreams,
  policyText,
  sessionEnded,
  sessionPath,
  streamName,
  type PolicySpec,
  type PolicyStatus,
  type PolicyValue,
} from './investigation-queue';
import { label, t } from './investigations-text';
import type { Session } from './types';

export function InvestigationPolicy({
  api,
  session,
  spec,
}: {
  api: Api;
  session: Session;
  spec: PolicySpec;
}) {
  const locale = useLocale();
  const [status, setStatus] = useState<PolicyStatus>();
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [readError, setReadError] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [revision, setRevision] = useState(0);
  const writing = useRef(false);
  const path = sessionPath(session.id, `automatic-${spec.kind}`);

  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const next = policyStatus(await api.get(path, controller.signal));
        if (!controller.signal.aborted && !writing.current) {
          setStatus(next);
          setReadError('');
        }
      } catch (failure) {
        if (!controller.signal.aborted) setReadError(message(failure));
      }
      if (!controller.signal.aborted) timer = setTimeout(poll, POLL_MS);
    };
    void poll();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [api, path, revision]);

  const send = async (body: Record<string, PolicyValue>, clearDraft: boolean) => {
    if (writing.current) return;
    writing.current = true;
    setBusy(true);
    setError('');
    setConfirming(false);
    try {
      setStatus(policyStatus(await api.post(path, body)));
      setReadError('');
      if (clearDraft) setDraft({});
    } catch (failure) {
      setError(message(failure));
    } finally {
      writing.current = false;
      setBusy(false);
      setRevision((value) => value + 1);
    }
  };

  const title = label(spec.kind, locale);
  const { patch, invalid } = policyPatch(spec, draft);
  const dirty = Object.keys(draft).length > 0;
  const streams = policyStreams(spec, session);
  const enabled = status?.policy.enabled === true;
  const blocked = busy || invalid.length > 0;
  const runtime = status?.runtime ?? {};

  return (
    <article className="inv-card" aria-label={title}>
      <div className="inv-row inv-head">
        <h4>{title}</h4>
        {status && (
          <span className={enabled ? 'inv-tag on' : 'inv-tag'}>{enabled ? t('On') : t('Off')}</span>
        )}
      </div>
      <p className="inv-note">{label(`${spec.kind}_hint`, locale)}</p>
      {readError && (
        <p className="inv-error" role="alert">
          {t('Could not refresh: {error}', { error: readError })}
        </p>
      )}
      {!status && !readError && <p className="inv-note">{t('Loading…')}</p>}
      {status && (
        <>
          <div className="inv-fields">
            {spec.fields.map((field) => {
              const value = draft[field.key] ?? policyText(status.policy[field.key]);
              const edit = (text: string) => {
                setConfirming(false);
                setDraft((old) => ({ ...old, [field.key]: text }));
              };
              const name = label(field.key, locale);
              switch (field.kind) {
                case 'stream':
                  return (
                    <label key={field.key}>
                      {name}
                      <select
                        value={value}
                        disabled={busy}
                        onChange={(event) => edit(event.target.value)}
                      >
                        <option value="">{t('All suitable streams')}</option>
                        {streams.map((stream) => (
                          <option key={stream.id} value={stream.id}>
                            {streamName(session, stream.id)}
                          </option>
                        ))}
                      </select>
                    </label>
                  );
                case 'number': {
                  const wrong = invalid.includes(field.key);
                  return (
                    <label key={field.key}>
                      {name}
                      <input
                        inputMode="decimal"
                        value={value}
                        disabled={busy}
                        aria-invalid={wrong}
                        onChange={(event) => edit(event.target.value)}
                      />
                      {wrong && (
                        <small className="inv-error">
                          {t(
                            field.integer ? 'Allowed: whole {min}…{max}' : 'Allowed: {min}…{max}',
                            {
                              min: field.min,
                              max: field.max,
                            },
                          )}
                        </small>
                      )}
                    </label>
                  );
                }
                default: {
                  const never: never = field;
                  return never;
                }
              }
            })}
          </div>
          {streams.length === 0 && (
            <p className="inv-note">{t('No suitable stream in this session.')}</p>
          )}
          {confirming && !enabled && (
            <p className="inv-warning">{t('The core will tune receivers without asking.')}</p>
          )}
          <div className="inv-row">
            {enabled ? (
              <button disabled={busy} onClick={() => void send({ enabled: false }, false)}>
                {t('Disable')}
              </button>
            ) : (
              <button
                className="primary"
                disabled={blocked || streams.length === 0 || sessionEnded(session)}
                onClick={() =>
                  spec.confirm && !confirming
                    ? setConfirming(true)
                    : void send({ ...patch, enabled: true }, true)
                }
              >
                {confirming ? t('Confirm enabling') : t('Enable')}
              </button>
            )}
            {confirming && !enabled && (
              <button onClick={() => setConfirming(false)}>{t('Back')}</button>
            )}
            {dirty && (
              <>
                <button disabled={blocked} onClick={() => void send(patch, true)}>
                  {t('Apply settings')}
                </button>
                <button
                  disabled={busy}
                  onClick={() => {
                    setDraft({});
                    setConfirming(false);
                  }}
                >
                  {t('Reset edits')}
                </button>
              </>
            )}
          </div>
          {error && (
            <p className="inv-error" role="alert">
              {error}
            </p>
          )}
          <dl className="inv-stats">
            <div>
              <dt>{t('Last run')}</dt>
              <dd>
                {label(policyText(runtime.last_result), locale)}
                {typeof runtime.last_run_at === 'string' && ` · ${utc(runtime.last_run_at)}`}
              </dd>
            </div>
            {spec.counters.map((key) => (
              <div key={key}>
                <dt>{label(key, locale)}</dt>
                <dd>{policyText(runtime[key]) || '0'}</dd>
              </div>
            ))}
          </dl>
          {typeof runtime.last_error === 'string' && runtime.last_error && (
            <p className="inv-error">{runtime.last_error}</p>
          )}
        </>
      )}
    </article>
  );
}
