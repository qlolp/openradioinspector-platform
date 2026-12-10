"""Explicit read-only archived N1/N2 context, with frozen anchor provenance."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from time import monotonic
import json
import os
from .sweep_average import validate_source, utc_interval
from .spectral_mask import same_json
from .sweep_threshold import ThresholdPanel


def require(ok):
    if not ok: raise ValueError('Некорректный архивный контекст sweep')


def scope_identity(value):
    """Session/stream IDs have no sweep-source length limit."""
    return (isinstance(value, str) and bool(value.strip())
            and not any(0xD800 <= ord(c) <= 0xDFFF for c in value))


def validate_scoped_source(source, session, stream):
    require(scope_identity(session) and scope_identity(stream))
    settings = validate_source(source, stream)
    require('session_id' not in source or source['session_id'] == session)
    return settings


def validate_counts(before, after):
    require(all(type(v) is int and 0 <= v <= 16 for v in (before, after)))
    return before, after


def validate_context(data, expected, source, before, after):
    validate_counts(before, after)
    session, stream = expected
    settings = validate_scoped_source(source, session, stream)
    require(isinstance(data, dict) and data.get('session_id') == session and data.get('stream_id') == stream)
    require(data.get('anchor_id') == source['id'] and data.get('order') == 'started_at_then_id')
    require(data.get('level_unit') == 'dBm')
    grid = source['frequencies_hz']; n = len(grid)
    require(type(data.get('points')) is int and data['points'] == n)
    require(same_json(data.get('frequencies_hz'), grid) and all(type(v) is int for v in data['frequencies_hz']))
    require(same_json(data.get('requested'), {'before': before, 'after': after}))
    for group in ('requested', 'available', 'missing'):
        values = data.get(group)
        require(isinstance(values, dict) and set(values) == {'before', 'after'})
        validate_counts(values['before'], values['after'])
    available, missing = data['available'], data['missing']
    for side, count in (('before', before), ('after', after)):
        require(available[side] <= count and missing[side] == count-available[side])
    require(type(data.get('complete')) is bool and data['complete'] == (not any(missing.values())))
    items = data.get('items')
    require(isinstance(items, list) and len(items) == available['before']+1+available['after'] and n*len(items) <= 131072)
    seen = set(); previous = None
    for offset, item in zip(range(-available['before'], available['after']+1), items):
        require(isinstance(item, dict) and type(item.get('offset')) is int and item['offset'] == offset)
        actual = dict(item, stream_id=stream, frequencies_hz=grid)
        require(same_json(validate_source(actual, stream), settings))
        require(item['id'] not in seen); seen.add(item['id'])
        key = (utc_interval(item['interval'])[0], item['id'].encode('utf-8'))
        require(previous is None or previous < key); previous = key
        if offset == 0:
            require(utc_interval(item['interval']) == utc_interval(source['interval']))
            for field in ('id', 'levels', 'level_unit', 'settings'):
                require(same_json(item.get(field), source[field]))
    return data


def result_text(data):
    lines = [f"Session {data['session_id']} · Stream {data['stream_id']} · Anchor {data['anchor_id']}",
             f"N1/N2 requested {data['requested']['before']}/{data['requested']['after']} · available {data['available']['before']}/{data['available']['after']} · missing {data['missing']['before']}/{data['missing']['after']} · complete={data['complete']}"]
    for item in data['items']:
        lines.append(f"{item['offset']:+d} · {item['id']} · UTC {item['interval']['started_at']} … {item['interval']['ended_at']} · dBm\nSettings: " + json.dumps(item['settings'], ensure_ascii=False, allow_nan=False, sort_keys=True))
    return '\n'.join(lines)


class SweepContextPanel(ThresholdPanel):
    def __init__(self, app, notebook):
        self.app = app; self.scope = None; self.generation = 0
        self.future = self.retired = self.data = self.source = self.chosen_source = None; self.closed = False
        self.result_json = None; self.exporting = False; self.occupancy_threshold = None; self.intercept_durations = None
        self.conclusion_durations = None; self.conclusion_threshold = None; self.conclusion_envelope = None
        self.journal_params = None; self.journal_envelope = None
        self.period_params = None; self.period_envelope = None
        self.dossier_params = None; self.dossier_envelope = None
        self.baseline_params = None; self.baseline_envelope = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='sweep-context')
        self._init_timers(app.root)
        tk, ttk = app.tk, app.ttk
        frame = ttk.Frame(notebook, padding=8); notebook.add(frame, text='Архивный контекст N1/N2')
        ttk.Label(frame, text='Разовый снимок архива вокруг выбранного sweep. N1/N2=2 — примеры. Не автоматический захват обнаружения; только чтение.', wraplength=1050).pack(fill='x')
        row = ttk.Frame(frame); row.pack(fill='x')
        self.anchor = tk.StringVar(); self.before = tk.StringVar(value='2'); self.after = tk.StringVar(value='2')
        self.threshold = tk.StringVar(value='-80')
        self.durations = tk.StringVar(value='0.1, 0.5, 1, 5')
        self.journal_from = tk.StringVar(value='')
        self.journal_until = tk.StringVar(value='')
        self.journal_gap = tk.StringVar(value='')
        self.dossier_frequency = tk.StringVar(value='')
        self.baseline_from = tk.StringVar(value='')
        self.baseline_until = tk.StringVar(value='')
        self.baseline_increase = tk.StringVar(value='6')
        self.anchors = ttk.Combobox(row, textvariable=self.anchor, state='readonly', width=35); self.anchors.pack(side='left')
        for title, var in (('N1 до (0…16)', self.before), ('N2 после (0…16)', self.after)):
            ttk.Label(row, text=title).pack(side='left'); ttk.Entry(row, textvariable=var, width=5).pack(side='left')
        self.button = ttk.Button(row, text='Зафиксировать / загрузить', command=self.analyze); self.button.pack(side='left')
        ttk.Button(row, text='Очистить', command=self.clear).pack(side='left')
        row = ttk.Frame(frame); row.pack(fill='x')
        ttk.Label(row, text='Порог dBm').pack(side='left')
        ttk.Entry(row, textvariable=self.threshold, width=7).pack(side='left')
        self.occupancy_button = ttk.Button(row, text='Занятость', command=lambda: self.analyze(True)); self.occupancy_button.pack(side='left')
        ttk.Label(row, text='Длительности, с').pack(side='left')
        ttk.Entry(row, textvariable=self.durations, width=16).pack(side='left')
        self.intercept_button = ttk.Button(row, text='Границы перехвата', command=self.analyze_intercept); self.intercept_button.pack(side='left')
        self.conclusion_button = ttk.Button(row, text='Заключение по окну', command=self.analyze_conclusion); self.conclusion_button.pack(side='left')
        self.export_button = ttk.Button(row, text='Экспорт JSON…', command=self.export_result, state='disabled'); self.export_button.pack(side='left')
        row = ttk.Frame(frame); row.pack(fill='x')
        ttk.Label(row, text='Журнал с UTC').pack(side='left')
        ttk.Entry(row, textvariable=self.journal_from, width=20).pack(side='left')
        ttk.Label(row, text='по UTC').pack(side='left')
        ttk.Entry(row, textvariable=self.journal_until, width=20).pack(side='left')
        ttk.Label(row, text='Разрыв, с').pack(side='left')
        ttk.Entry(row, textvariable=self.journal_gap, width=7).pack(side='left')
        ttk.Label(row, text='Частота, Гц').pack(side='left')
        ttk.Entry(row, textvariable=self.dossier_frequency, width=13).pack(side='left')
        self.journal_button = ttk.Button(row, text='Журнал сеанса', command=self.analyze_journal); self.journal_button.pack(side='left')
        self.period_button = ttk.Button(row, text='Заключение за период', command=self.analyze_period); self.period_button.pack(side='left')
        self.dossier_button = ttk.Button(row, text='Карточка кандидата', command=self.analyze_dossier); self.dossier_button.pack(side='left')
        row = ttk.Frame(frame); row.pack(fill='x')
        ttk.Label(row, text='Эталон с UTC').pack(side='left')
        ttk.Entry(row, textvariable=self.baseline_from, width=20).pack(side='left')
        ttk.Label(row, text='Эталон по UTC').pack(side='left')
        ttk.Entry(row, textvariable=self.baseline_until, width=20).pack(side='left')
        ttk.Label(row, text='Прирост, dB').pack(side='left')
        ttk.Entry(row, textvariable=self.baseline_increase, width=7).pack(side='left')
        self.baseline_button = ttk.Button(row, text='Отличия от эталона', command=self.analyze_baseline); self.baseline_button.pack(side='left')
        self.retained_info = tk.StringVar(); ttk.Label(frame, textvariable=self.retained_info, wraplength=1050).pack(fill='x')
        self.info = tk.StringVar(); ttk.Label(frame, textvariable=self.info, wraplength=1050).pack(fill='x')
        self.selected = tk.StringVar(); self.selection = ttk.Combobox(frame, textvariable=self.selected, state='readonly', width=70); self.selection.pack(fill='x')
        self.selection.bind('<<ComboboxSelected>>', lambda event: self.draw())
        self.canvas = tk.Canvas(frame, background='#07131c', height=260); self.canvas.pack(fill='both', expand=True); self.canvas.bind('<Configure>', lambda event: self.draw())
        self.details = tk.Text(frame, height=9, state='disabled', wrap='none'); self.details.pack(fill='both', expand=True)
        scroll = ttk.Scrollbar(frame, orient='vertical', command=self.details.yview); scroll.pack(side='right', fill='y'); self.details.configure(yscrollcommand=scroll.set)
        self.anchor.trace_add('write', self.choose_anchor)
        for var in (self.before, self.after, self.threshold, self.durations, self.journal_from, self.journal_until, self.journal_gap, self.dossier_frequency, self.baseline_from, self.baseline_until, self.baseline_increase):
            var.trace_add('write', lambda *args: self.clear())
        self.server_trace = app.server_var.trace_add('write', self.disconnect)
        self.clear()

    def sources(self):
        if getattr(self, 'snapshot_unavailable', False): return []
        snap = self.app.snapshot; stream = self.app.selected_stream_id()
        if (self.app.client is None or not self.app.session_id or not stream or snap is None
                or (snap.session or {}).get('id') != self.app.session_id or snap.spectrum_stream_id != stream): return []
        result = []
        for item in snap.sweeps:
            try: validate_scoped_source(item, self.app.session_id, stream)
            except (ValueError, TypeError, KeyError): continue
            result.append(item)
        return result

    def disconnect(self, *args):
        """A failed refresh invalidates even retained choices until a fresh snapshot arrives."""
        self.snapshot_unavailable = True
        self.invalidate_choice()
        self.anchor.set('')
        self.anchors.configure(values=[])

    def snapshot_refreshed(self):
        self.snapshot_unavailable = False
        self.button.configure(state='disabled' if self.future is not None else 'normal')
        self.update()
        self.refresh_controls()

    def refresh_controls(self):
        busy = 'disabled' if self.closed or self.future is not None or getattr(self, 'snapshot_unavailable', False) else 'normal'
        if hasattr(self, 'occupancy_button'):
            self.occupancy_button.configure(state=busy)
        if hasattr(self, 'intercept_button'):
            self.intercept_button.configure(state=busy)
        if hasattr(self, 'conclusion_button'):
            self.conclusion_button.configure(state=busy)
        if hasattr(self, 'journal_button'):
            self.journal_button.configure(state=busy)
        if hasattr(self, 'period_button'):
            self.period_button.configure(state=busy)
        if hasattr(self, 'dossier_button'):
            self.dossier_button.configure(state=busy)
        if hasattr(self, 'baseline_button'):
            self.baseline_button.configure(state=busy)
        if hasattr(self, 'export_button'):
            exportable = (self.data is not None
                          or getattr(self, 'journal_envelope', None) is not None
                          or getattr(self, 'period_envelope', None) is not None
                          or getattr(self, 'dossier_envelope', None) is not None
                          or getattr(self, 'baseline_envelope', None) is not None)
            self.export_button.configure(state='normal' if not self.closed and self.future is None and exportable and getattr(self, 'result_json', None) is not None and not getattr(self, 'exporting', False) else 'disabled')

    def choose_anchor(self, *args):
        self.invalidate_choice()
        matches = [s for s in self.sources() if s['id'] == self.anchor.get()]
        if len(matches) == 1: self.chosen_source = deepcopy(matches[0])

    def invalidate_choice(self, *args):
        self.chosen_source = None
        if hasattr(self, 'retained_info'): self.retained_info.set('')
        self.clear()

    def update(self):
        if self.closed: return
        scope = (id(self.app.client), self.app.session_id, self.app.selected_stream_id())
        if scope != self.scope:
            self.scope = scope; self.invalidate_choice(); self.anchor.set('')
        sources = self.sources(); selected = self.anchor.get()
        chosen = getattr(self, 'chosen_source', None)
        if chosen is not None and chosen['id'] != selected:
            self.invalidate_choice(); chosen = None
        matches = [s for s in sources if s['id'] == selected]
        if chosen is None and len(matches) == 1:
            chosen = self.chosen_source = deepcopy(matches[0])
        ids = [s['id'] for s in sources]
        retained = chosen is not None and chosen['id'] not in ids
        if retained: ids.append(chosen['id'])
        self.anchors.configure(values=ids)
        if hasattr(self, 'retained_info'):
            self.retained_info.set(f"Выбран anchor {chosen['id']} · сохранённый снимок (вне текущей страницы)" if retained else '')
        # The chosen full source survives polling/count edits independently of the result pin.

    def clear(self):
        super().clear(); self.source = None
        self.result_json = None; self.occupancy_threshold = None; self.intercept_durations = None
        self.conclusion_durations = None; self.conclusion_threshold = None; self.conclusion_envelope = None
        self.journal_params = None; self.journal_envelope = None
        self.period_params = None; self.period_envelope = None
        self.dossier_params = None; self.dossier_envelope = None
        self.baseline_params = None; self.baseline_envelope = None
        self.selection.configure(values=[]); self.selected.set('')
        self.info.set('Выберите anchor и загрузите N1/N2 явно. Автоматический захват не реализован.')
        if getattr(self, 'snapshot_unavailable', False):
            self.button.configure(state='disabled')
            self.info.set('Нет свежего снимка сервера. Загрузка недоступна до успешного обновления.')
        self.refresh_controls()

    def analyze_intercept(self):
        self.analyze('intercept')

    def analyze_conclusion(self):
        self.analyze('conclusion')

    def analyze_journal(self):
        self.analyze('journal')

    def analyze_period(self):
        self.analyze('period')

    def analyze_dossier(self):
        self.analyze('dossier')

    def analyze_baseline(self):
        self.analyze('baseline')

    def analyze(self, with_occupancy=False):
        self.update()
        if self.closed or self.future is not None or getattr(self, 'snapshot_unavailable', False): return
        if self.retired is not None and not self.retired.done():
            self.info.set('Предыдущий запрос завершается; повторите позже.'); return
        self.retired = None
        want_occupancy = with_occupancy is True
        want_intercept = with_occupancy == 'intercept'
        want_conclusion = with_occupancy == 'conclusion'
        want_journal = with_occupancy == 'journal'
        want_period = with_occupancy == 'period'
        want_dossier = with_occupancy == 'dossier'
        want_baseline = with_occupancy == 'baseline'
        if want_baseline:
            try:
                from ..archive_baseline import validate_baseline_request
                from ..baseline_export import parse_increase
                stream_id = self.app.selected_stream_id()
                require(self.app.client is not None and scope_identity(self.app.session_id) and scope_identity(stream_id))
                raw_inc = self.baseline_increase.get().strip() if hasattr(self, 'baseline_increase') else ''
                inc_val = parse_increase(raw_inc)
                raw_b_from = self.baseline_from.get().strip() if hasattr(self, 'baseline_from') else ''
                raw_b_until = self.baseline_until.get().strip() if hasattr(self, 'baseline_until') else ''
                raw_from = self.journal_from.get().strip() if hasattr(self, 'journal_from') else ''
                raw_until = self.journal_until.get().strip() if hasattr(self, 'journal_until') else ''
                _, norm_b_from, norm_b_until, norm_from, norm_until, norm_inc = validate_baseline_request({
                    'stream_id': stream_id,
                    'baseline_from': raw_b_from if raw_b_from != '' else None,
                    'baseline_until': raw_b_until if raw_b_until != '' else None,
                    'from': raw_from if raw_from != '' else None,
                    'until': raw_until if raw_until != '' else None,
                    'increase_db': inc_val,
                })
            except (ValueError, TypeError, KeyError) as exc:
                self.clear(); self.info.set(str(exc)); return
            self.clear()
            self.baseline_params = (norm_inc, norm_b_from, norm_b_until, norm_from, norm_until)
            self.expected = (self.app.session_id, stream_id)
            self.info.set('Запрос отличий от эталона по архиву…'); self.button.configure(state='disabled')
            self.deadline = monotonic()+8; generation = self.generation
            self.future = self.executor.submit(
                self.app.client.archive_baseline, self.app.session_id,
                norm_inc, stream_id, norm_b_from, norm_b_until, norm_from, norm_until,
            )
            self.refresh_controls()
            self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation)
            return
        if want_dossier:
            try:
                from ..candidate_dossier import validate_dossier_request
                from ..dossier_export import parse_frequency
                from ..journal_export import parse_gap
                from .sweep_occupancy import finite_number
                stream_id = self.app.selected_stream_id()
                require(self.app.client is not None and scope_identity(self.app.session_id) and scope_identity(stream_id))
                raw_freq = self.dossier_frequency.get().strip() if hasattr(self, 'dossier_frequency') else ''
                freq_val = parse_frequency(raw_freq)
                raw_thr = self.threshold.get().strip() if hasattr(self, 'threshold') else ''
                require(raw_thr != '')
                thr_val = float(raw_thr)
                require(finite_number(thr_val))
                raw_from = self.journal_from.get().strip() if hasattr(self, 'journal_from') else ''
                raw_until = self.journal_until.get().strip() if hasattr(self, 'journal_until') else ''
                raw_gap = self.journal_gap.get().strip() if hasattr(self, 'journal_gap') else ''
                gap_val = parse_gap(raw_gap) if raw_gap != '' else None
                _, norm_from, norm_until, norm_freq, norm_thr, norm_gap = validate_dossier_request({
                    'stream_id': stream_id,
                    'from': raw_from if raw_from != '' else None,
                    'until': raw_until if raw_until != '' else None,
                    'frequency_hz': freq_val,
                    'threshold_dbm': thr_val,
                    'max_gap_seconds': gap_val,
                })
            except (ValueError, TypeError, KeyError) as exc:
                self.clear(); self.info.set(str(exc)); return
            self.clear()
            self.dossier_params = (norm_freq, norm_thr, norm_from, norm_until, norm_gap)
            self.expected = (self.app.session_id, stream_id)
            self.info.set('Запрос карточки кандидата по архиву…'); self.button.configure(state='disabled')
            self.deadline = monotonic()+8; generation = self.generation
            self.future = self.executor.submit(
                self.app.client.candidate_dossier, self.app.session_id,
                norm_freq, norm_thr, stream_id, norm_from, norm_until, norm_gap,
            )
            self.refresh_controls()
            self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation)
            return
        if want_period:
            try:
                from ..period_conclusion import validate_period_request
                from .sweep_intercept import parse_durations_text
                from .sweep_occupancy import finite_number
                stream_id = self.app.selected_stream_id()
                require(self.app.client is not None and scope_identity(self.app.session_id) and scope_identity(stream_id))
                raw_thr = self.threshold.get().strip() if hasattr(self, 'threshold') else ''
                require(raw_thr != '')
                thr_val = float(raw_thr)
                require(finite_number(thr_val))
                dur_val = parse_durations_text(self.durations.get())
                raw_from = self.journal_from.get().strip() if hasattr(self, 'journal_from') else ''
                raw_until = self.journal_until.get().strip() if hasattr(self, 'journal_until') else ''
                _, norm_from, norm_until, norm_thr, norm_durations = validate_period_request({
                    'stream_id': stream_id,
                    'from': raw_from if raw_from != '' else None,
                    'until': raw_until if raw_until != '' else None,
                    'threshold_dbm': thr_val,
                    'durations_seconds': dur_val,
                })
            except (ValueError, TypeError, KeyError) as exc:
                self.clear(); self.info.set(str(exc)); return
            self.clear()
            self.period_params = (norm_thr, norm_durations, norm_from, norm_until)
            self.expected = (self.app.session_id, stream_id)
            self.info.set('Запрос заключения за период по архиву…'); self.button.configure(state='disabled')
            self.deadline = monotonic()+8; generation = self.generation
            self.future = self.executor.submit(
                self.app.client.period_conclusion, self.app.session_id,
                norm_thr, norm_durations, stream_id, norm_from, norm_until,
            )
            self.refresh_controls()
            self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation)
            return
        if want_journal:
            try:
                from ..journal_export import parse_gap
                from ..session_journal import validate_journal_request
                stream_id = self.app.selected_stream_id()
                require(self.app.client is not None and scope_identity(self.app.session_id) and scope_identity(stream_id))
                raw_from = self.journal_from.get().strip() if hasattr(self, 'journal_from') else ''
                raw_until = self.journal_until.get().strip() if hasattr(self, 'journal_until') else ''
                raw_gap = self.journal_gap.get().strip() if hasattr(self, 'journal_gap') else ''
                gap_val = parse_gap(raw_gap) if raw_gap != '' else None
                _, norm_from, norm_until, norm_gap = validate_journal_request({
                    'stream_id': stream_id,
                    'from': raw_from if raw_from != '' else None,
                    'until': raw_until if raw_until != '' else None,
                    'max_gap_seconds': gap_val,
                })
            except (ValueError, TypeError, KeyError) as exc:
                self.clear(); self.info.set(str(exc)); return
            self.clear()
            self.journal_params = (norm_from, norm_until, norm_gap)
            self.expected = (self.app.session_id, stream_id)
            self.info.set('Запрос журнала сеанса по архиву…'); self.button.configure(state='disabled')
            self.deadline = monotonic()+8; generation = self.generation
            self.future = self.executor.submit(
                self.app.client.session_journal, self.app.session_id,
                stream_id, norm_from, norm_until, norm_gap,
            )
            self.refresh_controls()
            self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation)
            return
        try:
            counts = validate_counts(int(self.before.get()), int(self.after.get()))
            source = deepcopy(getattr(self, 'chosen_source', None))
            require(isinstance(source, dict) and source['id'] == self.anchor.get())
            validate_scoped_source(source, self.app.session_id, self.app.selected_stream_id())
            threshold = None
            durations = None
            conclusion_threshold = None
            if want_occupancy:
                from .sweep_occupancy import finite_number
                threshold = float(self.threshold.get())
                require(finite_number(threshold))
            elif want_intercept:
                from .sweep_intercept import parse_durations_text
                durations = parse_durations_text(self.durations.get())
            elif want_conclusion:
                from .sweep_intercept import parse_durations_text
                from .sweep_occupancy import finite_number
                durations = parse_durations_text(self.durations.get())
                raw_thr = self.threshold.get().strip() if hasattr(self, 'threshold') else ''
                if raw_thr != '':
                    conclusion_threshold = float(raw_thr)
                    require(finite_number(conclusion_threshold))
        except (ValueError, TypeError, KeyError) as exc:
            self.clear(); self.info.set(str(exc)); return
        self.clear(); self.source = source; self.counts = counts
        self.occupancy_threshold = threshold
        self.intercept_durations = durations if want_intercept else None
        self.conclusion_durations = durations if want_conclusion else None
        self.conclusion_threshold = conclusion_threshold
        self.expected = (self.app.session_id, self.app.selected_stream_id())
        self.info.set(f"Зафиксирован anchor {source['id']}; загрузка…"); self.button.configure(state='disabled')
        self.deadline = monotonic()+8; generation = self.generation
        if want_occupancy:
            self.future = self.executor.submit(self.app.client.sweep_occupancy, self.app.session_id, source['id'], *counts, threshold)
        elif want_intercept:
            self.future = self.executor.submit(self.app.client.sweep_intercept, self.app.session_id, source['id'], *counts, durations)
        elif want_conclusion:
            self.future = self.executor.submit(self.app.client.observation_conclusion, self.app.session_id, source['id'], *counts, durations, conclusion_threshold)
        else:
            self.future = self.executor.submit(self.app.client.sweep_context, self.app.session_id, source['id'], *counts)
        self.refresh_controls()
        self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation)

    def finish(self, generation):
        if self.closed: return
        self.update()
        if generation != self.generation or self.future is None: return
        if monotonic() >= self.deadline:
            self.clear(); self.info.set('Превышен срок ожидания 8 секунд.'); return
        if not self.future.done(): self._schedule_after(self.app.root, 'analysis', 50, self.finish, generation); return
        future, self.future = self.future, None; self.button.configure(state='normal')
        try:
            data = future.result()
            if getattr(self, 'baseline_params', None) is not None:
                from .archive_baseline import baseline_text, validate_baseline
                norm_inc, norm_b_from, norm_b_until, norm_from, norm_until = self.baseline_params
                validate_baseline(
                    data, self.expected, increase_db=norm_inc,
                    baseline_from=norm_b_from, baseline_until=norm_b_until,
                    start=norm_from, until=norm_until,
                )
                self.result_json = getattr(data, 'data_json', None)
                self.baseline_envelope = deepcopy(dict(data))
                self.info.set('Отличия от эталона по архиву зафиксированы (только чтение).')
                self.show_details(baseline_text(self.baseline_envelope))
            elif getattr(self, 'dossier_params', None) is not None:
                from .candidate_dossier import dossier_text, validate_dossier
                norm_freq, norm_thr, norm_from, norm_until, norm_gap = self.dossier_params
                validate_dossier(
                    data, self.expected, frequency_hz=norm_freq, threshold_dbm=norm_thr,
                    start=norm_from, until=norm_until, max_gap_seconds=norm_gap,
                )
                self.result_json = getattr(data, 'data_json', None)
                self.dossier_envelope = deepcopy(dict(data))
                self.info.set('Карточка кандидата по архиву зафиксирована (только чтение).')
                self.show_details(dossier_text(self.dossier_envelope))
            elif getattr(self, 'period_params', None) is not None:
                from .period_conclusion import period_text, validate_period
                norm_thr, norm_durations, norm_from, norm_until = self.period_params
                validate_period(
                    data, self.expected, threshold_dbm=norm_thr, durations_seconds=norm_durations,
                    start=norm_from, until=norm_until,
                )
                self.result_json = getattr(data, 'data_json', None)
                self.period_envelope = deepcopy(dict(data))
                self.info.set('Заключение за период по архиву зафиксировано (только чтение).')
                self.show_details(period_text(self.period_envelope))
            elif getattr(self, 'journal_params', None) is not None:
                from .session_journal import journal_text, validate_journal
                norm_from, norm_until, norm_gap = self.journal_params
                validate_journal(data, self.expected, start=norm_from, until=norm_until, max_gap_seconds=norm_gap)
                self.result_json = getattr(data, 'data_json', None)
                self.journal_envelope = deepcopy(dict(data))
                self.info.set('Журнал сеанса по архиву зафиксирован (только чтение).')
                self.show_details(journal_text(self.journal_envelope))
            elif getattr(self, 'conclusion_durations', None) is not None:
                from .observation_conclusion import conclusion_text, validate_conclusion
                validate_conclusion(data, self.expected, self.source, *self.counts, self.conclusion_durations, getattr(self, 'conclusion_threshold', None))
                self.result_json = getattr(data, 'data_json', None)
                self.conclusion_envelope = deepcopy(dict(data))
                self.data = deepcopy(validate_context(data['window'], self.expected, self.source, *self.counts))
                self.selection.configure(values=[f"{s['offset']:+d} · {s['id']}" for s in self.data['items']])
                self.selection.current(self.data['available']['before'])
                self.info.set('Архивный снимок зафиксирован. Выберите строку для полного исходного спектра dBm.'); self.draw()
                self.show_details(conclusion_text(self.conclusion_envelope) + '\n\n' + result_text(self.data))
            else:
                if self.occupancy_threshold is not None:
                    from .sweep_occupancy import validate_occupancy
                    validate_occupancy(data, self.expected, self.source, *self.counts, self.occupancy_threshold)
                    self.result_json = getattr(data, 'data_json', None)
                elif getattr(self, 'intercept_durations', None) is not None:
                    from .sweep_intercept import validate_intercept
                    validate_intercept(data, self.expected, self.source, *self.counts, self.intercept_durations)
                    self.result_json = getattr(data, 'data_json', None)
                self.data = deepcopy(validate_context(data, self.expected, self.source, *self.counts))
                self.selection.configure(values=[f"{s['offset']:+d} · {s['id']}" for s in self.data['items']])
                self.selection.current(self.data['available']['before'])
                self.show_details(result_text(self.data)); self.info.set('Архивный снимок зафиксирован. Выберите строку для полного исходного спектра dBm.'); self.draw()
                if self.occupancy_threshold is not None:
                    from .sweep_occupancy import occupancy_text
                    self.show_details(occupancy_text(self.data) + '\n\n' + result_text(self.data))
                elif getattr(self, 'intercept_durations', None) is not None:
                    from .sweep_intercept import intercept_text
                    self.show_details(intercept_text(self.data) + '\n\n' + result_text(self.data))
        except Exception as exc:
            self.data = None; self.result_json = None; self.conclusion_envelope = None
            self.journal_envelope = None; self.journal_params = None
            self.period_envelope = None; self.period_params = None
            self.dossier_envelope = None; self.dossier_params = None
            self.baseline_envelope = None; self.baseline_params = None
            self.info.set(f'Контекст недоступен: {exc}. Остальные панели доступны.')
        self.refresh_controls()

    def export_result(self):
        from tkinter import TclError, filedialog, messagebox
        from .sweep_occupancy import save_occupancy_file
        from .sweep_intercept import save_intercept_file
        from .observation_conclusion import save_conclusion_file
        from .session_journal import save_journal_file
        from .period_conclusion import save_period_file
        from .candidate_dossier import save_dossier_file
        from .archive_baseline import save_baseline_file
        if self.closed or self.exporting: return
        self.update()
        is_baseline = getattr(self, 'baseline_envelope', None) is not None
        is_dossier = not is_baseline and getattr(self, 'dossier_envelope', None) is not None
        is_period = not is_baseline and not is_dossier and getattr(self, 'period_envelope', None) is not None
        is_journal = not is_baseline and not is_dossier and not is_period and getattr(self, 'journal_envelope', None) is not None
        if self.future is not None or (self.data is None and not is_journal and not is_period and not is_dossier and not is_baseline) or self.result_json is None: return
        is_conclusion = not is_baseline and not is_dossier and not is_period and not is_journal and getattr(self, 'conclusion_envelope', None) is not None
        is_intercept = not is_baseline and not is_dossier and not is_period and not is_journal and not is_conclusion and getattr(self, 'intercept_durations', None) is not None
        export_data = (self.baseline_envelope if is_baseline
                       else self.dossier_envelope if is_dossier
                       else self.period_envelope if is_period
                       else self.journal_envelope if is_journal
                       else self.conclusion_envelope if is_conclusion
                       else self.data)
        snapshot_target = (self.baseline_envelope if is_baseline
                           else self.dossier_envelope if is_dossier
                           else self.period_envelope if is_period
                           else self.journal_envelope if is_journal
                           else self.data)
        generation, data_json = self.generation, self.result_json
        self.exporting = True; self.refresh_controls()

        def current():
            if self.closed: return False
            self.update()
            active_target = (getattr(self, 'baseline_envelope', None) if is_baseline
                             else getattr(self, 'dossier_envelope', None) if is_dossier
                             else getattr(self, 'period_envelope', None) if is_period
                             else getattr(self, 'journal_envelope', None) if is_journal
                             else self.data)
            return not self.closed and self.generation == generation and self.future is None and active_target is snapshot_target

        try:
            title = ('Экспорт отличий от эталона по архиву' if is_baseline
                     else 'Экспорт карточки кандидата по архиву' if is_dossier
                     else 'Экспорт заключения за период по архиву' if is_period
                     else 'Экспорт журнала сеанса по архиву' if is_journal
                     else 'Экспорт заключения по окну наблюдения' if is_conclusion
                     else 'Экспорт границ перехвата и исходных свипов' if is_intercept
                     else 'Экспорт занятости и исходных свипов')
            default_name = ('archive-baseline.json' if is_baseline
                            else 'candidate-dossier.json' if is_dossier
                            else 'period-conclusion.json' if is_period
                            else 'session-journal.json' if is_journal
                            else 'observation-conclusion.json' if is_conclusion
                            else 'sweep-intercept.json' if is_intercept
                            else 'sweep-occupancy.json')
            path = filedialog.asksaveasfilename(parent=self.app.root, title=title,
                defaultextension='.json', initialfile=default_name, filetypes=[('JSON', '*.json')])
            if not current() or not path: return
            overwrite = os.path.lexists(path)
            if overwrite:
                approved = messagebox.askyesno('Заменить файл?', f'Заменить {path}?', parent=self.app.root)
                if not current() or not approved: return
            if is_baseline:
                save_baseline_file(path, export_data, data_json, overwrite)
                self.info.set(f'Отличия от эталона по архиву сохранены: {path}')
            elif is_dossier:
                save_dossier_file(path, export_data, data_json, overwrite)
                self.info.set(f'Карточка кандидата по архиву сохранена: {path}')
            elif is_period:
                save_period_file(path, export_data, data_json, overwrite)
                self.info.set(f'Заключение за период по архиву сохранено: {path}')
            elif is_journal:
                save_journal_file(path, export_data, data_json, overwrite)
                self.info.set(f'Журнал сеанса по архиву сохранён: {path}')
            elif is_conclusion:
                save_conclusion_file(path, export_data, data_json, overwrite)
                self.info.set(f'Заключение по окну и исходные измерения сохранены: {path}')
            elif is_intercept:
                save_intercept_file(path, export_data, data_json, overwrite)
                self.info.set(f'Границы перехвата и исходные измерения сохранены: {path}')
            else:
                save_occupancy_file(path, export_data, data_json, overwrite)
                self.info.set(f'Занятость и исходные измерения сохранены: {path}')
        except TclError:
            return
        except (OSError, ValueError, TypeError) as exc:
            if current(): self.info.set(f'Не удалось экспортировать результат: {exc}')
        finally:
            self.exporting = False
            if not self.closed: self.refresh_controls()

    def draw(self):
        self.canvas.delete('all')
        if not self.data: return
        index = self.selection.current()
        if not isinstance(index, int) or not 0 <= index < len(self.data['items']): return
        item = self.data['items'][index]; grid = self.data['frequencies_hz']; levels = item['levels']
        low, high = min(levels), max(levels); scale = max(abs(low), abs(high), 1); lower, upper = low/scale, high/scale
        w, h = max(160, self.canvas.winfo_width()), max(160, self.canvas.winfo_height())
        self.canvas.create_text(10, 5, anchor='nw', fill='#6cd8ff', text=f"Anchor {self.data['anchor_id']} · выбран {item['offset']:+d} {item['id']} · dBm\n{grid[0]} … {grid[-1]} Hz · {low} … {high} dBm")
        points = []
        for hz, level in zip(grid, levels):
            x = 20+((hz-grid[0])/(grid[-1]-grid[0]) if grid[-1] != grid[0] else .5)*(w-40)
            y = h-20-((level/scale-lower)/(upper-lower) if upper != lower else .5)*(h-75)
            points.extend((x,y))
        if len(levels) > 1: self.canvas.create_line(*points, fill='#6cd8ff', width=2)
        if len(levels) == 1 or all(points[i:i+2] == points[:2] for i in range(2,len(points),2)):
            x,y = points[:2]; self.canvas.create_oval(x-3,y-3,x+3,y+3,fill='#6cd8ff',outline='#6cd8ff')

    def close(self):
        if self.closed:
            return
        super().close()
        if hasattr(self, 'server_trace'): self.app.server_var.trace_remove('write', self.server_trace)
