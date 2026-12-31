"""Read-only structural VGA cut detection and layout planning.

Phase 2 of the VBIOS stripping utility lives here.  This module does not
create, relocate, checksum, or write an output image.  All offsets are absolute
offsets in the supplied ROM buffer and all spans are half-open.

The public entry points are :func:`plan_layout` (automatic planning or an
explicit ``cut=`` span), :func:`plan_cut` (an explicit byte cut), and
:func:`build_reference_graph`.  ``plan_layout`` returns a :class:`LayoutPlan`
with one of these statuses:

``planned``
    A safe cut is recorded in ``cut`` for a later phase.
``no-cut-needed``
    There is no safe removable span (or no legacy x86 image), and the input
    is a successful no-op.
``unsupported``
    The structure cannot be planned safely.  ``reasons`` explains why and
    ``cut`` is ``None``; an explicitly requested span is retained separately
    in ``requested_cut`` for diagnostics.

The end of the PCI/PCIR/ATOM header structures (``header_end``) is **not** a
proven exact VGA blob start.  When no explicit ``vga_start`` is supplied, the
planner conservatively computes ``ceil(header_end / 0x200) * 0x200`` and uses
the structural justification ``first 512-byte boundary after known legacy
headers``.  It preserves the complete prefix before that computed start; it
does not claim to prove the exact VGA blob boundary.  An explicit unaligned
``vga_start`` remains supported only with its own non-empty structural
justification.  From the effective start, the first applicable non-exception
reference or legacy boundary limits the largest safe **arbitrary-byte span**;
its length need not be a multiple of 512 bytes.  Alignment is informational
only, not a runtime requirement.  Explicit cuts may be 512-byte-aligned or
arbitrary-byte and go through the same complete reference-graph checks.
Automatic cuts are limited to the documented region before the first
required post-header structure.  If that region has no aligned start left,
the result is ``no-cut-needed`` rather than skipping required structures
and cutting later padding or tables.  If the computed start or any
references cannot be bounded safely, the result is ``unsupported``.

For the observed x86 PC-compatible headers, the accepted ``E9`` encoding at
``0x03`` is an x86 near jump with a signed 16-bit displacement; it is not
decoded as a far pointer.  ``EA``/far-jump and other opcodes are refused
rather than guessed.  A near-jump target identifies an initialization
instruction, not the start of the removable VGA blob, and is never used as
the VGA start.

The reference graph contains both pointer edges and protected structures.
A pointer edge retains its source field, target span, raw value, and base when
those are known.  A cut may not intersect a source field or a referenced
structure.  The sole exception is the x86 legacy initialization entry point
in an EFI-containing image: its target may become stale because the documented
assumption is that EFI firmware does not invoke legacy BIOS initialization.
That exception applies to the entry-point target only, never to its source
field or to any other pointer.

The nested ATOM table's declared ``usStructureSize`` is used as its protected
extent.  Table-specific bytecode and internal pointer semantics are still not
proven; those facts are retained as warnings and unsupported metadata on
references and are not silently treated as pointer-free data.  A known nested
table inside a cut is still rejected.  Unknown pointer semantics in a PCI/PCIR or
ATOM header, ambiguous PCIR termination, and ambiguous hidden-table handling
are refused rather than inferred.  In particular, no filename, marketing
name, device ID, or card-specific offset is consulted.

The ATOM data-master slot indexed by ``0x22`` is the structurally visible
hidden-table case exposed by Phase 1.  A non-null slot is included explicitly
as ``hidden_table_0x22``.  Null slots are not dereferenced and no unreferenced
table is invented.  The PCI-header byte range at offset ``0x22`` is not a
proven pointer field and is never dereferenced by this module.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Optional, Tuple, Union

try:  # Support package imports and direct imports from this directory.
    from . import rom
except ImportError:  # pragma: no cover - exercised by direct test imports
    import rom


CUT_ALIGNMENT = rom.PCI_IMAGE_UNIT
AUTOMATIC_VGA_START_JUSTIFICATION = (
    "first 512-byte boundary after known legacy headers"
)
EFI_ONLY_INIT_EXCEPTION = (
    "EFI-only legacy initialization entry point: EFI firmware is assumed not "
    "to invoke legacy BIOS initialization"
)
STATUS_PLANNED = "planned"
STATUS_NO_CUT = "no-cut-needed"
STATUS_UNSUPPORTED = "unsupported"


def _field_span(field: rom.FieldSpan) -> rom.Span:
    return rom.Span(field.offset, field.end, "reference-field")


def _intersects(left: rom.Span, right: rom.Span) -> bool:
    """Return whether two non-empty half-open spans intersect."""

    return left.start < right.end and right.start < left.end


def _unique_spans(spans: Tuple[rom.Span, ...]) -> Tuple[rom.Span, ...]:
    result = []
    seen = set()
    for span in spans:
        key = (span.start, span.end, span.kind)
        if key not in seen:
            seen.add(key)
            result.append(span)
    return tuple(result)


@dataclass(frozen=True)
class Reference:
    """One protected structure or one pointer edge in the layout graph.

    ``span`` is the protected structure/target span.  For a pointer edge,
    ``source`` is the field containing the pointer and ``span`` is its target;
    for a stand-alone structure, ``source`` is ``None``.  ``boundary`` marks
    spans which can bound an automatic cut.  Source fields are always
    protected, but are not themselves cut boundaries.
    """

    name: str
    kind: str
    span: rom.Span
    source: Optional[rom.FieldSpan] = None
    target_offset: Optional[int] = None
    raw_offset: Optional[int] = None
    base: Optional[int] = None
    exception: Optional[str] = None
    unsupported_reason: Optional[str] = None
    boundary: bool = True
    hidden: bool = False

    @property
    def location_span(self) -> rom.Span:
        return _field_span(self.source) if self.source is not None else self.span

    @property
    def protected_spans(self) -> Tuple[rom.Span, ...]:
        if self.source is None:
            return (self.span,)
        source_span = _field_span(self.source)
        if source_span.start == self.span.start and source_span.end == self.span.end:
            return (self.span,)
        return (source_span, self.span)

    @property
    def is_hidden_table_0x22(self) -> bool:
        return self.hidden


@dataclass(frozen=True)
class CutIssue:
    """A reference/span intersection found while validating a cut."""

    reference: Reference
    span: rom.Span
    allowed_stale: bool = False
    reason: str = ""


@dataclass(frozen=True)
class CutValidation:
    """Structured result of checking one proposed cut against a graph."""

    cut: rom.Span
    issues: Tuple[CutIssue, ...] = ()
    allowed_stale: Tuple[Reference, ...] = ()
    reasons: Tuple[str, ...] = ()

    @property
    def blocked_issues(self) -> Tuple[CutIssue, ...]:
        return tuple(issue for issue in self.issues if not issue.allowed_stale)

    @property
    def ok(self) -> bool:
        return not self.blocked_issues and not self.reasons

    @property
    def intersections(self) -> Tuple[CutIssue, ...]:
        return self.issues


@dataclass(frozen=True)
class ReferenceGraph:
    """Structural references and image metadata used by Phase 3.

    ``status`` is ``ok`` or ``unsupported``.  Fatal structural problems are
    in ``unsupported_reasons``; deferred nested-table content limitations are
    kept in ``warnings`` and on the corresponding ``Reference`` objects.
    """

    data_length: int
    references: Tuple[Reference, ...] = ()
    status: str = "ok"
    unsupported_reasons: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    images: Tuple[rom.PciImage, ...] = ()
    trailing_images: Tuple[rom.PciImage, ...] = ()
    legacy_image: Optional[rom.PciImage] = None
    # ``header_end`` is only the end of known header structures.  It is not
    # proof of the VGA blob start.  ``LayoutPlan.preamble_span`` and
    # ``LayoutPlan.vga_start`` describe the effective automatic or explicitly
    # justified boundary chosen by ``plan_layout``.
    header_end: Optional[int] = None
    preamble_span: Optional[rom.Span] = None
    vga_start: Optional[int] = None
    tail_start: Optional[int] = None
    trailing_spans: Tuple[rom.TrailingSpan, ...] = ()
    hidden_table_0x22: Optional[Reference] = None
    hidden_table_status: str = "not-present"

    @property
    def spans(self) -> Tuple[rom.Span, ...]:
        """All unique source and target spans protected by the graph."""

        spans = []
        for reference in self.references:
            spans.extend(reference.protected_spans)
        return _unique_spans(tuple(spans))

    @property
    def protected_spans(self) -> Tuple[rom.Span, ...]:
        return self.spans

    @property
    def efi_images(self) -> Tuple[rom.PciImage, ...]:
        return tuple(
            image
            for image in self.images + self.trailing_images
            if image.is_efi
        )

    @property
    def efi_image_spans(self) -> Tuple[rom.Span, ...]:
        return tuple(image.image_span for image in self.efi_images)

    @property
    def efi_image_end_offsets(self) -> Tuple[int, ...]:
        return tuple(image.end for image in self.efi_images)

    @property
    def preserved_trailing_spans(self) -> Tuple[rom.Span, ...]:
        return tuple(
            rom.Span(span.start, span.end, "preserved-trailing")
            for span in self.trailing_spans
        )

    def first_reference_after(self, offset: int) -> Optional[int]:
        """Return the first boundary-bearing target at or after ``offset``."""

        starts = [
            reference.span.start
            for reference in self.references
            if reference.boundary and reference.span.start >= offset
        ]
        return min(starts) if starts else None

    def intersecting_references(self, cut: rom.Span) -> Tuple[Reference, ...]:
        return tuple(
            reference
            for reference in self.references
            if any(_intersects(span, cut) for span in reference.protected_spans)
        )


@dataclass(frozen=True)
class LayoutPlan:
    """Read-only result of automatic or explicit VGA cut planning."""

    status: str
    data_length: int
    cut: Optional[rom.Span] = None
    requested_cut: Optional[rom.Span] = None
    legacy_image: Optional[rom.PciImage] = None
    reference_graph: Optional[ReferenceGraph] = None
    preamble_span: Optional[rom.Span] = None
    vga_start: Optional[int] = None
    vga_start_justification: Optional[str] = None
    tail_start: Optional[int] = None
    first_reference_offset: Optional[int] = None
    reasons: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    explicit: bool = False

    @property
    def ok(self) -> bool:
        return self.status in (STATUS_PLANNED, STATUS_NO_CUT)

    @property
    def cut_span(self) -> Optional[rom.Span]:
        return self.cut

    @property
    def proposed_cut(self) -> Optional[rom.Span]:
        return self.requested_cut

    @property
    def cut_start(self) -> Optional[int]:
        return self.cut.start if self.cut is not None else None

    @property
    def cut_end(self) -> Optional[int]:
        return self.cut.end if self.cut is not None else None

    @property
    def cut_length(self) -> int:
        return self.cut.length if self.cut is not None else 0

    @property
    def length(self) -> int:
        return self.cut_length

    @property
    def legacy_end(self) -> Optional[int]:
        return self.legacy_image.end if self.legacy_image is not None else None

    @property
    def header_end(self) -> Optional[int]:
        """End of known headers, explicitly not a proven VGA start."""

        return self.reference_graph.header_end if self.reference_graph else None

    @property
    def aligned(self) -> bool:
        return self.cut is not None and self.cut.length % CUT_ALIGNMENT == 0

    @property
    def references(self) -> Tuple[Reference, ...]:
        return self.reference_graph.references if self.reference_graph else ()

    @property
    def reference_spans(self) -> Tuple[rom.Span, ...]:
        return self.reference_graph.spans if self.reference_graph else ()

    @property
    def preserved_trailing_spans(self) -> Tuple[rom.Span, ...]:
        return (
            self.reference_graph.preserved_trailing_spans
            if self.reference_graph
            else ()
        )

    @property
    def efi_image_spans(self) -> Tuple[rom.Span, ...]:
        return self.reference_graph.efi_image_spans if self.reference_graph else ()

    @property
    def efi_image_end_offsets(self) -> Tuple[int, ...]:
        return (
            self.reference_graph.efi_image_end_offsets
            if self.reference_graph
            else ()
        )

    @property
    def reason(self) -> str:
        return "; ".join(self.reasons)

    @property
    def unsupported_reasons(self) -> Tuple[str, ...]:
        return self.reasons

    @property
    def output_length(self) -> int:
        """The input length; no output image is produced by Phase 2."""

        return self.data_length


class _GraphBuilder:
    def __init__(self, data_length: int) -> None:
        self.data_length = data_length
        self.references = []
        self.reasons = []
        self.warnings = []
        self.hidden_table = None
        self.hidden_status = "not-present"

    def add(self, reference: Reference) -> None:
        if reference not in self.references:
            self.references.append(reference)

    def structure(
        self,
        name: str,
        kind: str,
        span: rom.Span,
        *,
        boundary: bool = True,
    ) -> None:
        self.add(
            Reference(
                name=name,
                kind=kind,
                span=span,
                target_offset=span.start,
                boundary=boundary,
            )
        )

    def field(self, name: str, kind: str, field: rom.FieldSpan) -> None:
        self.add(
            Reference(
                name=name,
                kind=kind,
                span=_field_span(field),
                source=field,
                boundary=False,
            )
        )

    def pointer(
        self,
        name: str,
        kind: str,
        span: rom.Span,
        *,
        source: rom.FieldSpan,
        target_offset: int,
        raw_offset: Optional[int] = None,
        base: Optional[int] = None,
        exception: Optional[str] = None,
        unsupported_reason: Optional[str] = None,
        boundary: bool = True,
        hidden: bool = False,
    ) -> Reference:
        reference = Reference(
            name=name,
            kind=kind,
            span=span,
            source=source,
            target_offset=target_offset,
            raw_offset=raw_offset,
            base=base,
            exception=exception,
            unsupported_reason=unsupported_reason,
            boundary=boundary,
            hidden=hidden,
        )
        self.add(reference)
        return reference

    def fail(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)

    def warn(self, reason: str) -> None:
        if reason not in self.warnings:
            self.warnings.append(reason)


@dataclass(frozen=True)
class _Context:
    graph: ReferenceGraph


def _empty_graph(reason: str, data_length: int = 0) -> ReferenceGraph:
    return ReferenceGraph(
        data_length=data_length,
        status=STATUS_UNSUPPORTED,
        unsupported_reasons=(reason,),
    )


def _as_bytes(data: object) -> bytes:
    if isinstance(data, memoryview):
        return data.tobytes()
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    raise TypeError("ROM input must be bytes, bytearray, or memoryview")


def _add_image_header(
    builder: _GraphBuilder,
    data: bytes,
    image: rom.PciImage,
    *,
    efi_only: bool,
) -> None:
    """Add PCI/PCIR locations and the x86 entry-point edge for one image."""

    start = image.start
    pcir = image.pcir
    builder.structure(
        f"image-{image.index}-pci-header",
        "pci-rom-header",
        image.header_span,
        boundary=False,
    )
    builder.structure(
        f"image-{image.index}-pcir",
        "pcir",
        pcir.span,
        boundary=False,
    )
    builder.field(
        f"image-{image.index}-rom-size",
        "pci-rom-size-field",
        rom.FieldSpan(start + 0x02, 1),
    )
    builder.field(
        f"image-{image.index}-pci-data-pointer",
        "pci-data-structure-pointer-field",
        rom.FieldSpan(start + 0x18, 2),
    )
    builder.pointer(
        f"image-{image.index}-pci-data-structure",
        "pci-data-structure-pointer",
        pcir.span,
        source=rom.FieldSpan(start + 0x18, 2),
        target_offset=pcir.offset,
        raw_offset=image.pci_data_offset,
        base=start,
        boundary=False,
    )

    # PCIR fields are locations which must survive any cut.  The PCIR span
    # above also protects signature/vendor bytes not separately named here.
    for name, field in (
        ("pcir-length", pcir.pcir_length_field),
        ("pcir-revision", pcir.revision_field),
        ("pcir-image-length", pcir.image_length_field),
        ("pcir-code-type", pcir.code_type_field),
        ("pcir-indicator", pcir.indicator_field),
    ):
        builder.field(f"image-{image.index}-{name}", f"pcir-{name}-field", field)
    if pcir.extension_span is not None:
        builder.structure(
            f"image-{image.index}-pcir-extension",
            "pcir-extension",
            pcir.extension_span,
            boundary=False,
        )

    if pcir.revision == 3:
        # Revision 3 has additional pointer fields.  Phase 1 records their
        # locations but does not prove the extent/base semantics needed for a
        # safe cut.  Zero means absent; nonzero values are refused explicitly.
        for name, field in (
            ("device-list", pcir.device_list_field),
            ("maximum-runtime-image-length", pcir.max_runtime_image_length_field),
            ("configuration-utility", pcir.configuration_utility_field),
            ("dmtf-clp-entry-point", pcir.dmtf_clp_entry_point_field),
        ):
            if field is not None:
                builder.field(
                    f"image-{image.index}-{name}",
                    f"pcir-revision-3-{name}-field",
                    field,
                )
        if pcir.device_list_offset:
            builder.fail(
                f"image {image.index}: PCIR revision 3 device-list pointer "
                "has no proven target extent for safe layout planning"
            )
        if pcir.configuration_utility_offset:
            builder.fail(
                f"image {image.index}: PCIR revision 3 configuration-utility "
                "pointer semantics are not proven"
            )
        if pcir.dmtf_clp_entry_point_offset:
            builder.fail(
                f"image {image.index}: PCIR revision 3 DMTF CLP entry-point "
                "pointer semantics are not proven"
            )

    if image.code_type != 0:
        return

    # The PCI PC-compatible x86 initialization entry field occupies bytes
    # 0x03..0x05.  For the accepted ``E9`` encoding, x86 defines a near jump
    # ``E9 rel16``; rel16 is signed by x86 instruction semantics.  It is not
    # decoded as a far pointer.  ``EA`` (far jump) and other nonzero opcodes
    # are refused instead of guessed.  The target is an initialization
    # instruction, not proof of the removable VGA blob's start.  A zero field
    # is retained as an absent entry point for synthetic/minimal PCI images.
    entry_field = rom.FieldSpan(start + 0x03, 3)
    entry = data[start + 0x03 : start + 0x06]
    if len(entry) != 3:
        builder.fail(f"image {image.index}: truncated x86 initialization entry point")
        return
    if entry == b"\x00\x00\x00":
        builder.field(
            f"image-{image.index}-x86-init-absent",
            "x86-initialization-entry-field",
            entry_field,
        )
        return
    if entry[0] != 0xE9:
        builder.field(
            f"image-{image.index}-x86-init-unknown",
            "x86-initialization-entry-field",
            entry_field,
        )
        builder.fail(
            f"image {image.index}: unsupported x86 initialization entry-point "
            f"encoding 0x{entry[0]:02x}"
        )
        return
    relative = struct.unpack("<h", entry[1:3])[0]
    target = start + 0x06 + relative
    if target < start or target >= image.end:
        builder.fail(
            f"image {image.index}: x86 initialization entry-point target "
            "is outside its PCI image"
        )
        return
    exception = EFI_ONLY_INIT_EXCEPTION if efi_only else None
    builder.pointer(
        f"image-{image.index}-x86-initialization-entry",
        "x86-initialization-entry-point",
        rom.Span(target, target + 1, "x86-initialization-target"),
        source=entry_field,
        target_offset=target,
        raw_offset=relative,
        base=start + 0x06,
        exception=exception,
        # With the documented EFI-only exception the target is allowed to be
        # stale and therefore must not bound the automatic removable span.
        boundary=exception is None,
    )


def _add_atom(
    builder: _GraphBuilder,
    image: rom.PciImage,
    parsed_atom: object,
) -> None:
    header = parsed_atom.header
    if parsed_atom.image_span is not None and parsed_atom.image_span != image.image_span:
        builder.fail(f"ATOM image {image.index}: ATOM image span does not match PCI image")
        return
    builder.structure(
        f"image-{image.index}-atom-rom-header",
        "atom-rom-header",
        header.span,
        boundary=False,
    )
    masters = {master.offset: master for master in parsed_atom.master_tables}
    for pointer in header.pointer_references:
        if pointer.name == "pci_info":
            if pointer.target_offset != image.pcir.offset:
                builder.fail(
                    f"ATOM image {image.index}: PCI-info pointer does not target its PCIR"
                )
                continue
            target_span = image.pcir.span
            kind = "atom-pci-info-pointer"
        else:
            if pointer.target_offset is None:
                builder.field(
                    f"image-{image.index}-{pointer.name}-absent",
                    "atom-pointer-field",
                    pointer.location,
                )
                continue
            master = masters.get(pointer.target_offset)
            if master is None:
                builder.fail(
                    f"ATOM image {image.index}: {pointer.name} pointer has no parsed master"
                )
                continue
            target_span = master.span
            kind = f"atom-{pointer.name}-pointer"
        builder.pointer(
            f"image-{image.index}-{pointer.name}",
            kind,
            target_span,
            source=pointer.location,
            target_offset=pointer.target_offset,
            raw_offset=pointer.raw_offset,
            base=pointer.base,
        )

    for master in parsed_atom.master_tables:
        builder.structure(
            f"image-{image.index}-atom-{master.kind}-master",
            f"atom-{master.kind}-master-list",
            master.span,
            boundary=False,
        )
        if master.kind == "data" and master.table_count > 0x22:
            if 0x22 in master.null_indices:
                builder.hidden_status = "null-slot"
            else:
                builder.hidden_status = "not-referenced"

    for reference in parsed_atom.references:
        hidden = reference.kind == "data" and reference.index == 0x22
        if hidden:
            if builder.hidden_table is not None:
                builder.fail("multiple hidden ATOM table 0x22 references")
            builder.hidden_status = "identified"
        added = builder.pointer(
            f"image-{image.index}-atom-{reference.kind}[{reference.index}]",
            "atom-hidden-table-0x22" if hidden else f"atom-{reference.kind}-nested-table",
            reference.target_span,
            source=reference.pointer_location,
            target_offset=reference.target_offset,
            raw_offset=reference.offset,
            base=parsed_atom.rom_base,
            unsupported_reason=reference.unsupported_reason,
            hidden=hidden,
        )
        if hidden:
            builder.hidden_table = added
        if reference.unsupported_reason:
            builder.warn(
                f"ATOM image {image.index}: {reference.kind} table "
                f"{reference.index}: {reference.unsupported_reason}"
            )


def _check_atomic_overlaps(
    builder: _GraphBuilder,
    legacy: rom.PciImage,
    parsed_atom: object,
) -> None:
    """Reject overlapping atomic header/table structures, not containers."""

    atomic = [
        (legacy.header_span, "PCI ROM header"),
        (legacy.pcir.span, "PCIR"),
    ]
    if parsed_atom is not None:
        atomic.append((parsed_atom.header.span, "ATOM ROM header"))
        for master in parsed_atom.master_tables:
            atomic.append((master.span, f"ATOM {master.kind} master"))
        for reference in parsed_atom.references:
            atomic.append((reference.target_span, f"ATOM {reference.kind} table {reference.index}"))
    for index, (left, left_name) in enumerate(atomic):
        for right, right_name in atomic[index + 1 :]:
            if not _intersects(left, right):
                continue
            if (left.start, left.end) == (right.start, right.end):
                # Multiple master entries may deliberately share one nested
                # common header.  Headers and master containers may not be
                # aliased with another atomic structure.
                if "table" in left_name and "table" in right_name and "master" not in left_name and "master" not in right_name:
                    continue
            builder.fail(f"overlapping structures: {left_name} and {right_name}")


def _find_trailing_images(
    builder: _GraphBuilder,
    data: bytes,
    parsed: rom.RomParseResult,
) -> Tuple[rom.PciImage, ...]:
    """Identify structurally valid PCI images in the preserved suffix.

    The PCIR last-indicator terminates the *chain*.  A valid image after that
    point is retained as trailing data, not silently added to the chain.  A
    non-last or non-EFI image there makes termination ambiguous and is
    refused.  Candidates are 512-byte aligned relative to the first image;
    malformed signatures elsewhere in the suffix are ordinary trailing data.
    """

    if not parsed.images or parsed.tail_start is None:
        return ()
    tail_start = parsed.tail_start
    limit = parsed.data_length
    alignment_base = parsed.images[0].start
    first = tail_start + ((alignment_base - tail_start) % CUT_ALIGNMENT)
    found = []
    covered_until = tail_start
    index = len(parsed.images)
    for start in range(first, limit, CUT_ALIGNMENT):
        if start < covered_until:
            continue
        if data[start : start + 2] != rom.PCI_ROM_SIGNATURE:
            continue
        try:
            image = rom.parse_pci_image(data, start, index=index, limit=limit)
        except rom.ParseError as exc:
            if start == tail_start:
                builder.fail(f"trailing PCI signature is malformed: {exc}")
            continue
        index += 1
        if image.end > limit:
            continue
        if found and image.start < covered_until:
            builder.fail("overlapping PCI images in preserved trailing region")
            continue
        if not image.is_last:
            builder.fail(
                f"PCI image at 0x{start:x} follows PCIR termination but is not last"
            )
        if not image.is_efi:
            builder.fail(
                f"non-EFI PCI image at 0x{start:x} follows PCIR termination"
            )
        found.append(image)
        covered_until = image.end
        builder.structure(
            f"trailing-image-{image.index}-efi" if image.is_efi else f"trailing-image-{image.index}",
            "trailing-efi-image" if image.is_efi else "trailing-pci-image",
            image.image_span,
            boundary=True,
        )
    return tuple(found)


def _make_context(
    data: object,
    *,
    parsed: Optional[rom.RomParseResult] = None,
    start: int = 0,
    limit: Optional[int] = None,
) -> _Context:
    try:
        raw = _as_bytes(data)
    except (TypeError, ValueError) as exc:
        return _Context(_empty_graph(str(exc)))
    if parsed is None:
        try:
            parsed = rom.parse_vbios(raw, start=start, limit=limit)
        except (rom.ParseError, TypeError, ValueError) as exc:
            return _Context(_empty_graph(str(exc), len(raw)))
    elif parsed.data_length < 0 or parsed.data_length > len(raw):
        return _Context(_empty_graph("parsed ROM result has invalid input length", len(raw)))

    data_length = parsed.data_length
    data_for_scan = raw[:data_length]
    builder = _GraphBuilder(data_length)
    images = tuple(parsed.images)
    if not images:
        builder.fail("PCI option-ROM chain is empty")
        return _Context(
            ReferenceGraph(
                data_length=data_length,
                references=tuple(builder.references),
                status=STATUS_UNSUPPORTED,
                unsupported_reasons=tuple(builder.reasons),
                warnings=tuple(builder.warnings),
            )
        )

    # Preserve parser diagnostics without hiding them.  Phase 1's nested
    # table-content warnings are deferred to Phase 3; all other parser
    # refusals are fatal to layout planning.
    for reason in parsed.unsupported_reasons:
        if "table-specific layout not proven" in reason or "unsupported nested ATOM table content" in reason:
            builder.warn(reason)
        else:
            builder.fail(reason)

    if parsed.trailing_status not in ("identified", "empty"):
        builder.fail(
            f"trailing region is not structurally identified (status {parsed.trailing_status})"
        )
    tail_start = parsed.tail_start
    if tail_start is None:
        builder.fail("post-EFI trailing boundary cannot be derived")

    x86_images = tuple(image for image in images if image.code_type == 0)
    efi_images = tuple(image for image in images if image.is_efi)
    if not efi_images:
        builder.fail("no EFI image: EFI-only legacy initialization exception is unavailable")
    for image in images:
        if image.code_type not in (0, 3):
            builder.fail(
                f"image {image.index}: unsupported PCI option-ROM code type {image.code_type}"
            )
        if image.pcir.indicator & 0x7F:
            builder.fail(
                f"image {image.index}: unsupported PCIR image-indicator bits "
                f"0x{image.pcir.indicator & 0x7F:02x}"
            )
    if len(x86_images) > 1:
        builder.fail("multiple plausible legacy x86/VGA images in PCI chain")
    legacy = x86_images[0] if len(x86_images) == 1 else None
    if legacy is not None and legacy.index != 0:
        builder.fail("legacy x86/VGA image is not the first image in the PCI chain")
    if legacy is not None and tail_start is not None and legacy.end > tail_start:
        builder.fail("legacy PCI image extends beyond the preserved trailing boundary")

    # Add all chain-header references before selecting the header boundary.
    # The legacy image's full span is intentionally not atomic: its interior
    # may be compacted only after a separately justified VGA start exists.
    for image in images:
        _add_image_header(builder, data_for_scan, image, efi_only=bool(efi_images))
        if legacy is None or image.index != legacy.index:
            builder.structure(
                f"image-{image.index}-full-span",
                "efi-image" if image.is_efi else "pci-image",
                image.image_span,
                boundary=True,
            )

    atom_for_legacy = None
    if legacy is not None:
        matching_atoms = [
            result
            for result in parsed.atom_results
            if result.image_span is None or result.image_span == legacy.image_span
        ]
        if len(matching_atoms) > 1:
            builder.fail(f"legacy image {legacy.index}: multiple ATOM ROM headers")
        elif matching_atoms:
            atom_for_legacy = matching_atoms[0]
            _add_atom(builder, legacy, atom_for_legacy)
            for reason in atom_for_legacy.unsupported_reasons:
                builder.warn(f"ATOM image {legacy.index}: {reason}")
        elif any(
            reason.startswith(f"ATOM image {legacy.index}:")
            for reason in parsed.unsupported_reasons
        ):
            # Usually already recorded above; retain a clear refusal if a
            # caller supplied a hand-built RomParseResult.
            builder.fail(f"legacy image {legacy.index}: ATOM header could not be parsed safely")
    elif parsed.atom_results:
        builder.fail("ATOM results found without a unique legacy x86 image")
    if legacy is not None:
        _check_atomic_overlaps(builder, legacy, atom_for_legacy)

    for trailing in parsed.trailing_spans:
        builder.structure(
            "preserved-trailing-region",
            "preserved-trailing",
            rom.Span(trailing.start, trailing.end, "preserved-trailing"),
            boundary=True,
        )
    trailing_images = _find_trailing_images(builder, data_for_scan, parsed)

    header_end = None
    if legacy is not None:
        header_spans = [legacy.header_span, legacy.pcir.span]
        if atom_for_legacy is not None:
            header_spans.append(atom_for_legacy.header.span)
        header_end = max(span.end for span in header_spans)
        if header_end > legacy.end:
            builder.fail("legacy header structures extend beyond the legacy PCI image")
        else:
            # This is only a conservative header boundary.  It is deliberately
            # not called a VGA preamble or used as an automatic cut start.
            for reference in builder.references:
                if not reference.boundary:
                    continue
                span = reference.span
                if span.start < header_end < span.end:
                    builder.fail(
                        f"referenced structure {reference.name} straddles the legacy header boundary"
                    )
            if atom_for_legacy is not None:
                for reference in atom_for_legacy.references:
                    if reference.target_span.start < header_end:
                        builder.fail(
                            f"ATOM {reference.kind} table {reference.index} starts before "
                            "the known headers with no proven full extent"
                        )

    graph = ReferenceGraph(
        data_length=data_length,
        references=tuple(builder.references),
        status=STATUS_UNSUPPORTED if builder.reasons else "ok",
        unsupported_reasons=tuple(builder.reasons),
        warnings=tuple(builder.warnings),
        images=images,
        trailing_images=trailing_images,
        legacy_image=legacy,
        header_end=header_end,
        preamble_span=None,
        vga_start=None,
        tail_start=tail_start,
        trailing_spans=tuple(parsed.trailing_spans),
        hidden_table_0x22=builder.hidden_table,
        hidden_table_status=builder.hidden_status,
    )
    return _Context(graph)


def build_reference_graph(
    data: object,
    *,
    parsed: Optional[rom.RomParseResult] = None,
    start: int = 0,
    limit: Optional[int] = None,
) -> ReferenceGraph:
    """Build and return the read-only reference graph for ``data``.

    Structural failures are represented by ``graph.status == unsupported``
    and ``graph.unsupported_reasons`` rather than by guessing a layout.
    """

    return _make_context(data, parsed=parsed, start=start, limit=limit).graph


def validate_cut(graph: ReferenceGraph, cut: rom.Span) -> CutValidation:
    """Check ``cut`` against every source and target in ``graph``.

    Only an entry-point target carrying ``EFI_ONLY_INIT_EXCEPTION`` may be an
    allowed stale intersection.  All other intersections are blocking.
    """

    issues = []
    allowed = []
    reasons = list(graph.unsupported_reasons) if graph.status != "ok" else []
    if cut.start >= cut.end:
        reasons.append("cut must have positive length")
    for reference in graph.references:
        source_span = _field_span(reference.source) if reference.source is not None else None
        source_hit = source_span is not None and _intersects(source_span, cut)
        target_hit = _intersects(reference.span, cut)
        if not source_hit and not target_hit:
            continue
        if (
            target_hit
            and reference.kind == "x86-initialization-entry-point"
            and reference.exception == EFI_ONLY_INIT_EXCEPTION
            and not source_hit
        ):
            issue = CutIssue(
                reference,
                reference.span,
                allowed_stale=True,
                reason=reference.exception,
            )
            issues.append(issue)
            if reference not in allowed:
                allowed.append(reference)
            continue
        if source_hit:
            issues.append(
                CutIssue(
                    reference,
                    source_span,
                    reason=f"cut intersects pointer/source field {reference.name}",
                )
            )
        same_location = (
            source_span is not None
            and source_span.start == reference.span.start
            and source_span.end == reference.span.end
        )
        if target_hit and not same_location:
            issues.append(
                CutIssue(
                    reference,
                    reference.span,
                    reason=f"cut intersects referenced structure {reference.name}",
                )
            )
    return CutValidation(cut=cut, issues=tuple(issues), allowed_stale=tuple(allowed), reasons=tuple(reasons))


def _normalize_cut(
    cut: object,
    cut_start: Optional[int],
    cut_end: Optional[int],
) -> Optional[rom.Span]:
    if cut is not None and (cut_start is not None or cut_end is not None):
        raise ValueError("specify either cut or cut_start/cut_end, not both")
    if cut is None:
        if cut_start is None and cut_end is None:
            return None
        if cut_start is None or cut_end is None:
            raise ValueError("both cut_start and cut_end are required")
        start, end = cut_start, cut_end
    elif isinstance(cut, rom.Span):
        start, end = cut.start, cut.end
    elif isinstance(cut, (tuple, list)) and len(cut) == 2:
        start, end = cut
    else:
        raise ValueError("cut must be a Span or a (start, end) pair")
    if not isinstance(start, int) or not isinstance(end, int) or isinstance(start, bool) or isinstance(end, bool):
        raise ValueError("cut offsets must be integers")
    return rom.Span(start, end, "requested-vga-cut")


def _base_plan(
    graph: ReferenceGraph,
    *,
    status: str,
    cut: Optional[rom.Span] = None,
    requested_cut: Optional[rom.Span] = None,
    preamble_span: Optional[rom.Span] = None,
    vga_start: Optional[int] = None,
    vga_start_justification: Optional[str] = None,
    first_reference_offset: Optional[int] = None,
    reasons: Tuple[str, ...] = (),
    warnings: Tuple[str, ...] = (),
    explicit: bool = False,
) -> LayoutPlan:
    all_reasons = tuple(graph.unsupported_reasons) + tuple(
        reason for reason in reasons if reason not in graph.unsupported_reasons
    )
    all_warnings = tuple(graph.warnings) + tuple(
        warning for warning in warnings if warning not in graph.warnings
    )
    return LayoutPlan(
        status=status,
        data_length=graph.data_length,
        cut=cut,
        requested_cut=requested_cut,
        legacy_image=graph.legacy_image,
        reference_graph=graph,
        preamble_span=preamble_span,
        vga_start=vga_start,
        vga_start_justification=vga_start_justification,
        tail_start=graph.tail_start,
        first_reference_offset=first_reference_offset,
        reasons=all_reasons,
        warnings=all_warnings,
        explicit=explicit,
    )


def plan_layout(
    data: object,
    *,
    cut: object = None,
    cut_start: Optional[int] = None,
    cut_end: Optional[int] = None,
    parsed: Optional[rom.RomParseResult] = None,
    start: int = 0,
    limit: Optional[int] = None,
    vga_start: Optional[int] = None,
    vga_start_justification: Optional[str] = None,
) -> LayoutPlan:
    """Plan a VGA cut without writing an image.

    Without an explicit ``vga_start``, automatic planning uses the conservative
    first-512-byte-boundary start derived from ``header_end``.  Supplying
    ``cut``/``cut_start``/``cut_end`` validates an exact span from that same
    effective start; an explicit unaligned start still needs justification.
    ``parsed`` reuses a Phase 1 result.
    """

    context = _make_context(data, parsed=parsed, start=start, limit=limit)
    graph = context.graph
    try:
        requested = _normalize_cut(cut, cut_start, cut_end)
    except (TypeError, ValueError) as exc:
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            reasons=(str(exc),),
            explicit=cut is not None or cut_start is not None or cut_end is not None,
        )

    if graph.status == STATUS_UNSUPPORTED:
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            requested_cut=requested,
            explicit=requested is not None,
        )

    legacy = graph.legacy_image
    if legacy is None:
        if requested is not None:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("no unique legacy x86/VGA image is available for cutting",),
                explicit=True,
            )
        return _base_plan(graph, status=STATUS_NO_CUT)

    tail_start = graph.tail_start
    header_end = graph.header_end
    if header_end is None or tail_start is None or legacy.end > tail_start:
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            requested_cut=requested,
            reasons=("legacy cut and preserved trailing boundaries are ambiguous",),
            explicit=requested is not None,
        )

    # An explicit unaligned start is a low-level assertion requiring its own
    # justification.  Otherwise use the conservative, structurally justified
    # first 512-byte border at or after the known header end.  Neither path
    # cuts before header_end or discards the complete prefix before the start.
    explicit_vga_start = vga_start is not None
    effective_justification = (
        vga_start_justification
        if explicit_vga_start
        else AUTOMATIC_VGA_START_JUSTIFICATION
    )
    if vga_start is None and vga_start_justification is not None:
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            requested_cut=requested,
            reasons=("vga_start_justification requires vga_start",),
            explicit=requested is not None,
        )
    if explicit_vga_start:
        if (
            not isinstance(vga_start, int)
            or isinstance(vga_start, bool)
            or not isinstance(vga_start_justification, str)
            or not vga_start_justification.strip()
        ):
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("vga_start requires an integer and non-empty structural justification",),
                explicit=requested is not None,
            )
        if vga_start < header_end or vga_start > legacy.end:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("vga_start must preserve all known headers and lie within the legacy image",),
                explicit=requested is not None,
            )
        effective_start = vga_start
    else:
        effective_start = (
            (header_end + CUT_ALIGNMENT - 1) // CUT_ALIGNMENT
        ) * CUT_ALIGNMENT
        if effective_start > legacy.end:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("computed VGA start lies beyond the legacy PCI image",),
                explicit=requested is not None,
            )

    first_header_reference = graph.first_reference_after(header_end)
    if (
        not explicit_vga_start
        and first_header_reference is not None
        and effective_start > first_header_reference
    ):
        # Automatic stripping covers the documented VGA region before the
        # first required post-header ATOM structure.  If that region has no
        # aligned start left, do not skip required structures and cut later
        # padding or tables instead.
        effective_preamble = rom.Span(legacy.start, effective_start, "legacy-preamble")
        return _base_plan(
            graph,
            status=STATUS_NO_CUT,
            preamble_span=effective_preamble,
            vga_start=effective_start,
            vga_start_justification=effective_justification,
            first_reference_offset=first_header_reference,
            warnings=(
                "no 512-byte-aligned cut remains before the first required "
                "post-header structure",
            ),
        )

    # A reference which straddles the effective start cannot be preserved by
    # simply cutting at that offset.  The entry-point target is the sole
    # exception, and only for its own target span, never for its source field.
    for reference in graph.references:
        for span in reference.protected_spans:
            if not (span.start < effective_start < span.end):
                continue
            is_entry_target_exception = (
                reference.kind == "x86-initialization-entry-point"
                and reference.exception == EFI_ONLY_INIT_EXCEPTION
                and span.start == reference.span.start
                and span.end == reference.span.end
            )
            if not is_entry_target_exception:
                return _base_plan(
                    graph,
                    status=STATUS_UNSUPPORTED,
                    requested_cut=requested,
                    reasons=(
                        f"reference {reference.name} straddles effective VGA start "
                        f"0x{effective_start:x}",
                    ),
                    explicit=requested is not None,
                )

    if explicit_vga_start:
        if first_header_reference is not None and effective_start > first_header_reference:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("vga_start follows the first header-referenced structure",),
                explicit=requested is not None,
            )

    if requested is not None:
        if requested.start < effective_start:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("explicit cut must start at or after the justified VGA start",),
                explicit=True,
            )
        if requested.start < legacy.start or requested.end > legacy.end:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("explicit cut must lie within the legacy PCI image",),
                explicit=True,
            )
        if requested.start >= requested.end:
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=("explicit cut must have positive length",),
                explicit=True,
            )
        validation = validate_cut(graph, requested)
        if not validation.ok:
            reasons = [issue.reason for issue in validation.blocked_issues]
            reasons.extend(validation.reasons)
            return _base_plan(
                graph,
                status=STATUS_UNSUPPORTED,
                requested_cut=requested,
                reasons=tuple(reasons),
                explicit=True,
            )
        approved = rom.Span(requested.start, requested.end, "vga-cut")
        effective_preamble = rom.Span(legacy.start, effective_start, "legacy-preamble")
        warnings = []
        if requested.length % CUT_ALIGNMENT:
            warnings.append("explicit arbitrary-byte cut requires Phase 3 padding")
        for reference in validation.allowed_stale:
            warnings.append(f"allowed stale reference: {reference.name}: {reference.exception}")
        return _base_plan(
            graph,
            status=STATUS_PLANNED,
            cut=approved,
            requested_cut=requested,
            preamble_span=effective_preamble,
            vga_start=effective_start,
            vga_start_justification=effective_justification,
            warnings=tuple(warnings),
            explicit=True,
        )

    # Use the computed or explicitly justified start.  The first applicable
    # reference at/after that start and the legacy image end bound the cut;
    # the complete prefix before the start remains preserved.
    first_reference = graph.first_reference_after(effective_start)
    boundary = legacy.end if first_reference is None else min(first_reference, legacy.end)
    if boundary < effective_start:
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            first_reference_offset=first_reference,
            reasons=("first referenced structure overlaps the justified VGA start",),
        )
    # Use the complete safe byte span.  A 512-byte length is only a
    # regression/convenience case, never a requirement for automatic plans.
    cut_length = boundary - effective_start
    effective_preamble = rom.Span(legacy.start, effective_start, "legacy-preamble")
    if cut_length <= 0:
        return _base_plan(
            graph,
            status=STATUS_NO_CUT,
            preamble_span=effective_preamble,
            vga_start=effective_start,
            vga_start_justification=effective_justification,
            first_reference_offset=first_reference,
        )
    proposed = rom.Span(effective_start, effective_start + cut_length, "vga-cut")
    validation = validate_cut(graph, proposed)
    if not validation.ok:
        reasons = [issue.reason for issue in validation.blocked_issues]
        reasons.extend(validation.reasons)
        return _base_plan(
            graph,
            status=STATUS_UNSUPPORTED,
            requested_cut=proposed,
            first_reference_offset=first_reference,
            reasons=tuple(reasons),
        )
    warnings = [
        f"allowed stale reference: {reference.name}: {reference.exception}"
        for reference in validation.allowed_stale
    ]
    return _base_plan(
        graph,
        status=STATUS_PLANNED,
        cut=proposed,
        requested_cut=proposed,
        preamble_span=effective_preamble,
        vga_start=effective_start,
        vga_start_justification=effective_justification,
        first_reference_offset=first_reference,
        warnings=tuple(warnings),
    )


def plan_cut(
    data: object,
    start: int,
    end: int,
    *,
    parsed: Optional[rom.RomParseResult] = None,
    rom_start: int = 0,
    limit: Optional[int] = None,
    vga_start: Optional[int] = None,
    vga_start_justification: Optional[str] = None,
) -> LayoutPlan:
    """Validate an explicit cut from a computed or justified VGA start."""

    return plan_layout(
        data,
        cut=(start, end),
        parsed=parsed,
        start=rom_start,
        limit=limit,
        vga_start=vga_start,
        vga_start_justification=vga_start_justification,
    )


# Readable aliases for callers which use ROM/layout terminology.
plan_rom = plan_layout
plan = plan_layout


__all__ = [
    "CUT_ALIGNMENT",
    "AUTOMATIC_VGA_START_JUSTIFICATION",
    "EFI_ONLY_INIT_EXCEPTION",
    "STATUS_PLANNED",
    "STATUS_NO_CUT",
    "STATUS_UNSUPPORTED",
    "Reference",
    "CutIssue",
    "CutValidation",
    "ReferenceGraph",
    "LayoutPlan",
    "build_reference_graph",
    "validate_cut",
    "plan_layout",
    "plan_cut",
    "plan_rom",
    "plan",
]
