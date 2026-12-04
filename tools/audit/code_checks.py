"""Статические проверки исходного кода без внешних зависимостей.

Инструмент применяет набор эвристик к модулям пакета и печатает находки с
указанием файла и строки. Каждое правило помечено идентификатором, чтобы
результат можно было отфильтровать и обсуждать по существу, а не по совпадению
строк.

Запуск:

    python3 tools/audit/code_checks.py radioinspector
    python3 tools/audit/code_checks.py radioinspector --rule BARE-EXCEPT
"""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

SECRET_RE = re.compile(
    r"""(?i)\b(password|passwd|secret|api[_-]?key|token|private[_-]?key)\b['"]?\s*[:=]\s*["'][^"']{6,}["']"""
)


BASELINE_VERSION = 1
BASELINED_RULES = frozenset({
    "ASSERT-IN-PROD", "BARE-EXCEPT", "DYNAMIC-CODE", "GLOBAL",
    "MUTABLE-DEFAULT", "SHELL", "SWALLOW-EXC", "UNSAFE-PICKLE",
})
ALWAYS_NEW_RULES = frozenset({"SECRET", "SYNTAX"})
SYMBOL_NODES = (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
FindingKey = tuple[str, str, str, str]
Scope = dict[str, str]


def syntax_key(node: object) -> object:
    """Represent syntax independently of ast.dump formatting and optional empty fields."""
    if isinstance(node, ast.AST):
        fields = (
            (name, syntax_key(value))
            for name, value in sorted(ast.iter_fields(node))
            if value is not None and value != []
        )
        return type(node).__name__, tuple(fields)
    if isinstance(node, list):
        return tuple(syntax_key(item) for item in node)
    return node


@dataclass
class Finding:
    """Находка статического анализа."""

    rule: str
    path: str
    line: int
    message: str
    symbol: str = "<module>"
    fingerprint: str = ""

    def baseline_key(self) -> FindingKey:
        return self.rule, self.path, self.symbol, self.fingerprint

    def format(self) -> str:
        return f"{self.rule:<16} {self.path}:{self.line:<5} {self.message}"


class Checker(ast.NodeVisitor):
    """Сбор находок по одному модулю."""

    def __init__(self, path: Path) -> None:
        self.path = path.as_posix()
        self.findings: list[Finding] = []
        self.is_test = "tests" in path.parts or path.name.startswith("test_")
        self.aliases: dict[str, str] = {}
        self.imported: dict[str, int] = {}
        self.used_names: set[str] = set()
        self.parents: list[ast.AST] = []

    # -- вспомогательное ---------------------------------------------------
    def visit(self, node: ast.AST) -> None:
        self.parents.append(node)
        try:
            super().visit(node)
        finally:
            self.parents.pop()

    def add(
        self, rule: str, node: ast.AST, message: str, *, identity: str = "", resolved_callee: str = "",
    ) -> None:
        symbol = ".".join(parent.name for parent in self.parents if isinstance(parent, SYMBOL_NODES))
        fingerprint = ""
        if rule in BASELINED_RULES:
            syntax = identity or repr(syntax_key(node))
            if resolved_callee:
                syntax = f"{resolved_callee}:{syntax}"
            if isinstance(node, ast.ExceptHandler):
                # A silent handler's syntax alone does not identify the operation it protects.
                syntax += repr(syntax_key(self.parents[-2].body))
            fingerprint = hashlib.sha256(syntax.encode("utf-8")).hexdigest()
        self.findings.append(Finding(rule, self.path, node.lineno, message, symbol or "<module>", fingerprint))

    # -- обход -------------------------------------------------------------
    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            name = alias.asname or alias.name.split(".")[0]
            self.aliases[name] = alias.name if alias.asname else name
            self.imported[name] = node.lineno

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "__future__":
            return
        for alias in node.names:
            if alias.name != "*":
                name = alias.asname or alias.name
                self.aliases[name] = f"{node.module}.{alias.name}"
                self.imported[name] = node.lineno

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self.used_names.add(node.id)

    def visit_Assign(self, node: ast.Assign) -> None:
        if any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
            self.used_names.update(
                value.value for value in ast.walk(node.value)
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            )
        self.generic_visit(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is None:
            self.add("BARE-EXCEPT", node, "except без типа — глушит любые ошибки")
        elif isinstance(node.type, ast.Name) and node.type.id == "Exception":
            body = node.body
            silent = all(isinstance(stmt, ast.Pass) for stmt in body)
            if silent:
                self.add("SWALLOW-EXC", node, "except Exception: pass — ошибка теряется")
            elif len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                self.add("SWALLOW-EXC", node, "except Exception без логирования")
        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        args = node.args
        positional = args.posonlyargs + args.args
        positional_defaults = zip(reversed(positional), reversed(args.defaults))
        keyword_defaults = zip(args.kwonlyargs, args.kw_defaults)
        for argument, default in (*positional_defaults, *keyword_defaults):
            if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                self.add(
                    "MUTABLE-DEFAULT",
                    node,
                    f"изменяемый аргумент по умолчанию в {node.name}()",
                    identity=f"{argument.arg}={syntax_key(default)!r}",
                )
        branches = sum(
            1
            for n in ast.walk(node)
            if isinstance(n, (ast.If, ast.For, ast.While, ast.Try, ast.With))
        )
        length = (node.end_lineno or node.lineno) - node.lineno
        if branches >= 12:
            self.add("COMPLEXITY", node, f"{node.name}(): ветвлений {branches}")
        if length >= 150 and not self.is_test:
            self.add("LONG-FUNC", node, f"{node.name}(): {length} строк")
        self.generic_visit(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Assert(self, node: ast.Assert) -> None:
        if not self.is_test:
            self.add("ASSERT-IN-PROD", node, "assert в рабочем коде — снимается флагом -O")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Name):
            name = self.aliases.get(func.id, func.id)
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            module = self.aliases.get(func.value.id, func.value.id)
            name = f"{module}.{func.attr}"
        else:
            name = ""
        if name in ("eval", "exec", "compile", "builtins.eval", "builtins.exec", "builtins.compile"):
            self.add("DYNAMIC-CODE", node, f"{name}() — динамическая обработка кода", resolved_callee=name)
        if name in ("pickle.load", "pickle.loads", "marshal.load", "marshal.loads", "shelve.open"):
            self.add("UNSAFE-PICKLE", node, f"{name}() — десериализация данных", resolved_callee=name)
        shell_functions = ("subprocess.run", "subprocess.Popen", "subprocess.call",
                           "subprocess.check_call", "subprocess.check_output")
        if name in ("os.system", "os.popen") or (name in shell_functions and any(
            kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in node.keywords
        )):
            self.add("SHELL", node, f"{name}() — вызов оболочки", resolved_callee=name)
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        self.add("GLOBAL", node, f"global {', '.join(node.names)}")
        self.generic_visit(node)


def analyse(path: Path, *, strict: bool = False) -> tuple[list[Finding], list[str]]:
    """Находки и неиспользуемые импорты для одного файла."""
    source = path.read_text(encoding="utf-8", errors="strict" if strict else "replace")
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [Finding("SYNTAX", path.as_posix(), exc.lineno or 0, "синтаксическая ошибка")], []

    checker = Checker(path)
    checker.visit(tree)
    findings = list(checker.findings)

    for line, content in enumerate(source.splitlines(), 1):
        for match in SECRET_RE.finditer(content):
            findings.append(Finding("SECRET", path.as_posix(), line, f"литерал в поле {match.group(1)}"))
    unused = [(name, line) for name, line in checker.imported.items() if name not in checker.used_names]
    for name, line in sorted(unused, key=lambda item: item[1]):
        findings.append(Finding("UNUSED-IMPORT", path.as_posix(), line, f"импорт {name} не используется"))
    return findings, [name for name, _ in unused]


class AuditError(ValueError):
    """Ошибка конфигурации локальной проверки."""


def scoped_targets(paths: list[str]) -> tuple[Scope, list[Path]]:
    cwd = Path.cwd()
    scope: Scope = {}
    targets: set[Path] = set()

    def walk_error(error: OSError) -> None:
        raise error

    for raw in paths:
        path = Path(raw).resolve(strict=True)
        if not path.is_relative_to(cwd):
            raise AuditError("область проверки выходит за пределы рабочего каталога")
        relative = path.relative_to(cwd)
        name = relative.as_posix()
        if path.is_dir():
            scope[name] = "directory"
            directory_files = set()
            for directory, subdirs, files in os.walk(relative, onerror=walk_error):
                folder = Path(directory)
                if any((folder / subdir).is_symlink() for subdir in subdirs):
                    raise AuditError("область проверки содержит ссылку на каталог")
                for filename in files:
                    candidate = folder / filename
                    if candidate.suffix == ".py":
                        if candidate.is_symlink() or not candidate.is_file():
                            raise AuditError("исходный файл не является обычным файлом")
                        directory_files.add(candidate)
            if not directory_files:
                raise AuditError("в каталоге проверки нет файлов Python")
            targets.update(directory_files)
        elif path.is_file() and path.suffix == ".py":
            scope[name] = "file"
            targets.add(relative)
        else:
            raise AuditError("укажите каталоги или файлы Python")
    return scope, sorted(targets)


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise AuditError("базовая линия содержит повторяющееся поле")
    return fields


def read_baseline(path: Path, scope: Scope) -> Counter[FindingKey]:
    data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict) or data.keys() != {"version", "scope", "findings"}:
        raise AuditError("неверная структура базовой линии")
    if type(data["version"]) is not int or data["version"] != BASELINE_VERSION:
        raise AuditError("неподдерживаемая версия базовой линии")
    if data["scope"] != scope:
        raise AuditError("область проверки не совпадает с базовой линией")
    if not isinstance(data["findings"], list):
        raise AuditError("неверный список находок в базовой линии")

    expected: Counter[FindingKey] = Counter()
    for finding in data["findings"]:
        if not isinstance(finding, dict) or finding.keys() != {"rule", "path", "symbol", "fingerprint", "count"}:
            raise AuditError("неверная запись находки в базовой линии")
        rule, source, symbol, fingerprint, count = (
            finding[field] for field in ("rule", "path", "symbol", "fingerprint", "count")
        )
        if (not all(isinstance(field, str) for field in (rule, source, symbol, fingerprint))
                or rule not in BASELINED_RULES
                or not (symbol == "<module>" or all(part.isidentifier() for part in symbol.split(".")))
                or not re.fullmatch(r"[0-9a-f]{64}", fingerprint)
                or type(count) is not int or count < 1):
            raise AuditError("неверные поля находки в базовой линии")
        source_path = PurePosixPath(source)
        if (source_path.is_absolute() or ".." in source_path.parts or "\\" in source
                or source_path.suffix != ".py" or source_path.as_posix() != source
                or not any(source == target if kind == "file" else source_path.is_relative_to(target)
                           for target, kind in scope.items())):
            raise AuditError("путь находки выходит за пределы области проверки")
        key = (rule, source, symbol, fingerprint)
        if key in expected:
            raise AuditError("повторяющаяся находка в базовой линии")
        expected[key] = count
    return expected


def write_baseline(path: Path, scope: Scope, findings: list[Finding]) -> None:
    counts = Counter(finding.baseline_key() for finding in findings if finding.rule in BASELINED_RULES)
    data = {
        "version": BASELINE_VERSION,
        "scope": scope,
        "findings": [
            {"rule": rule, "path": source, "symbol": symbol, "fingerprint": fingerprint, "count": count}
            for (rule, source, symbol, fingerprint), count in sorted(counts.items())
        ],
    }
    temp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as file:
            temp = Path(file.name)
            json.dump(data, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.write("\n")
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def new_findings(findings: list[Finding], expected: Counter[FindingKey]) -> list[Finding]:
    regressions = []
    for finding in findings:
        if finding.rule in ALWAYS_NEW_RULES:
            regressions.append(finding)
        elif finding.rule in BASELINED_RULES:
            key = finding.baseline_key()
            if expected[key]:
                expected[key] -= 1
            else:
                regressions.append(finding)
    return regressions


def print_findings(findings: list[Finding], file_count: int) -> None:
    by_rule = Counter(finding.rule for finding in findings)
    for finding in findings:
        print(finding.format())
    print(f"\n# проверено файлов: {file_count}; находок: {len(findings)}")
    for rule, count in by_rule.most_common():
        print(f"#   {rule:<16} {count}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Статические проверки исходного кода")
    parser.add_argument("paths", nargs="+", help="каталоги или файлы для проверки")
    parser.add_argument("--rule", help="показывать только находки этого правила")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--baseline", type=Path, help="проверить новые находки по базовой линии")
    mode.add_argument("--write-baseline", type=Path, help="записать базовую линию для проверки вручную")
    args = parser.parse_args()

    if args.baseline is None and args.write_baseline is None:
        targets = []
        for raw in args.paths:
            root = Path(raw)
            targets.extend(sorted(root.rglob("*.py")) if root.is_dir() else [root])
        findings = [finding for path in targets for finding in analyse(path)[0]
                    if not args.rule or finding.rule == args.rule]
        print_findings(findings, len(targets))
        return 0

    if args.rule is not None:
        parser.error("--rule несовместим с проверкой или записью базовой линии")
    try:
        scope, targets = scoped_targets(args.paths)
        if args.write_baseline is not None and args.write_baseline.resolve().suffix.lower() == ".py":
            raise AuditError("базовая линия не должна заменять файл Python")
        expected = read_baseline(args.baseline, scope) if args.baseline is not None else Counter()
        findings = [finding for path in targets for finding in analyse(path, strict=True)[0]]
        if args.write_baseline is not None:
            blocking = [finding for finding in findings if finding.rule in ALWAYS_NEW_RULES]
            if blocking:
                print_findings(blocking, len(targets))
                return 1
            write_baseline(args.write_baseline, scope, findings)
            print_findings(findings, len(targets))
            return 0
    except AuditError as exc:
        print(f"Ошибка проверки: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError):
        print("Ошибка чтения исходного кода, чтения или записи базовой линии", file=sys.stderr)
        return 2

    regressions = new_findings(findings, expected)
    informational = [finding for finding in findings if finding.rule not in BASELINED_RULES | ALWAYS_NEW_RULES]
    print_findings(informational + regressions, len(targets))
    print(f"# новых находок для проверки: {len(regressions)}")
    return int(bool(regressions))


if __name__ == "__main__":
    sys.exit(main())
