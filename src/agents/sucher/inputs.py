"""Offline, lossless tabular staging and model-reported row accounting.

CSV/TSV values remain strings; Excel dates/times use ISO 8601 strings and
booleans remain booleans. CSV/TSV have ``sheet=None``. Blank data rows are real
rows (including empty CSV records), not silently skipped. Source row numbers
are logical CSV record numbers or Excel row numbers, with the header at 1.
Legacy Excel errors retain their error text/code; array and data-table formulas
retain typed expressions/metadata, never evaluated values.

A manager owns one staging operation. Existing artifacts are never replaced.
Reports are final snapshots: writing the same snapshot again is idempotent;
a changed snapshot requires a new workspace rather than overwriting a report.
Artifact links are workspace-relative; source_path is local audit metadata.
Validated model submissions and host resolutions are durably checkpointed below
inputs/row-submissions/ before updating memory. Only published *.jsonl checkpoints
are committed; a killed writer may leave an uncommitted *.tmp file. Checkpoints
retain raw model submissions and can be inspected without a final report.
A failure after publication blocks subsequent writes until checkpoint recovery
or a new workspace, rather than allowing conflicting durable row outcomes.
No sources are fetched and Excel dependencies are imported only when needed.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import re
import shutil
import sys
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from itertools import islice
from pathlib import Path
from threading import RLock
from uuid import uuid4


_EXTENSIONS = {".csv", ".tsv", ".xlsx", ".xls"}
_CSV_LIMIT_LOCK = RLock()
_NOTE = (
    "Row statuses are model reported, not independent verification. A model-reported "
    "completed row is not scientifically verified. Host-unresolved rows are not "
    "model reviewed and do not count as submitted rows."
)


def _local_path(path: Path) -> Path:
    """Reject symlinks before resolving, including symlink/../ escape tricks."""
    path = path.expanduser().absolute()
    current = Path(path.anchor)
    for component in path.parts[1:]:
        current /= component
        if current.is_symlink():
            raise ValueError(f"Symlinks are not allowed: {current}")
    return path.resolve()


def discover_input_paths(prompt: str, base_dir: Path) -> list[Path]:
    """Return explicitly named existing local tables, in first-mention order.

    Quotes/backticks allow spaces. This performs no globbing, directory walk,
    URL resolution, or network access. Symlink sources are not discoverable.
    """
    base_dir = _local_path(Path(base_dir))
    # Remove entire URL spans first, so a URL's path cannot become a local file.
    text = re.sub(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"'`]+", " ", prompt)
    tokens = re.finditer(
        r'`([^`]+)`|"([^"\n]+)"|\'([^\'\n]+)\'|([^\s`"\'()\[\]{}<>,;]+)', text
    )
    found: list[Path] = []
    seen: set[Path] = set()
    for match in tokens:
        quoted = next((value for value in match.groups()[:3] if value is not None), None)
        token = quoted if quoted is not None else match.group(4).rstrip("!?.")
        if not token or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", token):
            continue
        # A leading // is a network-path reference, not a local input.
        if token.startswith("//") or any(char in token for char in "*?\x00"):
            continue
        candidate = Path(token).expanduser()
        if candidate.suffix.lower() not in _EXTENSIONS:
            continue
        try:
            candidate = _local_path(candidate if candidate.is_absolute() else base_dir / candidate)
            if candidate.is_file() and candidate not in seen:
                found.append(candidate)
                seen.add(candidate)
        except (OSError, ValueError):
            continue
    return found


def _json_copy(value):
    try:
        return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("Values must be finite JSON-serializable data") from exc


def _json_line(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n"


@contextmanager
def _large_csv_fields() -> Iterator[None]:
    # csv's limit is process-global. Serialize our readers and restore the
    # caller's setting even if header validation or a later record fails.
    with _CSV_LIMIT_LOCK:
        previous = csv.field_size_limit()
        limit = sys.maxsize
        while True:
            try:
                csv.field_size_limit(max(previous, limit))
                break
            except OverflowError:
                limit //= 10
        try:
            yield
        finally:
            csv.field_size_limit(previous)


def _excel_value(value, formula_types: tuple[type, ...] = ()):
    if isinstance(value, formula_types):
        return {
            "excel_formula_type": value.t,
            "expression": getattr(value, "text", None),
            "metadata": _json_copy({key: item for key, item in vars(value).items() if key != "text"}),
        }
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite Excel values cannot be represented losslessly in JSON")
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError(f"Unsupported Excel cell value: {type(value).__name__}")


class TabularInputs:
    def __init__(self, workspace: Path, batch_size: int = 25):
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError("batch_size must be a positive integer")
        self.workspace = _local_path(Path(workspace))
        self.batch_size = batch_size
        self._manifest: dict | None = None
        self._batches: dict[str, dict] = {}
        self._results: dict[str, dict] = {}
        self._finished: set[str] = set()
        self._active: str | None = None
        self._report_digest: str | None = None
        self._checkpoint_failure: dict | None = None
        self._manifest_path = self.workspace / "inputs" / "manifest.json"
        self._results_path = self.workspace / "input-row-results.jsonl"

    def _confined(self, path: Path, *, existing: bool = False) -> Path:
        # Recheck the root too, in case a parent was replaced since construction.
        if _local_path(self.workspace) != self.workspace:
            raise ValueError("Workspace identity changed")
        path = _local_path(path)
        if not path.is_relative_to(self.workspace):
            raise ValueError(f"Path must be confined to workspace: {path}")
        if existing and not path.is_file():
            raise ValueError(f"Expected an existing regular file: {path}")
        return path

    def _new_file(self, path: Path):
        return self._confined(path).open("x", encoding="utf-8", newline="\n")

    def _link(self, path: Path) -> str:
        return path.relative_to(self.workspace).as_posix()

    def _ensure_writable(self) -> None:
        if self._checkpoint_failure is not None:
            raise RuntimeError(self._checkpoint_failure["message"])

    def _checkpoint(self, batch_id: str, accepted: dict, raw_rows: list[dict] | None = None):
        """Publish one durable, exclusive transaction without touching prior work.

        A hard link publishes a fully fsynced temporary file atomically and never
        replaces an existing artifact. A crash before publication leaves at most
        an ignorable .tmp; a crash afterwards retains the entire transaction.
        Any failure after publication poisons this manager: counters may not yet
        include that transaction, so neither retry nor host resolution is safe.
        """
        self._ensure_writable()
        if not accepted:
            return None
        directory = self._confined(self.workspace / "inputs" / "row-submissions")
        token = uuid4().hex
        temporary = directory / f".submission-{token}.tmp"
        final = self._confined(directory / f"submission-{token}.jsonl")
        record = {
            "version": 1, "batch_id": batch_id,
            "rows": [{"row_id": row_id, **result} for row_id, result in accepted.items()],
            "raw_rows": raw_rows,
        }
        created = False
        published = False
        identity = None
        try:
            try:
                with self._new_file(temporary) as stream:
                    created = True
                    info = os.fstat(stream.fileno())
                    identity = (info.st_dev, info.st_ino)
                    stream.write(_json_line(record))
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, final)
                published = True
                descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            finally:
                if created:
                    temporary.unlink()
        except BaseException:
            # Also detect a link that succeeded just before an interrupt/exception,
            # without mistaking an older UUID-collision artifact for our own.
            if not published and identity is not None:
                try:
                    info = final.lstat()
                    published = (info.st_dev, info.st_ino) == identity
                except OSError:
                    pass
            if published:
                link = self._link(final)
                self._checkpoint_failure = {
                    "checkpoint_file": link,
                    "message": (
                        f"Checkpoint {link} was published but finalization failed. "
                        "This manager is blocked to prevent conflicting row outcomes. "
                        "Recover the published checkpoint or use a new workspace before continuing."
                    ),
                }
            raise
        return self._link(final)

    def _batch(self, batch_id: str) -> dict:
        if not isinstance(batch_id, str) or batch_id not in self._batches:
            raise ValueError(f"Unknown batch: {batch_id!r}")
        return self._batches[batch_id]

    def stage(self, paths: list[Path]) -> dict:
        """Copy and hash originals, then stream all sheets into bounded batches.

        Malformed input aborts staging and removes only this attempt's newly
        created inputs directory. No partially staged manifest is published.
        Repeated source paths are deliberately treated as distinct inputs.
        """
        if self._manifest is not None:
            raise FileExistsError("This manager has already staged inputs")
        if not isinstance(paths, list):
            raise ValueError("paths must be a list of local Paths")
        sources = []
        for path in paths:
            if not isinstance(path, Path):
                raise ValueError("Each input must be a Path")
            source = _local_path(path)
            if source.suffix.lower() not in _EXTENSIONS or not source.is_file():
                raise ValueError(f"Not an existing supported local table: {source}")
            sources.append(source)
        inputs_dir = self._confined(self.workspace / "inputs")
        results_path = self._confined(self._results_path)
        if results_path.exists():
            raise FileExistsError(results_path)
        self.workspace.mkdir(parents=True, exist_ok=True)
        inputs_dir.mkdir(exist_ok=False)
        manifest = {
            "version": 1,
            "batch_size": self.batch_size,
            "inputs": [],
            "batches": [],
            "total_rows": 0,
            "warnings": [],
            "submissions_dir": "inputs/row-submissions",
            "note": _NOTE,
        }
        try:
            (inputs_dir / "originals").mkdir()
            (inputs_dir / "sheets").mkdir()
            (inputs_dir / "batches").mkdir()
            (inputs_dir / "row-submissions").mkdir()
            for index, source in enumerate(sources, 1):
                input_id = f"input-{index:06d}"
                original = inputs_dir / "originals" / f"{input_id}{source.suffix.lower()}"
                digest = hashlib.sha256()
                size = 0
                with source.open("rb") as reader, original.open("xb") as writer:
                    for chunk in iter(lambda: reader.read(1024 * 1024), b""):
                        writer.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                entry = {
                    "input_id": input_id,
                    "source_path": str(source),
                    "source_name": source.name,
                    "sha256": digest.hexdigest(),
                    "size_bytes": size,
                    "original_path": self._link(original),
                    "sheets": [],
                    "row_count": 0,
                }
                with closing(self._sheets(original)) as sheets:
                    for sheet_index, (name, records, excel, warnings) in enumerate(sheets, 1):
                        sheet = self._stage_sheet(
                            input_id, sheet_index, name, records, excel, warnings, manifest
                        )
                        entry["sheets"].append(sheet)
                        entry["row_count"] += sheet["row_count"]
                manifest["inputs"].append(entry)
                manifest["total_rows"] += entry["row_count"]
            with self._new_file(self._manifest_path) as stream:
                json.dump(manifest, stream, ensure_ascii=False, allow_nan=False, indent=2)
                stream.write("\n")
        except BaseException:
            # inputs_dir was reserved exclusively by this attempt, never adopted.
            shutil.rmtree(inputs_dir)
            raise
        self._manifest = manifest
        self._batches = {batch["batch_id"]: batch for batch in manifest["batches"]}
        return _json_copy(manifest)

    def _sheets(self, path: Path):
        if path.suffix in {".csv", ".tsv"}:
            with path.open("rb") as stream:
                bom = stream.read(2)
            encoding = "utf-16" if bom in {b"\xff\xfe", b"\xfe\xff"} else "utf-8-sig"
            with _large_csv_fields(), path.open("r", encoding=encoding, newline="") as stream:
                reader = csv.reader(stream, delimiter="\t" if path.suffix == ".tsv" else ",", strict=True)

                def text_records():
                    try:
                        yield from enumerate(reader, 1)
                    except (UnicodeError, csv.Error) as exc:
                        raise ValueError(
                            f"Cannot decode or parse {path.suffix} input {path.name}: {exc}. "
                            "Use UTF-8 (optional BOM) or UTF-16 with BOM, and valid quoted records."
                        ) from exc

                yield None, text_records(), False, []
        elif path.suffix == ".xlsx":
            # Validate XML without entities/DTDs before handing it to openpyxl,
            # independent of openpyxl's optional XML backend configuration.
            from zipfile import BadZipFile, ZipFile

            try:
                from defusedxml.ElementTree import iterparse
                from openpyxl import load_workbook
                from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula
            except ImportError as exc:
                raise ValueError(
                    "Reading .xlsx inputs requires openpyxl and defusedxml in the active "
                    "Python environment. Install 'openpyxl>=3.1.5,<4' and 'defusedxml', "
                    "then retry staging."
                ) from exc

            try:
                archive = ZipFile(path)
            except BadZipFile as exc:
                raise ValueError(
                    f"Cannot read .xlsx input {path.name}: expected a valid, unencrypted "
                    "Excel .xlsx workbook, not CSV text or a legacy .xls file."
                ) from exc
            with archive:
                for member in archive.infolist():
                    if member.filename.lower().endswith(".xml"):
                        with archive.open(member) as stream:
                            for _, element in iterparse(
                                stream, events=("end",), forbid_dtd=True,
                                forbid_entities=True, forbid_external=True,
                            ):
                                element.clear()
            workbook = load_workbook(
                path, read_only=True, data_only=False, keep_links=False, keep_vba=False
            )
            try:
                for worksheet in workbook.worksheets:
                    # Do not trust a producer's stale/incorrect dimension metadata.
                    worksheet.reset_dimensions()
                    warnings = [(
                        "Excel formulas are preserved literally; cached formula results "
                        "are not evaluated or used. No macros or formulas are executed. "
                        "Array/data-table formulas retain typed expressions and metadata."
                    )]
                    xlsx_records = (
                        (number, [_excel_value(value, (ArrayFormula, DataTableFormula)) for value in values])
                        for number, values in enumerate(worksheet.iter_rows(values_only=True), 1)
                    )
                    yield worksheet.title, xlsx_records, True, warnings
            finally:
                workbook.close()
        else:
            try:
                import xlrd
            except ImportError as exc:
                raise ValueError(
                    "Reading legacy .xls inputs requires xlrd in the active Python "
                    "environment. Install 'xlrd>=2.0.2,<3', then retry staging."
                ) from exc

            try:
                workbook = xlrd.open_workbook(str(path), on_demand=True)
            except Exception as exc:
                raise ValueError(
                    f"Cannot read .xls input {path.name}: expected a valid, unencrypted "
                    f"legacy Excel .xls workbook. Reader error: {exc}"
                ) from exc
            try:
                for worksheet in workbook.sheets():
                    def legacy_records(sheet=worksheet):
                        for number in range(sheet.nrows):
                            values = []
                            for cell in sheet.row(number):
                                if cell.ctype == xlrd.XL_CELL_DATE:
                                    value = xlrd.xldate_as_datetime(float(cell.value), workbook.datemode)
                                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                                    value = bool(cell.value)
                                elif cell.ctype in {xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK}:
                                    value = None
                                elif cell.ctype == xlrd.XL_CELL_ERROR:
                                    code = int(cell.value)
                                    values.append({
                                        "excel_error": xlrd.error_text_from_code.get(
                                            code, f"Unknown Excel error code {code}"
                                        ),
                                        "code": code,
                                    })
                                    continue
                                else:
                                    value = cell.value
                                values.append(_excel_value(value))
                            yield number + 1, values
                    yield worksheet.name, legacy_records(), True, [(
                        "Legacy .xls exposes cached cell values via xlrd; formula text "
                        "is unavailable. No formulas or macros are executed. "
                        "Error cells retain typed excel_error text and numeric code."
                    )]
            finally:
                workbook.release_resources()

    def _stage_sheet(self, input_id, sheet_index, name, records, excel, warnings, manifest):
        sheet_id = f"sheet-{sheet_index:04d}"
        sheet_path = self.workspace / "inputs" / "sheets" / f"{input_id}-{sheet_id}.jsonl"
        sheet = {
            "sheet": name, "sheet_id": sheet_id, "columns": [], "row_count": 0,
            "blank_rows": 0, "empty": True, "header_row": None,
            "rows_path": self._link(sheet_path), "warnings": list(warnings),
        }
        records = iter(records)
        first = next(records, None)
        # An actually empty Excel sheet may yield no records, or one empty row.
        if first is not None:
            source_row, header = first
            if not header or (excel and all(value is None for value in header)):
                if excel and next(records, None) is None:
                    first = None
                else:
                    raise ValueError(f"Empty header in {input_id}, sheet {name!r}")
            if first is not None:
                if any(not isinstance(value, str) or not value.strip() for value in header):
                    raise ValueError(f"Empty or non-text header in {input_id}, sheet {name!r}")
                if len({value.strip() for value in header}) != len(header):
                    raise ValueError(f"Duplicate headers in {input_id}, sheet {name!r}")
                sheet["columns"] = list(header)
                sheet["header_row"] = source_row
        columns = sheet["columns"]
        batch = None
        batch_stream = None
        try:
            with self._new_file(sheet_path) as sheet_stream:
                if first is not None:
                    for source_row, values in records:
                        values = list(values)
                        blank = not values or all(value in (None, "") for value in values)
                        if excel:
                            if any(value is not None for value in values[len(columns):]):
                                raise ValueError(f"Row width exceeds header at {input_id}:{name}:{source_row}")
                            values = values[:len(columns)]
                            values.extend([None] * (len(columns) - len(values)))
                        elif not values:
                            # csv.reader represents a physically blank record as [].
                            values = [""] * len(columns)
                        if len(values) != len(columns):
                            raise ValueError(
                                f"Row width mismatch at {input_id}:{name}:{source_row}: "
                                f"expected {len(columns)}, got {len(values)}"
                            )
                        row = {
                            "row_id": f"{input_id}:{sheet_id}:row-{source_row}",
                            "input_id": input_id, "sheet": name, "source_row": source_row,
                            "values": dict(zip(columns, values, strict=True)),
                        }
                        if batch is None or batch["row_count"] == self.batch_size:
                            if batch_stream is not None:
                                batch_stream.close()
                            batch_id = f"batch-{len(manifest['batches']) + 1:06d}"
                            batch_path = self.workspace / "inputs" / "batches" / f"{batch_id}.jsonl"
                            batch = {
                                "batch_id": batch_id, "input_id": input_id, "sheet": name,
                                "row_count": 0, "row_ids": [], "rows_path": self._link(batch_path),
                                "columns": list(columns),
                            }
                            manifest["batches"].append(batch)
                            batch_stream = self._new_file(batch_path)
                        line = _json_line(row)
                        sheet_stream.write(line)
                        assert batch_stream is not None
                        batch_stream.write(line)
                        batch["row_count"] += 1
                        batch["row_ids"].append(row["row_id"])
                        sheet["row_count"] += 1
                        sheet["blank_rows"] += int(blank)
        finally:
            if batch_stream is not None:
                batch_stream.close()
        sheet["empty"] = sheet["row_count"] == 0
        if sheet["empty"]:
            sheet["warnings"].append("Sheet contains no data rows.")
        if sheet["blank_rows"]:
            sheet["warnings"].append(f"Preserved {sheet['blank_rows']} blank data rows.")
        manifest["warnings"].extend(
            {"input_id": input_id, "sheet": name, "message": warning}
            for warning in sheet["warnings"]
        )
        return sheet

    def manifest(self) -> dict:
        if self._manifest is None:
            raise ValueError("No inputs have been staged")
        return _json_copy(self._manifest)

    def iter_batches(self) -> Iterator[dict]:
        for batch in self._batches.values():
            yield _json_copy(batch)

    def set_active_batch(self, batch_id: str | None) -> None:
        if batch_id is not None:
            self._ensure_writable()
            self._batch(batch_id)
            if batch_id in self._finished:
                raise ValueError(f"Batch is already finished: {batch_id}")
        self._active = batch_id

    def read_batch(self, batch_id: str, offset: int = 0, limit: int = 10) -> dict:
        batch = self._batch(batch_id)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a nonnegative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        path = self._confined(self.workspace / batch["rows_path"], existing=True)
        with path.open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in islice(stream, offset, offset + limit)]
        expected = batch["row_ids"][offset:offset + limit]
        if [row["row_id"] for row in rows] != expected:
            raise ValueError(f"Staged batch row identities changed: {batch_id}")
        following = offset + len(rows)
        return {
            "batch_id": batch_id, "rows": rows, "total_rows": batch["row_count"],
            "next_offset": following if following < batch["row_count"] else None,
            "rows_path": self._link(path),
        }

    def submit_rows(self, batch_id: str, rows: list[dict]) -> dict:
        self._ensure_writable()
        batch = self._batch(batch_id)
        if self._active != batch_id or batch_id in self._finished:
            raise ValueError("Submissions require the active, unfinished batch")
        if not isinstance(rows, list):
            raise ValueError("rows must be a list")
        allowed = set(batch["row_ids"])
        accepted = {}
        for row in rows:
            if not isinstance(row, dict) or not {"row_id", "status", "result"} <= row.keys():
                raise ValueError("Each submission requires row_id, status and result")
            if row.keys() - {"row_id", "status", "result", "evidence_files"}:
                raise ValueError("Unknown submission fields; original values cannot be replaced")
            row_id = row["row_id"]
            if not isinstance(row_id, str) or row_id not in allowed:
                raise ValueError(f"Unknown or cross-batch row ID: {row_id!r}")
            if row_id in accepted or row_id in self._results:
                raise ValueError(f"Duplicate row submission: {row_id}")
            if not isinstance(row["status"], str) or row["status"] not in {"completed", "unresolved", "failed"}:
                raise ValueError("status must be completed, unresolved or failed")
            if not isinstance(row["result"], dict):
                raise ValueError("result must be a JSON object")
            result = _json_copy(row["result"])
            evidence = row.get("evidence_files", [])
            if not isinstance(evidence, list) or any(not isinstance(item, str) or not item for item in evidence):
                raise ValueError("evidence_files must be a list of nonempty file paths")
            evidence_paths = []
            for item in evidence:
                path = Path(item)
                path = self._confined(path if path.is_absolute() else self.workspace / path, existing=True)
                evidence_paths.append(str(path.relative_to(self.workspace)))
            accepted[row_id] = {
                "status": row["status"], "result": result, "evidence_files": evidence_paths,
                "review_origin": "model", "model_reviewed": True,
            }
        # Nothing above mutates state or disk, including evidence validation.
        checkpoint_file = self._checkpoint(batch_id, accepted, _json_copy(rows))
        self._results.update(accepted)
        if not self.pending_rows(batch_id):
            self._finished.add(batch_id)
            self._active = None
        return {
            "batch_id": batch_id, "submitted_rows": len(accepted),
            "pending_rows": self.pending_rows(batch_id), "checkpoint_file": checkpoint_file,
        }

    def pending_rows(self, batch_id: str) -> list[str]:
        return [row_id for row_id in self._batch(batch_id)["row_ids"] if row_id not in self._results]

    def finish_batch(self, batch_id: str, reason: str) -> None:
        self._ensure_writable()
        self._batch(batch_id)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A nonempty reason is required")
        missing = {
            row_id: {
                "status": "unresolved", "result": {"reason": reason}, "evidence_files": [],
                "review_origin": "host", "model_reviewed": False,
            }
            for row_id in self.pending_rows(batch_id)
        }
        self._checkpoint(batch_id, missing)
        self._results.update(missing)
        self._finished.add(batch_id)
        if self._active == batch_id:
            self._active = None

    def summary(self) -> dict:
        tracked = self._manifest is not None
        total = self._manifest["total_rows"] if self._manifest is not None else 0
        counts = Counter(row["status"] for row in self._results.values())
        submitted = sum(row["review_origin"] == "model" for row in self._results.values())
        all_submitted = tracked and submitted == total
        state = {
            "status": "untracked" if not tracked else "complete" if counts["completed"] == total else "partial",
            "total_rows": total, "submitted_rows": submitted,
            "completed": counts["completed"], "unresolved": counts["unresolved"],
            "failed": counts["failed"], "pending": total - len(self._results),
            "batches_total": len(self._batches), "batches_finished": len(self._finished),
            "all_rows_accounted": tracked and len(self._results) == total,
            "all_rows_submitted": all_submitted,
            "manifest_file": self._link(self._manifest_path) if tracked else None,
            "results_file": self._link(self._results_path) if tracked else None,
            "note": _NOTE,
        }
        if self._checkpoint_failure is not None:
            state["status"] = "partial"
            state["checkpoint_error"] = _json_copy(self._checkpoint_failure)
            state["note"] += (
                " A published checkpoint requires recovery; counters reflect only "
                "in-memory state and may omit that checkpoint's rows."
            )
        return state

    def write_reports(self) -> dict:
        """Write every staged row in input order, including unsubmitted rows.

        Pending rows remain pending, rather than being silently marked reviewed.
        Only finish_batch turns missing submissions into explicit host-unresolved
        results. A summary's 'complete' means all rows were reported completed,
        not that their results were independently verified.
        """
        self._ensure_writable()
        if self._manifest is None:
            return self.summary()
        report_digest = hashlib.sha256()
        # A snapshot fingerprint permits idempotence without replacing any file.
        for batch in self._batches.values():
            report_digest.update(_json_line(batch).encode("utf-8"))
            for row_id in batch["row_ids"]:
                report_digest.update(_json_line(self._results.get(row_id, {})).encode("utf-8"))
        digest = report_digest.hexdigest()
        path = self._confined(self._results_path)
        if self._report_digest == digest:
            self._confined(path, existing=True)
            return self.summary()
        created = False
        try:
            with self._new_file(path) as stream:
                created = True
                for batch in self._batches.values():
                    offset = 0
                    while offset < batch["row_count"]:
                        page = self.read_batch(batch["batch_id"], offset, self.batch_size)
                        for original in page["rows"]:
                            report = {
                                **original, "batch_id": batch["batch_id"],
                                **self._results.get(original["row_id"], {
                                    "status": "pending", "result": {}, "evidence_files": [],
                                    "review_origin": None, "model_reviewed": False,
                                }),
                            }
                            stream.write(_json_line(report))
                        offset += len(page["rows"])
        except BaseException:
            if created:
                path.unlink()
            raise
        self._report_digest = digest
        return self.summary()
