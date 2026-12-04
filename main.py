#!/usr/bin/env python3
"""Bitcoin Price Call: one number, one case.

A tiny deterministic program that writes a single 275-character
BTC/USD forecast to ``<output>/entry.txt``.

The forecast itself is one definite price -- $54,800 -- for 21:00 WIB
(14:00 UTC) on 5 December 2026, with the case for it and the level
that would break it:

* On 4 Dec 2026 a quantum-warning panic flushed BTC about 10.5% in a
  day to $50,700, with roughly $2.6B of liquidations.
* Buyers then defended that low -- the lowest print since August
  2024 -- so the forced selling looks exhausted rather than the
  start of a fresh leg down.
* The bounce that follows should carry price back toward the $55,000
  area, but the headline overhang caps it just short of it; that is
  why the call is $54,800 and not a round number.
* The call is wrong if a new low under $50,700 prints; that opens
  $48,000 next.

The program is standard library only, with no network and no
randomness, so the same bytes land on disk on every run.

The write path, step by step:

1. :func:`validate_forecast` checks the text against the gate
   (UTF-8 text, 1 to 280 characters, not only whitespace, no
   trailing newline, no control characters). It raises
   :class:`ForecastError` instead of asserting, so a bad entry
   fails loudly even under ``python -O``.
2. :func:`resolve_output_dir` picks the directory:
   ``MAKEFUN_OUTPUT_DIR`` when it names a real path, else
   ``/output``. It creates the directory when missing but never
   deletes it -- the grader mounts that directory, and removing
   the mount point would break the run.
3. :func:`empty_output_dir` clears the directory's *contents*
   (regular files and symlinks at the top level only). The
   directory itself and any subdirectories are left alone.
4. :func:`stage_bytes` writes the forecast to a temp file inside
   the output directory (never in /tmp, so the rename never
   crosses a filesystem), flushes and fsyncs it, and sets mode
   0644. :func:`publish_staged` then moves it into place with
   :func:`os.replace`, chmods the target 0644 again (a replace can
   expose the target with the temp file's mode on some
   filesystems, so both chmods are load-bearing), and fsyncs the
   directory so the rename is durable.
5. :func:`verify_written_entry` re-reads ``entry.txt`` from disk
   and checks the bytes, the decoded text and the file mode
   (0644) against what was validated, raising
   :class:`RuntimeError` on any mismatch.

Nothing here depends on the working directory, the invoking user,
or the environment beyond ``MAKEFUN_OUTPUT_DIR``.
"""

import os
import tempfile

FORECAST = (
    "BTC/USD: $54,800 at 21:00 WIB, 5 Dec 2026. "
    "The quantum-warning flush drove BTC to $50,700 on $2.6B "
    "liquidations, then buyers defended the August-2024 low; "
    "a dead-cat bounce toward $55,000 follows as forced selling "
    "exhausts. Wrong if a low under $50,700 prints \u2014 then $48,000."
)

DEFAULT_DIR = "/output"
FILENAME = "entry.txt"
STAGING_PREFIX = ".forecast-"
STAGING_SUFFIX = ".tmp"
FILE_MODE = 0o644
MIN_CHARS = 1
MAX_CHARS = 280


class ForecastError(ValueError):
    """Raised when the forecast text breaks the competition gate."""


def validate_forecast(text):
    """Validate ``text`` against the gate and return it unchanged.

    Rules, in gate order: it must be a ``str``; 1 to 280 characters
    long; not only whitespace; with no trailing newline; with no
    control characters (anything below U+0020, plus U+007F DEL --
    so no ``\\n``, ``\\r`` or tab anywhere); and encodable as UTF-8.
    Each failure raises :class:`ForecastError` naming the rule and
    the offending value, so the cause is visible without
    re-reading the gate.
    """
    if not isinstance(text, str):
        raise ForecastError(f"forecast must be a str, got {type(text).__name__}")
    if not MIN_CHARS <= len(text) <= MAX_CHARS:
        raise ForecastError(
            f"forecast must be {MIN_CHARS}-{MAX_CHARS} characters, "
            f"got {len(text)}"
        )
    if not text.strip():
        raise ForecastError("forecast must not be only whitespace")
    if text.endswith("\n"):
        raise ForecastError("forecast must not end with a trailing newline")
    bad = sorted({hex(ord(c)) for c in text if ord(c) < 0x20 or ord(c) == 0x7F})
    if bad:
        raise ForecastError(
            f"forecast must not contain control characters, found {bad}"
        )
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ForecastError(f"forecast must be UTF-8 text: {exc}") from exc
    return text


def validate_forecast_bytes(data):
    """Decode ``data`` as strict UTF-8, validate it, return the text.

    The read-back half of the gate: bytes on disk must decode
    cleanly and then satisfy exactly the same rules as the text we
    set out to write. A decoding failure is a validation error,
    not a crash with a bare ``UnicodeDecodeError``.
    """
    if not isinstance(data, (bytes, bytearray)):
        raise ForecastError(
            f"forecast bytes must be bytes, got {type(data).__name__}"
        )
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ForecastError(
            f"forecast on disk must be UTF-8 text: {exc}"
        ) from exc
    return validate_forecast(text)


def resolve_output_dir():
    """Pick the output directory, creating it when it does not exist.

    ``MAKEFUN_OUTPUT_DIR`` wins when it names a real path:
    surrounding whitespace is stripped, and a value that is empty
    or only whitespace is treated exactly like an unset variable,
    falling back to ``/output``. A non-empty value is used as given
    -- including a path that does not exist yet, which is created
    with ``os.makedirs(..., exist_ok=True)``. Only a genuine
    creation failure (for example a file sitting where the directory
    should be) raises :class:`RuntimeError`.
    """
    raw = os.environ.get("MAKEFUN_OUTPUT_DIR")
    chosen = raw.strip() if raw and raw.strip() else DEFAULT_DIR
    try:
        os.makedirs(chosen, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"cannot create output directory {chosen!r}: {exc}"
        ) from exc
    if not os.path.isdir(chosen):
        raise RuntimeError(
            f"output path {chosen!r} exists but is not a directory"
        )
    return chosen


def empty_output_dir(directory):
    """Clear the output directory's contents, never the directory.

    Only regular files and symlinks at the top level are removed;
    subdirectories are left alone, and the directory itself is
    never touched. A file that resists removal is skipped rather
    than aborting the run. Returns the number of entries removed.
    """
    try:
        names = os.listdir(directory)
    except OSError:
        return 0
    removed = 0
    for name in names:
        path = os.path.join(directory, name)
        try:
            if os.path.isfile(path) or os.path.islink(path):
                os.remove(path)
                removed += 1
        except OSError:
            continue
    return removed


def sync_dir(path):
    """Flush directory ``path`` to disk so a rename inside it sticks."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stage_bytes(directory, data):
    """Stage ``data`` in a temp file inside ``directory``.

    The temp file is created with :func:`tempfile.mkstemp` in the
    same directory as the final file, so the later rename never
    crosses filesystems. The bytes are flushed and fsynced, and the
    temp file gets mode 0644 before anything moves. Returns the
    temp file's path; the caller publishes it with
    :func:`publish_staged`.
    """
    fd, tmp = tempfile.mkstemp(
        prefix=STAGING_PREFIX, suffix=STAGING_SUFFIX, dir=directory
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, FILE_MODE)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return tmp


def publish_staged(directory, tmp):
    """Move staged file ``tmp`` into place as ``entry.txt``.

    :func:`os.replace` swaps the staged file onto the target, the
    target is chmodded 0644 again (a replace can expose it with the
    temp file's mode on some filesystems, so both chmods matter),
    and the directory is fsynced so the rename is durable. If the
    replace fails, the staged file is unlinked and the error is
    re-raised; the previous ``entry.txt``, if any, is untouched.
    Returns the full path of the written file.
    """
    target = os.path.join(directory, FILENAME)
    try:
        os.replace(tmp, target)
        os.chmod(target, FILE_MODE)
        sync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return target


def verify_written_entry(target, expected_data, expected_text):
    """Read ``target`` back; check it is exactly what was validated.

    The bytes on disk must equal ``expected_data`` byte for byte,
    the decoded text must pass :func:`validate_forecast` and equal
    ``expected_text``, and the file mode must be exactly 0644. Any
    mismatch raises :class:`RuntimeError` -- a bad write can never
    silently pass as a valid entry.
    """
    with open(target, "rb") as handle:
        written = handle.read()
    if written != expected_data:
        raise RuntimeError(
            "read-back mismatch: entry.txt differs from the forecast"
        )
    if validate_forecast_bytes(written) != expected_text:
        raise RuntimeError(
            "read-back mismatch: entry.txt decodes to different text"
        )
    mode = os.stat(target).st_mode & 0o777
    if mode != FILE_MODE:
        raise RuntimeError(f"entry.txt must be mode 0644, got {oct(mode)}")


def main():
    """Validate, resolve, clear, stage, publish and verify. Returns 0."""
    text = validate_forecast(FORECAST)
    directory = resolve_output_dir()
    data = text.encode("utf-8")
    empty_output_dir(directory)
    staged = stage_bytes(directory, data)
    target = publish_staged(directory, staged)
    verify_written_entry(target, data, text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
