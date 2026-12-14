"""Byte-for-byte contract for the original deterministic sweep generator."""
from pathlib import Path
import unittest

from benchmarks.ori_bench import source
from benchmarks.ori_bench.config import Config


def original_sweep(config, index):
    """Independent scalar oracle from the pre-optimization benchmark."""
    start = source.start_us(config, 'sweep', index)
    edges = (-100.125, -0.0, -1.0000000000000002, -32.75)
    return dict(id=source.identifier(config, 'sweep', index), session_id=config.session_id,
                stream_id=config.spectrum_id, interval=source.interval(start, start + 70_000),
                frequencies_hz=[100_000_001 + 1000 * j for j in range(config.points)],
                levels=[edges[j] if j < 4 else -100.0 + ((index + j) % 128) / 8
                        for j in range(config.points)],
                level_unit='dBm', settings=dict(adapter='synthetic-benchmark', synthetic=True,
                                               generator_output=False, rbw_hz=10_000, benchmark_index=index))


def config_for(points):
    return Config('http://127.0.0.1:1', Path('/unused'), run_id='synthetic-sweep', points=points)


class SyntheticSweepTests(unittest.TestCase):
    def test_serialization_matches_scalar_source_for_all_phases_and_boundaries(self):
        for points in (1, 2, 3, 4, 5, 127, 128, 129, 290, 4096, 65_536):
            config = config_for(points)
            indices = range(128) if points <= 4096 else (0, 1, 126, 127, 128, 17_999)
            for index in indices:
                with self.subTest(points=points, index=index):
                    expected = source.encode(original_sweep(config, index))
                    self.assertEqual(source.encode(source.sweep(config, index)), expected)

    def test_edits_cannot_change_other_sweeps_or_the_cached_template(self):
        config = config_for(4096)
        first = source.sweep(config, 127)
        same = source.sweep(config, 127)
        next_period = source.sweep(config, 255)
        first['frequencies_hz'][0] = 0
        first['levels'][1] = 0.0
        first['levels'].clear()
        first['interval'].clear()
        first['settings'].clear()
        for index, result in [(127, same), (255, next_period), (127, source.sweep(config, 127))]:
            self.assertEqual(source.encode(result), source.encode(original_sweep(config, index)))

    def test_cache_retains_one_immutable_width_and_no_indexed_arrays(self):
        for points in (1, 4096, 65_536, 290):
            source.sweep(config_for(points), 12345)
            self.assertIsInstance(source._sweep_grid(points), tuple)
            self.assertEqual(len(source._sweep_grid(points)), points)
        info = source._sweep_grid.cache_info()
        self.assertEqual((info.maxsize, info.currsize), (1, 1))
        self.assertEqual(len(source._LEVEL_PERIOD), 128)
        with self.assertRaises(ValueError):
            source._sweep_grid(65_537)
