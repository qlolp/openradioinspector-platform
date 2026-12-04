// @vitest-environment happy-dom
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { expect, it, vi } from 'vitest';
import { Api } from '../src/api';
import { PrivateBackupStatus } from '../src/PrivateBackupStatus';
import { setLocale } from '../src/i18n';

it('reads backup status on demand, distinguishes delivery from restoration and sends no commands', async () => {
  setLocale('en');
  const request = vi.fn(async () => ({
    contract: 'openradioinspector-platform',
    contract_version: 1,
    data: {
      configured: true,
      pending: 2,
      last_uploaded_utc: '2026-11-30T21:00:00Z',
      last_restored_utc: null,
      last_error: 'quota',
    },
  }));
  const element = document.createElement('div'),
    root = createRoot(element);
  try {
    await act(async () => root.render(<PrivateBackupStatus api={new Api({ request })} />));
    expect(request).not.toHaveBeenCalled();
    await act(async () => (element.querySelector('button') as HTMLButtonElement).click());
    expect(request).toHaveBeenCalledTimes(1);
    expect(request.mock.calls[0]).toMatchObject({
      0: '/api/v1/private-backup/status',
      1: undefined,
    });
    expect(element.textContent).toContain('2026-11-30');
    expect(element.textContent).toContain('No verified restore');
    expect(element.textContent).toContain('Google Drive storage is full');
  } finally {
    await act(async () => root.unmount());
  }
});

it('shows verified recovery on a clean machine before its first backup is configured', async () => {
  setLocale('en');
  const request = vi.fn(async () => ({
    contract: 'openradioinspector-platform',
    contract_version: 1,
    data: {
      configured: false,
      pending: 0,
      last_uploaded_utc: null,
      last_restored_utc: '2026-12-01T04:05:27.683220Z',
      last_error: null,
    },
  }));
  const element = document.createElement('div');
  const root = createRoot(element);
  try {
    await act(async () => root.render(<PrivateBackupStatus api={new Api({ request })} />));
    await act(async () => element.querySelector('button')!.click());
    expect(element.textContent).toContain('2026-12-01');
    expect(element.textContent).toContain('No verified upload');
    expect(element.textContent).toContain('Configure private backup on the archive node');
  } finally {
    await act(async () => root.unmount());
  }
});
