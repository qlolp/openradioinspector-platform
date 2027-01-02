import { expect, it } from 'vitest';
import { deviceErrorHint, looksLikeDeviceFailure } from '../src/device-errors';

it('maps permission and busy serial failures to recovery text', () => {
  expect(deviceErrorHint('Permission denied (os error 13)')).toMatch(/dialout|COM permissions/i);
  expect(deviceErrorHint('Resource busy (os error 16)')).toMatch(/busy/i);
  expect(deviceErrorHint('The system cannot find the file specified')).toMatch(/missing|Reconnect/i);
  expect(deviceErrorHint('Device I/O failed: timed out')).toMatch(/did not answer/i);
});

it('treats Linux os error 5 as I/O, not permission', () => {
  expect(deviceErrorHint('Input/output error (os error 5)')).toMatch(/did not answer/i);
  expect(deviceErrorHint('Access is denied (os error 5)')).toMatch(/dialout|COM permissions/i);
});

it('falls back to the shared USB/port checklist', () => {
  expect(deviceErrorHint('unexpected worker halt')).toMatch(/USB cable/i);
  expect(deviceErrorHint('')).toMatch(/USB cable/i);
});

it('detects technical device failures for hint display', () => {
  expect(looksLikeDeviceFailure('Permission denied opening /dev/ttyUSB0')).toBe(true);
  expect(looksLikeDeviceFailure('/dev/ttyAMA0')).toBe(true);
  expect(looksLikeDeviceFailure('failed on /dev/serial0')).toBe(true);
  expect(looksLikeDeviceFailure('Quiet reference ready')).toBe(false);
  expect(looksLikeDeviceFailure('Export report ready')).toBe(false);
  expect(looksLikeDeviceFailure('Unsupported transport mode')).toBe(false);
  expect(looksLikeDeviceFailure('Guard worker paused')).toBe(false);
});
