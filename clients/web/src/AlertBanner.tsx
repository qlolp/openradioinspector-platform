import { useEffect, useRef, useState } from 'react';
import { hz, titleCase, utc } from './components';
import { t } from './i18n';
import { isUnauthorizedCandidate, newestUnauthorizedIds, sortEventsForGuard } from './signal-id';
import type { MonitoringEvent } from './types';

export function AlertBanner({
  events,
  soundEnabled,
  onOpen,
  onAck,
}: {
  events: readonly MonitoringEvent[];
  soundEnabled: boolean;
  onOpen: (event: MonitoringEvent) => void;
  onAck: (ids: string[]) => void;
}) {
  const seen = useRef(new Set<string>());
  const primed = useRef(false);
  const [alertIds, setAlertIds] = useState<string[]>([]);
  const [flash, setFlash] = useState(false);

  useEffect(() => {
    const current = new Set(events.map((event) => event.id));
    if (!primed.current) {
      seen.current = current;
      primed.current = true;
      return;
    }
    const fresh = newestUnauthorizedIds(seen.current, events);
    for (const id of current) seen.current.add(id);
    if (!fresh.length) return;
    setAlertIds((previous) =>
      [...fresh, ...previous.filter((id) => !fresh.includes(id))].slice(0, 8),
    );
    setFlash(true);
    if (soundEnabled) {
      try {
        const context = new AudioContext();
        const oscillator = context.createOscillator();
        const gain = context.createGain();
        oscillator.type = 'square';
        oscillator.frequency.value = 880;
        gain.gain.value = 0.04;
        oscillator.connect(gain);
        gain.connect(context.destination);
        oscillator.start();
        oscillator.stop(context.currentTime + 0.12);
        void context.close();
      } catch {
        /* Audio cue is optional. */
      }
    }
    const timer = window.setTimeout(() => setFlash(false), 1600);
    return () => window.clearTimeout(timer);
  }, [events, soundEnabled]);

  const byId = new Map(events.map((event) => [event.id, event]));
  const active = alertIds
    .map((id) => byId.get(id))
    .filter((event): event is MonitoringEvent => !!event && isUnauthorizedCandidate(event));
  if (!active.length) return null;
  const primary = sortEventsForGuard(active)[0];

  return (
    <div
      className={'alert-banner' + (flash ? ' alert-banner-flash' : '')}
      role="status"
      aria-live="assertive"
      data-testid="unknown-alert-banner"
    >
      <div>
        <small>{t('UNAUTHORIZED ON SITE')}</small>
        <strong className="mono">{hz(primary.center_frequency_hz)}</strong>
        <span>
          {titleCase(primary.kind)} · {utc(primary.last_seen)} · {active.length}
          {' ' + t('open alert(s)')}
        </span>
        <p className="muted">
          {t(
            'New deviation outside the allowed catalog. This is not an automatic bug or implant verdict.',
          )}
        </p>
      </div>
      <div className="actions">
        <button className="primary" onClick={() => onOpen(primary)}>
          {t('Open alert')}
        </button>
        <button
          onClick={() => {
            onAck(active.map((event) => event.id));
            setAlertIds([]);
          }}
        >
          {t('Dismiss banner')}
        </button>
      </div>
    </div>
  );
}
