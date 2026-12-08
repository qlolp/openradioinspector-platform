import { useEffect, useState } from 'react';
import { readNodeWorkers, type Api } from './api';
import { titleCase } from './components';
import { t, useLocale } from './i18n';
import type { NodeWorkerSummary } from './types';

function formatStates(states: Record<string, number>): string {
  const entries = Object.entries(states)
    .filter(([, count]) => count > 0)
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0));
  if (!entries.length) return t('No active worker');
  return entries.map(([state, count]) => `${t(titleCase(state))} ${count}`).join(' · ');
}

export function NodeWorkerStatus({ api }: { api: Api }) {
  useLocale();
  const [open, setOpen] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [receipt, setReceipt] = useState<
    { owner: Api; ok: true; summary: NodeWorkerSummary } | { owner: Api; ok: false; error: string }
  >();

  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void readNodeWorkers(api, controller.signal).then(
      (summary) => {
        if (!controller.signal.aborted) setReceipt({ owner: api, ok: true, summary });
      },
      (reason) => {
        if (!controller.signal.aborted) {
          const message = reason instanceof Error ? reason.message : String(reason);
          setReceipt({ owner: api, ok: false, error: message || 'Unavailable' });
        }
      },
    );
    return () => controller.abort();
  }, [api, open, refresh]);

  const current = receipt?.owner === api ? receipt : undefined;

  return (
    <section className="node-worker-status" aria-label={t('Node worker summary')}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {t('Node worker summary')}
      </button>
      {open && (
        <div aria-live="polite">
          {current === undefined ? (
            <p>{t('Loading node worker summary')}</p>
          ) : !current.ok ? (
            <p className="error-text">{t(current.error)}</p>
          ) : current.summary.kind === 'counts' ? (
            <>
              <p className="muted">
                {t('Showing bounded node aggregate (>1000 archived sessions)')}
              </p>
              <dl className="status-list">
                <div>
                  <dt>{t('Active node workers')}</dt>
                  <dd>
                    {current.summary.counts.alive} / {current.summary.counts.workers}
                  </dd>
                </div>
                <div>
                  <dt>{t('Archived sessions on node')}</dt>
                  <dd>{current.summary.counts.sessions}</dd>
                </div>
                <div>
                  <dt>{t('Workers by state')}</dt>
                  <dd>{formatStates(current.summary.counts.states)}</dd>
                </div>
              </dl>
            </>
          ) : (
            (() => {
              const { workers } = current.summary;
              const alive = workers.filter((worker) => worker.alive).length;
              const states: Record<string, number> = {};
              for (const worker of workers) {
                states[worker.state] = (states[worker.state] ?? 0) + 1;
              }
              return (
                <dl className="status-list">
                  <div>
                    <dt>{t('Active node workers')}</dt>
                    <dd>
                      {alive} / {workers.length}
                    </dd>
                  </div>
                  <div>
                    <dt>{t('Workers by state')}</dt>
                    <dd>{formatStates(states)}</dd>
                  </div>
                </dl>
              );
            })()
          )}
          <button
            type="button"
            onClick={() => {
              setReceipt(undefined);
              setRefresh((n) => n + 1);
            }}
          >
            {t('Refresh worker summary')}
          </button>
        </div>
      )}
    </section>
  );
}
