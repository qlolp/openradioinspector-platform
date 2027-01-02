"""Oracle cases for native field-strength-rms-v2, rf-explorer-band-power and sweep-tolerance-envelope."""
import copy
import json

from analysis_support.oracle import ROOT, case, sweep, write
from tests.test_rf_explorer_survey_export import START, STEP, sweep as survey_window  # noqa: E402

FIELD, POWER, ENVELOPE = 'field_strength_rms_v2', 'rf_explorer_band_power', 'sweep_tolerance_envelope'
FIXTURE = json.loads((ROOT / 'tests/fixtures/field-strength-rms-v2.json').read_text(encoding='utf-8'))
HUGE = 10 ** 400


def field_source(**changes):
    raw = FIXTURE['source']
    value = {key: raw[key] for key in ('frequencies_hz', 'levels', 'level_unit', 'settings')}
    value.update(changes)
    return sweep('src', 0, 1, **value)


def field_request(frequency=200, sweep_id='src', **profile):
    calibration = copy.deepcopy(FIXTURE['request']['calibration'])
    calibration.update(profile)
    return {'sweep_id': sweep_id, 'frequency_hz': frequency, 'calibration': calibration}


def points(**changes):
    items = copy.deepcopy(FIXTURE['request']['calibration']['points'])
    for item in items:
        item.update(changes)
    return items


def window(name, tile=1, levels=None, drop=(), unit='dBm', **settings):
    raw = survey_window(tile, total=20, points=16)['measurement']
    recorded = {**raw['settings'], **settings}
    for key in drop:
        recorded.pop(key)
    return sweep(name, tile, 0.125, frequencies_hz=raw['frequencies_hz'],
                 levels=levels or raw['levels'], level_unit=unit, settings=recorded)


def cases():
    out = []

    def adder(method):
        def add(name, payload, sweeps=(), **extra):
            item = case(f'{method}/{name}', method, copy.deepcopy(payload), sweeps, **extra)
            result = item['expected'].get('result')
            if result and method == FIELD:
                # Python orders interpolated coefficients by string hash.
                calibration = result['calibration']
                calibration['coefficients'] = dict(sorted(calibration['coefficients'].items()))
            out.append(item)
        return add

    add = adder(FIELD)
    source = [field_source()]
    context = FIXTURE['source']['settings']
    add('interpolated', field_request(), source)
    add('exact-point', field_request(100), source)
    add('unknown-uncertainty', field_request(points=points(uncertainty_db=None)), source)
    add('integer-coefficients', field_request(100, impedance_ohm=50, rbw_hz=1000.0, points=points(
        antenna_factor_db_per_m=20, cable_loss_db=2, preamp_gain_db=10, level_correction_db=0, uncertainty_db=3)),
        source)
    add('unicode-digest', field_request(id='тракт "А"\\\n\t\x01\x7f😀', uncertainty_basis='k=2',
                                        points=points(cable_loss_db=1e-7, level_correction_db=-0.0,
                                                      preamp_gain_db=1.5e-5)), source)
    add('offset-validity', field_request(valid_from='2026-11-11 15:00:00+03:00',
                                         valid_until='2026-11-11T12:00:01.0000009Z'), source)
    add('short-validity', field_request(valid_from='20261111T1200Z', valid_until='2026-11-11T07:00:01.5-0500'),
        source)
    for unit, level in (('dBW', -97.3), ('W', 2e-7), ('mW', 0.003), ('µW', 4.2), ('dBmV', -20.5),
                        ('дБмкВ', 41.25), ('V', 0.001), ('mV', 3.5), ('μV', 120.0), ('dBuV/m', 61.5),
                        ('dBV/m', -58.5), ('V/m', 0.02), ('mV/m', 7.0), ('uV/m', 900.0), (' дБм ', -60.0),
                        ('s_meter_count', 120.0), ('dBFS', -30.0), ('V', -1.0), ('W', 0.0), ('dBm', 4000.0),
                        ('dBuV/m', 7000.0), ('V/m', 0.0)):
        add(f'unit-{unit.strip()}-{level}', field_request(), [field_source(level_unit=unit, levels=[level] * 3)])
    add('expired', field_request(valid_until='2026-11-11T12:00:00.5Z'), source)
    add('wrong-chain', field_request(measurement_chain_id='other'), source)
    add('bool-context', field_request(rbw_hz=1), [field_source(settings={**context, 'rbw_hz': True})])
    add('no-context', field_request(), [field_source(settings={})])
    add('no-bin', field_request(150), source)
    add('duplicate-bin', field_request(), [field_source(frequencies_hz=[200, 200, 300])])
    add('extrapolation', field_request(300, points=points()[:1]), source)
    wide = points()
    wide[0]['cable_loss_db'], wide[1]['cable_loss_db'] = -1.7e308, 1.7e308
    add('overflowing-span', field_request(points=wide), source)
    add('overflowing-span-field', field_request(points=wide), [field_source(level_unit='dBuV/m')])
    wide = points()
    wide[0]['cable_loss_db'], wide[1]['cable_loss_db'] = -10 ** 308, 10 ** 308
    add('overflowing-int-span', field_request(points=wide), source)
    add('missing-session', field_request(), missing_session=True)
    add('invalid-before-missing-session', {}, missing_session=True)
    add('missing-sweep', field_request(sweep_id='nope'))
    invalid = {
        'id': field_request(sweep_id=' '), 'long-id': field_request(sweep_id='я' * 513),
        'frequency': field_request(200.0), 'negative': field_request(-1), 'profile': {**field_request(), 'calibration': {}},
        'text': field_request(reference_plane=5), 'version': field_request(version=0),
        'detector': field_request(detector='PEAK'), 'impedance': field_request(impedance_ohm=0),
        'huge': field_request(rbw_hz=HUGE), 'time-type': field_request(valid_from=5),
        'time-naive': field_request(valid_from='2020-01-01'), 'time-naive-clock': field_request(valid_until='2030-01-01T00:00'),
        'time-bad': field_request(valid_from='2020-02-30T00:00:00Z'), 'time-leap': field_request(valid_from='2020-01-01T00:00:60Z'),
        'time-range': field_request(valid_from='0001-01-01T00:00:00+01:00'),
        'time-order': field_request(valid_until='2019-01-01T00:00:00Z'), 'no-points': field_request(points=[]),
        'point': field_request(points=[{}]), 'order': field_request(points=points()[::-1]),
        'coefficient': field_request(points=points(cable_loss_db=None)),
        'uncertainty': field_request(points=points(uncertainty_db=-1)),
    }
    for name, payload in invalid.items():
        add(f'invalid-{name}', payload)

    add = adder(POWER)
    varied = [-100 + (i * 37 % 90) / 2 for i in range(16)]
    frame = [window('w', levels=varied)]

    def band(start=START, stop=START + 3 * STEP, sweep_id='w'):
        return {'sweep_id': sweep_id, 'start_hz': start, 'stop_hz': stop}

    add('flat', band(), [window('w')])
    add('whole-window', band(stop=START + 15 * STEP), frame)
    add('inner', band(START + 5 * STEP, START + 7 * STEP), frame)
    raw = survey_window(1)['measurement']
    add('full-frame', band(stop=START + 111 * STEP), [sweep(
        'w', 0, 1, frequencies_hz=raw['frequencies_hz'], settings=raw['settings'],
        levels=[-110 + (i * 53 % 120) / 2 for i in range(112)])])
    add('float-identity', band(), [window('w', device_identity={
        'main_model': 3.0, 'expansion_model': 5, 'firmware': '01.34'})])
    add('off-grid', band(START + 1), frame)
    add('outside', band(stop=START + 16 * STEP), frame)
    add('max-hold', band(), [window('w', detector='max_hold', detector_code=4, artifact_kind='processed_trace')])
    add('unit', band(), [window('w', unit='dBuV')])
    add('gaps', band(), [window('w', rbw_hz=5000)])
    add('bad-level', band(), [window('w', levels=[-90.1] * 16)])
    add('short', band(), [sweep('w', 0, settings=frame[0]['settings'])])
    add('missing-session', band(), missing_session=True)
    add('invalid-before-missing-session', {}, missing_session=True)
    add('missing-sweep', band(sweep_id='nope'))
    add('invalid-order', band(START, START))
    add('invalid-float', band(float(START)))
    add('invalid-id', band(sweep_id='x' * 129))
    refusals = [
        {'adapter': 'tinysa'}, {'settings_readback': 1}, {'simulated': None},
        {'device_identity': {'main_model': 3, 'expansion_model': 5, 'firmware': '01.33'}},
        {'step_hz': 10000.0}, {'points': 17}, {'step_hz': 10 ** 30}, {'step_hz': -STEP},
        {'active_input': 'left'}, {'active_board': 'main', 'active_input': 'left',
                                   'board_min_hz': 240_000_000, 'board_max_hz': 960_000_000},
        {'board_min_hz': False}, {'rbw_hz': 15001}, {'board_max_span_hz': 10 ** 30 + 1},
        {'board_max_span_hz': 10 ** 30}, {'board_max_span_hz': -10 ** 30}, {'board_max_span_hz': 100_000},
        {'rbw_hz': 2000}, {'amplitude_top_dbm': -120}, {'amplitude_bottom_dbm': 'x'},
        {'detector_code': 6}, {'detector': 'max'}, {'artifact_kind': 'processed_trace'},
        {'offset_db': 10000}, {'offset_db': -100}, {'level_encoding': 'raw'},
    ]
    for index, changes in enumerate(refusals):
        add(f'readback-{index}', band(), [window('w', **changes)])

    add = adder(ENVELOPE)

    def envelope(upper=2, lower=3, reference='r', target='t'):
        return {'reference_id': reference, 'target_id': target,
                'upper_deviation_db': upper, 'lower_deviation_db': lower}

    pair = [sweep('r', 0), sweep('t', 1, levels=[-80.0, -80.0, -85.0, -93.125])]
    add('generic', envelope(), pair)
    add('self', envelope(0, -0.0, target='r'), pair[:1])
    add('duplicates', envelope(0.5, 1.5), [
        sweep('r', 0, frequencies_hz=[100, 200, 200, 400], settings={'a': 1, 'sequence': 1}),
        sweep('t', 1, frequencies_hz=[101, 200, 200, 200],
              settings={'a': 1.0, 'measurement_qualification': None})])
    shifted = [-88.5, -95.5] + [-91.5] * 14
    add('tiles', envelope(), [window('r'), window('t', 2, levels=shifted)])
    survey = {**frame[0]['settings']['survey'], 'extra': 1}
    add('survey-extra', envelope(), [window('r'), window('t', survey=survey)])
    add('survey-bad', envelope(), [window('r'), window('t', survey=[1])])
    add('readback', envelope(), [window('r', rbw_hz=1), window('t')])
    add('other-stream', envelope(), [pair[0], sweep('t', 1, stream_id='other')])
    add('unit', envelope(), [pair[0], sweep('t', 1, level_unit='dBuV')])
    add('unsafe-hz', envelope(), [sweep('r', 0, frequencies_hz=[1, 2, 3, 2 ** 53]), pair[1]])
    add('no-settings', envelope(), [sweep('r', 0, settings={'sequence': 1}), pair[1]])
    add('null-setting', envelope(), [sweep('r', 0, settings={'a': [None]}), pair[1]])
    add('settings-differ', envelope(), [sweep('r', 0, settings={'adapter': 'synthetic', 'rbw_hz': True}), pair[1]])
    add('overflow', envelope(1.7e308), [sweep('r', 0, levels=[1.7e308] * 4), pair[1]])
    add('missing-session', envelope(), missing_session=True)
    add('invalid-before-missing-session', {}, missing_session=True)
    add('missing-sweep', envelope(), pair[:1])
    add('invalid-upper', envelope(-1, reference=''))
    add('invalid-lower', envelope(lower=True))
    add('invalid-huge', envelope(lower=HUGE))
    add('invalid-id', envelope(target=' '))
    return out


if __name__ == '__main__':
    write('web-analyses', cases())
