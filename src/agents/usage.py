"""Local, content-free accounting of returned model requests.

Limits are shared pre-request stop thresholds, NOT provider billing hard caps:
requests already in flight can cross them. Use one tracker per workspace/process.
Unknown usage is never estimated; any incomplete core usage blocks the next
budgeted request. Prices are explicit user-supplied USD/million-token rates,
applied to every model, not a model-price lookup or a provider billing assertion.
"""

from __future__ import annotations

import inspect
import json
import math
import os
import re
import stat
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import RLock


class UsageBudgetExceeded(RuntimeError):
    """The next model request cannot safely proceed under configured limits."""


class UsageAccountingError(RuntimeError):
    """Accounting is unhealthy; stop requests even when no budget is configured.

    Do not retry record() on this tracker: the request may already be journaled.
    Repair storage and explicitly create a new tracker to restore the journal.
    """


BudgetExceeded = UsageBudgetExceeded

_TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cached_input_tokens", "cache_write_input_tokens")
_MISSING = object()


def _field(value, name: str):
    """Read explicit fields without manufacturing attributes on test doubles."""
    if isinstance(value, Mapping):
        return value.get(name)
    if inspect.getattr_static(value, name, _MISSING) is not _MISSING:
        return getattr(value, name, None)
    # OpenAI's Pydantic models keep provider-specific extra fields separately.
    if inspect.getattr_static(value, "__pydantic_extra__", _MISSING) is not _MISSING:
        extra = getattr(value, "__pydantic_extra__", None)
        if isinstance(extra, Mapping):
            return extra.get(name)
    return None


def _count(value) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _first_count(value, *names: str) -> int | None:
    for name in names:
        result = _count(_field(value, name))
        if result is not None:
            return result
    return None


def _identifier(value) -> str | None:
    # Never stringify a response, message, arbitrary object, or exception.
    if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@+\-]{0,199}", value)
            and not value.lower().startswith(("sk-", "sk_", "bearer", "key-"))):
        return value
    return None


def _number(name: str, value, *, positive: bool = False) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite {'positive' if positive else 'nonnegative'} number")
    try:
        number = float(value)
    except (ValueError, OverflowError):
        number = math.inf
    if not math.isfinite(number) or (number <= 0 if positive else number < 0):
        raise ValueError(f"{name} must be a finite {'positive' if positive else 'nonnegative'} number")
    return number


def _empty() -> dict:
    return {"calls": 0, "missing_usage_calls": 0, "partial_usage_calls": 0,
            "unknown_cost_calls": 0, "known_cost_usd": Decimal(0),
            **{f"known_{key}": 0 for key in _TOKEN_FIELDS},
            **{f"unreported_{key}_calls": 0 for key in _TOKEN_FIELDS}}


class UsageTracker:
    """Append-only request accounting, with an atomically replaced usage.json.

    model-usage.jsonl is authoritative on restart, including after a summary-write
    failure. Historical prices are not retroactively changed by new settings.
    Missing optional cache counters remain null, not zero. Core completeness
    requires input, output and total counts (the exact input+output sum may be
    used when total is omitted); reasoning and cached subsets are never added
    again. Native separate-cache input counts are normalized only when both
    read and write counts are reported. No provider-reported monetary fields,
    prompt, response body, headers or credentials are serialized.

    Storage/path failures permanently poison this instance. Never retry record()
    after UsageAccountingError: a complete journal entry may already exist.
    Existing workspace/ancestor device+inode identities are pinned; symlinks are
    rejected, including before lazily creating a previously absent workspace.
    """

    def __init__(self, workspace: Path, *, max_tokens: int | None = None,
                 max_cost_usd: float | None = None,
                 input_price_per_million: float | None = None,
                 output_price_per_million: float | None = None,
                 cached_input_price_per_million: float | None = None) -> None:
        # Validate before touching disk; callers can do this before credentials.
        if max_tokens is not None and (type(max_tokens) is not int or max_tokens <= 0):
            raise ValueError("max_tokens must be a positive finite integer")
        self.max_tokens = max_tokens
        self.max_cost_usd = _number("max_cost_usd", max_cost_usd, positive=True)
        self.pricing = {
            "input_price_per_million": _number("input_price_per_million", input_price_per_million),
            "output_price_per_million": _number("output_price_per_million", output_price_per_million),
            "cached_input_price_per_million": _number("cached_input_price_per_million", cached_input_price_per_million),
        }
        if self.pricing["cached_input_price_per_million"] is None:
            self.pricing["cached_input_price_per_million"] = self.pricing["input_price_per_million"]
        # Preserve the lexical path: resolve() would hide symlink ancestors.
        self.workspace = Path(workspace).absolute()
        self._lock = RLock()
        self._accounting_error: str | None = None
        self._directories: dict[Path, tuple[int, int]] = {}
        self._totals = _empty()
        self._models: dict[str, dict] = {}
        self._phases: dict[str, dict] = {}
        try:
            self._restore()
        except UsageAccountingError:
            raise
        except Exception as exc:
            raise self._unhealthy("Usage accounting initialization failed; prior usage cannot safely be read or persisted") from exc

    def _unhealthy(self, reason: str) -> UsageAccountingError:
        # Never include arbitrary filesystem/provider exception text in logs.
        if self._accounting_error is None:
            self._accounting_error = reason
        return UsageAccountingError(self._accounting_error)

    def _require_healthy(self) -> None:
        if self._accounting_error is not None:
            raise UsageAccountingError(self._accounting_error)

    def _check_workspace(self, *, create: bool = False) -> None:
        self._require_healthy()
        try:
            for path in (*reversed(self.workspace.parents), self.workspace):
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    if path in self._directories:
                        raise self._unhealthy("Usage workspace or ancestor disappeared; accounting is unhealthy")
                    continue
                if stat.S_ISLNK(info.st_mode):
                    raise self._unhealthy("Usage workspace and ancestors must not be symlinks")
                if not stat.S_ISDIR(info.st_mode):
                    raise self._unhealthy("Usage workspace and ancestors must be directories")
                identity = (info.st_dev, info.st_ino)
                if path in self._directories and self._directories[path] != identity:
                    raise self._unhealthy("Usage workspace or ancestor identity changed; accounting is unhealthy")
                self._directories[path] = identity
            if create:
                self.workspace.mkdir(parents=True, exist_ok=True)
                self._check_workspace()
        except OSError as exc:
            raise self._unhealthy("Usage workspace could not be safely checked or created; accounting is unhealthy") from exc

    def _path(self, name: str) -> Path:
        self._check_workspace()
        path = self.workspace / name
        try:
            if path.is_symlink():
                raise self._unhealthy("Usage files must not be symlinks")
        except OSError as exc:
            raise self._unhealthy("Usage file could not be safely checked; accounting is unhealthy") from exc
        return path

    def _open_workspace(self, *, create: bool = False) -> int:
        self._check_workspace(create=create)
        fd = os.open(self.workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != self._directories.get(self.workspace):
                raise self._unhealthy("Usage workspace identity changed while opening; accounting is unhealthy")
            self._check_workspace()
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _restore(self) -> None:
        journal = self._path("model-usage.jsonl")
        if journal.exists():
            directory_fd = self._open_workspace()
            try:
                fd = os.open("model-usage.jsonl", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
                with os.fdopen(fd, encoding="utf-8") as stream:
                    for line in stream:
                        try:
                            event = json.loads(line)
                            self._validate_event(event)
                        except (ValueError, TypeError, KeyError) as exc:
                            raise self._unhealthy("Invalid model usage journal; refusing to discard prior usage") from exc
                        self._add(event)
            finally:
                os.close(directory_fd)
            # Repair a stale summary, including when the restored budget blocks
            # the next request. The journal is authoritative, never re-appended.
            self._save_summary()
        elif self._path("usage.json").exists():
            raise self._unhealthy("Usage summary exists without its request journal; refusing to discard prior usage")

    @staticmethod
    def _validate_event(event: dict) -> None:
        if (not isinstance(event, dict) or event.get("version") != 1
                or event.get("usage_status") not in {"reported", "partial", "missing"}
                or _identifier(event.get("model")) is None or _identifier(event.get("phase")) is None):
            raise ValueError("Invalid usage event")
        for key in _TOKEN_FIELDS:
            if key not in event or (event[key] is not None and _count(event[key]) is None):
                raise ValueError("Invalid token count")
        _number("cost_usd", event["cost_usd"])
        if event["usage_status"] == "reported" and any(event[key] is None for key in _TOKEN_FIELDS[:3]):
            raise ValueError("Incomplete reported usage")

    def _add(self, event: dict) -> None:
        for aggregate in (self._totals, self._models.setdefault(event["model"], _empty()),
                          self._phases.setdefault(event["phase"], _empty())):
            aggregate["calls"] += 1
            for key in _TOKEN_FIELDS:
                value = event[key]
                if value is None:
                    aggregate[f"unreported_{key}_calls"] += 1
                else:
                    aggregate[f"known_{key}"] += value
            if event["usage_status"] != "reported":
                aggregate[f"{event['usage_status']}_usage_calls"] += 1
            if event["cost_usd"] is None:
                aggregate["unknown_cost_calls"] += 1
            else:
                aggregate["known_cost_usd"] += Decimal(str(event["cost_usd"]))

    @staticmethod
    def _view(aggregate: dict) -> dict:
        known_cost = float(aggregate["known_cost_usd"])
        result = {**aggregate, "known_cost_usd": known_cost if math.isfinite(known_cost) else None}
        for key in _TOKEN_FIELDS:
            result[key] = None if aggregate[f"unreported_{key}_calls"] else aggregate[f"known_{key}"]
        result["unknown_usage_calls"] = aggregate["missing_usage_calls"] + aggregate["partial_usage_calls"]
        result["usage_complete"] = result["unknown_usage_calls"] == 0
        result["cost_usd"] = None if aggregate["unknown_cost_calls"] else result["known_cost_usd"]
        return result

    def _budget_reason(self) -> str | None:
        if self.max_tokens is None and self.max_cost_usd is None:
            return None
        if self._totals["missing_usage_calls"] or self._totals["partial_usage_calls"]:
            return "Usage budget cannot be enforced: returned request usage is missing or partial"
        if self.max_tokens is not None and self._totals["known_total_tokens"] >= self.max_tokens:
            return "Usage token stop threshold reached or exceeded"
        if self.max_cost_usd is not None:
            if self._totals["unknown_cost_calls"]:
                return "Usage cost budget cannot be enforced: usage or configured pricing is unknown"
            if self._totals["known_cost_usd"] >= Decimal(str(self.max_cost_usd)):
                return "Usage cost stop threshold reached or exceeded"
        return None

    def before_request(self, model: str, phase: str) -> None:
        """Require healthy storage, then check usage without reserving a request."""
        with self._lock:
            self._require_healthy()
            self._path("model-usage.jsonl")
            self._path("usage.json")
            reason = self._budget_reason()
            if reason:
                raise UsageBudgetExceeded(reason)
            # No calls or tokens are counted until an actual response is returned.

    def _usage(self, response) -> dict:
        usage = _field(response, "usage")
        prompt = _first_count(usage, "prompt_tokens", "input_tokens")
        output = _first_count(usage, "completion_tokens", "output_tokens")
        total = _first_count(usage, "total_tokens")
        details = _field(usage, "prompt_tokens_details") or _field(usage, "input_tokens_details")
        cached = _first_count(details, "cached_tokens", "cache_read_tokens", "cache_read_input_tokens")
        if cached is None:
            cached = _first_count(usage, "cached_input_tokens", "cache_read_input_tokens", "cache_read_tokens", "cached_tokens")
        written = _first_count(details, "cache_write_tokens", "cache_creation_tokens", "cache_creation_input_tokens")
        if written is None:
            written = _first_count(usage, "cache_creation_input_tokens", "cache_write_input_tokens", "cache_write_tokens", "cache_creation_tokens")
        reported_input = prompt
        accounting = "inclusive_input"
        # Native Anthropic-style usage reports uncached input separately. Do
        # not silently treat either omitted cache component as a reported zero.
        if (_field(usage, "prompt_tokens") is None
                and (_field(usage, "cache_creation_input_tokens") is not None
                     or _field(usage, "cache_read_input_tokens") is not None)):
            accounting = "separate_cache_input"
            prompt = prompt + cached + written if prompt is not None and cached is not None and written is not None else None
        total_source = "reported" if total is not None else None
        if total is None and prompt is not None and output is not None:
            total, total_source = prompt + output, "input_plus_output"
        counts = {"input_tokens": prompt, "output_tokens": output, "total_tokens": total,
                  "cached_input_tokens": cached, "cache_write_input_tokens": written}
        known_core = sum(counts[key] is not None for key in _TOKEN_FIELDS[:3])
        consistent = (prompt is not None and output is not None and total is not None and total == prompt + output
                      and (cached is None or cached <= prompt)
                      and (written is None or written <= prompt)
                      and (cached is None or written is None or cached + written <= prompt))
        status = "reported" if consistent else "partial" if known_core else "missing"
        return {**counts, "reported_input_tokens": reported_input, "input_accounting": accounting,
                "total_tokens_source": total_source, "usage_status": status}

    def _cost(self, usage: dict) -> float | None:
        input_rate = self.pricing["input_price_per_million"]
        output_rate = self.pricing["output_price_per_million"]
        cached_rate = self.pricing["cached_input_price_per_million"]
        if usage["usage_status"] != "reported" or input_rate is None or output_rate is None:
            return None
        cached = usage["cached_input_tokens"]
        if cached_rate != input_rate and cached is None:
            return None
        # If both rates match, cache reporting is unnecessary for exact cost.
        cached = cached if cached is not None else 0
        cost = ((Decimal(usage["input_tokens"] - cached) * Decimal(str(input_rate))
                 + Decimal(cached) * Decimal(str(cached_rate))
                 + Decimal(usage["output_tokens"]) * Decimal(str(output_rate))) / Decimal(1_000_000))
        result = float(cost)
        return result if math.isfinite(result) else None

    def record(self, response, *, model: str, phase: str) -> None:
        """Durably record a returned request BEFORE interpreting its content."""
        with self._lock:
            self._require_healthy()
            usage = self._usage(response)
            event = {"version": 1, "timestamp": datetime.now(UTC).isoformat(),
                     "requested_model": _identifier(model),
                     "model": _identifier(_field(response, "model")) or _identifier(model) or "unknown",
                     "phase": _identifier(phase) or "unknown",
                     "response_id": _identifier(_field(response, "id")),
                     **usage, "cost_usd": self._cost(usage), "pricing": dict(self.pricing)}
            try:
                self._append_event(event)
            except Exception as exc:
                raise self._unhealthy("Usage journal persistence failed; accounting is unhealthy and further model requests are disabled") from exc
            try:
                # Accept the published event exactly once, even if summary
                # publication fails. Sticky failure prevents conflicting retries.
                self._add(event)
                self._save_summary()
            except Exception as exc:
                raise self._unhealthy("Usage summary persistence failed after the request was journaled; do not retry recording it; further model requests are disabled") from exc

    def _append_event(self, event: dict) -> None:
        directory_fd = self._open_workspace(create=True)
        try:
            self._path("model-usage.jsonl")
            fd = os.open("model-usage.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                         0o600, dir_fd=directory_fd)
            with os.fdopen(fd, "a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, allow_nan=False) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _save_summary(self) -> None:
        directory_fd = self._open_workspace()
        name = f".usage-{uuid.uuid4().hex}.tmp"
        created = False
        try:
            self._path("usage.json")
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=directory_fd)
            created = True
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.summary(), stream, indent=2, allow_nan=False)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            self._path("usage.json")
            os.replace(name, "usage.json", src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
            os.fsync(directory_fd)
        finally:
            try:
                if created:
                    try:
                        os.unlink(name, dir_fd=directory_fd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(directory_fd)

    def summary(self) -> dict:
        """Return JSON-safe totals; known_* fields are lower bounds if incomplete."""
        with self._lock:
            return {"version": 1, **self._view(self._totals),
                    "per_model": {key: self._view(value) for key, value in self._models.items()},
                    "per_phase": {key: self._view(value) for key, value in self._phases.items()},
                    "pricing": dict(self.pricing),
                    "limits": {"max_tokens": self.max_tokens, "max_cost_usd": self.max_cost_usd,
                               "kind": "pre_request_stop_threshold", "in_flight_may_exceed": True,
                               "scope": "all models and phases sharing this tracker"},
                    "accounting_healthy": self._accounting_error is None,
                    "accounting_error": self._accounting_error,
                    "stop_reason": self._accounting_error or self._budget_reason(),
                    "limitations": [
                        "Token counts are provider-reported; total may be the exact sum of reported input and output, never an estimate.",
                        "Reasoning tokens are already inside output; cached read/write tokens are input subsets, not additional tokens.",
                        "Missing cache counters are unknown, not zero. Native separate-cache input requires both cache counters to normalize input.",
                        "Costs use only explicit configured USD per million rates applied to ALL models, not provider billing or hardcoded prices.",
                        "A separate verifier model requires matching configured rates; if those rates are not valid for it, do not assert its cost.",
                        "Cache-write input uses the configured input rate; any separate provider cache-write surcharge is not priced.",
                        "Historical request prices are retained; changing rates does not reprice previous requests.",
                        "Limits stop the next request, not in-flight requests; missing/partial core usage fails closed when any budget is configured.",
                        "Only returned requests are recorded; provider charges for failed/cancelled requests without usage are unknown.",
                        "Accounting/storage failures permanently disable requests on this tracker, even without a budget; repair storage and restore a new tracker.",
                        "A failed summary write may follow a published request journal entry; do not retry recording that response.",
                    ]}
