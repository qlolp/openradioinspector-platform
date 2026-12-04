import { t, getLocale } from './i18n';
import { normalizeUTC } from './wire';
import { useEffect, useRef, useState, type ReactNode } from 'react';

export const hz = (value?: number | bigint | null) =>
  value == null
    ? '—'
    : value.toLocaleString(getLocale() === 'ru' ? 'ru-RU' : 'en-US') + ' ' + t('Hz');
export function FrequencyCursor({
  hz: frequency,
  low,
  high,
}: {
  hz?: number | null;
  low: number;
  high: number;
}) {
  if (
    frequency == null ||
    !Number.isFinite(low) ||
    high <= low ||
    frequency < low ||
    frequency > high
  )
    return null;
  return (
    <span className="frequency-cursor" aria-hidden="true">
      <i
        data-cursor-hz={frequency}
        style={{ left: ((frequency - low) / (high - low)) * 100 + '%' }}
      />
    </span>
  );
}
export const utc = (value?: string) => {
  if (!value) return '—';
  try {
    return normalizeUTC(value).replace('T', ' ').replace('Z', ' UTC');
  } catch {
    return t('Invalid UTC time');
  }
};
/** Repaint idle ages each second and use the actual clock on every source update. */
export function useMeasurementTime() {
  const [, setSecond] = useState(0);
  useEffect(() => {
    const timer = setInterval(() => setSecond((value) => value + 1), 1000);
    return () => clearInterval(timer);
  }, []);
  return Date.now();
}
export const titleCase = (value?: string) =>
  t(value ? value.replaceAll('_', ' ').replace(/^./, (c) => c.toUpperCase()) : 'Unknown');
export function Modal({
  label,
  close,
  wide,
  children,
}: {
  label: string;
  close: () => void;
  wide?: boolean;
  children: ReactNode;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  useEffect(() => {
    const previous = document.activeElement as HTMLElement | null;
    ref.current?.showModal();
    return () => {
      ref.current?.close();
      previous?.focus();
    };
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label={t(label)}
      className={wide ? 'modal wide' : 'modal'}
      onCancel={(event) => {
        event.preventDefault();
        close();
      }}
    >
      {children}
    </dialog>
  );
}
export function Panel({
  title,
  eyebrow,
  aside,
  children,
  className = '',
}: {
  title: string;
  eyebrow?: string;
  aside?: ReactNode;
  children: ReactNode;
  className?: string;
}) {
  return (
    <section className={'panel ' + className}>
      <div className="panel-heading">
        <div>
          {eyebrow && <div className="eyebrow">{t(eyebrow)}</div>}
          <h2>{t(title)}</h2>
        </div>
        {aside}
      </div>
      {children}
    </section>
  );
}
