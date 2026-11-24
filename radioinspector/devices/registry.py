"""Реестр средств измерений и фабрика подключений.

Строки подключения имеют следующий вид:

===========================  =================================================
``scpi://host[:port]``       SCPI поверх TCP-сокета (порт 5025 по умолчанию)
``vxi11://host``             VXI-11 / LXI через внешнюю библиотеку
``serial://COM3:9600``       SCPI через COM-порт
``soapy://<args>``           SDR через SoapySDR
``rtl_tcp://host:port``      SDR через rtl_tcp
``sim://``                   Встроенный генератор измерений
===========================  =================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .base import Instrument, InstrumentError


@dataclass
class DeviceDescriptor:
    """Описание поддерживаемого типа средства измерений."""

    key: str
    title: str
    vendor: str
    transport: str
    notes: str = ""

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "title": self.title,
            "vendor": self.vendor,
            "transport": self.transport,
            "notes": self.notes,
        }


# Один элемент на схему, которую принимает open_instrument.
SUPPORTED_DEVICE_FAMILIES: list[DeviceDescriptor] = [
    DeviceDescriptor("scpi", "Сетевой адаптер SCPI", "", "TCP", "По умолчанию используется порт 5025."),
    DeviceDescriptor("vxi11", "Сетевой адаптер VXI-11", "", "VXI-11", "Доступность зависит от библиотеки VXI-11."),
    DeviceDescriptor("serial", "Последовательный адаптер SCPI", "", "USB/UART", "Укажите порт прибора и скорость обмена."),
    DeviceDescriptor("soapy", "Адаптер SoapySDR", "", "SoapySDR", "Драйвер выбранного SDR должен быть установлен локально."),
    DeviceDescriptor("rtl_tcp", "Клиент rtl_tcp", "", "TCP", "Подключается к запущенному серверу rtl_tcp."),
    DeviceDescriptor("sim", "Синтетический источник", "OpenRadioInspector", "Локальный", "Генерирует учебные измерения."),
]


def open_instrument(connection: str, **kwargs) -> Instrument:
    """Создаёт средство измерений по строке подключения."""
    scheme, _, remainder = connection.partition("://")
    scheme = scheme.lower()

    if scheme == "sim":
        from .simulator import SimulatedInstrument

        return SimulatedInstrument(**kwargs)

    if scheme == "scpi":
        from .scpi import ScpiInstrument

        host, _, port = remainder.partition(":")
        return ScpiInstrument(host, int(port) if port else 5025, **kwargs)

    if scheme == "vxi11":
        from .scpi import Vxi11Instrument

        host, _, resource = remainder.partition("/")
        return Vxi11Instrument(host, resource)

    if scheme == "serial":
        from .serial_scpi import SerialScpiInstrument

        port, _, baud = remainder.partition(":")
        return SerialScpiInstrument(port, int(baud) if baud else 9600, **kwargs)

    if scheme == "soapy":
        from .soapy import SoapyInstrument

        return SoapyInstrument(remainder, **kwargs)

    if scheme in ("rtl_tcp", "rtltcp"):
        from .rtl import RtlTcpInstrument

        host, _, port = remainder.partition(":")
        return RtlTcpInstrument(host, int(port) if port else 1234, **kwargs)

    raise InstrumentError(f"Неизвестная схема подключения: {connection}")


def list_schemes() -> list[str]:
    """Перечень поддерживаемых схем подключения."""
    return [d.key for d in SUPPORTED_DEVICE_FAMILIES]


def describe_devices() -> list[dict]:
    """Описание поддерживаемых типов оборудования."""
    return [d.as_dict() for d in SUPPORTED_DEVICE_FAMILIES]
