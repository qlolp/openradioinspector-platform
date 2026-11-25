"""OpenRadioInspector — открытый комплекс программ для исследования
радиочастотного спектра и измерения параметров высокочастотных излучений.

Пакет реализует функциональный аналог комплекса измерительных программ
«Инспектор» (RadioInspector) на открытых компонентах:

* :mod:`radioinspector.units` — преобразования единиц измерения;
* :mod:`radioinspector.trace` — модель спектральной характеристики;
* :mod:`radioinspector.measurements` — алгоритмы измерения параметров
  излучений (полоса β/2, полоса по уровню −N дБ, напряжённость поля, оценка
  центральной частоты);
* :mod:`radioinspector.threshold` — линия порога;
* :mod:`radioinspector.signals` — список сигналов, превысивших порог;
* :mod:`radioinspector.panorama` — база данных панорам;
* :mod:`radioinspector.assignments` — база данных частотных присвоений;
* :mod:`radioinspector.occupancy` — оценка загрузки спектра;
* :mod:`radioinspector.interference` — поиск источников помех;
* :mod:`radioinspector.geoloc` — карты покрытия и амплитудная пеленгация;
* :mod:`radioinspector.devices` — управление средствами измерений;
* :mod:`radioinspector.export` — форматы обмена данными;
* :mod:`radioinspector.reporting` — формирование протоколов;
* :mod:`radioinspector.web` — веб-интерфейс.
"""

from __future__ import annotations

from importlib import import_module as _import_module
from typing import TYPE_CHECKING

from .field_strength import field_strength_rms_v2

# The calibration module and the public legacy function share a name. Load
# the module first so a later calibration import cannot shadow the function.
globals().pop("field_strength", None)

__version__ = "0.4.0.dev0"

if TYPE_CHECKING:
    from .assignments import Assignment, AssignmentDatabase
    from .interference import detect_interference
    from .measurements import (
        bandwidth_at_level,
        center_frequency_centroid,
        field_strength,
        measure_signal,
        occupied_bandwidth_beta2,
    )
    from .occupancy import band_occupancy, occupancy_from_store
    from .panorama import PanoramaLibrary, PanoramaStore, ScanSettings
    from .signals import SignalList
    from .threshold import ThresholdLine
    from .trace import Trace

# Keep package imports light for CLI help, version and service probes.
_EXPORT_MODULES = {
    "Assignment": "assignments",
    "AssignmentDatabase": "assignments",
    "PanoramaLibrary": "panorama",
    "PanoramaStore": "panorama",
    "ScanSettings": "panorama",
    "SignalList": "signals",
    "ThresholdLine": "threshold",
    "Trace": "trace",
    "bandwidth_at_level": "measurements",
    "band_occupancy": "occupancy",
    "center_frequency_centroid": "measurements",
    "detect_interference": "interference",
    "field_strength": "measurements",
    "field_strength_rms_v2": "measurements",
    "measure_signal": "measurements",
    "occupancy_from_store": "occupancy",
    "occupied_bandwidth_beta2": "measurements",
}
_SUBMODULES = frozenset(_EXPORT_MODULES.values()) | {"contracts", "units"}
__all__ = ["__version__", *_EXPORT_MODULES]


def __getattr__(name: str):
    if name in _EXPORT_MODULES:
        value = getattr(_import_module("." + _EXPORT_MODULES[name], __name__), name)
    elif name in _SUBMODULES:
        value = _import_module("." + name, __name__)
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()).union(__all__, _SUBMODULES))
