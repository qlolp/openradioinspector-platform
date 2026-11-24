# Протоколы измерений и DOCX

`docx_report.py` формирует протокол напрямую в WordprocessingML без Pandoc, LibreOffice, `python-docx` или других обязательных зависимостей. Поддерживаются заголовки, статическое содержание, абзацы, таблицы с фиксированной шириной, header, footer и номер текущей страницы. Файл записывается атомарным replace.

## CLI

```bash
# Markdown/HTML-текст по-прежнему доступен.
python3 -m radioinspector report \
  --database ./data/sample.pan --output protocol.md

# Нативный DOCX.
python3 -m radioinspector report \
  --database ./data/sample.pan --format docx --output protocol.docx
```

`--format` принимает `md` (по умолчанию) и `docx`. Для DOCX укажите `--output`. Свой текстовый шаблон передайте через `--template`. Доступные поля ORI, единицы и правила подстановки приведены в справочнике. [Поля протокола](report-keywords.md)

## Формат документа

Парсер преобразует заголовки Markdown первого, второго и третьего уровней в стили Word, а строки вида `| a | b |` — в таблицу с равной шириной колонок. Строки-разделители Markdown в DOCX пропускаются. Заголовки содержания фиксируются при генерации. Word обновляет номера страниц через поля `PAGEREF` при открытии документа.

Пакет содержит `document.xml`, `styles.xml`, `settings.xml`, `header1.xml`, `footer1.xml`, relationships и свойства документа. Он проходит проверку OOXML/XSD и семантических связей; визуальный предпросмотр Word/WPS этим не заменяется.
