"""Phase 4: a safe, read-only-input command line interface for VBIOS stripping.

The command deliberately delegates all format and layout decisions to
:mod:`relocate` (and therefore :mod:`layout` and :mod:`rom`).  It does not
inspect a file name, a marketing name, a device ID, or a card-specific
profile when deciding whether to cut.

Usage::

    python3 cli.py INPUT OUTPUT [--dry-run] [--json]
    python3 cli.py INPUT --dry-run [--json]
    python3 cli.py INPUT --check-fit [--json]

``--check-fit`` checks an already-inserted ROM and never writes output.
``OUTPUT`` is optional for a dry run.  Existing output paths are always
refused; there is intentionally no overwrite/``--force`` mode.  A successful
write uses a temporary file in the output parent followed by an atomic
no-replace hard-link publication. The input is always opened read-only.

Exit statuses are ``0`` for planned and no-cut-needed results, ``1`` for an
unsupported result or an operational refusal, and ``2`` for command-line
usage errors.  With ``--json``, the report is written to stdout, including
for refusals; without it, reports go to stdout on success and errors go to
stderr.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence

try:  # Support both direct script execution and package-style imports.
    from . import fit, relocate
except ImportError:  # pragma: no cover - exercised by direct script imports
    import fit
    import relocate


STATUS_PLANNED = relocate.STATUS_PLANNED
STATUS_NO_CUT = relocate.STATUS_NO_CUT
STATUS_UNSUPPORTED = relocate.STATUS_UNSUPPORTED

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2


class _CliError(Exception):
    """An operational refusal which must not result in an output write."""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Plan and safely compact a structurally supported VBIOS image. "
            "Input is read-only and existing output paths are refused."
        ),
        epilog=(
            "Exit status: 0 = planned/no-cut-needed, 1 = refusal or I/O error, "
            "2 = usage error. No --force/overwrite mode is provided."
        ),
        allow_abbrev=False,
    )
    parser.add_argument("input", metavar="INPUT", help="ROM image to read read-only")
    parser.add_argument(
        "output",
        metavar="OUTPUT",
        nargs="?",
        help="output image path (required for writes)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="perform planning/relocation in memory without writing an output file",
    )
    parser.add_argument(
        "--check-fit",
        action="store_true",
        help="check final EFI image bounds without stripping or writing",
    )
    parser.add_argument(
        "--json",
        dest="json_report",
        action="store_true",
        help="emit the machine-readable report as JSON on stdout",
    )
    return parser


def _resolved_path(path: Path) -> str:
    """Return a normalized path with existing symlinks resolved."""

    return os.path.realpath(os.path.abspath(os.fspath(path)))


def _same_file(input_path: Path, output_path: Path) -> bool:
    """Check both resolved names and, when possible, file identity."""

    try:
        if _resolved_path(input_path) == _resolved_path(output_path):
            return True
    except (OSError, ValueError):
        # The existence/collision checks below still provide a safe refusal.
        pass
    try:
        if os.path.exists(input_path) and os.path.exists(output_path):
            return bool(os.path.samefile(input_path, output_path))
    except (OSError, ValueError):
        pass
    return False


def _check_output_paths(input_path: Path, output_path: Optional[Path]) -> None:
    """Refuse input aliases and every pre-existing output directory entry."""

    if output_path is None:
        return
    if _same_file(input_path, output_path):
        raise _CliError(
            "input and output must be different files "
            "(resolved path and same-file checks failed)"
        )
    # lexists also catches a dangling symlink, which exists() would miss.
    if os.path.lexists(output_path):
        raise _CliError(
            f"output path already exists; refusing to overwrite: {output_path}"
        )


def _read_input(path: Path) -> bytes:
    # "rb" is intentional: no input file is ever opened for writing.
    with path.open("rb") as stream:
        return stream.read()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _string_list(values: Any) -> List[str]:
    if values is None:
        return []
    return [str(value) for value in values]


def _span_dict(span: Any) -> Optional[Dict[str, Any]]:
    """Convert a Span-like object to JSON-safe half-open span metadata."""

    if span is None:
        return None
    if isinstance(span, dict):
        start = span.get("start")
        end = span.get("end")
        kind = span.get("kind")
    elif isinstance(span, (tuple, list)) and len(span) == 2:
        start, end = span
        kind = None
    else:
        start = getattr(span, "start", None)
        end = getattr(span, "end", None)
        kind = getattr(span, "kind", None)
    if start is None or end is None:
        return None
    start = int(start)
    end = int(end)
    result: Dict[str, Any] = {
        "start": start,
        "end": end,
        "length": end - start,
    }
    if kind is not None:
        result["kind"] = str(kind)
    return result


def _trailing_span_dict(span: Any) -> Dict[str, Any]:
    result = _span_dict(span) or {}
    if isinstance(span, dict):
        source = span
        get = source.get
    else:
        get = lambda name, default=None: getattr(span, name, default)
    for name in ("fixed_end", "fixed_offset", "source"):
        value = get(name)
        if value is not None:
            result[name] = value
    return result


def _image_dict(image: Any) -> Dict[str, Any]:
    span = _span_dict(getattr(image, "image_span", None))
    start = getattr(image, "start", None)
    end = getattr(image, "end", None)
    length = end - start if start is not None and end is not None else None
    return {
        "index": getattr(image, "index", None),
        "start": start,
        "end": end,
        "length": length,
        "kind": getattr(image, "kind", None),
        "code_type": getattr(image, "code_type", None),
        "is_efi": getattr(image, "is_efi", None),
        "span": span,
        # Keep the explicit name available to callers which prefer it.
        "image_span": span,
    }


def _pointer_dict(pointer: Any) -> Dict[str, Any]:
    fields = (
        "name",
        "kind",
        "source_offset",
        "target_offset",
        "old_value",
        "new_value",
        "delta",
        "new_source_offset",
        "new_target_offset",
        "source_delta",
        "value_delta",
        "allowed_stale",
    )
    result = {name: getattr(pointer, name, None) for name in fields}
    # These aliases make the distinction between target and raw-value
    # displacement explicit without discarding the original fields.
    result["target_delta"] = getattr(pointer, "delta", None)
    result["raw_delta"] = getattr(pointer, "value_delta", None)
    return result


def _new_report(input_path: Path, output_path: Optional[Path], dry_run: bool) -> Dict[str, Any]:
    input_text = os.fspath(input_path)
    output_text = os.fspath(output_path) if output_path is not None else None
    return {
        "status": "error",
        "input": input_text,
        "output": output_text,
        "input_path": input_text,
        "output_path": output_text,
        "input_length": None,
        "output_length": None,
        "input_sha256": None,
        "output_sha256": None,
        "sha256": {"input": None, "output": None},
        "dry_run": bool(dry_run),
        "output_written": False,
        "images": [],
        "image_spans": [],
        "detected_image_spans": [],
        "cut": None,
        "cut_span": None,
        "cut_length": 0,
        "requested_cut": None,
        "requested_cut_length": 0,
        "relocations": [],
        "relocated_pointers": [],
        "preserved_trailing_spans": [],
        "trailing_spans": [],
        "new_legacy_end": None,
        "new_efi_image_end_offsets": [],
        "efi_image_end_offsets": [],
        "input_efi_image_end_offsets": [],
        "warnings": [],
        "reasons": [],
        "unsupported_reasons": [],
        "error": None,
    }


def _images_for_plan(plan: Any) -> List[Any]:
    if plan is None:
        return []
    graph = getattr(plan, "reference_graph", None)
    if graph is None:
        legacy = getattr(plan, "legacy_image", None)
        return [legacy] if legacy is not None else []
    images = list(getattr(graph, "images", ()) or ())
    for image in getattr(graph, "trailing_images", ()) or ():
        if image not in images:
            images.append(image)
    return images


def _populate_report(
    report: Dict[str, Any],
    result: Any,
    input_hash: str,
    output_bytes: Optional[bytes],
) -> None:
    """Fill the report exclusively from structural relocation metadata."""

    plan = getattr(result, "plan", None)
    graph = getattr(plan, "reference_graph", None) if plan is not None else None
    status = getattr(result, "status", STATUS_UNSUPPORTED)
    output_hash = _sha256(output_bytes) if output_bytes is not None else None

    report["status"] = status
    report["input_sha256"] = input_hash
    report["output_sha256"] = output_hash
    report["sha256"] = {"input": input_hash, "output": output_hash}
    report["output_length"] = len(output_bytes) if output_bytes is not None else None

    images = _images_for_plan(plan)
    image_dicts = [_image_dict(image) for image in images]
    image_spans = []
    for image in images:
        span = _span_dict(getattr(image, "image_span", None))
        if span is not None:
            image_spans.append(span)
    report["images"] = image_dicts
    report["image_spans"] = image_spans
    report["detected_image_spans"] = image_spans

    cut = getattr(plan, "cut", None) if plan is not None else None
    requested = getattr(plan, "requested_cut", None) if plan is not None else None
    cut_dict = _span_dict(cut)
    requested_dict = _span_dict(requested)
    report["cut"] = cut_dict
    report["cut_span"] = cut_dict
    report["cut_length"] = cut_dict["length"] if cut_dict is not None else 0
    report["requested_cut"] = requested_dict
    report["requested_cut_length"] = (
        requested_dict["length"] if requested_dict is not None else 0
    )

    pointers = [
        _pointer_dict(pointer)
        for pointer in (getattr(result, "relocations", ()) or ())
    ]
    report["relocations"] = pointers
    report["relocated_pointers"] = pointers

    trailing_source = getattr(graph, "trailing_spans", None) if graph is not None else None
    if not trailing_source and plan is not None:
        trailing_source = getattr(plan, "preserved_trailing_spans", ()) or ()
    trailing = [_trailing_span_dict(span) for span in (trailing_source or ())]
    report["preserved_trailing_spans"] = trailing
    report["trailing_spans"] = trailing

    new_legacy_end = getattr(result, "new_legacy_end", None)
    new_efi_ends = [
        int(value)
        for value in (getattr(result, "new_efi_image_end_offsets", ()) or ())
    ]
    report["new_legacy_end"] = new_legacy_end
    report["new_efi_image_end_offsets"] = list(new_efi_ends)
    report["efi_image_end_offsets"] = list(new_efi_ends)
    if plan is not None:
        input_efi_ends = getattr(plan, "efi_image_end_offsets", ()) or ()
    elif graph is not None:
        input_efi_ends = getattr(graph, "efi_image_end_offsets", ()) or ()
    else:
        input_efi_ends = ()
    report["input_efi_image_end_offsets"] = [int(value) for value in input_efi_ends]

    warnings = _string_list(getattr(result, "warnings", ()) or ())
    reasons = _string_list(getattr(result, "reasons", ()) or ())
    if not reasons and status == STATUS_UNSUPPORTED and plan is not None:
        reasons = _string_list(getattr(plan, "reasons", ()) or ())
        if not reasons and graph is not None:
            reasons = _string_list(
                getattr(graph, "unsupported_reasons", ()) or ()
            )
    report["warnings"] = warnings
    report["reasons"] = reasons
    report["unsupported_reasons"] = list(reasons)


def _atomic_write(output_path: Path, data: bytes, *, input_path: Path) -> None:
    """Publish *data* atomically without ever replacing a destination.

    The temporary file is always in ``output_path.parent``.  A hard link from
    that complete temporary inode to the destination is an atomic no-replace
    operation on the supported POSIX filesystems.  Unlike ``os.replace``, it
    cannot overwrite a file created after the final existence check.
    """

    _check_output_paths(input_path, output_path)
    parent = output_path.parent
    if not parent.is_dir():
        raise _CliError(f"output parent is not a directory: {parent}")

    temporary_name: Optional[str] = None
    descriptor: Optional[int] = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{output_path.name}.", suffix=".tmp", dir=str(parent)
        )
        stream = os.fdopen(descriptor, "wb")
        descriptor = None  # The stream now owns the descriptor.
        with stream:
            written = stream.write(data)
            if written != len(data):
                raise OSError(
                    f"short temporary-file write: {written} of {len(data)} bytes"
                )
            stream.flush()
            os.fsync(stream.fileno())

        _check_output_paths(input_path, output_path)
        try:
            os.link(temporary_name, output_path)
        except FileExistsError as exc:
            raise _CliError(
                f"output path already exists; refusing to overwrite: {output_path}"
            ) from exc
        # The destination now names the complete inode.  Cleanup failure must
        # not mask successful publication or an earlier write exception.
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        else:
            temporary_name = None
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass


def _emit_report(report: Dict[str, Any], as_json: bool, *, error: bool) -> None:
    if as_json:
        # Keep stdout parseable even on refusals; error and reasons are fields
        # in the report rather than additional human text on stdout.
        json.dump(report, sys.stdout, sort_keys=True, separators=(",", ":"))
        sys.stdout.write("\n")
        return

    stream = sys.stderr if error else sys.stdout
    lines = [
        f"status: {report.get('status')}",
        f"input: {report.get('input')}",
        f"input sha256: {report.get('input_sha256') or 'unavailable'}",
    ]
    if report.get("output") is not None:
        lines.append(f"output: {report.get('output')}")
        lines.append(
            f"output sha256: {report.get('output_sha256') or 'unavailable'}"
        )
    lines.extend(
        (
            f"dry-run: {str(bool(report.get('dry_run'))).lower()}",
            f"output written: {str(bool(report.get('output_written'))).lower()}",
        )
    )
    cut = report.get("cut")
    if cut is None:
        lines.append("cut: none")
    else:
        lines.append(
            f"cut: {cut['start']}..{cut['end']} (length {cut['length']})"
        )
    lines.append(f"relocated pointers: {len(report.get('relocations') or ())}")
    if report.get("new_legacy_end") is not None:
        lines.append(f"new legacy end: {report['new_legacy_end']}")
    lines.append(
        "new EFI image end offsets: "
        + str(report.get("new_efi_image_end_offsets") or ())
    )
    for warning in report.get("warnings") or ():
        lines.append(f"warning: {warning}")
    for reason in report.get("reasons") or ():
        lines.append(f"reason: {reason}")
    if report.get("error"):
        lines.append(f"error: {report['error']}")
    elif error:
        lines.append("error: operation refused")
    print("\n".join(lines), file=stream)


def _check_fit(input_path: Path, json_report: bool) -> int:
    try:
        result = fit.evaluate_fit(_read_input(input_path))
    except OSError as exc:
        result = fit.FitResult("unsupported", reasons=(str(exc),))
    exit_code = EXIT_SUCCESS if result.status == "fits" else EXIT_FAILURE
    if json_report:
        report = dict(asdict(result), input=str(input_path), exit_code=exit_code, output_written=False)
        _emit_report(report, True, error=bool(exit_code))
    else:
        stream = sys.stderr if exit_code else sys.stdout
        ends = ", ".join(f"0x{end:x}" for end in result.efi_image_end_offsets)
        print(f"status: {result.status}", f"limit: 0x{result.limit:x}",
              f"EFI image end offsets: {ends or 'none'}", sep="\n", file=stream)
        for reason in result.reasons:
            print(f"reason: {reason}", file=stream)
    return exit_code


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the CLI and return its process exit status.

    ``argv`` excludes the program name, as with ``argparse.parse_args``.  The
    function is intentionally callable from tests without spawning a process.
    """

    parser = _build_parser()
    arguments = list(argv) if argv is not None else list(sys.argv[1:])
    try:
        args = parser.parse_args(arguments)
        if args.check_fit and (args.output is not None or args.dry_run):
            parser.error("--check-fit cannot be combined with OUTPUT or --dry-run")
        if not args.check_fit and args.output is None and not args.dry_run:
            parser.error("OUTPUT is required unless --dry-run is used")
    except SystemExit as exc:
        # Returning the status keeps main() testable while preserving normal
        # argparse help/usage behavior when this function is used as a script.
        exit_code = int(exc.code) if isinstance(exc.code, int) else EXIT_FAILURE
        if exit_code != 0 and "--json" in arguments:
            _emit_report(
                {
                    "status": "error",
                    "error": "command-line usage error",
                    "reasons": ["command-line usage error"],
                    "unsupported_reasons": ["command-line usage error"],
                    "output_written": False,
                    "dry_run": "--dry-run" in arguments,
                    "exit_code": exit_code,
                },
                True,
                error=True,
            )
        return exit_code

    input_path = Path(args.input)
    if args.check_fit:
        return _check_fit(input_path, args.json_report)
    output_path = Path(args.output) if args.output is not None else None
    report = _new_report(input_path, output_path, args.dry_run)
    exit_code = EXIT_SUCCESS
    error_output = False

    try:
        data = _read_input(input_path)
        input_hash = _sha256(data)
        report["input_length"] = len(data)
        report["input_sha256"] = input_hash
        report["sha256"]["input"] = input_hash

        # Refuse collisions before doing any relocation or creating a temp
        # file.  The writer performs the same checks again before replacement.
        _check_output_paths(input_path, output_path)
        result = relocate.relocate_image(data)
        status = getattr(result, "status", None)

        if status == STATUS_UNSUPPORTED:
            _populate_report(report, result, input_hash, None)
            report["error"] = "unsupported input"
            exit_code = EXIT_FAILURE
            error_output = True
        elif status not in (STATUS_PLANNED, STATUS_NO_CUT):
            raise _CliError(f"relocation returned unknown status {status!r}")
        else:
            raw_output = getattr(result, "output", None)
            if raw_output is None:
                raise _CliError(
                    f"relocation returned no output for status {status!r}"
                )
            output_bytes = bytes(raw_output)
            if status == STATUS_NO_CUT:
                # The API specifies an exact no-op.  Enforce that invariant at
                # the file boundary rather than trusting a hand-built result.
                if output_bytes != data:
                    raise _CliError("no-cut-needed relocation changed the input bytes")
                output_bytes = data
            _populate_report(report, result, input_hash, output_bytes)

            if not args.dry_run:
                # A non-dry-run invocation without OUTPUT was rejected above.
                assert output_path is not None
                _atomic_write(output_path, output_bytes, input_path=input_path)
                report["output_written"] = True
    except Exception as exc:  # Operational errors are reported without traceback.
        report["status"] = "error"
        if not args.dry_run and not report.get("output_written"):
            # These hashes describe an attempted, not published, output.
            report["output_sha256"] = None
            report["output_length"] = None
            report["sha256"]["output"] = None
        report["error"] = str(exc) or exc.__class__.__name__
        exit_code = EXIT_FAILURE
        error_output = True

    _emit_report(report, args.json_report, error=error_output)
    return exit_code


__all__ = [
    "EXIT_FAILURE",
    "EXIT_SUCCESS",
    "EXIT_USAGE",
    "STATUS_NO_CUT",
    "STATUS_PLANNED",
    "STATUS_UNSUPPORTED",
    "main",
]


if __name__ == "__main__":  # pragma: no cover - covered by subprocess use
    sys.exit(main())
