# Разбор содержимого и capability

Слой 0.7 дорожной карты охраны спектра. [Карта](product-spectrum-guard-roadmap.md)

## Что доступно сейчас

- AF PCM: быстрое прослушивание выбранного фрагмента в карточке (`Play fragment`),
  предустановки окна (`Full recording`, `First 5 s`, `Last 5 s`), метки и экспорт
  WAV из карточки события, когда включена capability `audio_evidence_export`.
- `decoded_mode` в карточке Signal ID показывается только если узел подтвердил
  readback частоты приёмника (`ardv1_rx_readback`). Иначе текст: «режим не подтверждён».
- Сводка `Content analysis capabilities` в `Settings → Audio` читает `/api/v1/capabilities`
  fail-closed (`audio_evidence_export`, `ardv1_rx_readback`, флаги `digital_decoder_*`).
  Планировщик IQ в `radioinspector/iq.py` принимает явные профили; каталог
  `IQ_REQUIREMENTS` пуст, пока стандарт не прошёл профиль и тесты.

## Что не заявляется

- Криптографическая расшифровка цифрового трафика.
- Автоматический вердикт «жучок» или «закладка».
- Цифровые режимы и IQ-декодеры без записи в capability узла.

## Wi‑Fi

Опциональный `radioinspector/wifi.py` и клиентский помощник инвентаря
`ori.wifi-inventory.v1` (`WifiInventoryHelper` в WebUI + справочная привязка
каналов 2.4/5 ГГц в `SignalIdWorkbench`) остаются отдельным инвентарём 2.4/5 ГГц
(`calibration: "uncalibrated_adapter_rssi"`, `guard_dbm_mixed: false`).
Его уровни RSSI никогда не смешивают с Guard dBm без калибровочного профиля.

Статус: реализовано и проверено синтетическими тестами в WebUI (`hardware_tested: false`);
аппаратная приёмка цифровых декодеров не выполнена.
