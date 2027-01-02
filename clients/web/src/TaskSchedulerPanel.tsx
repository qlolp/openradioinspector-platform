import { useCallback, useEffect, useState } from 'react';
import type { Api } from './api';
import { normalizeOptionalUtcInput } from './ArchiveBaselinePanel';
import { useOpsText } from './archive-ops-i18n';
import { Panel, utc } from './components';
import { encodePathSegment } from './wire';

export const QUEUED_TASK_STATUS = 'В очереди на выполнение';

const ERROR_OUTCOMES = new Set([
  'файл задания (на сканирование частот) не найден',
  'аварийное завершение приложения',
]);

const WARNING_OUTCOMES = new Set([
  'принудительно завершено оператором',
  'принудительно завершено другой задачей',
]);

export interface TaskSchedulerStatus {
  enabled: boolean;
  scheduler_alive?: boolean;
  execution_available?: boolean;
  policy_persistent?: boolean;
  restart_requires_opt_in?: boolean;
  interval_seconds?: number;
  tasks?: {
    total?: number;
    queued?: number;
    running?: number;
    completed?: number;
  };
  runtime?: {
    completed_tasks?: number;
  };
}

export interface ScheduledTaskItem {
  name: string;
  status: string;
  outcome?: string | null;
  start_at: string;
  duration_s: number;
  equipment?: string | null;
  operator?: string | null;
  place?: string | null;
}

export interface TaskListResponse {
  count: number;
  items: ScheduledTaskItem[];
}

export function TaskSchedulerPanel({
  api,
  features,
}: {
  api: Api;
  features?: Record<string, unknown>;
}) {
  const tr = useOpsText();
  const schedulerSupported = features?.control_task_scheduler === true;
  const listSupported = features?.control_task_scheduler_task_list !== false;
  const createSupported = features?.control_task_scheduler_task_create !== false;
  const cancelSupported = features?.control_task_scheduler_task_cancel !== false;

  const [status, setStatus] = useState<TaskSchedulerStatus | null>(null);
  const [tasks, setTasks] = useState<ScheduledTaskItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [creating, setCreating] = useState(false);
  const [cancellingName, setCancellingName] = useState<string | null>(null);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const [name, setName] = useState('');
  const [sourceKind, setSourceKind] = useState<'task_file' | 'panorama_file'>('task_file');
  const [filePath, setFilePath] = useState('');
  const [startAt, setStartAt] = useState('');
  const [durationSeconds, setDurationSeconds] = useState('60');
  const [equipment, setEquipment] = useState('');
  const [operator, setOperator] = useState('');
  const [place, setPlace] = useState('');

  const refresh = useCallback(
    async (signal?: AbortSignal) => {
      if (!schedulerSupported) return;
      setLoading(true);
      setError('');
      try {
        const [nextStatus, nextTasks] = await Promise.all([
          api.get<TaskSchedulerStatus>('/task-scheduler', signal),
          listSupported
            ? api.get<TaskListResponse>('/task-scheduler/tasks', signal)
            : Promise.resolve({ count: 0, items: [] }),
        ]);
        if (!signal?.aborted) {
          setStatus(nextStatus);
          setTasks(Array.isArray(nextTasks.items) ? nextTasks.items : []);
        }
      } catch (cause) {
        if (!signal?.aborted) {
          setError(cause instanceof Error ? cause.message : 'Unavailable');
        }
      } finally {
        if (!signal?.aborted) setLoading(false);
      }
    },
    [api, schedulerSupported, listSupported],
  );

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);

  if (!schedulerSupported) {
    return (
      <Panel title={tr('tasks_title')} eyebrow={tr('tasks_eyebrow')}>
        <p className="muted">{tr('tasks_unavailable')}</p>
      </Panel>
    );
  }

  async function toggleScheduler() {
    if (!status || toggling) return;
    setToggling(true);
    setError('');
    setNotice('');
    try {
      const updated = await api.post<TaskSchedulerStatus>('/task-scheduler', {
        enabled: !status.enabled,
      });
      setStatus(updated);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Failed to update scheduler');
    } finally {
      setToggling(false);
    }
  }

  async function createTask(event: React.FormEvent) {
    event.preventDefault();
    if (creating) return;
    setError('');
    setNotice('');

    const trimmedName = name.trim();
    const trimmedPath = filePath.trim();
    const parsedDuration = Number(durationSeconds);
    let normalizedStart: string | null = null;
    try {
      normalizedStart = normalizeOptionalUtcInput(startAt);
    } catch {
      normalizedStart = null;
    }

    if (
      !trimmedName ||
      !trimmedPath ||
      !normalizedStart ||
      !Number.isFinite(parsedDuration) ||
      parsedDuration <= 0
    ) {
      setError(tr('err_task_validation'));
      return;
    }

    // Never send status or outcome from the client; TaskBook assigns both atomically on the server.
    const payload: Record<string, unknown> = {
      name: trimmedName,
      [sourceKind]: trimmedPath,
      start_at: normalizedStart,
      duration_s: parsedDuration,
    };
    if (equipment.trim()) payload.equipment = equipment.trim();
    if (operator.trim()) payload.operator = operator.trim();
    if (place.trim()) payload.place = place.trim();

    setCreating(true);
    try {
      const created = await api.post<ScheduledTaskItem>('/task-scheduler/tasks', payload);
      setNotice(
        tr('task_created_notice', {
          name: created.name,
          status: created.status,
          start: utc(created.start_at),
        }),
      );
      setName('');
      setFilePath('');
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Task creation failed');
    } finally {
      setCreating(false);
    }
  }

  async function cancelTask(taskName: string) {
    if (cancellingName !== null) return;
    setCancellingName(taskName);
    setError('');
    setNotice('');
    try {
      const cancelled = await api.post<ScheduledTaskItem>(
        '/task-scheduler/tasks/' + encodePathSegment(taskName) + '/cancel',
        {},
      );
      setNotice(
        tr('task_cancelled_notice', {
          name: cancelled.name,
          status: cancelled.status,
        }),
      );
      await refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Task cancellation failed');
    } finally {
      setCancellingName(null);
    }
  }

  const totalCount = status?.tasks?.total ?? tasks.length;
  const completedCount = status?.tasks?.completed ?? status?.runtime?.completed_tasks ?? 0;

  return (
    <Panel
      title={tr('tasks_title')}
      eyebrow={tr('tasks_eyebrow')}
      data-testid="task-scheduler-panel"
      aside={
        <div className="actions">
          <span className={'badge ' + (status?.enabled ? 'good' : '')}>
            {status?.enabled ? tr('scheduler_enabled') : tr('scheduler_disabled')}
          </span>
          <button type="button" disabled={loading} onClick={() => void refresh()}>
            {tr('refresh_tasks')}
          </button>
        </div>
      }
    >
      <div className="actions">
        <span className={'badge ' + (status?.execution_available ? 'good' : 'warn')}>
          {status?.execution_available ? tr('execution_bound') : tr('execution_software_only')}
        </span>
        <span className="mono muted">
          {tr('tasks_counts_summary', { total: totalCount, completed: completedCount })}
        </span>
        <button
          type="button"
          className="primary"
          disabled={!status || toggling}
          onClick={() => void toggleScheduler()}
          data-testid="task-scheduler-toggle-btn"
        >
          {status?.enabled ? tr('disable_scheduler') : tr('enable_scheduler')}
        </button>
      </div>

      {status?.restart_requires_opt_in !== false && <p className="muted">{tr('opt_in_notice')}</p>}

      {notice && (
        <p className="good-text" role="status">
          {notice}
        </p>
      )}
      {error && (
        <p className="error-text" role="alert">
          {error}
        </p>
      )}

      {createSupported && (
        <form onSubmit={(e) => void createTask(e)} data-testid="task-create-form">
          <h4>{tr('new_task_heading')}</h4>
          <div className="form-grid">
            <label>
              {tr('task_name_label')}
              <input
                required
                maxLength={128}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </label>
            <label>
              {tr('task_source_kind_label')}
              <select
                value={sourceKind}
                onChange={(e) => setSourceKind(e.target.value as 'task_file' | 'panorama_file')}
              >
                <option value="task_file">{tr('task_source_scan')}</option>
                <option value="panorama_file">{tr('task_source_panorama')}</option>
              </select>
            </label>
            <label>
              {tr('task_file_path_label')}
              <input required value={filePath} onChange={(e) => setFilePath(e.target.value)} />
            </label>
            <label>
              {tr('task_start_utc_label')}
              <input
                type="text"
                required
                placeholder="2026-11-07T12:00:00Z"
                value={startAt}
                onChange={(e) => setStartAt(e.target.value)}
              />
            </label>
            <label>
              {tr('task_duration_label')}
              <input
                type="number"
                min={1}
                step="any"
                required
                value={durationSeconds}
                onChange={(e) => setDurationSeconds(e.target.value)}
              />
            </label>
            <label>
              {tr('task_equipment_label')}
              <input value={equipment} onChange={(e) => setEquipment(e.target.value)} />
            </label>
            <label>
              {tr('task_operator_label')}
              <input value={operator} onChange={(e) => setOperator(e.target.value)} />
            </label>
            <label>
              {tr('task_place_label')}
              <input value={place} onChange={(e) => setPlace(e.target.value)} />
            </label>
          </div>
          <div className="actions">
            <button type="submit" className="primary" disabled={creating}>
              {creating ? tr('creating_task') : tr('create_task_btn')}
            </button>
          </div>
        </form>
      )}

      {tasks.length === 0 ? (
        <p className="empty">{tr('no_tasks_yet')}</p>
      ) : (
        <div className="dossier-episode-list" data-testid="task-book-list">
          {tasks.map((task) => {
            const isQueued = task.status === QUEUED_TASK_STATUS;
            const outcomeClass =
              task.outcome && ERROR_OUTCOMES.has(task.outcome)
                ? 'error-text'
                : task.outcome && WARNING_OUTCOMES.has(task.outcome)
                  ? 'warn'
                  : 'muted';
            return (
              <div key={task.name} className="dossier-episode-row" data-testid="task-book-row">
                <div>
                  <strong className="mono">{task.name}</strong> ·{' '}
                  <span className="badge">{task.status}</span>
                  {task.outcome && <span className={' ' + outcomeClass}> · {task.outcome}</span>}
                  <div className="mono muted">
                    {utc(task.start_at)} · {task.duration_s}s
                    {task.equipment ? ` · ${task.equipment}` : ''}
                    {task.operator ? ` · ${task.operator}` : ''}
                    {task.place ? ` · ${task.place}` : ''}
                  </div>
                </div>
                {cancelSupported && isQueued && (
                  <button
                    type="button"
                    disabled={cancellingName !== null}
                    onClick={() => void cancelTask(task.name)}
                    data-testid="task-cancel-btn"
                  >
                    {cancellingName === task.name ? tr('cancelling_task') : tr('cancel_task_btn')}
                  </button>
                )}
              </div>
            );
          })}
        </div>
      )}
    </Panel>
  );
}
