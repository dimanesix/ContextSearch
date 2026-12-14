#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
find_contexts.py — поиск заданных контекстов во всех файлах проекта.

Контексты (вызовы функций, методы, имена структур и т. п.) задаются в отдельном
текстовом файле, по одному на строку. Скрипт обходит проект, находит строки,
содержащие контексты, и записывает в лог:

  * полный путь к файлу;
  * строку с найденным контекстом (с номером строки);
  * по 3 строки выше и ниже совпадения (число настраивается ключом -n).

Примеры запуска
---------------

    python find_contexts.py contexts.txt
    python find_contexts.py contexts.txt -r D:/src/project -o report.txt
    python find_contexts.py contexts.txt -r . -n 5 --ext .py,.c,.h -i
    python find_contexts.py contexts.txt --regex -i

Контексты по умолчанию ищутся как точная подстрока (удобно для записей вида
"LoadLibraryA(" или "struct header"). Ключ --regex включает режим регулярных
выражений, ключ -i отключает учёт регистра.
"""

from __future__ import annotations

import argparse
import codecs
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

# Каталоги, которые по умолчанию не сканируются (сравнение без учёта регистра).
DEFAULT_EXCLUDE_DIRS = (
    ".git", ".hg", ".svn", ".bzr",
    "node_modules", "bower_components",
    "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".tox", ".eggs", ".venv", "venv", "env",
    ".idea", ".vscode",
    "dist", "build", "target", "coverage", "htmlcov",
)

# Сколько символов строки выводить в лог (защита от гигантских минифицированных строк).
MAX_LINE_WIDTH = 400


@dataclass
class Match:
    """Одна строка файла, в которой найден хотя бы один контекст."""

    line_no: int          # номер строки, начиная с 1
    contexts: list[str]   # какие именно контексты найдены в этой строке


@dataclass
class FileResult:
    """Результат поиска по одному файлу."""

    path: Path
    lines: list[str]      # все строки файла (нужны для вывода окрестностей)
    matches: list[Match]


# ---------------------------------------------------------------------------
# Чтение файлов
# ---------------------------------------------------------------------------

def decode_bytes(data: bytes) -> str:
    """Декодирует содержимое файла, подбирая кодировку.

    Порядок: BOM (UTF-8/UTF-16/UTF-32), затем UTF-8, затем CP1251 (частая
    кодировка в русскоязычных Windows-проектах), в крайнем случае Latin-1.
    """
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig", errors="replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    if data.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return data.decode("utf-32", errors="replace")

    for encoding in ("utf-8", "cp1251"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def load_contexts(path: Path) -> list[str]:
    """Загружает список контекстов из файла: одна запись на строку.

    Пустые строки и повторы отбрасываются, пробелы по краям обрезаются.
    """
    text = decode_bytes(path.read_bytes())
    contexts: list[str] = []
    seen: set[str] = set()
    for raw in text.splitlines():
        context = raw.strip()
        if not context or context in seen:
            continue
        seen.add(context)
        contexts.append(context)
    return contexts


# ---------------------------------------------------------------------------
# Поиск
# ---------------------------------------------------------------------------

class Matcher:
    """Проверяет строку на наличие контекстов (подстрока или регулярное выражение)."""

    def __init__(self, contexts: list[str], use_regex: bool, ignore_case: bool) -> None:
        self.use_regex = use_regex
        self.ignore_case = ignore_case
        self._patterns: list[tuple[str, re.Pattern[str]]] | None = None
        self._literals: list[tuple[str, str]] = []

        if use_regex:
            flags = re.IGNORECASE if ignore_case else 0
            patterns = []
            for context in contexts:
                try:
                    patterns.append((context, re.compile(context, flags)))
                except re.error as exc:
                    raise SystemExit(
                        f"Ошибка в регулярном выражении {context!r}: {exc}"
                    ) from exc
            self._patterns = patterns
        else:
            self._literals = [
                (context, context.casefold() if ignore_case else context)
                for context in contexts
            ]

    def match(self, line: str) -> list[str]:
        """Возвращает список контекстов, найденных в строке."""
        hits: list[str] = []
        if self._patterns is not None:
            for context, pattern in self._patterns:
                if pattern.search(line):
                    hits.append(context)
            return hits

        haystack = line.casefold() if self.ignore_case else line
        for context, needle in self._literals:
            if needle in haystack:
                hits.append(context)
        return hits


def parse_extensions(value: str) -> set[str]:
    """Преобразует строку '.py, .c,h' в множество {'.py', '.c', '.h'}."""
    extensions: set[str] = set()
    for part in value.split(","):
        part = part.strip().lower()
        if not part:
            continue
        if not part.startswith("."):
            part = "." + part
        extensions.add(part)
    return extensions


def iter_files(
    root: Path,
    exclude_dirs: set[str],
    extensions: set[str],
    excluded_files: set[str],
    max_bytes: int,
) -> Iterator[Path]:
    """Обходит дерево каталогов и возвращает файлы, подлежащие сканированию."""
    for dirpath, dirnames, filenames in os.walk(root):
        # Исключённые каталоги вырезаем прямо в обходе, чтобы не тратить время.
        dirnames[:] = sorted(
            d for d in dirnames if d.casefold() not in exclude_dirs
        )
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if extensions and path.suffix.casefold() not in extensions:
                continue
            try:
                normalized = os.path.normcase(str(path.resolve()))
            except OSError:
                continue
            if normalized in excluded_files:
                continue
            try:
                if path.stat().st_size > max_bytes:
                    continue
            except OSError:
                continue
            yield path


def search_project(
    root: Path,
    matcher: Matcher,
    args: argparse.Namespace,
    excluded_files: set[str],
    progress: Callable[[Path, int], None] | None = None,
) -> tuple[list[FileResult], list[str], int]:
    """Сканирует проект. Возвращает (результаты, предупреждения, число файлов)."""
    exclude_dirs: set[str] = set()
    if not args.no_default_excludes:
        exclude_dirs.update(d.casefold() for d in DEFAULT_EXCLUDE_DIRS)
    exclude_dirs.update(
        part.strip().casefold()
        for part in args.exclude_dir.split(",")
        if part.strip()
    )
    extensions = parse_extensions(args.ext)
    max_bytes = int(args.max_size * 1024 * 1024)

    results: list[FileResult] = []
    warnings: list[str] = []
    scanned = 0

    for path in iter_files(root, exclude_dirs, extensions, excluded_files, max_bytes):
        scanned += 1
        try:
            data = path.read_bytes()
        except OSError as exc:
            warnings.append(f"{path}: не удалось прочитать файл ({exc})")
            continue

        # Двоичные файлы пропускаем: NUL-байт в начале — надёжный признак.
        if len(data) > max_bytes or b"\x00" in data[:8192]:
            continue

        text = decode_bytes(data)
        lines = text.splitlines()

        matches: list[Match] = []
        for number, line in enumerate(lines, 1):
            found = matcher.match(line)
            if found:
                matches.append(Match(number, found))

        if matches:
            results.append(FileResult(path, lines, matches))
            if progress is not None:
                progress(path, len(matches))

    results.sort(key=lambda result: os.path.normcase(str(result.path)))
    return results, warnings, scanned


# ---------------------------------------------------------------------------
# Формирование отчёта
# ---------------------------------------------------------------------------

def build_blocks(matches: list[Match], padding: int, total_lines: int) -> list[dict]:
    """Объединяет окрестности близких совпадений в общие блоки.

    Благодаря этому соседние совпадения не выводят одни и те же строки дважды.
    """
    blocks: list[dict] = []
    for match in matches:
        start = max(1, match.line_no - padding)
        end = min(total_lines, match.line_no + padding)
        if blocks and start <= blocks[-1]["end"] + 1:
            block = blocks[-1]
            block["end"] = max(block["end"], end)
            block["matches"].append(match)
        else:
            blocks.append({"start": start, "end": end, "matches": [match]})
    return blocks


def shorten(text: str, limit: int = MAX_LINE_WIDTH) -> str:
    """Обрезает слишком длинную строку, чтобы лог оставался читаемым."""
    if len(text) <= limit:
        return text
    return text[:limit] + " … [строка обрезана]"


def build_report(
    results: list[FileResult],
    contexts: list[str],
    args: argparse.Namespace,
    root: Path,
    scanned: int,
    warnings: list[str],
    elapsed: float,
) -> str:
    """Собирает текст лога."""
    sep = "=" * 100
    thin = "-" * 100
    out: list[str] = []
    add = out.append

    add(sep)
    add("ОТЧЁТ О ПОИСКЕ КОНТЕКСТОВ")
    add(sep)
    add(f"Каталог поиска      : {root}")
    add(f"Файл контекстов     : {Path(args.contexts).resolve()}")
    add(f"Контекстов в списке : {len(contexts)}")
    add(
        "Режим поиска        : "
        + ("регулярное выражение" if args.regex else "точное вхождение")
        + (", без учёта регистра" if args.ignore_case else ", с учётом регистра")
    )
    add(f"Контекстные строки  : {args.lines} выше и {args.lines} ниже")
    add(f"Сформирован         : {time.strftime('%Y-%m-%d %H:%M:%S')}")

    for result in results:
        add("")
        add(sep)
        add(f"ФАЙЛ: {result.path.resolve()}")
        add(f"Совпадений: {len(result.matches)}")
        add(thin)

        for block in build_blocks(result.matches, args.lines, len(result.lines)):
            matched_lines = {match.line_no for match in block["matches"]}
            for number in range(block["start"], block["end"] + 1):
                marker = ">>" if number in matched_lines else "  "
                line = shorten(result.lines[number - 1].rstrip())
                add(f"{marker} {number:6d} | {line}")
            for match in block["matches"]:
                found = ", ".join(match.contexts)
                add(f"   Совпадение: строка {match.line_no} — {found}")
            add("")

    found_contexts = {
        context
        for result in results
        for match in result.matches
        for context in match.contexts
    }
    missing = [context for context in contexts if context not in found_contexts]

    add(sep)
    add("ИТОГО")
    add(thin)
    add(f"Просканировано файлов      : {scanned}")
    add(f"Файлов с совпадениями      : {len(results)}")
    add(f"Строк с совпадениями       : {sum(len(result.matches) for result in results)}")
    add(f"Найдено контекстов         : {len(contexts) - len(missing)} из {len(contexts)}")
    if missing:
        add("")
        add("Не найдены:")
        for context in missing:
            add(f"  - {context}")
    if warnings:
        add("")
        add("Предупреждения:")
        for warning in warnings:
            add(f"  ! {warning}")
    add("")
    add(f"Время выполнения           : {elapsed:.2f} с")
    add(sep)
    add("")

    return "\n".join(out)


# ---------------------------------------------------------------------------
# Командная строка
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Поиск контекстов (вызовов функций, методов, структур) во всех файлах "
            "проекта с записью полного пути, найденной строки и окрестностей в лог."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "contexts",
        help="файл со списком контекстов (одна запись на строку)",
    )
    parser.add_argument(
        "-r", "--root",
        default=".",
        help="каталог проекта для поиска",
    )
    parser.add_argument(
        "-o", "--output",
        default="context_report.txt",
        help="файл лога",
    )
    parser.add_argument(
        "-n", "--lines",
        type=int,
        default=3,
        help="сколько строк показывать выше и ниже совпадения",
    )
    parser.add_argument(
        "--ext",
        default="",
        help="учитывать только файлы с указанными расширениями (через запятую)",
    )
    parser.add_argument(
        "--regex",
        action="store_true",
        help="искать контексты как регулярные выражения",
    )
    parser.add_argument(
        "-i", "--ignore-case",
        action="store_true",
        help="не учитывать регистр при поиске",
    )
    parser.add_argument(
        "--exclude-dir",
        default="",
        help="дополнительные каталоги-исключения (через запятую)",
    )
    parser.add_argument(
        "--no-default-excludes",
        action="store_true",
        help="не исключать каталоги по умолчанию (.git, node_modules и т. п.)",
    )
    parser.add_argument(
        "--max-size",
        type=float,
        default=10.0,
        help="максимальный размер файла в МБ (более крупные пропускаются)",
    )
    parser.add_argument(
        "-q", "--quiet",
        action="store_true",
        help="не выводить прогресс в консоль",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Единая кодировка консольного вывода (важно при перенаправлении в файл).
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass

    args = parse_args(argv)
    if args.lines < 0:
        args.lines = 0

    root = Path(args.root)
    if not root.is_dir():
        print(f"Ошибка: каталог не найден: {root}", file=sys.stderr)
        return 2
    root = root.resolve()

    contexts_path = Path(args.contexts)
    if not contexts_path.is_file():
        print(f"Ошибка: файл контекстов не найден: {contexts_path}", file=sys.stderr)
        return 2

    contexts = load_contexts(contexts_path)
    if not contexts:
        print("Ошибка: файл контекстов пуст (нет ни одной записи).", file=sys.stderr)
        return 2

    try:
        matcher = Matcher(contexts, args.regex, args.ignore_case)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2

    output_path = Path(args.output).resolve()
    excluded_files = {
        os.path.normcase(str(contexts_path.resolve())),
        os.path.normcase(str(output_path)),
    }

    def progress(path: Path, count: int) -> None:
        if not args.quiet:
            print(f"[+] {path}  (совпадений: {count})")

    if not args.quiet:
        print(f"Поиск в каталоге : {root}")
        print(f"Контекстов       : {len(contexts)}")

    started = time.perf_counter()
    results, warnings, scanned = search_project(
        root, matcher, args, excluded_files, None if args.quiet else progress
    )
    elapsed = time.perf_counter() - started

    report = build_report(results, contexts, args, root, scanned, warnings, elapsed)
    try:
        output_path.write_text(report, encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"Ошибка записи лога {output_path}: {exc}", file=sys.stderr)
        return 3

    found_contexts = {
        context
        for result in results
        for match in result.matches
        for context in match.contexts
    }
    missing = [context for context in contexts if context not in found_contexts]

    print("-" * 60)
    print(f"Просканировано файлов : {scanned}")
    print(f"Файлов с совпадениями : {len(results)}")
    print(f"Строк с совпадениями  : {sum(len(result.matches) for result in results)}")
    print(f"Найдено контекстов    : {len(contexts) - len(missing)} из {len(contexts)}")
    if missing:
        print("Не найдены            : " + ", ".join(missing))
    print(f"Лог сохранён          : {output_path}")
    print(f"Время выполнения      : {elapsed:.2f} с")
    return 0


if __name__ == "__main__":
    sys.exit(main())
