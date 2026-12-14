#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
context_search_gui.py — графический интерфейс поиска контекстов по проекту.

GUI объединяет возможности двух консольных скриптов:

  * find_contexts.py       — текстовый лог;
  * find_contexts_html.py  — HTML-отчёт с алфавитной навигацией.

Можно выбрать каталог проекта, файл контекстов, тип отчёта, число строк
окрестностей, фильтр расширений, регулярные выражения, регистр, исключаемые
каталоги, максимальный размер файла и максимальную длину строки в HTML.

Запуск из исходников:

    python context_search_gui.py

Сборка автономного exe (Windows, нужен PyInstaller):

    powershell -ExecutionPolicy Bypass -File build_exe.ps1
"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import find_contexts
    import find_contexts_html as core
except ImportError as exc:  # подсказка, если модули лежат не рядом
    raise SystemExit(
        "Не найдены find_contexts.py и find_contexts_html.py. "
        "Положите context_search_gui.py в ту же папку."
    ) from exc


APP_TITLE = "Поиск контекстов по проекту"
HTML_NAME = "context_report.html"
TXT_NAME = "context_report.txt"


def _is_generated_report(text: str) -> bool:
    """Отличает ранее сгенерированные отчёты от обычных файлов проекта."""
    if core.REPORT_MARKER in text[:512]:
        return True
    # Текстовый отчёт начинается с линии '=' и заголовка.
    head = text[:400].splitlines()
    return (
        len(head) >= 2
        and head[0].startswith("=" * 50)
        and head[1].strip() == "ОТЧЁТ О ПОИСКЕ КОНТЕКСТОВ"
    )


# ---------------------------------------------------------------------------
# Поиск и формирование отчёта (выполняется в фоновом потоке)
# ---------------------------------------------------------------------------

def generate_report(
    options: SimpleNamespace,
    output_path: Path,
    stop_event: threading.Event | None = None,
    emit: Callable[[str, object], None] | None = None,
) -> dict:
    """Выполняет поиск и сохраняет отчёт. Возвращает словарь-сводку.

    emit(kind, payload) вызывается из рабочего потока:
      * "match" — (путь, число совпадений в файле);
      * "scan"  — число уже просканированных файлов.
    """
    notify = emit or (lambda _kind, _payload: None)
    stop = stop_event or threading.Event()
    started = time.perf_counter()

    contexts_path = Path(options.contexts)
    if not contexts_path.is_file():
        raise FileNotFoundError(f"Файл контекстов не найден: {contexts_path}")
    contexts = core.load_contexts(contexts_path)
    if not contexts:
        raise ValueError("Файл контекстов пуст (нет ни одной записи).")

    matcher = core.Matcher(contexts, options.regex, options.ignore_case)

    root = Path(options.root)
    if not root.is_dir():
        raise NotADirectoryError(f"Каталог проекта не найден: {root}")
    root = root.resolve()

    exclude_dirs: set[str] = set()
    if not options.no_default_excludes:
        exclude_dirs.update(d.casefold() for d in core.DEFAULT_EXCLUDE_DIRS)
    exclude_dirs.update(
        part.strip().casefold()
        for part in options.exclude_dir.split(",")
        if part.strip()
    )

    extensions = core.parse_extensions(options.ext)
    max_bytes = int(options.max_size * 1024 * 1024)

    output_path = output_path.resolve()
    excluded_files = {
        os.path.normcase(str(contexts_path.resolve())),
        os.path.normcase(str(output_path)),
    }

    results: list[core.FileResult] = []
    warnings: list[str] = []
    scanned = 0
    canceled = False

    for path in core.iter_files(
        root, exclude_dirs, extensions, excluded_files, max_bytes
    ):
        if stop.is_set():
            canceled = True
            break

        scanned += 1
        try:
            data = path.read_bytes()
        except OSError as exc:
            warnings.append(f"{path}: не удалось прочитать файл ({exc})")
            continue

        if len(data) > max_bytes or b"\x00" in data[:8192]:
            continue

        text = core.decode_bytes(data)
        if _is_generated_report(text):
            continue  # ранее сгенерированный HTML-отчёт или текстовый лог

        lines = text.splitlines()
        matches: list[core.Match] = []
        for number, line in enumerate(lines, 1):
            found = matcher.match(line)
            if found:
                matches.append(core.Match(number, found))

        if matches:
            results.append(core.FileResult(path, lines, matches))
            notify("match", (str(path), len(matches)))

        if scanned % 20 == 0:
            notify("scan", scanned)

    results.sort(key=lambda result: os.path.normcase(str(result.path)))
    elapsed = time.perf_counter() - started

    if canceled:
        return {
            "canceled": True,
            "scanned": scanned,
            "files_with_matches": len(results),
            "match_lines": sum(len(result.matches) for result in results),
            "elapsed": elapsed,
        }

    notify("scan", scanned)

    if options.report_type == "html":
        document = core.build_html(
            results, contexts, options, root, output_path, scanned, warnings, elapsed
        )
    else:
        document = find_contexts.build_report(
            results, contexts, options, root, scanned, warnings, elapsed
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(document, encoding="utf-8", errors="replace")

    found_contexts = {
        context
        for result in results
        for match in result.matches
        for context in match.contexts
    }
    missing = [context for context in contexts if context not in found_contexts]

    return {
        "canceled": False,
        "report_path": str(output_path),
        "report_type": options.report_type,
        "scanned": scanned,
        "files_with_matches": len(results),
        "match_lines": sum(len(result.matches) for result in results),
        "found_contexts": len(contexts) - len(missing),
        "total_contexts": len(contexts),
        "missing": missing,
        "warnings": warnings,
        "elapsed": elapsed,
    }


# ---------------------------------------------------------------------------
# Интерфейс
# ---------------------------------------------------------------------------

class ContextSearchApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()

        self.title(APP_TITLE)
        self.geometry("960x820")
        self.minsize(780, 640)

        self._queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._last_report: Path | None = None
        self._output_manual = False
        self._running = False
        self._input_widgets: list[ttk.Widget] = []

        self._build_variables()
        self._build_style()
        self._build_ui()
        self._sync_type_widgets()

        self.after(100, self._poll)

    # -- инициализация ------------------------------------------------------

    def _build_variables(self) -> None:
        working_dir = Path.cwd()
        default_contexts = working_dir / "contexts.txt"
        self.project_var = tk.StringVar(value=str(working_dir))
        self.contexts_var = tk.StringVar(
            value=str(default_contexts) if default_contexts.is_file() else ""
        )
        self.output_var = tk.StringVar(value=str(working_dir / HTML_NAME))
        self.report_type_var = tk.StringVar(value="html")
        self.lines_var = tk.StringVar(value="3")
        self.ext_var = tk.StringVar(value="")
        self.max_size_var = tk.StringVar(value="10.0")
        self.width_var = tk.StringVar(value="1000")
        self.exclude_var = tk.StringVar(value="")
        self.regex_var = tk.BooleanVar(value=False)
        self.ignore_case_var = tk.BooleanVar(value=False)
        self.no_defaults_var = tk.BooleanVar(value=False)
        self.title_var = tk.StringVar(value="Отчёт: поиск контекстов")
        self.status_var = tk.StringVar(value="Готов к работе")

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        self.option_add("*Font", ("Segoe UI", 10))
        style.configure("Hint.TLabel", foreground="#666666")
        style.configure("Status.TLabel", foreground="#333333")
        style.configure("Title.TLabel", font=("Segoe UI", 16, "bold"))

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        main = ttk.Frame(self, padding=14)
        main.grid(row=0, column=0, sticky="nsew")
        main.columnconfigure(0, weight=1)

        row = 0
        ttk.Label(
            main, text="Поиск контекстов в файлах проекта", style="Title.TLabel"
        ).grid(row=row, column=0, sticky="w")
        row += 1
        ttk.Label(
            main,
            text=(
                "Задайте файл со списком контекстов (по одному на строку) и "
                "сформируйте HTML-отчёт или текстовый лог."
            ),
            style="Hint.TLabel",
        ).grid(row=row, column=0, sticky="w", pady=(2, 0))
        row += 1

        row = self._build_source_section(main, row)
        row = self._build_report_section(main, row)
        row = self._build_search_section(main, row)
        row = self._build_actions(main, row)
        self._build_log(main, row)

    def _build_source_section(self, parent: ttk.Frame, row: int) -> int:
        frame = ttk.LabelFrame(parent, text="Исходные данные", padding=10)
        frame.grid(row=row, column=0, sticky="ew", pady=(10, 0))
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="Каталог проекта:").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=3
        )
        project_entry = ttk.Entry(frame, textvariable=self.project_var)
        project_entry.grid(row=0, column=1, sticky="ew", pady=3)
        project_button = ttk.Button(
            frame, text="Обзор…", width=10, command=self._browse_project
        )
        project_button.grid(row=0, column=2, padx=(8, 0), pady=3)

        ttk.Label(frame, text="Файл контекстов:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=3
        )
        contexts_entry = ttk.Entry(frame, textvariable=self.contexts_var)
        contexts_entry.grid(row=1, column=1, sticky="ew", pady=3)
        contexts_button = ttk.Button(
            frame, text="Обзор…", width=10, command=self._browse_contexts
        )
        contexts_button.grid(row=1, column=2, padx=(8, 0), pady=3)

        self._input_widgets.extend(
            [project_entry, contexts_entry, project_button, contexts_button]
        )
        return row + 1

    def _build_report_section(self, parent: ttk.Frame, row: int) -> int:
        frame = ttk.LabelFrame(parent, text="Отчёт", padding=10)
        frame.grid(row=row, column=0, sticky="ew", pady=(10, 0))
        frame.columnconfigure(1, weight=1)

        type_row = ttk.Frame(frame)
        type_row.grid(row=0, column=0, columnspan=3, sticky="w")
        html_radio = ttk.Radiobutton(
            type_row,
            text="HTML-отчёт (алфавитная навигация, раскрываемый код)",
            variable=self.report_type_var,
            value="html",
            command=self._on_type_change,
        )
        html_radio.pack(side="left", padx=(0, 18))
        txt_radio = ttk.Radiobutton(
            type_row,
            text="Текстовый лог",
            variable=self.report_type_var,
            value="txt",
            command=self._on_type_change,
        )
        txt_radio.pack(side="left")

        ttk.Label(frame, text="Сохранить как:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=3
        )
        output_entry = ttk.Entry(frame, textvariable=self.output_var)
        output_entry.grid(row=1, column=1, sticky="ew", pady=3)
        output_entry.bind("<KeyRelease>", self._mark_output_manual)
        output_button = ttk.Button(
            frame, text="Обзор…", width=10, command=self._browse_output
        )
        output_button.grid(row=1, column=2, padx=(8, 0), pady=3)

        ttk.Label(frame, text="Заголовок (HTML):").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=3
        )
        self.title_entry = ttk.Entry(frame, textvariable=self.title_var)
        self.title_entry.grid(row=2, column=1, columnspan=2, sticky="ew", pady=3)

        self._input_widgets.extend(
            [html_radio, txt_radio, output_entry, output_button, self.title_entry]
        )
        return row + 1

    def _build_search_section(self, parent: ttk.Frame, row: int) -> int:
        frame = ttk.LabelFrame(parent, text="Параметры поиска", padding=10)
        frame.grid(row=row, column=0, sticky="ew", pady=(10, 0))
        for column in (1, 3):
            frame.columnconfigure(column, weight=1)

        ttk.Label(frame, text="Строк контекста:").grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=3
        )
        lines_spin = ttk.Spinbox(
            frame, from_=0, to=200, width=8, textvariable=self.lines_var
        )
        lines_spin.grid(row=0, column=1, sticky="w", pady=3)

        ttk.Label(frame, text="Расширения (.py, .c, …):").grid(
            row=0, column=2, sticky="w", padx=(18, 8), pady=3
        )
        ext_entry = ttk.Entry(frame, textvariable=self.ext_var)
        ext_entry.grid(row=0, column=3, sticky="ew", pady=3)

        ttk.Label(frame, text="Макс. размер файла, МБ:").grid(
            row=1, column=0, sticky="w", padx=(0, 8), pady=3
        )
        size_spin = ttk.Spinbox(
            frame,
            from_=0.1,
            to=1024,
            increment=1,
            width=8,
            textvariable=self.max_size_var,
        )
        size_spin.grid(row=1, column=1, sticky="w", pady=3)

        ttk.Label(frame, text="Макс. длина строки (HTML):").grid(
            row=1, column=2, sticky="w", padx=(18, 8), pady=3
        )
        self.width_spin = ttk.Spinbox(
            frame,
            from_=0,
            to=100000,
            increment=100,
            width=8,
            textvariable=self.width_var,
        )
        self.width_spin.grid(row=1, column=3, sticky="w", pady=3)

        ttk.Label(frame, text="Исключить каталоги:").grid(
            row=2, column=0, sticky="w", padx=(0, 8), pady=3
        )
        exclude_entry = ttk.Entry(frame, textvariable=self.exclude_var)
        exclude_entry.grid(
            row=2, column=1, columnspan=3, sticky="ew", pady=3
        )

        flags = ttk.Frame(frame)
        flags.grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ignore_case_check = ttk.Checkbutton(
            flags, text="Без учёта регистра", variable=self.ignore_case_var
        )
        ignore_case_check.pack(side="left", padx=(0, 18))
        regex_check = ttk.Checkbutton(
            flags,
            text="Регулярные выражения",
            variable=self.regex_var,
        )
        regex_check.pack(side="left", padx=(0, 18))
        no_defaults_check = ttk.Checkbutton(
            flags,
            text="Не исключать служебные каталоги по умолчанию",
            variable=self.no_defaults_var,
        )
        no_defaults_check.pack(side="left")

        self._input_widgets.extend(
            [
                lines_spin,
                ext_entry,
                size_spin,
                self.width_spin,
                exclude_entry,
                ignore_case_check,
                regex_check,
                no_defaults_check,
            ]
        )
        return row + 1

    def _build_actions(self, parent: ttk.Frame, row: int) -> int:
        frame = ttk.Frame(parent)
        frame.grid(row=row, column=0, sticky="ew", pady=(10, 0))

        self.start_button = ttk.Button(
            frame, text="Начать поиск", command=self._start
        )
        self.start_button.pack(side="left")
        self.stop_button = ttk.Button(
            frame, text="Остановить", command=self._cancel
        )
        self.stop_button.pack(side="left", padx=(8, 0))
        self.stop_button.state(["disabled"])

        self.open_report_button = ttk.Button(
            frame, text="Открыть отчёт", command=self._open_report
        )
        self.open_report_button.pack(side="right")
        self.open_report_button.state(["disabled"])
        self.open_folder_button = ttk.Button(
            frame, text="Открыть папку отчёта", command=self._open_folder
        )
        self.open_folder_button.pack(side="right", padx=(0, 8))
        self.open_folder_button.state(["disabled"])

        return row + 1

    def _build_log(self, parent: ttk.Frame, row: int) -> None:
        progress_frame = ttk.Frame(parent)
        progress_frame.grid(row=row, column=0, sticky="ew", pady=(10, 4))
        progress_frame.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(progress_frame, mode="indeterminate")
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(
            progress_frame, textvariable=self.status_var, style="Status.TLabel"
        ).grid(row=0, column=1, sticky="e", padx=(12, 0))

        log_frame = ttk.LabelFrame(parent, text="Журнал", padding=6)
        log_frame.grid(row=row + 1, column=0, sticky="nsew", pady=(6, 0))
        parent.rowconfigure(row + 1, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)

        self.log = tk.Text(
            log_frame,
            height=12,
            wrap="word",
            font=("Consolas", 9),
            state="disabled",
            relief="solid",
            borderwidth=1,
            background="#fbfbfc",
        )
        scrollbar = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log.yview
        )
        self.log.configure(yscrollcommand=scrollbar.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")

    # -- выбор файлов -------------------------------------------------------

    def _mark_output_manual(self, _event: tk.Event) -> None:
        self._output_manual = True

    def _browse_project(self) -> None:
        initial = self.project_var.get().strip() or str(Path.cwd())
        chosen = filedialog.askdirectory(
            parent=self, title="Выберите каталог проекта", initialdir=initial
        )
        if not chosen:
            return
        self.project_var.set(chosen)
        if not self._output_manual:
            suffix = ".html" if self.report_type_var.get() == "html" else ".txt"
            self.output_var.set(str(Path(chosen) / f"context_report{suffix}"))

    def _browse_contexts(self) -> None:
        initial = self.project_var.get().strip() or str(Path.cwd())
        chosen = filedialog.askopenfilename(
            parent=self,
            title="Файл со списком контекстов",
            initialdir=initial,
            filetypes=[("Текстовые файлы", "*.txt"), ("Все файлы", "*.*")],
        )
        if chosen:
            self.contexts_var.set(chosen)

    def _browse_output(self) -> None:
        report_type = self.report_type_var.get()
        suffix = ".html" if report_type == "html" else ".txt"
        current = self.output_var.get().strip()
        initial = (
            Path(current)
            if current
            else Path(self.project_var.get().strip() or Path.cwd())
            / f"context_report{suffix}"
        )
        chosen = filedialog.asksaveasfilename(
            parent=self,
            title="Сохранить отчёт как",
            initialdir=str(initial.parent),
            initialfile=initial.name,
            defaultextension=suffix,
            filetypes=[
                ("HTML-отчёт", "*.html"),
                ("Текстовый отчёт", "*.txt"),
                ("Все файлы", "*.*"),
            ],
        )
        if chosen:
            self.output_var.set(chosen)
            self._output_manual = True

    def _on_type_change(self) -> None:
        if self._running:
            return
        suffix = ".html" if self.report_type_var.get() == "html" else ".txt"
        current = self.output_var.get().strip()
        if current:
            path = Path(current)
            if path.suffix.lower() in {".html", ".htm", ".txt"}:
                self.output_var.set(str(path.with_suffix(suffix)))
        self._sync_type_widgets()

    def _sync_type_widgets(self) -> None:
        enabled = (
            self.report_type_var.get() == "html" and not self._running
        )
        state = ["!disabled"] if enabled else ["disabled"]
        self.title_entry.state(state)
        self.width_spin.state(state)

    # -- запуск и завершение ------------------------------------------------

    def _parse_int(self, variable: tk.StringVar, name: str, minimum: int) -> int:
        raw = variable.get().strip()
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"Поле «{name}»: нужно целое число.") from exc
        if value < minimum:
            raise ValueError(f"Поле «{name}»: значение не меньше {minimum}.")
        return value

    def _parse_float(self, variable: tk.StringVar, name: str, minimum: float) -> float:
        raw = variable.get().strip().replace(",", ".")
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"Поле «{name}»: нужно число.") from exc
        if value <= minimum:
            raise ValueError(f"Поле «{name}»: значение больше {minimum}.")
        return value

    def _collect_options(self) -> tuple[SimpleNamespace, Path]:
        project = self.project_var.get().strip()
        contexts = self.contexts_var.get().strip()
        output = self.output_var.get().strip()

        if not project:
            raise ValueError("Укажите каталог проекта.")
        if not Path(project).is_dir():
            raise ValueError(f"Каталог проекта не найден:\n{project}")
        if not contexts:
            raise ValueError("Укажите файл со списком контекстов.")
        if not Path(contexts).is_file():
            raise ValueError(f"Файл контекстов не найден:\n{contexts}")
        if not output:
            raise ValueError("Укажите, куда сохранить отчёт.")

        lines = self._parse_int(self.lines_var, "Строк контекста", 0)
        max_size = self._parse_float(
            self.max_size_var, "Макс. размер файла, МБ", 0.0
        )
        max_width = self._parse_int(
            self.width_var, "Макс. длина строки (HTML)", 0
        )

        report_type = self.report_type_var.get()
        output_path = Path(output)
        if not output_path.suffix:
            output_path = output_path.with_suffix(
                ".html" if report_type == "html" else ".txt"
            )

        options = SimpleNamespace(
            root=project,
            contexts=contexts,
            report_type=report_type,
            lines=lines,
            ext=self.ext_var.get().strip(),
            regex=self.regex_var.get(),
            ignore_case=self.ignore_case_var.get(),
            exclude_dir=self.exclude_var.get().strip(),
            no_default_excludes=self.no_defaults_var.get(),
            max_size=max_size,
            max_line_width=max_width,
            title=self.title_var.get().strip() or "Отчёт: поиск контекстов",
        )
        return options, output_path

    def _start(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        try:
            options, output_path = self._collect_options()
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, str(exc), parent=self)
            return

        self._clear_log()
        self._last_report = None
        self._stop_event = threading.Event()
        self._set_running(True)
        self.progress.start(12)
        self.status_var.set("Поиск…")

        report_name = "HTML-отчёт" if options.report_type == "html" else "текстовый лог"
        self._append_log(f"Поиск в каталоге  : {options.root}")
        self._append_log(f"Файл контекстов   : {options.contexts}")
        self._append_log(f"Тип отчёта        : {report_name}")
        self._append_log(f"Строк контекста   : {options.lines}")
        self._append_log("")

        self._worker = threading.Thread(
            target=self._run_worker,
            args=(options, output_path, self._stop_event),
            daemon=True,
        )
        self._worker.start()

    def _run_worker(
        self,
        options: SimpleNamespace,
        output_path: Path,
        stop_event: threading.Event,
    ) -> None:
        try:
            summary = generate_report(
                options,
                output_path,
                stop_event,
                lambda kind, payload: self._queue.put((kind, payload)),
            )
        except SystemExit as exc:  # ошибка в регулярном выражении
            self._queue.put(("error", str(exc)))
            return
        except Exception:  # noqa: BLE001 — показываем пользователю любую ошибку
            self._queue.put(("error", traceback.format_exc()))
            return

        kind = "canceled" if summary.get("canceled") else "done"
        self._queue.put((kind, summary))

    def _cancel(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._stop_event.set()
            self.stop_button.state(["disabled"])
            self.status_var.set("Останавливаю поиск…")

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self._queue.get_nowait()
                if kind == "match":
                    path, count = payload
                    self._append_log(f"[+] {path}  (совпадений: {count})")
                elif kind == "scan":
                    self.status_var.set(f"Просканировано файлов: {payload}")
                elif kind == "done":
                    self._finish(payload)
                elif kind == "canceled":
                    self._finish_canceled(payload)
                elif kind == "error":
                    self._finish_error(str(payload))
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _finish(self, summary: dict) -> None:
        self.progress.stop()
        self._set_running(False)

        self._append_log("")
        self._append_log("-" * 70)
        self._append_log(f"Просканировано файлов : {summary['scanned']}")
        self._append_log(f"Файлов с совпадениями : {summary['files_with_matches']}")
        self._append_log(f"Строк с совпадениями  : {summary['match_lines']}")
        self._append_log(
            f"Найдено контекстов    : {summary['found_contexts']} "
            f"из {summary['total_contexts']}"
        )
        if summary["missing"]:
            self._append_log("Не найдены            : " + ", ".join(summary["missing"]))
        for warning in summary["warnings"]:
            self._append_log(f"! {warning}")
        self._append_log("")
        self._append_log(f"Отчёт сохранён        : {summary['report_path']}")
        self._append_log(f"Время выполнения      : {summary['elapsed']:.2f} с")

        self._last_report = Path(summary["report_path"])
        self.open_report_button.state(["!disabled"])
        self.open_folder_button.state(["!disabled"])
        missing_note = (
            f", не найдено: {len(summary['missing'])}" if summary["missing"] else ""
        )
        self.status_var.set(
            f"Готово: файлов с совпадениями — {summary['files_with_matches']}"
            f"{missing_note}"
        )

    def _finish_canceled(self, summary: dict) -> None:
        self.progress.stop()
        self._set_running(False)
        self._append_log("")
        self._append_log(
            "Поиск остановлен пользователем. "
            f"Просканировано файлов: {summary['scanned']}."
        )
        self.status_var.set("Поиск остановлен")

    def _finish_error(self, message: str) -> None:
        self.progress.stop()
        self._set_running(False)
        self._append_log("")
        self._append_log("ОШИБКА:")
        self._append_log(message)
        self.status_var.set("Ошибка")
        short = message.strip().splitlines()[-1] if message.strip() else "Ошибка"
        messagebox.showerror(APP_TITLE, short, parent=self)

    def _set_running(self, running: bool) -> None:
        self._running = running
        state = ["disabled"] if running else ["!disabled"]
        for widget in self._input_widgets:
            widget.state(state)

        if running:
            self.start_button.state(["disabled"])
            self.stop_button.state(["!disabled"])
            self.open_report_button.state(["disabled"])
            self.open_folder_button.state(["disabled"])
        else:
            self.start_button.state(["!disabled"])
            self.stop_button.state(["disabled"])
            if self._last_report is not None and self._last_report.exists():
                self.open_report_button.state(["!disabled"])
                self.open_folder_button.state(["!disabled"])
            self._sync_type_widgets()

    # -- журнал и открытие --------------------------------------------------

    def _clear_log(self) -> None:
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _append_log(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def _open_path(self, path: Path) -> None:
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(path))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                import subprocess

                subprocess.Popen(["open", str(path)])
            else:
                import subprocess

                subprocess.Popen(["xdg-open", str(path)])
        except OSError as exc:
            messagebox.showerror(
                APP_TITLE, f"Не удалось открыть:\n{path}\n\n{exc}", parent=self
            )

    def _open_report(self) -> None:
        if self._last_report is not None and self._last_report.exists():
            self._open_path(self._last_report)

    def _open_folder(self) -> None:
        if self._last_report is not None:
            self._open_path(self._last_report.parent)

    def report_callback_exception(self, exc, val, tb) -> None:  # noqa: ANN001
        messagebox.showerror(
            APP_TITLE, f"Ошибка интерфейса:\n{val}", parent=self
        )


def main() -> None:
    try:
        from ctypes import windll

        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:  # noqa: BLE001 — не критично вне Windows
        pass

    app = ContextSearchApp()
    app.mainloop()


if __name__ == "__main__":
    main()
