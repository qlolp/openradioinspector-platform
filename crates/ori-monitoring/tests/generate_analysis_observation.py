"""Oracle cases for native sweep-intercept and observation-conclusion."""
from analysis_support.oracle import case, sweep, write

INTERCEPT, CONCLUSION = 'sweep_intercept', 'observation_conclusion'


def request(**changes):
    value = {'sweep_id': 's2', 'before': 2, 'after': 2, 'durations_seconds': [5, 0.3, 1.0, 1 / 3]}
    value.update(changes)
    return value


def series():
    spans = [(0, 0.5), (2, 0.25), (3.125, 1), (6, 0.5), (6, 0.75)]
    return [sweep(f's{i}', start, length,
                  levels=[-90 + i, -70.25 - i, -0.0 if i == 1 else -85, -95.125],
                  settings={'adapter': 'synthetic', 'rbw_hz': 10000 if i % 2 else 10000.0, 'sequence': i,
                            'measurement_qualification': None, 'nested': {'b': [1, -0.0, 1e-7], 'a': 'я'}})
            for i, (start, length) in enumerate(spans)]


def changed(index, **changes):
    sweeps = series()
    sweeps[index].update(changes)
    return sweeps


def cases():
    out = []
    for method in (INTERCEPT, CONCLUSION):
        def add(name, payload, sweeps=(), **extra):
            out.append(case(f'{method}/{name}', method, payload, sweeps, **extra))

        add('full', request(), series())
        add('incomplete', request(before=5, after=3), series())
        add('single', request(before=0, after=0), series()[2:3])
        add('zero-cycle', request(sweep_id='s3', before=0, after=1), series()[3:])
        add('tie-order', request(sweep_id='s4', before=1, after=1), list(reversed(series())))
        add('other-stream', request(), series() + [sweep('x', 2.5, stream_id='other')])
        add('overlap', request(sweep_id='b', before=1, after=1, durations_seconds=[1e-9, 86400]),
            [sweep('a', 0, 3), sweep('b', 1, 0.5), sweep('c', 4, 0.000123)])
        add('missing-session', request(), missing_session=True)
        add('invalid-before-missing-session', {}, missing_session=True)
        add('missing-sweep', request(sweep_id='nope'))
        add('extra-field', request(extra=1))
        for key, values in {
            'sweep_id': ['', '  ', '\u001c', 7, None, 'я' * 129],
            'before': [-1, 17, 1.0, True, '1', 10 ** 30],
            'after': [-1, 17, None],
            'durations_seconds': [[], 3, list(range(1, 18)), [0], [-1], [86400.5], [True], ['1'], [None],
                                  [10 ** 400], [1, 1.0]],
        }.items():
            for index, value in enumerate(values):
                add(f'bad-{key}-{index}', request(**{key: value}))
        add('settings-differ', request(), changed(1, settings={'adapter': 'other'}))
        add('bool-is-not-number', request(), changed(0, settings={'adapter': 'synthetic', 'rbw_hz': True}))
        add('no-settings', request(), changed(2, settings={'sequence': 1}))
        add('null-setting', request(), changed(3, settings={'adapter': None}))
        add('grid-differs', request(), changed(4, frequencies_hz=[1, 2, 3, 4]))
        add('unit', request(before=0, after=0), [sweep('s2', 0, stream_id='receiver', level_unit='s_meter_count')])
        add('long-neighbour', request(before=1, after=0), [sweep('n' * 129, 0), sweep('s2', 1)])
        add('unsafe-hz', request(before=0, after=0), [sweep('s2', 0, frequencies_hz=[1, 2, 3, 2 ** 53])])
        add('big-numbers', request(before=1, after=0), [
            sweep('s1', 0, settings={'v': 10 ** 20, 'w': [2 ** 60]}),
            sweep('s2', 1, settings={'v': 1e20, 'w': [float(2 ** 60)]})])
    for index, value in enumerate([-80, -80.5, -0.0, 10, None, True, '-80', [], 10 ** 400]):
        out.append(case(f'threshold-{index}', CONCLUSION, request(threshold_dbm=value), series()))
    out.append(case('threshold-incomplete', CONCLUSION, request(before=3, threshold_dbm=-90), series()))
    out.append(case('threshold-before-context', CONCLUSION, request(before=99, threshold_dbm='x')))
    return out


if __name__ == '__main__':
    write('observation', cases())
