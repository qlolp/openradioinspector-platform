import { receiveSession, type ReceiveForm, ZS407_RECEIVE } from './api';
import type { Session } from './types';

export function zs407Session({
  name,
  analyzerPort,
  startHz,
  stopHz,
  points,
  rbwHz,
}: Pick<ReceiveForm, 'name' | 'analyzerPort' | 'startHz' | 'stopHz' | 'points' | 'rbwHz'>) {
  if (!name.trim() || new TextEncoder().encode(name.trim()).length > 200)
    throw Error('Enter a session name of up to 200 UTF-8 bytes.');
  // Reuse validation of conservative, single-window bounds. Deliberately
  // do not forward other settings (plans, pairing, simulator or control).
  const request = receiveSession({
    name: name.trim(),
    analyzerPort,
    startHz,
    stopHz,
    points,
    rbwHz,
    simulator: false,
    primarySource: 'tinysa',
    receiverPort: '',
    checkEvents: false,
    tinyGrid: false,
  });
  const stream = request.streams[0];
  stream.device = 'tinySA ULTRA+ ZS407';
  stream.settings.receive_profile = ZS407_RECEIVE;
  stream.settings.period_s = 0.05;
  return request;
}

export function isZs407Session(session: Session) {
  const stream = session.streams[0],
    settings = stream?.settings;
  return (
    session.streams.length === 1 &&
    !!session.id &&
    !!stream.id &&
    stream.role === 'spectrum_analyzer' &&
    stream.level_unit === 'dBm' &&
    settings?.adapter === 'tinysa-serial' &&
    settings.receive_profile === ZS407_RECEIVE &&
    !('scan_plan' in settings) &&
    !('monitoring_instrument_context' in settings)
  );
}
