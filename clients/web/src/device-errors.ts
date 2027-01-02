/** Map raw serial/device failures to first-duty recovery text for operators. */

const HINTS: ReadonlyArray<readonly [RegExp, string]> = [
  [
    // Windows ACCESS_DENIED is "os error 5" with "Access is denied"; Linux EIO is also
    // "os error 5" but with "Input/output error" and must not match this permission hint.
    /permission denied|access is denied|os error 13|\beacces\b/i,
    'The node cannot open this serial port. Check cable ownership, dialout/COM permissions, and that no other program holds the port.',
  ],
  [
    /resource busy|sharing violation|os error 16|os error 32|already in use|exclusive access/i,
    'The selected serial port is busy. Close the other program or stop the conflicting worker, then refresh ports and retry.',
  ],
  [
    /no such file|cannot find the file|os error 2|system cannot find|does not exist/i,
    'The assigned serial port is missing. Reconnect the instrument USB cable, refresh the node port list, and enter the new path.',
  ],
  [
    /explicit serial|serial path required|two distinct explicit serial/i,
    'Enter a physical serial port on the selected node for each instrument.',
  ],
  [
    /timeout|timed out|i\/o error|device i\/o|broken pipe|input\/output error|os error 5/i,
    'The instrument did not answer on this port. Check power, the USB data cable, and that the port matches the connected device.',
  ],
];

const DEFAULT_HINT =
  'Check the USB cable, assigned serial port and exclusive access on the node. Restore the connection and recheck status.';

/** Operator recovery text for a device/port failure message. */
export function deviceErrorHint(raw: string | undefined | null): string {
  const text = (raw ?? '').trim();
  if (!text) return DEFAULT_HINT;
  for (const [pattern, hint] of HINTS) {
    if (pattern.test(text)) return hint;
  }
  return DEFAULT_HINT;
}

/** True when the message looks like a technical serial/device failure. */
export function looksLikeDeviceFailure(raw: string | undefined | null): boolean {
  const text = (raw ?? '').trim();
  if (!text) return false;
  if (HINTS.some(([pattern]) => pattern.test(text))) return true;
  // Keep word boundaries so "report"/"transport"/"unsupported" do not match "port".
  // /dev/tty* and /dev/serial* must not require \b before '/', because '/' is non-word
  // (so \b fails at start-of-string and after a space).
  return /(?:\b(?:serial(?:\s+port)?|com\d+|tty(?:usb|acm|s)\d*|usb(?:[\s-]serial)?|instrument|adapter)\b|\/dev\/(?:tty|serial)[\w.-]*)/i.test(
    text,
  );
}
