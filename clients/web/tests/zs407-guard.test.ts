import { describe, expect, it } from 'vitest';
import {
  extractZs407GuardStatus,
  isZs407GuardSession,
  isZs407Session,
  makeZs407ReferenceId,
  zs407GuardSession,
} from '../src/zs407';
import type { Session, Sweep } from '../src/types';

describe('ZS407 Guard Wizard model & status parser', () => {
  it('builds a validated multi-window ZS407 Guard + Site Monitor session', () => {
    const ref = makeZs407ReferenceId();
    const req = zs407GuardSession({
      name: 'ZS407 Guard Office',
      analyzerPort: '/dev/cu.usbmodem123',
      startHz: 88_000_000,
      stopHz: 108_000_000,
      stepHz: 100_000,
      rbwHz: 30_000,
      ultra: false,
      learn: 4,
      marginDb: 15,
      siteEnabled: true,
      siteName: 'Office 301',
      reference: ref,
      reuse: false,
      rules: [
        {
          name: 'FM Limit',
          kind: 'immediate',
          start_hz: 88_000_000,
          stop_hz: 108_000_000,
          limit_dbm: -50,
        },
      ],
    });
    const session: Session = {
      ...req,
      id: 'guard-1',
      state: 'running',
      streams: [{ ...req.streams[0], id: 'st-1' }],
    };
    expect(isZs407Session(session)).toBe(true);
    expect(isZs407GuardSession(session)).toBe(true);
    expect(req.streams[0].settings.zs407_monitor).toEqual({
      version: 1,
      site: 'Office 301',
      reference: ref,
      reuse: false,
      rules: [
        {
          name: 'FM Limit',
          kind: 'immediate',
          start_hz: 88_000_000,
          stop_hz: 108_000_000,
          limit_dbm: -50,
        },
      ],
    });
  });

  it('rejects above-800MHz survey when Ultra is off', () => {
    expect(() =>
      zs407GuardSession({
        name: 'Wide',
        analyzerPort: 'COM4',
        startHz: 100_000,
        stopHz: 6_000_000_000,
        stepHz: 599_990,
        rbwHz: 850_000,
        ultra: false,
        learn: 12,
        marginDb: 15,
        siteEnabled: false,
        siteName: '',
        reference: makeZs407ReferenceId(),
        reuse: false,
        rules: [],
      }),
    ).toThrow(/Ultra/);
  });

  it('extracts learning, checking, and armed HUD status from sweep settings', () => {
    const learningSweep: Sweep = {
      id: 'sw-2',
      session_id: 'g',
      stream_id: 's',
      level_unit: 'dBm',
      interval: { started_at: '2026-12-19T12:00:00Z', ended_at: '2026-12-19T12:00:02Z' },
      frequencies_hz: [88_000_000, 108_000_000],
      levels: [-90, -92],
      settings: {
        scan_pass: 2,
        scan_index: 0,
        scan_total: 1,
        field_guard: { version: 1, learn: 4, completed: 2, armed: false, events: [] },
      },
    };
    const st1 = extractZs407GuardStatus(learningSweep);
    expect(st1?.phase).toBe('learning');
    expect(st1?.completed).toBe(2);
    expect(st1?.required).toBe(4);
    expect(st1?.armed).toBe(false);

    const armedSweep: Sweep = {
      ...learningSweep,
      id: 'sw-5',
      settings: {
        scan_pass: 5,
        smart_guard: {
          phase: 'armed',
          completed: 4,
          required: 4,
          reuse: false,
          events: [
            {
              id: 'e1',
              kind: 'rule',
              rule: 'FM Limit',
              frequency_hz: 101_900_000,
              level_dbm: -48.5,
            },
          ],
        },
      },
    };
    const st2 = extractZs407GuardStatus(armedSweep);
    expect(st2?.phase).toBe('armed');
    expect(st2?.armed).toBe(true);
    expect(st2?.recentEvents[0]).toMatchObject({
      kind: 'rule',
      rule: 'FM Limit',
      frequencyHz: 101_900_000,
      levelDbm: -48.5,
    });
  });
});
