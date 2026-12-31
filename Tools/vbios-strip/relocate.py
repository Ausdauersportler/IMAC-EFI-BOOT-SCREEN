"""Phase 3: compact a planned VBIOS cut and relocate proven references.

This module is deliberately read-only with respect to its input.  It consumes
the structural objects produced by :mod:`layout`; it does not discover ROMs,
parse device-specific data, or interpret pointer-like bytes outside the
reference graph.

The byte layout is the confirmed Phase 3 layout.  Original offsets in the
removed span have no mapped output offset.  Every other original offset is
mapped according to its region, and fields are mapped only when the complete
field stays in one region.  The latter rule prevents a field from being split
across a cut, padding area, PCI image boundary, or preserved trailing region.

``PointerRelocation.delta`` is the displacement of the original target offset
(``new_target - old_target``).  ``value_delta`` and ``source_delta`` are
available separately for diagnostics because a relative pointer's raw value
can change even when its target and base move by the same amount.  Records are
produced for every known pointer edge validated during a planned relocation,
including unchanged edges and the explicitly allowed stale x86 entry point.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

try:  # Support package imports and direct imports from this directory.
    from . import layout
    from . import rom
except ImportError:  # pragma: no cover - exercised by direct test imports
    import layout
    import rom


STATUS_PLANNED = layout.STATUS_PLANNED
STATUS_NO_CUT = layout.STATUS_NO_CUT
STATUS_UNSUPPORTED = layout.STATUS_UNSUPPORTED

_PCI_IMAGE_UNIT = rom.PCI_IMAGE_UNIT
_PCI_IMAGE_SIZE_OFFSET = 0x02
_PCI_CHECKSUM_OFFSET = 0x21
_ATOM_COMMON_HEADER_SIZE = 4
_X86_ENTRY_KIND = "x86-initialization-entry-point"

# These are the pointer kinds emitted by layout._add_image_header and
# layout._add_atom.  Aliases for master pointers are accepted because both
# spellings occur in callers, while no other pointer kind is guessed.
_UNSIGNED_POINTER_KINDS = frozenset(
    (
        "pci-data-structure-pointer",
        "atom-pci-info-pointer",
        "atom-command_master-pointer",
        "atom-data_master-pointer",
        "atom-command-master-pointer",
        "atom-data-master-pointer",
        "atom-command-nested-table",
        "atom-data-nested-table",
        "atom-hidden-table-0x22",
    )
)
_NESTED_TABLE_KINDS = frozenset(
    (
        "atom-command-nested-table",
        "atom-data-nested-table",
        "atom-hidden-table-0x22",
    )
)


@dataclass(frozen=True)
class PointerRelocation:
    """One validated known pointer field and its original/output locations.

    ``source_offset`` and ``target_offset`` are original input offsets;
    ``old_value`` and ``new_value`` are the raw little-endian field values
    (signed for the x86 rel16 entry).  ``delta`` is the target displacement,
    not necessarily the raw-value displacement.  A removed target has no
    mapped target and is represented by ``new_target_offset=None`` only for
    the explicitly allowed stale x86 entry-point exception.
    """

    name: str
    kind: str
    source_offset: int
    target_offset: int
    old_value: int
    new_value: int
    delta: int
    new_source_offset: Optional[int] = None
    new_target_offset: Optional[int] = None
    source_delta: int = 0
    value_delta: int = 0
    allowed_stale: bool = False

    @property
    def target_delta(self) -> int:
        """Alias emphasizing that ``delta`` describes target movement."""

        return self.delta

    @property
    def raw_delta(self) -> int:
        return self.value_delta


@dataclass(frozen=True)
class RelocationResult:
    """Result of a read-only relocation attempt.

    ``output`` is ``None`` for every refusal.  A planned result owns a new
    bytes object; a no-cut result contains exactly the input bytes.
    """

    status: str
    output: Optional[bytes]
    plan: Optional[layout.LayoutPlan]
    relocations: Tuple[PointerRelocation, ...] = ()
    warnings: Tuple[str, ...] = ()
    reasons: Tuple[str, ...] = ()
    new_legacy_end: Optional[int] = None
    new_efi_image_end_offsets: Tuple[int, ...] = ()


class _Unsafe(ValueError):
    """An internal safety refusal which must not produce partial output."""


@dataclass(frozen=True)
class _Write:
    """One required field replacement in the compacted output."""

    name: str
    source_offset: int
    output_offset: int
    old: bytes
    new: bytes

    @property
    def output_end(self) -> int:
        return self.output_offset + len(self.new)


def _unique(items) -> Tuple[str, ...]:
    result = []
    seen = set()
    for item in items:
        text = str(item)
        if text not in seen:
            seen.add(text)
            result.append(text)
    return tuple(result)


def _warnings(plan: Optional[layout.LayoutPlan]) -> Tuple[str, ...]:
    if plan is None:
        return ()
    return tuple(getattr(plan, "warnings", ()) or ())


def _plan_reasons(plan: Optional[layout.LayoutPlan]) -> Tuple[str, ...]:
    if plan is None:
        return ()
    reasons = list(getattr(plan, "reasons", ()) or ())
    graph = getattr(plan, "reference_graph", None)
    if graph is not None:
        reasons.extend(getattr(graph, "unsupported_reasons", ()) or ())
    return _unique(reasons)


def _unsupported(
    plan: Optional[layout.LayoutPlan],
    reasons,
    *,
    warnings: Optional[Tuple[str, ...]] = None,
) -> RelocationResult:
    reason_tuple = _unique(reasons) or ("relocation is unsupported",)
    return RelocationResult(
        status=STATUS_UNSUPPORTED,
        output=None,
        plan=plan,
        relocations=(),
        warnings=_warnings(plan) if warnings is None else tuple(warnings),
        reasons=reason_tuple,
        new_legacy_end=None,
        new_efi_image_end_offsets=(),
    )


def _as_bytes(data: object) -> bytes:
    if isinstance(data, memoryview):
        return data.tobytes()
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise TypeError("ROM input must be bytes, bytearray, or memoryview")


def _integer(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise _Unsafe(f"{what} must be an integer")
    return value


def _intersects(start: int, end: int, other_start: int, other_end: int) -> bool:
    if start >= end or other_start >= other_end:
        return False
    return start < other_end and other_start < end


def _is_nested_table(reference: layout.Reference) -> bool:
    return reference.kind in _NESTED_TABLE_KINDS


def _is_header_only_nested_table(reference: layout.Reference) -> bool:
    # AtomTableReference.target_span is the declared usStructureSize extent.
    # A four-byte extent contains only the common header; no payload semantics
    # are inferred.  Larger extents are handled conservatively below.  If a
    # reason is present, accept only the parser's known content-warning shape,
    # not an arbitrary unsupported reason on a hand-built reference.
    if not _is_nested_table(reference) or reference.span.length != _ATOM_COMMON_HEADER_SIZE:
        return False
    reason = reference.unsupported_reason
    if reason is None:
        return True
    return (
        reason.startswith("unsupported nested ATOM table content revision ")
        and reason.endswith("table-specific layout not proven")
    )


def _has_pointer_metadata(reference: layout.Reference) -> bool:
    return (
        reference.target_offset is not None
        or reference.raw_offset is not None
        or reference.base is not None
    )


def _is_plain_field(reference: layout.Reference) -> bool:
    """Recognize the non-pointer fields emitted by layout._GraphBuilder.field."""

    return (
        not _has_pointer_metadata(reference)
        and reference.kind.endswith("-field")
    )


def _validate_plan_against_raw(raw: bytes, plan: layout.LayoutPlan) -> None:
    """Reject a supplied plan whose structural graph or reasons are inconsistent."""

    graph = getattr(plan, "reference_graph", None)
    if graph is None:
        raise _Unsafe("layout plan has no reference graph")
    if getattr(plan, "reasons", ()):
        raise _Unsafe("layout plan carries refusal reasons")
    if graph.status != "ok" or graph.unsupported_reasons:
        raise _Unsafe("layout plan has an unsupported reference graph")

    legacy = getattr(plan, "legacy_image", None) or graph.legacy_image
    if legacy is not None:
        rom_start = legacy.start
    elif graph.images:
        rom_start = graph.images[0].start
    else:
        rom_start = 0
    try:
        fresh = layout.build_reference_graph(raw, start=rom_start)
    except Exception as exc:
        raise _Unsafe(f"could not revalidate input structure: {exc}")
    if fresh != graph:
        detail = "; ".join(str(reason) for reason in fresh.unsupported_reasons)
        suffix = f": {detail}" if detail else ""
        raise _Unsafe("supplied reference graph does not match input structure" + suffix)


class _CutLayout:
    """Validated cut geometry and original-to-output offset mapping."""

    def __init__(self, raw: bytes, plan: layout.LayoutPlan) -> None:
        self.raw = raw
        self.length = len(raw)
        graph = plan.reference_graph
        if graph is None:
            raise _Unsafe("planned layout has no reference graph")
        if graph.status != "ok":
            raise _Unsafe("planned layout has an unsupported reference graph")
        if getattr(plan, "reasons", ()):
            raise _Unsafe(
                "planned layout carries refusal reasons: "
                + "; ".join(str(reason) for reason in plan.reasons)
            )
        if graph.data_length != self.length or plan.data_length != self.length:
            raise _Unsafe("layout plan does not match the input length")

        legacy = plan.legacy_image or graph.legacy_image
        if legacy is None:
            raise _Unsafe("planned layout has no legacy PCI image")
        if graph.legacy_image is not None and graph.legacy_image != legacy:
            raise _Unsafe("layout plan and reference graph disagree on legacy image")
        self.legacy = legacy
        self.graph = graph

        cut = plan.cut
        if cut is None:
            raise _Unsafe("planned layout has no cut span")
        self.cut_start = _integer(cut.start, "cut start")
        self.cut_end = _integer(cut.end, "cut end")
        self.legacy_end = _integer(legacy.end, "legacy image end")
        tail_start = plan.tail_start
        if tail_start is None:
            tail_start = graph.tail_start
        self.tail_start = _integer(tail_start, "tail start")
        if graph.tail_start is not None and graph.tail_start != self.tail_start:
            raise _Unsafe("layout plan and reference graph disagree on tail start")

        if self.cut_start < 0 or self.cut_end > self.length:
            raise _Unsafe("cut lies outside the input")
        if self.cut_start >= self.cut_end:
            raise _Unsafe("cut must have positive length")
        if self.legacy.start < 0 or self.legacy.end > self.length:
            raise _Unsafe("legacy PCI image lies outside the input")
        if self.legacy.start > self.cut_start or self.cut_end > self.legacy_end:
            raise _Unsafe("cut must lie within the legacy PCI image")
        if self.legacy_end > self.tail_start or self.tail_start > self.length:
            raise _Unsafe("require cut_end <= legacy_end <= tail_start within input")

        preamble = plan.preamble_span
        requested = plan.requested_cut
        if preamble is None or requested is None or plan.vga_start is None:
            raise _Unsafe("planned layout lacks preamble or requested-cut metadata")
        vga_start = _integer(plan.vga_start, "VGA start")
        preamble_start = _integer(preamble.start, "preamble start")
        preamble_end = _integer(preamble.end, "preamble end")
        requested_start = _integer(requested.start, "requested cut start")
        requested_end = _integer(requested.end, "requested cut end")
        if preamble_start != self.legacy.start or preamble_end != vga_start:
            raise _Unsafe("planned preamble does not match the legacy image/VGA start")
        if not isinstance(plan.vga_start_justification, str) or not plan.vga_start_justification.strip():
            raise _Unsafe("planned VGA start lacks a structural justification")
        if vga_start < self.legacy.start or vga_start > self.legacy.end or self.cut_start < vga_start:
            raise _Unsafe("cut contradicts the preserved preamble/VGA start")
        if (requested_start, requested_end) != (self.cut_start, self.cut_end):
            raise _Unsafe("planned cut does not match its requested cut")

        self.d = self.cut_end - self.cut_start
        self.p = self.d % _PCI_IMAGE_UNIT
        self.q = self.d - self.p
        self.new_legacy_end = self.legacy_end - self.q
        if self.new_legacy_end < 0:
            raise _Unsafe("relocated legacy image end is negative")

        self.new_legacy_start = self.map_offset(self.legacy.start)
        old_length = self.legacy.end - self.legacy.start
        if old_length != self.legacy.pcir.image_length:
            raise _Unsafe("legacy PCI image length does not match its PCIR declaration")
        size_field = rom.FieldSpan(self.legacy.start + _PCI_IMAGE_SIZE_OFFSET, 1)
        pcir_length_field = self.legacy.pcir.image_length_field
        if size_field.end > self.legacy.end or pcir_length_field is None:
            raise _Unsafe("legacy length field lies outside the PCI image")
        if pcir_length_field.offset < self.legacy.start or pcir_length_field.end > self.legacy.end:
            raise _Unsafe("legacy PCIR length field lies outside the PCI image")
        if pcir_length_field.end > self.length:
            raise _Unsafe("legacy PCIR length field is truncated")
        if raw[size_field.offset] != self.legacy.pcir.image_length_units:
            raise _Unsafe("PCI image-size byte does not match the PCIR image length")
        raw_pcir_units = int.from_bytes(
            raw[pcir_length_field.offset : pcir_length_field.end], "little"
        )
        if raw_pcir_units != self.legacy.pcir.image_length_units:
            raise _Unsafe("raw PCIR image length does not match the parsed plan")
        self.new_legacy_length = old_length - self.q
        if self.new_legacy_length <= 0 or self.new_legacy_length % _PCI_IMAGE_UNIT:
            raise _Unsafe("new legacy image length is not a positive 512-byte multiple")
        if self.new_legacy_start + self.new_legacy_length != self.new_legacy_end:
            raise _Unsafe("legacy image start and end have inconsistent region deltas")
        self.new_image_units = self.new_legacy_length // _PCI_IMAGE_UNIT
        # Both the PCI header byte and PCIR USHORT must represent the same
        # nonzero unit count.  The byte is the narrower representation.
        if not 1 <= self.new_image_units <= 0xFF:
            raise _Unsafe("new legacy image length does not fit both length fields")

        # EFI image lengths are not changed.  Map each complete image span and
        # then add its original length; this also handles an exclusive end
        # exactly at tail_start without incorrectly mapping that end to the
        # preserved suffix.
        self.new_efi_image_end_offsets = []
        for image in graph.efi_images:
            if image.start < 0 or image.end > self.length or image.end <= image.start:
                raise _Unsafe(f"EFI image {image.index} has invalid bounds")
            new_start = self.map_field(
                rom.FieldSpan(image.start, image.end - image.start)
            )
            new_end = new_start + (image.end - image.start)
            if new_end > self.length:
                raise _Unsafe(f"EFI image {image.index} maps outside the output")
            self.new_efi_image_end_offsets.append(new_end)
        self.new_efi_image_end_offsets = tuple(self.new_efi_image_end_offsets)

        # Build the exact confirmed byte layout before doing any field writes.
        self.initial_output = (
            raw[: self.cut_start]
            + raw[self.cut_end : self.legacy_end]
            + bytes(self.p)
            + raw[self.legacy_end : self.tail_start]
            + bytes(self.q)
            + raw[self.tail_start :]
        )
        if len(self.initial_output) != self.length:
            raise _Unsafe("confirmed layout did not preserve output length")

    def map_offset(self, offset: object) -> int:
        """Map one original offset, refusing the removed half-open span."""

        offset = _integer(offset, "offset")
        if offset < 0 or offset > self.length:
            raise _Unsafe(f"offset 0x{offset:x} lies outside the input")
        if self.cut_start <= offset < self.cut_end:
            raise _Unsafe(f"offset 0x{offset:x} is in the removed span")
        if offset < self.cut_start:
            return offset
        if self.cut_end <= offset < self.legacy_end:
            return offset - self.d
        if self.legacy_end <= offset < self.tail_start:
            return offset - self.q
        # The preserved suffix, including an offset exactly at tail_start,
        # remains at its original offset.
        return offset

    def map_field(self, field: rom.FieldSpan) -> int:
        """Map a complete field without splitting it across layout regions."""

        start = _integer(field.offset, "field offset")
        size = _integer(field.size, "field size")
        if size <= 0 or start < 0 or start + size > self.length:
            raise _Unsafe("required field lies outside the input")
        end = start + size
        if end <= self.cut_start:
            return start
        if start >= self.cut_end and end <= self.legacy_end:
            return start - self.d
        if start >= self.legacy_end and end <= self.tail_start:
            return start - self.q
        if start >= self.tail_start:
            return start
        raise _Unsafe(
            f"field at 0x{start:x} crosses a cut, padding, or region boundary"
        )

    def map_target_span(self, reference: layout.Reference) -> None:
        """Ensure a referenced structure is not split by the new layout."""

        span = reference.span
        if span.start < 0 or span.end > self.length or span.end < span.start:
            raise _Unsafe(f"reference {reference.name} has invalid target bounds")
        if span.length == 0:
            self.map_offset(span.start)
        else:
            self.map_field(rom.FieldSpan(span.start, span.length))

    def padding_spans(self) -> Tuple[Tuple[int, int], ...]:
        # The p zero bytes end at new_legacy_end; the q zero bytes end at the
        # original tail_start.  Empty spans are harmless and simplify checks.
        return (
            (self.legacy_end - self.d, self.new_legacy_end),
            (self.tail_start - self.q, self.tail_start),
        )


def _check_cut(layout_: _CutLayout, plan: layout.LayoutPlan) -> None:
    validation = layout.validate_cut(layout_.graph, plan.cut)
    if not validation.ok:
        reasons = [issue.reason for issue in validation.blocked_issues]
        reasons.extend(validation.reasons)
        raise _Unsafe("; ".join(reasons) or "cut intersects a protected reference")
    for reference in validation.allowed_stale:
        if not (
            reference.kind == _X86_ENTRY_KIND
            and reference.exception == layout.EFI_ONLY_INIT_EXCEPTION
        ):
            raise _Unsafe(f"non-x86 stale reference was allowed: {reference.name}")


def _check_nested_tables(layout_: _CutLayout) -> None:
    """Refuse unproven nested payload semantics during an actual relocation.

    The existing parser proves only the common header and declared extent.  A
    planned cut can move legacy content and therefore can affect unknown
    internal references in a nested table with payload bytes.  There is no
    proven rule in the existing parser/documentation for those references, so
    the safe Phase 3 behavior is refusal.  Header-only synthetic tables are
    explicitly allowed; their four bytes contain no table-specific payload.
    """

    for reference in layout_.graph.references:
        if not _is_nested_table(reference):
            continue
        span = reference.span
        if span.start < 0 or span.start + 2 > layout_.length:
            raise _Unsafe(f"nested ATOM table {reference.name} has no readable size")
        declared_size = int.from_bytes(
            layout_.raw[span.start : span.start + 2], "little"
        )
        if declared_size != span.length:
            raise _Unsafe(
                f"nested ATOM table {reference.name} span does not match its raw structure size"
            )
        if span.length > _ATOM_COMMON_HEADER_SIZE:
            raise _Unsafe(
                f"nested ATOM table {reference.name} has bytes beyond its "
                "four-byte common header; internal pointer/bytecode semantics "
                "are not proven and relocation could affect them"
            )


def _validate_pointer_target(layout_: _CutLayout, reference: layout.Reference) -> None:
    target = _integer(reference.target_offset, f"{reference.name} target")
    if target < 0 or target >= layout_.length:
        raise _Unsafe(f"pointer {reference.name} target lies outside the input")
    span = reference.span
    if span.start < 0 or span.end > layout_.length or span.end < span.start:
        raise _Unsafe(f"pointer {reference.name} has invalid target span")
    if span.length == 0:
        if target != span.start:
            raise _Unsafe(f"pointer {reference.name} target is outside its span")
    elif not span.start <= target < span.end:
        raise _Unsafe(f"pointer {reference.name} target is outside its span")


def _make_write(
    layout_: _CutLayout,
    field: rom.FieldSpan,
    new: bytes,
    name: str,
) -> _Write:
    size = _integer(field.size, f"{name} field width")
    if size <= 0 or len(new) != size:
        raise _Unsafe(f"{name} has an invalid replacement width")
    output_offset = layout_.map_field(field)
    old = layout_.raw[field.offset : field.end]
    if len(old) != size:
        raise _Unsafe(f"{name} source field is truncated")
    if output_offset < 0 or output_offset + size > layout_.length:
        raise _Unsafe(f"{name} output field lies outside the output")
    # Before any writes, the mapped field must be exactly the copied source
    # field.  This catches an incorrect region delta or a padding collision.
    if layout_.initial_output[output_offset : output_offset + size] != old:
        raise _Unsafe(f"{name} cannot be safely written at its mapped offset")
    for pad_start, pad_end in layout_.padding_spans():
        if _intersects(output_offset, output_offset + size, pad_start, pad_end):
            raise _Unsafe(f"{name} would overwrite layout padding")
    return _Write(name, field.offset, output_offset, old, new)


def _check_write_collisions(writes) -> None:
    ordered = sorted(writes, key=lambda write: (write.output_offset, write.output_end, write.name))
    previous = None
    for write in ordered:
        if previous is not None and write.output_offset < previous.output_end:
            raise _Unsafe(
                f"required fields {previous.name} and {write.name} overlap in output"
            )
        previous = write


def _relocate_pointer(layout_: _CutLayout, reference: layout.Reference):
    """Return (audit record, required field write) for one known pointer."""

    field = reference.source
    if field is None:
        raise _Unsafe(f"pointer {reference.name} has no source field")
    if field.size <= 0 or field.offset < 0 or field.end > layout_.length:
        raise _Unsafe(f"pointer {reference.name} has invalid source bounds")
    new_source = layout_.map_field(field)
    old_bytes = layout_.raw[field.offset : field.end]
    if len(old_bytes) != field.size:
        raise _Unsafe(f"pointer {reference.name} source field is truncated")

    is_x86 = reference.kind == _X86_ENTRY_KIND
    if not is_x86 and reference.kind not in _UNSIGNED_POINTER_KINDS:
        raise _Unsafe(f"unknown pointer semantics for {reference.name} ({reference.kind})")

    target = _integer(reference.target_offset, f"{reference.name} target")
    _validate_pointer_target(layout_, reference)
    target_in_removed = layout_.cut_start <= target < layout_.cut_end
    target_span_hit = _intersects(
        reference.span.start, reference.span.end, layout_.cut_start, layout_.cut_end
    )

    if is_x86:
        if field.offset != layout_.legacy.start + 0x03:
            raise _Unsafe(f"x86 entry {reference.name} is not at the legacy entry field")
        if field.size != 3 or old_bytes[0] != 0xE9:
            raise _Unsafe(f"x86 entry {reference.name} is not a three-byte E9 rel16 field")
        if reference.base != field.offset + 3:
            raise _Unsafe(f"x86 entry {reference.name} has an inconsistent instruction base")
        if reference.raw_offset is None or reference.base is None:
            raise _Unsafe(f"x86 entry {reference.name} lacks rel16/base metadata")
        old_value = int.from_bytes(old_bytes[1:3], "little", signed=True)
        if _integer(reference.raw_offset, "x86 raw displacement") != old_value:
            raise _Unsafe(f"x86 entry {reference.name} raw displacement does not match bytes")
        base = _integer(reference.base, "x86 entry base")
        if base < 0 or base > layout_.length or base + old_value != target:
            raise _Unsafe(f"x86 entry {reference.name} base/target arithmetic is inconsistent")
        if reference.span.start != target or reference.span.end != target + 1:
            raise _Unsafe(f"x86 entry {reference.name} target span does not match the instruction")
        if target_span_hit and not target_in_removed:
            raise _Unsafe(f"x86 entry {reference.name} target span intersects the cut")
        if target_in_removed:
            if reference.exception != layout.EFI_ONLY_INIT_EXCEPTION:
                raise _Unsafe(f"removed x86 target {reference.name} has no EFI-only exception")
            # The sole permitted stale case: retain the original rel16 bytes.
            # No target mapping is claimed for the removed offset.
            new_value = old_value
            new_bytes = old_bytes
            new_target = None
            delta = 0
            allowed_stale = True
        else:
            layout_.map_target_span(reference)
            new_target = layout_.map_offset(target)
            new_base = layout_.map_offset(base)
            new_value = new_target - new_base
            if not -0x8000 <= new_value <= 0x7FFF:
                raise _Unsafe(f"x86 entry {reference.name} rel16 overflow")
            new_bytes = b"\xE9" + new_value.to_bytes(2, "little", signed=True)
            delta = new_target - target
            allowed_stale = False
    else:
        # PCI data-structure and ATOM master/nested/hidden pointers are
        # USHORT, base-relative, unsigned little-endian offsets.
        if field.size != 2:
            raise _Unsafe(f"pointer {reference.name} is not a USHORT field")
        if reference.raw_offset is None or reference.base is None:
            raise _Unsafe(f"pointer {reference.name} lacks raw/base metadata")
        old_value = int.from_bytes(old_bytes, "little", signed=False)
        if _integer(reference.raw_offset, "pointer raw value") != old_value:
            raise _Unsafe(f"pointer {reference.name} raw value does not match bytes")
        base = _integer(reference.base, "pointer base")
        if base < 0 or base > layout_.length or base + old_value != target:
            raise _Unsafe(f"pointer {reference.name} base/target arithmetic is inconsistent")
        if target_in_removed or target_span_hit:
            raise _Unsafe(f"pointer {reference.name} targets the removed span")
        layout_.map_target_span(reference)
        new_target = layout_.map_offset(target)
        new_base = layout_.map_offset(base)
        new_value = new_target - new_base
        if not 0 <= new_value <= 0xFFFF:
            raise _Unsafe(f"pointer {reference.name} USHORT overflow/underflow")
        new_bytes = new_value.to_bytes(2, "little", signed=False)
        delta = new_target - target
        allowed_stale = False

    record = PointerRelocation(
        name=reference.name,
        kind=reference.kind,
        source_offset=field.offset,
        target_offset=target,
        old_value=old_value,
        new_value=new_value,
        delta=delta,
        new_source_offset=new_source,
        new_target_offset=new_target,
        source_delta=new_source - field.offset,
        value_delta=new_value - old_value,
        allowed_stale=allowed_stale,
    )
    write = _make_write(layout_, field, new_bytes, reference.name)
    return record, write


def _length_writes(layout_: _CutLayout):
    legacy = layout_.legacy
    units = layout_.new_image_units
    size_field = rom.FieldSpan(legacy.start + _PCI_IMAGE_SIZE_OFFSET, 1)
    pcir_field = legacy.pcir.image_length_field
    if pcir_field is None or pcir_field.size != 2:
        raise _Unsafe("legacy PCIR image-length field is missing or not USHORT")
    writes = []
    for field, value, name in (
        (size_field, units, "legacy PCI image-size byte"),
        (pcir_field, units, "legacy PCIR image length"),
    ):
        if field.offset < legacy.start or field.end > legacy.end:
            raise _Unsafe(f"{name} lies outside the original legacy image")
        write = _make_write(layout_, field, value.to_bytes(field.size, "little"), name)
        if write.output_offset < layout_.new_legacy_start or write.output_end > layout_.new_legacy_end:
            raise _Unsafe(f"{name} lies outside the new legacy image")
        writes.append(write)
    return writes


def _checksum_field(layout_: _CutLayout) -> rom.FieldSpan:
    legacy = layout_.legacy
    field = rom.FieldSpan(legacy.start + _PCI_CHECKSUM_OFFSET, 1)
    if field.offset < legacy.start or field.end > legacy.end:
        raise _Unsafe("legacy checksum field lies outside the original legacy image")
    output_offset = layout_.map_field(field)
    if not layout_.new_legacy_start <= output_offset < layout_.new_legacy_end:
        raise _Unsafe("legacy checksum field lies outside the new legacy image")
    return field


def _apply_writes(layout_: _CutLayout, writes) -> bytearray:
    _check_write_collisions(writes)
    output = bytearray(layout_.initial_output)
    for write in sorted(writes, key=lambda item: item.output_offset):
        # Non-overlap is checked above; this also verifies that no earlier
        # operation unexpectedly changed a required source field.
        if output[write.output_offset : write.output_end] != write.old:
            raise _Unsafe(f"required field {write.name} changed before it was written")
        if write.output_end > layout_.tail_start and write.old != write.new:
            raise _Unsafe(f"required field {write.name} would modify preserved trailing data")
        output[write.output_offset : write.output_end] = write.new
    return output


def _check_unchanged_other_lengths(layout_: _CutLayout, output: bytearray) -> None:
    legacy = layout_.legacy
    for image in layout_.graph.images + layout_.graph.trailing_images:
        if image == legacy:
            continue
        fields = (
            (image.pcir.image_length_field, "PCIR length", 2),
            (rom.FieldSpan(image.start + _PCI_IMAGE_SIZE_OFFSET, 1), "PCI image-size byte", 1),
        )
        for field, label, expected_size in fields:
            if field is None or field.size != expected_size:
                raise _Unsafe(f"image {image.index} has an invalid {label} field")
            output_offset = layout_.map_field(field)
            if output[output_offset : output_offset + expected_size] != layout_.raw[field.offset : field.end]:
                raise _Unsafe(f"image {image.index} {label} changed during legacy relocation")


def _check_pci_chain(layout_: _CutLayout, output: bytearray) -> None:
    """Verify that compaction leaves a parseable, correctly placed PCI chain."""

    try:
        parsed = rom.parse_pci_rom(bytes(output), start=layout_.legacy.start)
    except (rom.ParseError, TypeError, ValueError, IndexError) as exc:
        raise _Unsafe(f"compacted PCI chain does not parse: {exc}")
    original_images = layout_.graph.images
    if len(parsed.images) != len(original_images):
        raise _Unsafe("compacted PCI chain changed the image count")
    for old, new in zip(original_images, parsed.images):
        expected_start = layout_.map_offset(old.start)
        expected_length = (
            layout_.new_legacy_length
            if old == layout_.legacy
            else old.end - old.start
        )
        expected_end = expected_start + expected_length
        if (new.start, new.end) != (expected_start, expected_end):
            raise _Unsafe(f"compacted PCI image {old.index} has incorrect bounds")
        expected_pcir = layout_.map_offset(old.pcir.offset)
        if new.pcir.offset != expected_pcir:
            raise _Unsafe(f"compacted PCI image {old.index} has a stale PCIR pointer")
        if new.code_type != old.code_type or new.pcir.indicator != old.pcir.indicator:
            raise _Unsafe(f"compacted PCI image {old.index} changed its type or indicator")


def _relocate_planned(raw: bytes, plan: layout.LayoutPlan) -> RelocationResult:
    try:
        layout_ = _CutLayout(raw, plan)
        _check_cut(layout_, plan)
        _check_nested_tables(layout_)

        writes = []
        records = []
        seen_sources = set()
        for reference in layout_.graph.references:
            # A nested payload is never interpreted.  Header-only nested
            # tables retain their parser warning but are safe to relocate as
            # common-header-only synthetic structures.
            if reference.unsupported_reason and not _is_header_only_nested_table(reference):
                raise _Unsafe(
                    f"reference {reference.name} has unsupported semantics: "
                    f"{reference.unsupported_reason}"
                )
            known = (
                reference.kind == _X86_ENTRY_KIND
                or reference.kind in _UNSIGNED_POINTER_KINDS
            )
            if reference.source is None:
                if (
                    known
                    or reference.raw_offset is not None
                    or reference.base is not None
                    or (reference.target_offset is not None and "pointer" in reference.kind)
                ):
                    raise _Unsafe(f"pointer {reference.name} has no source field")
                continue
            if not known:
                if _has_pointer_metadata(reference) or not _is_plain_field(reference):
                    raise _Unsafe(
                        f"unknown pointer semantics for {reference.name} ({reference.kind})"
                    )
                # Ordinary protected fields are not pointer rewrites.
                continue
            source_key = (reference.source.offset, reference.source.size)
            if source_key in seen_sources:
                raise _Unsafe(f"multiple pointer semantics share source field {source_key}")
            seen_sources.add(source_key)
            record, write = _relocate_pointer(layout_, reference)
            records.append(record)
            writes.append(write)

        writes.extend(_length_writes(layout_))
        checksum_field = _checksum_field(layout_)
        checksum_output = layout_.map_field(checksum_field)
        checksum_range = (checksum_output, checksum_output + 1)
        for write in writes:
            if _intersects(checksum_range[0], checksum_range[1], write.output_offset, write.output_end):
                raise _Unsafe("legacy checksum field overlaps another required field")

        output = _apply_writes(layout_, writes)
        _check_unchanged_other_lengths(layout_, output)

        # atomtool.py's documented first-legacy-image checksum rule, applied
        # only after pointer and length updates and over the new image only.
        checksum_sum = sum(output[layout_.new_legacy_start : layout_.new_legacy_end]) & 0xFF
        old_checksum = layout_.raw[checksum_field.offset]
        if output[checksum_output] != old_checksum:
            raise _Unsafe("legacy checksum field was changed by another required write")
        if checksum_sum:
            output[checksum_output] = (old_checksum - checksum_sum) & 0xFF
        if sum(output[layout_.new_legacy_start : layout_.new_legacy_end]) & 0xFF:
            raise _Unsafe("legacy checksum repair did not produce a zero sum")
        # The checksum byte is written after the first other-length check;
        # repeat it so even a malformed overlapping plan cannot change them.
        _check_unchanged_other_lengths(layout_, output)

        if len(output) != layout_.length:
            raise _Unsafe("relocation changed the output length")
        if output[layout_.tail_start :] != layout_.raw[layout_.tail_start :]:
            raise _Unsafe("preserved trailing bytes changed")
        for pad_start, pad_end in layout_.padding_spans():
            if output[pad_start:pad_end] != bytes(pad_end - pad_start):
                raise _Unsafe("layout padding was overwritten")
        _check_pci_chain(layout_, output)

        return RelocationResult(
            status=STATUS_PLANNED,
            output=bytes(output),
            plan=plan,
            relocations=tuple(records),
            warnings=_warnings(plan),
            reasons=(),
            new_legacy_end=layout_.new_legacy_end,
            new_efi_image_end_offsets=layout_.new_efi_image_end_offsets,
        )
    except _Unsafe as exc:
        return _unsupported(plan, (str(exc),))
    except (TypeError, ValueError, OverflowError, IndexError, AttributeError) as exc:
        return _unsupported(plan, (f"unsafe relocation: {exc}",))


def relocate_image(data: object, *, plan: Optional[layout.LayoutPlan] = None) -> RelocationResult:
    """Compact ``data`` according to ``plan`` without mutating the input.

    If ``plan`` is omitted, :func:`layout.plan_layout` is called.  A supplied
    plan is still checked against the input length, graph status, cut
    intersections, field bounds, and pointer arithmetic before any output is
    returned.  No files or external systems are accessed.
    """

    if plan is None:
        try:
            plan = layout.plan_layout(data)
        except Exception as exc:  # Planner refusals are data, not partial output.
            return _unsupported(None, (f"layout planning failed: {exc}",))
    try:
        raw = _as_bytes(data)
    except (TypeError, ValueError) as exc:
        return _unsupported(plan, (str(exc),))

    try:
        data_length = _integer(getattr(plan, "data_length"), "plan data length")
    except _Unsafe as exc:
        return _unsupported(plan, (str(exc),))
    if data_length != len(raw):
        return _unsupported(plan, ("layout plan does not match the input length",))

    status = getattr(plan, "status", None)
    if status == STATUS_UNSUPPORTED:
        return _unsupported(plan, _plan_reasons(plan))
    if status in (STATUS_NO_CUT, STATUS_PLANNED):
        try:
            _validate_plan_against_raw(raw, plan)
        except _Unsafe as exc:
            return _unsupported(plan, (str(exc),))
    if status == STATUS_NO_CUT:
        graph = getattr(plan, "reference_graph", None)
        if graph is not None and graph.status != "ok":
            return _unsupported(plan, _plan_reasons(plan))
        if getattr(plan, "cut", None) is not None or getattr(plan, "requested_cut", None) is not None:
            return _unsupported(plan, ("no-cut plan unexpectedly contains a cut",))
        return RelocationResult(
            status=STATUS_NO_CUT,
            output=raw,
            plan=plan,
            relocations=(),
            warnings=_warnings(plan),
            reasons=_plan_reasons(plan),
            new_legacy_end=getattr(plan, "legacy_end", None),
            new_efi_image_end_offsets=tuple(getattr(plan, "efi_image_end_offsets", ()) or ()),
        )
    if status != STATUS_PLANNED:
        return _unsupported(plan, (f"unknown layout status {status!r}",))
    return _relocate_planned(raw, plan)


__all__ = [
    "PointerRelocation",
    "RelocationResult",
    "relocate_image",
    "STATUS_PLANNED",
    "STATUS_NO_CUT",
    "STATUS_UNSUPPORTED",
]
