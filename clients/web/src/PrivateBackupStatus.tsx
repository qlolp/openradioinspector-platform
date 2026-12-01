import { useEffect, useState } from 'react';
import type { Api } from './api';
import { utc } from './components';
import { t } from './i18n';

interface BackupStatus {
  configured: boolean;
  pending: number;
  last_uploaded_utc: string | null;
  last_restored_utc: string | null;
  last_error: string | null;
}

const issues: Record<string, string> = {
  authorization: 'Google Drive authorization needs renewal',
  quota: 'Google Drive storage is full',
  network: 'Waiting for a connection to Google Drive',
  source: 'The source archive could not be read',
  encryption: 'Check the archive encryption configuration',
  integrity: 'The archive verification failed',
  storage: 'Check the free space on the archive node',
};

export function PrivateBackupStatus({ api }: { api: Api }) {
  const [open, setOpen] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [receipt, setReceipt] = useState<{ owner: Api; value: BackupStatus | null }>();
  useEffect(() => {
    if (!open) return;
    const controller = new AbortController();
    void api.get<BackupStatus>('/private-backup/status', controller.signal).then(
      (value) => {
        if (!controller.signal.aborted) setReceipt({ owner: api, value });
      },
      () => {
        if (!controller.signal.aborted) setReceipt({ owner: api, value: null });
      },
    );
    return () => controller.abort();
  }, [api, open, refresh]);
  const value = receipt?.owner === api ? receipt.value : undefined;
  return (
    <section aria-label={t('Private Google Drive backup')}>
      <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {t('Private Google Drive backup')}
      </button>
      {open && (
        <div aria-live="polite">
          {value === undefined ? (
            <p>{t('Loading backup status')}</p>
          ) : value === null ? (
            <p>{t('Backup status is unavailable on this node')}</p>
          ) : !value.configured ? (
            <p>{t('Configure private backup on the archive node')}</p>
          ) : (
            <>
              <dl>
                <dt>{t('Last verified upload')}</dt>
                <dd>
                  {value.last_uploaded_utc ? utc(value.last_uploaded_utc) : t('No verified upload')}
                </dd>
                <dt>{t('Last verified restore')}</dt>
                <dd>
                  {value.last_restored_utc
                    ? utc(value.last_restored_utc)
                    : t('No verified restore')}
                </dd>
                <dt>{t('Snapshots waiting to upload')}</dt>
                <dd>{value.pending}</dd>
              </dl>
              {value.last_error && (
                <p>{t(issues[value.last_error] ?? 'Check backup status on the archive node')}</p>
              )}
            </>
          )}
          <button
            type="button"
            onClick={() => {
              setReceipt(undefined);
              setRefresh((n) => n + 1);
            }}
          >
            {t('Refresh backup status')}
          </button>
        </div>
      )}
    </section>
  );
}
