import { useCallback, useEffect, useRef, useState } from 'react';
import type { Api } from './api';
import type { Session } from './types';
import { message } from './useDesk';
import {
  acknowledgeZs407,
  applyZs407Changes,
  followZs407,
  readZs407Journal,
  zs407Scope,
  zs407Watermark,
  type Zs407Change,
  type Zs407Episode,
  type Zs407Scope,
} from './zs407-guard';

const POLL_MS = 2000;
const SOUND_KEY = 'ori-zs407-sound';
const NOTIFY_KEY = 'ori-zs407-notify';

const stored = (key: string) => {
  try {
    return localStorage.getItem(key) === '1';
  } catch {
    return false;
  }
};
const store = (key: string, on: boolean) => {
  try {
    localStorage.setItem(key, on ? '1' : '0');
  } catch {
    /* Preferences are optional. */
  }
};
const canNotify = () => typeof Notification !== 'undefined';

export interface Zs407Watch {
  sessionId?: string;
  live: boolean;
  episodes: Zs407Episode[];
  error?: string;
  gap: boolean;
  skipped: number;
  acknowledge: (seen: Zs407Episode[]) => void;
  sound: boolean;
  setSound: (on: boolean) => void;
  notify: boolean;
  notifyAvailable: boolean;
  notifyDenied: boolean;
  setNotify: (on: boolean) => void;
}

interface Feed {
  sessionId?: string;
  episodes: Zs407Episode[];
  error?: string;
  gap: boolean;
  skipped: number;
}
const empty: Feed = { episodes: [], gap: false, skipped: 0 };

/**
 * Follows the running guard session independently of the dialog. History read
 * on attach is silent, except for a session this client has just started.
 */
export function useZs407Watch(
  api: Api,
  session: Session | undefined,
  freshId: string | undefined,
  describe: (c: Zs407Change) => { title: string; body: string },
): Zs407Watch {
  const [feed, setFeed] = useState<Feed>(empty);
  const [sound, setSoundState] = useState(() => stored(SOUND_KEY));
  const [notify, setNotifyState] = useState(
    () => stored(NOTIFY_KEY) && canNotify() && Notification.permission === 'granted',
  );
  const [notifyDenied, setNotifyDenied] = useState(false);
  const audio = useRef<AudioContext | undefined>(undefined);
  const options = useRef({ sound, notify, describe });
  options.current = { sound, notify, describe };
  const current = useRef<Feed>(empty);
  const commit = useCallback((next: Feed) => {
    current.current = next;
    setFeed(next);
  }, []);

  const unlockAudio = () => {
    try {
      audio.current ??= new AudioContext();
      void audio.current.resume().catch(() => {});
    } catch {
      /* Audio cue is optional. */
    }
  };
  useEffect(() => {
    if (!sound) return;
    // Browsers allow audio only after a user gesture.
    window.addEventListener('pointerdown', unlockAudio);
    window.addEventListener('keydown', unlockAudio);
    return () => {
      window.removeEventListener('pointerdown', unlockAudio);
      window.removeEventListener('keydown', unlockAudio);
    };
  }, [sound]);
  useEffect(
    () => () => {
      void audio.current?.close().catch(() => {});
      audio.current = undefined;
    },
    [],
  );

  const announce = useCallback((cues: Zs407Change[]) => {
    if (!cues.length) return;
    const { sound, notify, describe } = options.current;
    const ctx = audio.current;
    if (sound && ctx) {
      try {
        const osc = ctx.createOscillator(),
          gain = ctx.createGain();
        osc.frequency.value = 880;
        gain.gain.value = 0.08;
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start();
        osc.stop(ctx.currentTime + 0.2);
      } catch {
        /* Audio cue is optional. */
      }
    }
    if (
      notify &&
      canNotify() &&
      Notification.permission === 'granted' &&
      (document.hidden || !document.hasFocus())
    ) {
      try {
        const { title, body } = describe(cues.find((c) => c.severity === 'alarm') ?? cues[0]);
        const n = new Notification(title, { body, tag: 'ori-zs407-guard' });
        n.onclick = () => {
          window.focus();
          n.close();
        };
      } catch {
        /* Some mobile browsers reject the constructor. */
      }
    }
  }, []);

  const scope = session && zs407Scope(session);
  const sessionId = scope?.sessionId,
    streamId = scope?.streamId,
    journal = scope?.journal;
  const stopped = useRef(false);
  const wake = useRef<(() => void) | undefined>(undefined);
  const freshRef = useRef(freshId);
  freshRef.current = freshId;

  // The effect outlives a stop so that the final events are still read.
  const [held, setHeld] = useState<Zs407Scope>();
  if (scope && (held?.sessionId !== scope.sessionId || held.streamId !== scope.streamId))
    setHeld(scope);
  const watchedId = held?.sessionId,
    watchedStream = held?.streamId,
    watchedJournal = held?.journal;
  useEffect(() => {
    const sessionId = watchedId,
      streamId = watchedStream,
      journal = watchedJournal;
    // Keep the cards of a stopped session reviewable.
    if (!sessionId || !streamId || !journal) return;
    const scope = { sessionId, streamId, journal };
    stopped.current = false;
    const fresh = sessionId === freshRef.current;
    const controller = new AbortController();
    const { signal } = controller;
    let cursor: number | undefined;
    let timer: ReturnType<typeof setTimeout>;
    commit({ ...empty, sessionId });
    const own = (changes: Zs407Change[]) => changes.filter((c) => c.journal === journal);
    let running = false;
    async function tick() {
      running = true;
      const last = stopped.current;
      try {
        const top = await zs407Watermark(api, signal);
        if (signal.aborted) return;
        if (cursor === undefined || top < cursor) {
          const page = await readZs407Journal(api, scope, top, signal, 8);
          if (signal.aborted) return;
          const { episodes, cues } = applyZs407Changes([], own(page.changes.reverse()));
          if (fresh && cursor === undefined) announce(cues);
          cursor = top;
          commit({ ...empty, sessionId, episodes, skipped: page.skipped });
        } else if (top > cursor) {
          const page = await followZs407(api, scope, cursor, top, signal);
          if (signal.aborted) return;
          const prev = current.current;
          const { episodes, cues } = applyZs407Changes(prev.episodes, own(page.changes));
          cursor = top;
          announce(cues);
          commit({
            sessionId,
            episodes,
            gap: prev.gap || page.gap,
            skipped: prev.skipped + page.skipped,
          });
        } else if (current.current.error) {
          commit({ ...current.current, error: undefined });
        }
      } catch (e) {
        if (signal.aborted) return;
        commit({ ...current.current, error: message(e) });
      }
      running = false;
      // After a stop, one more full read picks up the final events.
      if (last && !current.current.error) return;
      timer = setTimeout(tick, stopped.current && !last ? 0 : POLL_MS);
    }
    wake.current = () => {
      if (running) return;
      clearTimeout(timer);
      void tick();
    };
    void tick();
    return () => {
      controller.abort();
      clearTimeout(timer);
      wake.current = undefined;
    };
  }, [api, watchedId, watchedStream, watchedJournal, commit, announce]);

  useEffect(() => {
    if (sessionId || !wake.current) return;
    stopped.current = true;
    wake.current();
  }, [sessionId]);

  const acknowledge = useCallback(
    (seen: Zs407Episode[]) =>
      commit({ ...current.current, episodes: acknowledgeZs407(current.current.episodes, seen) }),
    [commit],
  );

  return {
    ...feed,
    live: !!sessionId && feed.sessionId === sessionId,
    acknowledge,
    sound,
    setSound: (on) => {
      if (on) unlockAudio();
      store(SOUND_KEY, on);
      setSoundState(on);
    },
    notify,
    notifyAvailable: canNotify(),
    notifyDenied,
    setNotify: (on) => {
      setNotifyDenied(false);
      const apply = (value: boolean) => {
        store(NOTIFY_KEY, value);
        setNotifyState(value);
      };
      if (!on || !canNotify()) return apply(false);
      // Permission is requested only after an explicit action.
      Promise.resolve()
        .then(() => Notification.requestPermission())
        .then(
          (result) => {
            apply(result === 'granted');
            setNotifyDenied(result !== 'granted');
          },
          () => setNotifyDenied(true),
        );
    },
  };
}
