"""Oracle cases for native sweep-comparison, sweep-average-comparison and sweep-average-change-detection."""
import copy

from analysis_support.oracle import case, sweep, write

PAIR, AVERAGE, DETECT = 'compare_sweeps', 'sweep_average_comparison', 'sweep_average_change_detection'
HUGE = 10 ** 400
GRID = [100_000_000 + 25_000 * i for i in range(10)]


def pair(reference='r', target='t'):
    return {'reference_id': reference, 'target_id': target}


def average(references=('a', 'b'), target='t'):
    return {'reference_ids': list(references), 'target_id': target}


def detect(threshold=6, bins=2, **changes):
    return {**average(**changes), 'minimum_increase_db': threshold, 'minimum_bins': bins}


def wide(name, start, levels, **changes):
    return sweep(name, start, 0.25, frequencies_hz=GRID, levels=levels, **changes)


def cases():
    out = []

    def adder(method):
        def add(name, payload, sweeps=(), **extra):
            out.append(case(f'{method}/{name}', method, copy.deepcopy(payload), sweeps, **extra))
        return add

    add = adder(PAIR)
    r = sweep('r', 0)
    t = sweep('t', 2.125, levels=[-88.5, -75.25, -80.0, -90.125])
    add('pair', pair(), [r, t])
    add('self', pair(target='r'), [r])
    add('all-negative', pair(), [r, sweep('t', 1, levels=[-100.5, -80.25, -95.0, -105.125])])
    add('all-positive', pair(), [r, sweep('t', 1, levels=[-80.5, -60.25, -75.0, -85.125])])
    add('duplicates-and-metadata', pair(), [
        sweep('r', 0, frequencies_hz=[100, 200, 200, 400], settings={'a': 1, 'b': [0, {'c': 'я'}], 'sequence': 1}),
        sweep('t', 1, frequencies_hz=[100, 200, 200, 400], levels=[-90, -70, -85, -95],
              settings={'b': [-0.0, {'c': 'я'}], 'a': 1.0, 'measurement_qualification': None})])
    add('unsafe-hz', pair(), [sweep(n, i, frequencies_hz=[1, 2, 3, 2 ** 53]) for i, n in enumerate('rt')])
    add('other-stream', pair(), [r, sweep('t', 1, stream_id='other')])
    add('unit', pair(), [r, sweep('t', 1, level_unit='dBuV')])
    add('grid', pair(), [r, sweep('t', 1, frequencies_hz=[1, 2, 3, 4])])
    add('no-settings', pair(), [sweep('r', 0, settings={'sequence': 1}), t])
    add('null-setting', pair(), [r, sweep('t', 1, settings={'a': [None]})])
    add('settings-differ', pair(), [r, sweep('t', 1, settings={'adapter': 'synthetic', 'rbw_hz': True})])
    add('overflow', pair(), [sweep('r', 0, levels=[-1.7e308] * 4), sweep('t', 1, levels=[1.7e308] * 4)])
    add('missing-session', pair(), missing_session=True)
    add('missing-sweep', pair(), [r])
    add('blank-reference', pair(reference=' '), missing_session=True)
    add('bad-target', pair(target=5))

    a = wide('a', 4.5, [-90.0, -91.5, -88.25, -70.0, -95.0, -92.0, -90.0, -89.0, -93.5, -90.0])
    b = wide('b', 1, [-92.0, -90.5, -89.75, -64.0, -95.0, -91.0, -94.0, -87.0, -93.0, -96.0])
    c = wide('c', 2, [-91.0, -93.0, -87.0, -67.5, -95.0, -90.0, -92.0, -88.5, -94.25, -91.0])
    target = wide('t', 10, [-91.0, -80.0, -70.0, -60.0, -95.0, -80.0, -100.0, -75.0, -75.0, -80.0])
    sources = [a, b, c, target]

    add = adder(AVERAGE)
    add('average', average(('a', 'b', 'c')), sources)
    add('reordered', average(('c', 'a')), sources)
    add('equal', average(), [sweep('a', 0), sweep('b', 1), sweep('t', 2)])
    add('sixteen', average([f's{i}' for i in range(16)]),
        [sweep(f's{i}', i, levels=[-100 + i * 1.3, -80 - i * 0.7, -60.0, -90 + i % 3]) for i in range(16)]
        + [sweep('t', 20)])
    add('extreme-spread', average(), [sweep('a', 0, levels=[1.7e308, -1e4, 0.0, 1e-300]),
                                      sweep('b', 1, levels=[-1.7e308, -90.0, -0.0, 2e-300]), sweep('t', 2)])
    add('overflow', average(), [sweep('a', 0, levels=[-1.7e308] * 4), sweep('b', 1, levels=[-1.7e308] * 4),
                                sweep('t', 2, levels=[1.7e308] * 4)])
    add('unsafe-hz', average(), [sweep(n, i, frequencies_hz=[1, 2, 3, 2 ** 53]) for i, n in enumerate('abt')])
    add('other-stream', average(), [a, b | {'stream_id': 'other'}, target])
    add('unit', average(), [a, b, target | {'level_unit': 'dBFS'}])
    add('settings-differ', average(), [a | {'settings': {'adapter': 'x'}}, b, target])
    add('missing-session', average(), missing_session=True)
    add('invalid-before-missing-session', {}, missing_session=True)
    add('missing-sweep', average(('a', 'zz'), 'yy'), [a])
    add('missing-target', average(), [a, b])
    for name, payload in (
            ('extra', average() | {'x': 1}), ('one', average(['a'])), ('many', average(['a'] * 17)),
            ('not-list', average() | {'reference_ids': 'ab'}), ('blank', average(['a', ' '])),
            ('long', average(target='я' * 129)), ('number', average(['a', 1])),
            ('repeat', average(['a', 'a'], 'a')), ('target-inside', average(['a', 't']))):
        add(f'invalid-{name}', payload)

    add = adder(DETECT)
    add('regions', detect(references=('a', 'b', 'c')), sources)
    add('single-bins', detect(5.5, 1), sources)
    add('zero-threshold', detect(0, 1), sources)
    add('no-regions', detect(120, 16384), sources)
    add('ties', detect(10, 2), [wide('a', 0, [-90.0] * 10), wide('b', 1, [-90.0] * 10),
                                wide('t', 2, [-80.0, -75.0, -75.0, -90.0, -80.0, -90.0, -90.0, -90.0, -80.0, -80.0])])
    add('other-stream', detect(), [a, b | {'stream_id': 'other'}, target])
    add('missing-session', detect(), missing_session=True)
    add('invalid-before-missing-session', {}, missing_session=True)
    add('missing-sweep', detect(), [a])
    add('invalid-sources-first', detect(-1, 0, references=['a']))
    for name, payload in (('negative', detect(-0.5)), ('high', detect(120.5)), ('bool', detect(True)),
                          ('text', detect('5')), ('huge', detect(HUGE)), ('zero-bins', detect(bins=0)),
                          ('many-bins', detect(bins=16385)), ('float-bins', detect(bins=2.0)),
                          ('bool-bins', detect(bins=True))):
        add(f'invalid-{name}', payload)
    return out


if __name__ == '__main__':
    write('compare', cases())
