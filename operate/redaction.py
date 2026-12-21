# -*- coding: utf-8 -*-
# ------------------------------------------------------------------------------
#
#   Copyright 2026 Valory AG
#
#   Licensed under the Apache License, Version 2.0 (the "License");
#   you may not use this file except in compliance with the License.
#   You may obtain a copy of the License at
#
#       http://www.apache.org/licenses/LICENSE-2.0
#
#   Unless required by applicable law or agreed to in writing, software
#   distributed under the License is distributed on an "AS IS" BASIS,
#   WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#   See the License for the specific language governing permissions and
#   limitations under the License.
#
# ------------------------------------------------------------------------------

"""Redaction of secrets from the middleware's stdout, stderr and root log handlers."""

import atexit
import bisect
import io
import logging
import os
import re
import sys
import threading
import types
import typing as t
import weakref
from contextlib import contextmanager, suppress

from eth_account.hdaccount.mnemonic import VALID_WORD_COUNTS, get_wordlist

PRIVATE_KEY_KIND = "private_key"
PASSWORD_KIND = "password"  # nosec B105
TOKEN_KIND = "token"  # nosec B105
KEY_SECRET_KIND = "key_secret"  # nosec B105
ENV_KIND_PREFIX = "env:"
SEED_PHRASE_KIND = "seed_phrase"
UNPARSEABLE_KIND = "unparseable"
_MARKER_PREFIX = "[REDACTED:"
#: One redaction marker; a value that is exactly one is already redacted.
_MARKER = re.compile(r"\[REDACTED:[^\]\n]*\]")

#: Every fixed kind this module writes a marker for (user env values add ``env:<name>``).
_MARKER_KINDS = (
    PRIVATE_KEY_KIND,
    PASSWORD_KIND,
    TOKEN_KIND,
    KEY_SECRET_KIND,
    SEED_PHRASE_KIND,
    UNPARSEABLE_KIND,
)
#: A marker this module writes; a held value inside one is part of that marker, not a fresh match.
_KNOWN_MARKER = re.compile(
    r"\[REDACTED:(?:"
    + "|".join(map(re.escape, _MARKER_KINDS))
    + rf"|{re.escape(ENV_KIND_PREFIX)}[A-Za-z0-9_]+)\]"
)

#: User env values shorter than this are redacted only after their own name.
MIN_ENV_VALUE_LENGTH = 8

_BIP39_WORDS = frozenset(get_wordlist("english"))
_BIP39_PREFIXES = frozenset(
    word[:size] for word in _BIP39_WORDS for size in range(1, len(word))
)
_MIN_SEED_PHRASE_WORDS = min(VALID_WORD_COUNTS)

_NAME_CHARS = r"A-Za-z0-9_.\-"
# Unicode `\s` for the re.ASCII patterns; see CLAUDE.md "Redaction (`operate/redaction.py`)".
_SPACE_CHARS = (
    r"\t\n\v\f\r \x1c-\x1f\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
)
_SPACE = rf"[{_SPACE_CHARS}]"
_HEX64 = r"(?:0x)?[0-9a-fA-F]{64}(?![0-9a-fA-F])"
_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
_WORD = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]+(?![A-Za-z0-9_])")
_GAP = re.compile(r"\s+")
_BARE_INTEGER = re.compile(r"[0-9]+")
# A label may follow 64 hex it is glued to; `(?=[pk])` first, as that lookbehind is slow to try at every position of a hex run.
_KEY_LABEL_START = rf"(?=[pk])(?:(?<![{_NAME_CHARS}])|(?<=[0-9a-fA-F]{{64}}))"
_KEY_LABEL = (
    rf"{_KEY_LABEL_START}private_?key[\"']?{_SPACE}*[:=]{_SPACE}*[\"']?"
    rf"|{_KEY_LABEL_START}key{_SPACE}*={_SPACE}*[\"']?"
    rf"|[\"']key[\"']{_SPACE}*:{_SPACE}*[\"']?"
)
_LABELLED_KEY = re.compile(
    rf"(?P<label>{_KEY_LABEL}){_HEX64}", re.IGNORECASE | re.ASCII
)
_BEARER_VALUE = r"[A-Za-z0-9\-._~+/]"
_BEARER = re.compile(
    rf"(?P<label>\bBearer{_SPACE}+){_BEARER_VALUE}+=*", re.IGNORECASE | re.ASCII
)
# Starts only at the start of a run: a `\b` start backtracks quadratically on `eyJ-eyJ-…`.
_JWT_START = r"(?<![A-Za-z0-9_\-])eyJ"
_BASE64URL = r"[A-Za-z0-9_\-]"
_JWT = re.compile(rf"{_JWT_START}{_BASE64URL}+\.{_BASE64URL}+\.{_BASE64URL}+")
#: A value under a name, unquoted, ends at whitespace, a quote or a separator.
_BARE_VALUE = rf"[^{_SPACE_CHARS}\"',;&(){{}}\[\]]"
#: A held value's pattern, its replacement for a match (the match itself when it is not the value), and its kind.
_Rule = t.Tuple[t.Pattern[str], t.Callable[[t.Match[str]], str], str]
# Keyword in a lookahead: inside the name itself the pattern backtracks quadratically.
_SECRET_NAME = (
    rf"(?=[{_NAME_CHARS}]*?(?:password|secret|token|api_key))[{_NAME_CHARS}]+"
)


#: A partial line's end a rule could still complete; see CLAUDE.md, "Redaction (`operate/redaction.py`)" → Streams.
_RULE_TAIL = re.compile(
    r"(?:"
    rf"(?:{_KEY_LABEL})(?:0x?)?[0-9a-fA-F]{{0,63}}"
    rf"|(?:{_KEY_LABEL_START}|[\"'])(?:private_?)?key[\"']?{_SPACE}*"
    rf"|(?:[\"']|(?<![{_NAME_CHARS}])){_SECRET_NAME}[\"']?{_SPACE}*"
    rf"(?:[:=]{_SPACE}*(?:[\"'][^\n]*|{_BARE_VALUE}*))?"
    rf"|\bBearer(?:{_SPACE}+{_BEARER_VALUE}*=*)?"
    rf"|{_JWT_START}(?:{_BASE64URL}|\.)*"
    r")\Z",
    re.IGNORECASE | re.ASCII,
)
# Bounds each flush's search, which is tried at every position in reach.
_RULE_TAIL_REACH = 4096
#: Words a label or name starts with; a partial line ending partway through one is kept back.
_LABEL_WORD_STARTS = frozenset(
    word[:size]
    for word in (
        "private_key",
        "privatekey",
        "password",
        "secret",
        "token",
        "api_key",
        "bearer",
        "eyj",
    )
    for size in range(1, len(word))
)
_LONGEST_LABEL_WORD_START = max(map(len, _LABEL_WORD_STARTS))
_QUOTES = "'\""
#: Only the last this many characters of a name ending a partial line are looked at.
_LONGEST_LABEL_NAME = 256
#: A run of BIP-39 words longer than this is kept back only by its last ``_HELD_PHRASE_WORDS``.
_LONGEST_HELD_RUN = 36
_HELD_PHRASE_WORDS = 24


def env_kind(name: str) -> str:
    """The held-value kind of the user env variable ``name``."""
    return f"{ENV_KIND_PREFIX}{name}"


def _marker(kind: str) -> str:
    return f"{_MARKER_PREFIX}{kind}]"


UNPARSEABLE = _marker(UNPARSEABLE_KIND)


#: A quoted value ending at its own quote, read past backslash-escaped characters (as JSON
#: writes it) and raw; and one ending at either quote, so a label it would run over is still found.
_QUOTED_READINGS = (
    r"(?:\\.|(?!(?P=q2))[^\\\n])*",
    r"(?:(?!(?P=q2))[^\n])*",
    r"[^\"'\n]*",
)


def _named_value_patterns(name: str, flags: int = 0) -> t.Tuple[t.Pattern[str], ...]:
    """``name=value``, ``name: value`` and ``"name": "value"``, value optionally quoted, once per quoted reading."""
    return tuple(
        re.compile(
            rf"(?P<label>(?:(?P<q1>[\"'])|(?<![{_NAME_CHARS}])){name}(?(q1)(?P=q1)){_SPACE}*[:=]{_SPACE}*)"
            rf"(?:(?P<q2>[\"'])(?P<quoted>{quoted})(?P=q2)"
            rf"|(?P<bare>{_BARE_VALUE}+))",
            flags,
        )
        for quoted in _QUOTED_READINGS
    )


_SECRET_NAMED_VALUES = _named_value_patterns(_SECRET_NAME, re.IGNORECASE | re.ASCII)


def _json_escaped(value: str) -> str:
    """``value`` with its backslashes and double quotes backslash-escaped, as JSON writes them."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _replace_named_value(match: t.Match[str], replacement: str) -> str:
    """Replace the value of a named-value match, keeping its name and quotes."""
    value = match.group("quoted") or match.group("bare")
    if not value or _MARKER.fullmatch(value):
        return match.group(0)
    quote = match.group("q2") or ""
    return f"{match.group('label')}{quote}{replacement}{quote}"


def _splice(text: str, replacements: t.Iterable[t.Tuple[int, int, str]]) -> str:
    """``text`` with each (start, end) span, in order and not overlapping, replaced by its text."""
    parts: t.List[str] = []
    copied = 0
    for start, end, replacement in replacements:
        parts += [text[copied:start], replacement]
        copied = end
    parts.append(text[copied:])
    return "".join(parts)


def _splice_with_segments(
    text: str, replacements: t.Sequence[t.Tuple[int, int, str]]
) -> t.Tuple[str, t.List["_Segment"]]:
    """``_splice``, and where each replacement went."""
    segments: t.List[_Segment] = []
    shift = 0
    for start, end, replaced in replacements:
        segments.append((start, end, start + shift, start + shift + len(replaced)))
        shift += len(replaced) - (end - start)
    return _splice(text, replacements), segments


#: A replaced span: (start, end) in the original text, then (start, end) in the result.
_Segment = t.Tuple[int, int, int, int]


def _original_position(
    position: int, segments: t.List[_Segment], new_starts: t.List[int], is_end: bool
) -> int:
    """Map a position in a spliced text back to the original; at or inside a replacement, to that replacement's original edge."""
    index = bisect.bisect_right(new_starts, position) - 1
    if index < 0:
        return position
    start, end, new_start, new_end = segments[index]
    if position < new_end:
        return end if is_end and position > new_start else start
    return position - new_end + end


#: Every live registry and stream, so a forked child can replace the locks it inherits.
_REGISTRIES: "weakref.WeakSet[HeldValueRegistry]" = weakref.WeakSet()
_STREAMS: "weakref.WeakSet[RedactingStream]" = weakref.WeakSet()


class HeldValueRegistry:
    """Secret values the process holds, each redacted wherever it appears."""

    def __init__(self) -> None:
        """Initialise an empty registry."""
        # Reentrant: a signal handler can log while this thread holds the lock.
        self._lock = threading.RLock()
        self._rules: t.Dict[t.Tuple[str, str], t.List[_Rule]] = {}
        self._ordered: t.List[_Rule] = []
        self._forms: t.Dict[t.Tuple[str, str], _HeldForms] = {}
        self._all_forms = _HeldForms((), (), ())
        _REGISTRIES.add(self)

    def reset_after_fork(self) -> None:
        """Give a forked child's copy a fresh lock: one another parent thread held is never released there."""
        self._lock = threading.RLock()

    def register(self, value: str, kind: str) -> None:
        """Hold ``value`` for the life of the process; empty or non-text values, and env values that are addresses, are ignored."""
        if not isinstance(value, str) or not value:
            return
        if kind.startswith(ENV_KIND_PREFIX) and _ADDRESS.fullmatch(value):
            return
        with self._lock:
            if (kind, value) in self._rules:
                return
            forms = _held_forms(value, kind)
            self._rules[(kind, value)] = self._rules_for(value, kind, forms)
            ordered = sorted(self._rules.items(), key=lambda item: -len(item[0][1]))
            self._ordered = [rule for _, rules in ordered for rule in rules]
            self._forms[(kind, value)] = forms
            held = self._forms.values()
            self._all_forms = _HeldForms(
                exact=tuple(text for forms in held for text in forms.exact),
                folded=tuple(text for forms in held for text in forms.folded),
                names=tuple(text for forms in held for text in forms.names),
            )

    def unfinished_start(self, text: str, before: t.Optional[int] = None) -> int:
        """Where a held match that more text could still complete starts in ``text`` (or ``before``, if earlier); ``len(text)`` if none."""
        with self._lock:
            forms = self._all_forms
        start = len(text) if before is None else min(before, len(text))
        for name in forms.names:
            found = text.find(name)
            if found != -1:
                start = min(start, found)
        longest = max(map(len, forms.exact + forms.folded + forms.names), default=0)
        for index in range(max(0, len(text) - longest + 1), start):
            tail = text[index:]
            if _is_proper_prefix(tail, forms.exact + forms.names) or (
                _is_proper_prefix(tail.lower(), forms.folded)
            ):
                start = index
                break
        return start

    @staticmethod
    def _rules_for(value: str, kind: str, forms: "_HeldForms") -> t.List[_Rule]:
        marker = _marker(kind)
        if forms.folded or forms.exact:
            pattern = re.compile(
                "|".join(map(re.escape, forms.folded or forms.exact)),
                re.IGNORECASE if forms.folded else 0,
            )
            return [(pattern, lambda _: marker, kind)]
        written = _written_forms(value)
        return [
            (
                after_name,
                lambda m: (
                    _replace_named_value(m, marker)
                    if (m.group("quoted") or m.group("bare")) in written
                    else m.group(0)
                ),
                kind,
            )
            for name in forms.names
            for after_name in _named_value_patterns(re.escape(name))
        ]

    def _matches(self, text: str, named: bool) -> t.List[t.Tuple[int, int, str, str]]:
        """Each match in ``text`` of the plain or the name-anchored held rules, as (start, end, replacement, kind), earliest and longest first."""
        with self._lock:
            rules = self._ordered
        markers = [m.span() for m in _KNOWN_MARKER.finditer(text)]
        marker_starts = [start for start, _ in markers]
        found = []
        for pattern, replacement, kind in rules:
            if _is_named(pattern) != named:
                continue
            for match in pattern.finditer(text):
                if _inside_marker(match.span(), markers, marker_starts):
                    continue
                replaced = replacement(match)
                if replaced != match.group(0):
                    found.append((match.start(), match.end(), replaced, kind))
        return sorted(found, key=lambda item: (item[0], -item[1]))

    def _redact_plain(self, text: str) -> t.Tuple[str, t.List[_Segment]]:
        """``text`` with plain held values replaced, and where each replacement went."""
        groups: t.List[t.Tuple[int, int, str, str]] = []
        for start, end, replaced, kind in self._matches(text, named=False):
            if groups and start < groups[-1][1]:
                group_start, group_end, _, group_kind = groups[-1]
                groups[-1] = (
                    group_start,
                    max(group_end, end),
                    _marker(group_kind),
                    group_kind,
                )
            else:
                groups.append((start, end, replaced, kind))
        return _splice_with_segments(text, [(s, e, r) for s, e, r, _ in groups])

    def _redact_named(self, text: str) -> str:
        with self._lock:
            rules = self._ordered
        for pattern, replacement, _ in rules:
            if _is_named(pattern):
                text = pattern.sub(replacement, text)
        return text

    def held_redacted(
        self, text: str
    ) -> t.Tuple[str, t.List[_Segment], t.Callable[[int, int], t.Tuple[int, int]]]:
        """``text`` with its plain held values replaced, where each replacement went, and a map from a span in that back to ``text``."""
        plain, segments = self._redact_plain(text)
        return plain, segments, _span_map(segments)

    def spans(self, text: str) -> t.List[t.Tuple[int, int]]:
        """The spans of ``text`` that ``redact`` replaces, a short value's with its name, in order."""
        plain, segments, to_original = self.held_redacted(text)
        named = [
            to_original(start, end)
            for start, end, _, _ in self._matches(plain, named=True)
        ]
        return sorted({(start, end) for start, end, _, _ in segments} | set(named))

    def redact(self, text: str) -> str:
        """Replace every held value in ``text``."""
        return self._redact_named(self._redact_plain(text)[0])


class _HeldForms(t.NamedTuple):
    """How a held value is matched: as these texts, these texts in any case, or after one of these names (a short value)."""

    exact: t.Tuple[str, ...]
    folded: t.Tuple[str, ...]
    names: t.Tuple[str, ...]


def _held_forms(value: str, kind: str) -> _HeldForms:
    """How ``value``, held as ``kind``, is matched; the one place that decides it, for the rules and the flush hold-back alike."""
    if kind == PRIVATE_KEY_KIND and re.fullmatch(_HEX64, value):
        digits = (value[2:] if value[:2].lower() == "0x" else value).lower()
        return _HeldForms((), (f"0x{digits}", digits), ())
    if not kind.startswith(ENV_KIND_PREFIX) or len(value) >= MIN_ENV_VALUE_LENGTH:
        return _HeldForms(_written_forms(value), (), ())
    name = kind[len(ENV_KIND_PREFIX) :]
    return _HeldForms((), (), (name,) if name else ())


def _written_forms(value: str) -> t.Tuple[str, ...]:
    """``value`` as written, JSON-escaped and as Python's ``repr`` writes it inside its quotes; longest first."""
    forms = {value, _json_escaped(value), repr(value)[1:-1]}
    return tuple(sorted(forms, key=lambda form: (-len(form), form)))


def _inside_marker(
    span: t.Tuple[int, int],
    markers: t.Sequence[t.Tuple[int, int]],
    marker_starts: t.Sequence[int],
) -> bool:
    """Whether ``span`` lies within one of ``markers``, which are in order and never overlap."""
    index = bisect.bisect_right(marker_starts, span[0]) - 1
    return index >= 0 and span[1] <= markers[index][1]


def _is_proper_prefix(text: str, candidates: t.Iterable[str]) -> bool:
    """Whether ``text`` begins, but is shorter than, any of ``candidates``."""
    return any(len(text) < len(c) and c.startswith(text) for c in candidates)


def _is_named(pattern: t.Pattern[str]) -> bool:
    """Whether ``pattern`` is a short value's name-anchored rule."""
    return "quoted" in pattern.groupindex


_REGISTRY = HeldValueRegistry()


def register_held_value(value: str, kind: str) -> None:
    """Hold ``value`` in the process-wide registry; see ``HeldValueRegistry.register``."""
    _REGISTRY.register(value, kind)


def register_user_env_value(name: str, value: t.Any) -> None:
    """Hold the user env variable ``name``'s ``value``, as text."""
    register_held_value(str(value), env_kind(name))


def _merge_overlapping(
    spans: t.Iterable[t.Tuple[int, int]],
) -> t.List[t.Tuple[int, int]]:
    """``spans`` in order, with each run of overlapping spans as one."""
    merged: t.List[t.Tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _widen(
    spans: t.List[t.Tuple[int, int]], covered: t.Sequence[t.Tuple[int, int]]
) -> t.List[t.Tuple[int, int]]:
    """Grow each span over every held or label span it overlaps, then merge spans that overlap or touch."""
    groups = _merge_overlapping(covered)
    merged: t.List[t.Tuple[int, int]] = []
    first = 0
    for start, end in sorted(spans):
        while first < len(groups) and groups[first][1] <= start:
            first += 1
        index = first
        while index < len(groups) and groups[index][0] < end:
            start = min(start, groups[index][0])
            end = max(end, groups[index][1])
            index += 1
        if merged and start <= merged[-1][1]:
            merged[-1] = (min(merged[-1][0], start), max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _label_spans(text: str) -> t.List[t.Tuple[int, int]]:
    """The spans of labelled keys and secret-name values that the later rules replace."""
    spans = [match.span() for match in _LABELLED_KEY.finditer(text)]
    spans += [match.span() for match in _secret_value_matches(text)]
    return spans


def _secret_value_matches(text: str) -> t.List[t.Match[str]]:
    """The secret-name matches in ``text`` whose value is redacted, under every quoted reading."""
    return [
        match
        for pattern in _SECRET_NAMED_VALUES
        for match in pattern.finditer(text)
        if _replace_secret_value(match) != match.group(0)
    ]


def _redact_seed_phrases(text: str) -> str:
    """Replace every run of whitespace-separated BIP-39 words at least as long as the shortest mnemonic, with any held value or label it overlaps."""
    spans: t.List[t.Tuple[int, int]] = []
    run: t.List[t.Match[str]] = []

    def close_run() -> None:
        if len(run) >= _MIN_SEED_PHRASE_WORDS:
            spans.append((run[0].start(), run[-1].end()))
        run.clear()

    for word in _WORD.finditer(text):
        if word.group(0).lower() not in _BIP39_WORDS:
            close_run()
            continue
        if run and not _GAP.fullmatch(text, run[-1].end(), word.start()):
            close_run()
        run.append(word)
    close_run()

    if not spans:
        return text
    held = _REGISTRY.spans(text) + _label_spans(text)
    marker = _marker(SEED_PHRASE_KIND)
    return _splice(text, [(s, e, marker) for s, e in _widen(spans, held)])


def _keep_label(kind: str) -> t.Callable[[t.Match[str]], str]:
    marker = _marker(kind)
    return lambda m: f"{m.group('label')}{marker}"


def _redact_private_keys(text: str) -> str:
    return _keys_redacted(text)[0]


def _redact_tokens(text: str) -> str:
    text = _BEARER.sub(_keep_label(TOKEN_KIND), text)
    text = _JWT.sub(_marker(TOKEN_KIND), text)
    return _redact_secret_values(text)


def _redact_secret_values(text: str) -> str:
    """Replace the union of the value spans every quoted reading finds."""
    spans = _merge_overlapping(
        match.span("quoted" if match.group("q2") else "bare")
        for match in _secret_value_matches(text)
    )
    marker = _marker(TOKEN_KIND)
    return _splice(text, [(start, end, marker) for start, end in spans])


def _replace_secret_value(match: t.Match[str]) -> str:
    """Redact a secret-shaped name's value; see CLAUDE.md *Redaction (`operate/redaction.py`)* for what is kept."""
    is_token_name = "token" in match.group("label").lower()
    value = match.group("quoted") or match.group("bare") or ""
    if is_token_name and (
        _BARE_INTEGER.fullmatch(match.group("bare") or "") or _ADDRESS.fullmatch(value)
    ):
        return match.group(0)
    return _replace_named_value(match, _marker(TOKEN_KIND))


#: Passes until the output stops changing; a replaced value can expose a secret written right after it.
_MAX_PASSES = 4


def _redact_once(text: str) -> str:
    """Apply every redaction rule to ``text`` once, in order."""
    # Order, and why seed phrases run twice: see CLAUDE.md *Redaction (`operate/redaction.py`)*.
    text = _redact_seed_phrases(text)
    text = _REGISTRY.redact(text)
    text = _redact_private_keys(text)
    text = _redact_seed_phrases(text)
    return _redact_tokens(text)


def redact(text: str) -> str:
    """Apply every redaction rule to ``text`` until a further pass changes nothing."""
    for _ in range(_MAX_PASSES):
        redacted = _redact_once(text)
        if redacted == text:
            break
        text = redacted
    return text


#: The redactor failures already reported on the raw stderr, as (type, file, line).
_reported_failures: t.Set[t.Tuple[str, str, int]] = set()


def _redact_or_unparseable(text: str) -> str:
    try:
        return redact(text)
    except Exception as e:  # pylint: disable=broad-except
        _report_redaction_failure(e)
        return UNPARSEABLE + ("\n" if text.endswith("\n") else "")


def _innermost_location(tb: t.Optional[types.TracebackType]) -> t.Tuple[str, int]:
    """The file name and line where ``tb`` was raised, read without the source file."""
    if tb is None:
        return ("<unknown>", 0)
    while tb.tb_next is not None:
        tb = tb.tb_next
    return (os.path.basename(tb.tb_frame.f_code.co_filename), tb.tb_lineno)


def _report_redaction_failure(error: Exception) -> None:
    """Write a notice of ``error`` on the raw stderr unless one was written for its type and innermost frame."""
    # A last-resort notice must never break the fallback that called it.
    with suppress(Exception):
        key = (type(error).__name__, *_innermost_location(error.__traceback__))
        if key in _reported_failures or sys.__stderr__ is None:
            return
        sys.__stderr__.write(
            f"Output redaction failed ({key[0]} at {key[1]}:{key[2]}); "
            f"affected output is written as {UNPARSEABLE}\n"
        )
        _reported_failures.add(key)


class RedactingFilter(logging.Filter):
    """Redacts a record's message, traceback and stack before any handler formats it."""

    _formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        """Rewrite ``record`` in place, each part on its own so one failure keeps the rest; never drops it."""
        try:
            message = record.getMessage()
        except Exception as e:  # pylint: disable=broad-except
            # The caller's format error: no failure notice; the call site's file name only, no home path.
            record.msg = (
                f"{UNPARSEABLE} ({type(e).__name__} at "
                f"{record.filename}:{record.lineno})"
            )
        else:
            record.msg = _redact_or_unparseable(message)
        record.args = None
        try:
            if record.exc_info:
                record.exc_text = self._formatter.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact(record.exc_text)
        except Exception as e:  # pylint: disable=broad-except
            _report_redaction_failure(e)
            record.exc_text = UNPARSEABLE
        record.exc_info = None
        if record.stack_info:
            record.stack_info = _redact_or_unparseable(record.stack_info)
        return True


class RedactingStream(io.TextIOBase):
    """Redacts whole lines, holding text until a newline or flush so a secret split across writes is still matched."""

    def __init__(self, wrapped: t.TextIO) -> None:
        """Wrap ``wrapped``."""
        super().__init__()
        self._wrapped = wrapped
        self._pending = ""
        # Reentrant: a signal handler can log while this thread is inside write().
        self._lock = threading.RLock()
        self._writing = False
        self._reentered = ""
        _STREAMS.add(self)

    def reset_after_fork(self) -> None:
        """Start a forked child's copy unlocked and idle; a partial line it inherited is the parent's to write."""
        self._lock = threading.RLock()
        self._writing = False
        self._pending = ""
        self._reentered = ""

    @property
    def wrapped(self) -> t.TextIO:
        """The stream written to."""
        return self._wrapped

    @property
    def encoding(self) -> str:  # type: ignore[override]
        """The wrapped stream's encoding."""
        return self._wrapped.encoding

    def writable(self) -> bool:
        """Always writable."""
        return True

    def write(self, text: str) -> int:
        """Buffer ``text`` and write out every completed line, redacted."""
        with self._lock:
            if self._writing:
                # Re-entered from a signal handler: its own line buffer, so the outer call's is untouched.
                self._reentered = self._write_lines(self._reentered + text)
                return len(text)
            with self._outer_write():
                self._pending = self._write_lines(self._pending + text)
        return len(text)

    @contextmanager
    def _outer_write(self) -> t.Iterator[None]:
        """Mark a write in progress; afterwards keep any partial line a re-entered write left."""
        self._writing = True
        try:
            yield
        finally:
            self._writing = False
            self._pending, self._reentered = self._pending + self._reentered, ""

    def _write_lines(self, buffered: str) -> str:
        """Write every completed line in ``buffered``, redacted; return the partial rest."""
        lines, newline, rest = buffered.rpartition("\n")
        if newline:
            self._wrapped.write(_redact_or_unparseable(lines + newline))
        return rest

    def flush(self) -> None:
        """Write out the partial line up to any held value or rule match it may end partway through, redacted; then flush the wrapped stream."""
        self._write_partial(final=False)

    def close(self) -> None:
        """Write out all of any partial line, redacted, then close."""
        self.write_held_back()
        super().close()

    def write_held_back(self) -> None:
        """Write out all of any partial line, redacted, also what a flush kept back; then flush the wrapped stream."""
        self._write_partial(final=True)

    def _write_partial(self, final: bool) -> None:
        """Write the partial line, all of it if ``final``, unless a write is in progress; then flush the wrapped stream."""
        if self._wrapped.closed:
            return
        with self._lock:
            if self._pending and not self._writing:
                with self._outer_write():
                    cut = (
                        len(self._pending)
                        if final
                        else _unfinished_start(self._pending)
                    )
                    if cut:
                        self._wrapped.write(_redact_or_unparseable(self._pending[:cut]))
                    self._pending = self._pending[cut:]
        self._wrapped.flush()

    def fileno(self) -> int:
        """The wrapped stream's descriptor; child processes writing to it are not redacted."""
        return self._wrapped.fileno()

    def isatty(self) -> bool:
        """Whether the wrapped stream is a terminal."""
        return self._wrapped.isatty()


def _rule_unfinished_start(text: str) -> int:
    """Where a rule's match that more text could still complete starts at the end of ``text``; ``len(text)`` if none."""
    tail = _RULE_TAIL.search(text, max(0, len(text) - _RULE_TAIL_REACH))
    start = min(tail.start() if tail else len(text), _label_word_start(text))
    # A label is a BIP-39 word too, so the words before it may yet join it in a phrase.
    return min(_phrase_tail_start(text), _phrase_tail_start(text, start))


def _is_word_char(char: str) -> bool:
    """Whether ``char`` joins a word for ``_WORD``'s boundaries."""
    return char.isascii() and (char.isalnum() or char == "_")


def _label_word_start(text: str) -> int:
    """Where the name that ends ``text`` starts (with its opening quote), if it ends partway through a label word; ``len(text)`` if not."""
    start = len(text)
    while start > max(0, len(text) - _LONGEST_LABEL_NAME) and (
        _is_word_char(text[start - 1]) or text[start - 1] in ".-"
    ):
        start -= 1
    name = text[start:].lower()
    if not any(
        name[-size:] in _LABEL_WORD_STARTS
        for size in range(1, min(len(name), _LONGEST_LABEL_WORD_START) + 1)
    ):
        return len(text)
    return _before_quote(text, start)


def _before_quote(text: str, index: int) -> int:
    """``index``, moved back over a quote right before it, which a quoted name needs."""
    return index - 1 if index > 0 and text[index - 1] in _QUOTES else index


def _phrase_tail_start(text: str, stop: t.Optional[int] = None) -> int:
    """Where the run of whitespace-separated BIP-39 words that ends ``text[:stop]`` starts (its last word may be cut short; a long run, its last ``_HELD_PHRASE_WORDS``); ``stop`` if none."""
    stop = len(text) if stop is None else stop
    word_starts: t.List[int] = []
    end = stop
    while end > 0 and text[end - 1].isspace():
        end -= 1
    while len(word_starts) <= _LONGEST_HELD_RUN:
        word_end = end
        while end > 0 and text[end - 1].isascii() and text[end - 1].isalpha():
            end -= 1
        word = text[end:word_end].lower()
        cut_short = word_end == stop and word in _BIP39_PREFIXES
        if not word or not (word in _BIP39_WORDS or cut_short):
            break
        if end > 0 and _is_word_char(text[end - 1]):
            break
        word_starts.append(end)
        gap_end = end
        while end > 0 and text[end - 1].isspace():
            end -= 1
        if end == gap_end:
            break
    if len(word_starts) > _LONGEST_HELD_RUN:
        return word_starts[_HELD_PHRASE_WORDS - 1]
    return word_starts[-1] if word_starts else stop


def _unfinished_start(text: str) -> int:
    """Where the part of ``text`` a flush must keep back starts (a held value's or a rule's unfinished match); on a failure, the start of ``text``."""
    try:
        # Rules on the held-redacted text too, as ``redact`` runs held values first, so a
        # label right after a held value has its boundary.
        plain, _, to_original = _REGISTRY.held_redacted(text)
        # And with labelled keys replaced, as a word glued to a key starts a run only then.
        keyed, keyed_to_plain = _keys_redacted(plain)
        plain_tail = _rule_unfinished_start(plain)
        keyed_start = _rule_unfinished_start(keyed)
        keyed_tail = keyed_to_plain(keyed_start, keyed_start)[0]
        start = min(
            _rule_unfinished_start(text),
            to_original(plain_tail, plain_tail)[0],
            to_original(keyed_tail, keyed_tail)[0],
        )
        start = _REGISTRY.unfinished_start(text, before=start)
        groups = _merge_overlapping(
            _cut_guard_spans(text)
            + [to_original(*span) for span in _cut_guard_spans(plain)]
            + _REGISTRY.spans(text)
        )
        # A quoted name needs its opening quote, and words short of a phrase may still join one.
        while True:
            moved = _out_of_spans(start, groups)
            run_start = _phrase_tail_start(text, moved)
            if len(_WORD.findall(text, run_start, moved)) < _MIN_SEED_PHRASE_WORDS:
                moved = run_start
            if moved == start:
                break
            start = moved
        return _out_of_spans(_before_quote(text, start), groups)
    except Exception as e:  # pylint: disable=broad-except
        _report_redaction_failure(e)
        return 0


def _span_map(
    segments: t.List[_Segment],
) -> t.Callable[[int, int], t.Tuple[int, int]]:
    """A map from a span in a spliced text back to the text ``segments`` were replaced in."""
    new_starts = [segment[2] for segment in segments]

    def to_original(start: int, end: int) -> t.Tuple[int, int]:
        return (
            _original_position(start, segments, new_starts, is_end=False),
            _original_position(end, segments, new_starts, is_end=True),
        )

    return to_original


def _keys_redacted(
    text: str,
) -> t.Tuple[str, t.Callable[[int, int], t.Tuple[int, int]]]:
    """``text`` with its labelled keys replaced as ``_redact_private_keys`` does, and a map from a span in that back to ``text``."""
    replace = _keep_label(PRIVATE_KEY_KIND)
    keyed, segments = _splice_with_segments(
        text,
        [(*match.span(), replace(match)) for match in _LABELLED_KEY.finditer(text)],
    )
    return keyed, _span_map(segments)


def _cut_guard_spans(text: str) -> t.List[t.Tuple[int, int]]:
    """The spans a flush must not cut: labelled keys, secret values, ``Bearer`` tokens and JWTs."""
    return (
        _label_spans(text)
        + [match.span() for match in _BEARER.finditer(text)]
        + [match.span() for match in _JWT.finditer(text)]
    )


def _out_of_spans(cut: int, groups: t.Sequence[t.Tuple[int, int]]) -> int:
    """``cut``, moved back to the start of the merged ``groups`` run it falls strictly inside."""
    index = bisect.bisect_right(groups, (cut, len(groups) and groups[-1][1])) - 1
    if index >= 0 and groups[index][0] < cut < groups[index][1]:
        return groups[index][0]
    return cut


def _reset_after_fork() -> None:
    """Give a forked child fresh registry and stream locks: a lock another parent thread held is never released there."""
    for registry in list(_REGISTRIES):
        registry.reset_after_fork()
    for stream in list(_STREAMS):
        stream.reset_after_fork()


def _write_all_partial_lines() -> None:
    """Write out every stream's partial line in full, as the process exits."""
    for stream in list(_STREAMS):
        with suppress(Exception):
            stream.write_held_back()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)
atexit.register(_write_all_partial_lines)


def install_redaction() -> None:
    """Redact everything this process writes to stdout and stderr; safe to call twice."""
    wrapped_by_original: t.Dict[int, RedactingStream] = {}
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        if stream is None:
            continue
        if not isinstance(stream, RedactingStream):
            stream = RedactingStream(stream)
            setattr(sys, name, stream)
        wrapped_by_original[id(stream.wrapped)] = stream

    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.StreamHandler):
            rewired = wrapped_by_original.get(id(handler.stream))
            if rewired is not None:
                handler.setStream(rewired)
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(RedactingFilter())
