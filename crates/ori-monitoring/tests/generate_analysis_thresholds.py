"""Oracle cases for native sweep-threshold, sweep-three-thresholds and sweep-mask-analysis."""
import json

from analysis_support.oracle import case, sweep, write

ADAPTIVE, THREE, MASK = 'sweep_threshold', 'sweep_three_thresholds', 'sweep_mask_analysis'
BIG = 1.7e308


def mask(points=((100_000_000, -90), (100_150_000, -80.5), (100_250_000, 5), (100_300_000, -70)), **changes):
    value = {'format': 'openradioinspector-spectral-mask', 'format_version': 1, 'name': 'Lab',
             'frequency_unit': 'Hz', 'level_unit': 'dBm', 'interpolation': 'linear_dbm',
             'vertices': [{'frequency_hz': hz, 'limit_dbm': level} for hz, level in points]}
    value.update(changes)
    return json.dumps(value, ensure_ascii=False)


def wide(low=-90, high=-90):
    return mask(((0, low), (2 ** 53 - 1, high)))


def request(method, **changes):
    value = {
        ADAPTIVE: {'sweep_id': 's1', 'window_points': 5, 'margin_db': 6},
        THREE: {'sweep_id': 's1', 'levels_dbm': [-90, -80.5, -70]},
        MASK: {'sweep_id': 's1', 'mask_json': mask()},
    }[method]
    value.update(changes)
    return value


def one(levels, grid=None, name='s1', **changes):
    grid = grid or [100_000_000 + 10_000 * i for i in range(len(levels))]
    return [sweep(name, 0.25, frequencies_hz=grid, levels=levels, **changes)]


def spectrum():
    levels = [-95.0 - (i % 7) * 0.37 for i in range(40)]
    levels[0], levels[10], levels[11], levels[12], levels[25], levels[39] = -70, -60.5, -50, -50, -88, -40.1
    return one(levels, settings={'adapter': 'synthetic', 'sequence': 3, 'measurement_qualification': None,
                                 'nested': {'b': [1, -0.0, 1e-7], 'a': 'я'}})


def cases():
    out = []
    for method in (ADAPTIVE, THREE, MASK):
        def add(name, sweeps=(), missing_session=False, **changes):
            out.append(case(f'{method}/{name}', method, request(method, **changes), sweeps,
                            missing_session=missing_session))

        base = [sweep('s1', 0)]
        add('basic', base)
        add('missing-session', missing_session=True)
        add('invalid-before-missing-session', missing_session=True, sweep_id=' ')
        if method != ADAPTIVE:  # The HTTP layer always builds a complete query payload.
            out.append(case(f'{method}/empty', method, {}, missing_session=True))
        add('missing-sweep', sweep_id='nope')
        add('unit', [sweep('s1', 0, stream_id='receiver', level_unit='s_meter_count')])
        add('no-settings', [sweep('s1', 0, settings={'sequence': 1})])
        add('null-setting', [sweep('s1', 0, settings={'adapter': None})])
        add('unsafe-hz', one([-90, -80, -90], [1, 2, 2 ** 53]))
        add('huge-hz', one([-90, -60, -90], [1, 2 ** 63 + 5, 2 ** 64 + 1]))
        add('long-id', one([-90, -60, -90], name='я' * 129), sweep_id='я' * 129)
        for index, value in enumerate(['', '\u001c', 7, None]):
            add(f'bad-id-{index}', sweep_id=value)

    def adaptive(name, sweeps=(), **changes):
        out.append(case(f'{ADAPTIVE}/{name}', ADAPTIVE, request(ADAPTIVE, **changes), sweeps))

    adaptive('spectrum', spectrum(), window_points=9, margin_db=4.5)
    adaptive('window-wider', spectrum(), window_points=101, margin_db=0)
    adaptive('max-margin', spectrum(), window_points=3, margin_db=120)
    adaptive('negative-zero', one([-0.0, 0.0, -0.0, 0.0, -0.0]), margin_db=-0.0)
    adaptive('subnormal', one([5e-324, 5e-324, 1e-323, 5e-324]), margin_db=0)
    adaptive('huge-median', one([BIG, BIG, BIG, BIG]), margin_db=0)
    adaptive('overflow', one([-BIG, 0, BIG, BIG]), margin_db=0)
    adaptive('two-points', one([-90, -80]))
    adaptive('repeated-hz', one([-90, -60, -60, -90, -90], [5, 5, 6, 6, 6]))
    for index, value in enumerate([1, 4, 103, 5.0, True, '5', 10 ** 30]):
        adaptive(f'bad-window-{index}', window_points=value)
    for index, value in enumerate([-0.1, 120.5, True, '6', None, 10 ** 400]):
        adaptive(f'bad-margin-{index}', margin_db=value)

    def three(name, sweeps=(), **changes):
        out.append(case(f'{THREE}/{name}', THREE, request(THREE, **changes), sweeps))

    three('spectrum', spectrum(), levels_dbm=[-60, -96, -96])
    three('equal-is-not-above', one([-80, -80, -70, -70, -80]), levels_dbm=[-80, -70, -0.0])
    three('single-point', one([-80]))
    three('overflow', one([BIG]), levels_dbm=[0, 0, -BIG])
    three('extra-field', extra=1)
    for index, value in enumerate([[], [1, 2], [1, 2, 3, 4], 5, None, [1, True, 3], [1, '2', 3],
                                   [1, None, 3], [1, 2, 10 ** 400]]):
        three(f'bad-levels-{index}', levels_dbm=value)

    def masked(name, sweeps=(), text=None, **changes):
        if text is not None:
            changes['mask_json'] = text
        out.append(case(f'{MASK}/{name}', MASK, request(MASK, **changes), sweeps))

    base = [sweep('s1', 0)]
    masked('spectrum', spectrum(), mask(((99_000_000, -97), (100_110_000, -55), (100_110_001, -93.3),
                                         (100_390_000, -45)), name='  й Маска  '))
    masked('flat', base, wide(-80, -80))
    masked('opposite-signs', base, wide(-BIG, BIG))
    masked('same-sign-huge', base, wide(BIG, 1e308))
    masked('negative-zero', one([0, 1, 2], [0, 5, 10]), mask(((0, -0.0), (10, 0.0))))
    masked('single-point', one([-80], [100_200_000]))
    masked('repeated-hz', one([-80, -70, -60], [100_150_000, 100_150_000, 100_250_000]))
    masked('overflow', one([BIG, 0], [1, 2]), wide(-BIG, -BIG))
    masked('uncovered-low', one([-80, -70], [99_999_999, 100_100_000]))
    masked('uncovered-high', one([-80, -70], [100_000_000, 100_300_001]))
    masked('extra-field', extra=1)
    masked('not-text', mask_json={})
    masked('lookup-before-parse', text='{')
    out.append(case(f'{MASK}/lookup-before-parse-session', MASK, request(MASK, mask_json='{'),
                    missing_session=True))
    masked('parse-before-unit', [sweep('s1', 0, stream_id='receiver', level_unit='s_meter_count')], '{')
    masked('too-large', base, ' ' * 65_537)
    good = mask()
    documents = [
        '', '{', good + 'x', '\ufeff' + good, '[]', '{}', mask(extra=1),
        good.replace('"name"', '"name": "A", "name"'),
        good.replace('"limit_dbm"', '"limit_dbm": 1, "limit_dbm"'),
        good.replace('-80.5', 'NaN'), good.replace('-80.5', '-Infinity'), good.replace('-80.5', '1e999'),
        good.replace('Lab', '\\ud800'), good.replace('100150000', '100150000.0'),
        good.replace('100150000', '1' + '0' * 30), good.replace('-80.5', '1' + '0' * 400),
        good.replace('"format_version": 1', '"format_version": 1.0'),
        good.replace('100000000', '-0'),
        mask(format='other'), mask(format_version=2), mask(format_version=True),
        mask(frequency_unit='MHz'), mask(level_unit='dB'), mask(interpolation='step'),
        mask(name=3), mask(name='a\n'), mask(name='a\u200b'), mask(name='  '), mask(name='я' * 81),
        mask(vertices={}), mask(((1, 0),)), mask(tuple((i, 0) for i in range(129))),
        mask(vertices=[{'frequency_hz': 1}, 2]), mask(((5, 0), (5, 1))), mask(((-1, 0), (5, 1))),
        mask(((0, 0), (2 ** 53, 1))), mask(((0, True), (5, 1))), mask(((0, '1'), (5, 1))),
    ]
    for index, text in enumerate(documents):
        masked(f'document-{index}', base, text)
    return out


if __name__ == '__main__':
    write('thresholds', cases())
