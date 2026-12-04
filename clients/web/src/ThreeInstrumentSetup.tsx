import { useState } from 'react';
import { hz, Modal } from './components';
import { t } from './i18n';
import { boardProfiles } from './rf-explorer';
import { useArchiveRead } from './RfExplorerOriginals';
import { buildDutySession, type DutyForm } from './three-instrument';
import type { Session } from './types';
import { message, type Desk } from './useDesk';

const initial: DutyForm = {
  name: '',
  room: '',
  site: '',
  receivePath: '',
  plan: 'crosscheck',
  tinyPort: '',
  rfPort: '',
  arPort: '',
  tinyStart: '100000000',
  tinyStop: '101110000',
  rfStart: '100000000',
  rfStop: '101110000',
  arFrequency: '100010000',
  board: 'expansion',
};
export const planLabel = (plan: unknown) =>
  t(plan === 'coverage_split' ? 'Split coverage' : 'Overlapping crosscheck');
export function ThreeInstrumentSetup({
  desk,
  close,
  created,
}: {
  desk: Desk;
  close: () => void;
  created: (session: Session) => void;
}) {
  const [form, setForm] = useState(initial),
    [review, setReview] = useState(false),
    [error, setError] = useState('');
  const ports = useArchiveRead<{ ports: string[] }>(
    desk.api,
    desk.capabilities?.features.serial_port_candidates === true ? '/serial-ports' : undefined,
  );
  const edit = (key: keyof DutyForm, value: string) => {
    setForm({ ...form, [key]: value });
    setError('');
  };
  const input = (key: keyof DutyForm, label: string, kind: 'port' | 'hz' | 'name') => (
    <label>
      {t(label)}
      <input
        value={form[key]}
        required={!['site', 'room', 'receivePath'].includes(key)}
        list={kind === 'port' ? 'three-ports' : undefined}
        inputMode={kind === 'hz' ? 'numeric' : undefined}
        pattern={kind === 'hz' ? '[0-9]+' : undefined}
        maxLength={kind === 'port' ? 1024 : kind === 'hz' ? 12 : 200}
        onChange={(e) => edit(key, e.target.value)}
      />
    </label>
  );
  const normalDetectorSelection = desk.capabilities?.features.rf_explorer_normal_selection === true;
  async function submit() {
    try {
      const body = buildDutySession(form, { normalDetectorSelection });
      if (!review) {
        setReview(true);
        return;
      }
      const result = await desk.run(
        'Create session',
        () => desk.api.post<Session>('/sessions', body),
        [],
      );
      if (result) {
        created(result);
        await desk.reloadSessions();
      }
    } catch (cause) {
      setError(message(cause));
    }
  }
  return (
    <Modal
      wide
      label="Prepare three instruments"
      close={() => {
        if (!desk.busy) close();
      }}
    >
      <h2>{t(review ? 'Review session' : 'Prepare three instruments')}</h2>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        {review ? (
          <>
            <h3>
              {form.name} · {planLabel(form.plan)}
            </h3>
            <dl className="status-list">
              <div>
                <dt>tinySA Ultra</dt>
                <dd>
                  {form.tinyPort} · {hz(+form.tinyStart)} – {hz(+form.tinyStop)} · RBW {hz(10000)}
                </dd>
              </div>
              <div>
                <dt>RF Explorer 3G Combo</dt>
                <dd>
                  {form.rfPort} · {hz(+form.rfStart)} – {hz(+form.rfStop)} ·{' '}
                  {t(boardProfiles[form.board].label)} ·{' '}
                  {t(
                    normalDetectorSelection
                      ? 'Normal detector requested by core'
                      : 'Select Normal on the analyzer before recording',
                  )}
                </dd>
              </div>
              <div>
                <dt>AR-DV1</dt>
                <dd>
                  {form.arPort} · FM · {hz(+form.arFrequency)} · {t('s_meter_count')}
                </dd>
              </div>
            </dl>
            <p>
              {t(
                'Creation saves a receive-only session. Start recording separately when the instruments are ready.',
              )}
            </p>
          </>
        ) : (
          <>
            <div className="form-grid">
              {input('name', 'Session name', 'name')}
              <label>
                {t('Survey plan')}
                <select value={form.plan} onChange={(e) => edit('plan', e.target.value)}>
                  <option value="crosscheck">{planLabel('crosscheck')}</option>
                  <option value="coverage_split">{planLabel('coverage_split')}</option>
                </select>
              </label>
            </div>
            {desk.capabilities?.features.room_visit_comparison === true && (
              <fieldset>
                <legend>{t('Room visit (optional)')}</legend>
                <div className="form-grid">
                  {input('site', 'Site', 'name')}
                  {input('room', 'Room', 'name')}
                  {input('receivePath', 'Antenna and receive path', 'name')}
                </div>
              </fieldset>
            )}
            <datalist id="three-ports">
              {ports?.value?.ports.map((port) => (
                <option key={port} value={port} />
              ))}
            </datalist>
            <fieldset>
              <legend>tinySA Ultra</legend>
              <div className="form-grid">
                {input('tinyPort', 'tinySA serial port', 'port')}
                {input('tinyStart', 'tinySA start (Hz)', 'hz')}
                {input('tinyStop', 'tinySA stop (Hz)', 'hz')}
              </div>
              <small>{t('One receive window · 2–290 points · 10 kHz spacing · 10 kHz RBW')}</small>
            </fieldset>
            <fieldset>
              <legend>RF Explorer 3G Combo</legend>
              <div className="form-grid">
                {input('rfPort', 'RF Explorer serial port', 'port')}
                <label>
                  {t('Expected SMA input')}
                  <select value={form.board} onChange={(e) => edit('board', e.target.value)}>
                    {Object.entries(boardProfiles).map(([id, p]) => (
                      <option key={id} value={id}>
                        {t(p.label)}
                      </option>
                    ))}
                  </select>
                </label>
                {input('rfStart', 'RF Explorer start (Hz)', 'hz')}
                {input('rfStop', 'RF Explorer stop (Hz)', 'hz')}
              </div>
              <small>
                {t('Survey grid')} · {hz(10000)} · {hz(boardProfiles[form.board].low)} –{' '}
                {hz(boardProfiles[form.board].high)}
              </small>
            </fieldset>
            <fieldset>
              <legend>AR-DV1 · FM</legend>
              <div className="form-grid">
                {input('arPort', 'AR-DV1 serial port', 'port')}
                {input('arFrequency', 'AR-DV1 frequency (Hz)', 'hz')}
              </div>
            </fieldset>
          </>
        )}
        {!!(error || desk.action.state === 'Error') && (
          <p role="alert">{t(error || desk.action.text)}</p>
        )}
        <div className="actions">
          <button className="primary" disabled={desk.busy}>
            {t(review ? 'Create session' : 'Review session')}
          </button>
          {review && (
            <button type="button" disabled={desk.busy} onClick={() => setReview(false)}>
              {t('Back')}
            </button>
          )}
          <button type="button" disabled={desk.busy} onClick={close}>
            {t('Cancel')}
          </button>
        </div>
      </form>
    </Modal>
  );
}
