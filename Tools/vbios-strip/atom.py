"""Bounds-checked ATOM ROM-header and master-table parsing.

The parser handles the common ATOM table header, the revision 1/2 ROM header
prefix, and proven master-list layouts consisting of a common header followed
by USHORT table offsets. Nested payloads are checked for known relocation
semantics. All returned offsets are absolute
input offsets; raw pointer values and their base are retained separately for
later relocation planning.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import AbstractSet, Optional, Tuple, Iterable

try:  # Support both package-style and direct imports from this directory.
    from . import atom_payload
    from .rom import (
        PCIR_SIGNATURE,
        FieldSpan,
        ParseError,
        Span,
        UnsupportedFormat,
    )
except ImportError:  # pragma: no cover - exercised by direct test imports
    import atom_payload
    from rom import (
        PCIR_SIGNATURE,
        FieldSpan,
        ParseError,
        Span,
        UnsupportedFormat,
    )


ATOM_SIGNATURE = b"ATOM"
ATOM_COMMON_HEADER_SIZE = 0x04
ATOM_ROM_HEADER_BASE_SIZE = 0x24
ATOM_ROM_HEADER_REVISION_2_SIZE = 0x28
ATOM_MASTER_LIST_HEADER_SIZE = ATOM_COMMON_HEADER_SIZE
ATOM_MASTER_ENTRY_SIZE = 2
_SUPPORTED_ROM_FORMAT_REVISIONS = frozenset((1, 2))
# Revisions 1 and 2 of the USHORT master-list container are supported.
# RX5500XT supplied read-only validation for revision 2, content revision 1.
# Nested table revisions are validated separately.
_SUPPORTED_MASTER_FORMAT_REVISIONS = frozenset((1, 2))

# Exception aliases keep the two parser modules pleasant to use together.
AtomParseError = ParseError
UnsupportedAtomFormat = UnsupportedFormat


@dataclass(frozen=True)
class AtomCommonHeader:
    """The common prefix and declared extent of an ATOM ROM or table."""

    offset: int
    structure_size: int
    format_revision: int
    content_revision: int
    span: Span
    size_field: FieldSpan
    format_revision_field: FieldSpan
    content_revision_field: FieldSpan

    @property
    def version(self) -> Tuple[int, int]:
        return (self.format_revision, self.content_revision)


@dataclass(frozen=True)
class AtomPointerReference:
    """A raw ATOM pointer and its resolved target, if it is present."""

    name: str
    kind: str
    location: FieldSpan
    raw_offset: int
    target_offset: Optional[int]
    base: int

    @property
    def present(self) -> bool:
        return self.target_offset is not None


@dataclass(frozen=True)
class AtomRomHeader:
    """Parsed ATOM ROM header and its structural pointer fields."""

    offset: int
    structure_size: int
    format_revision: int
    content_revision: int
    span: Span
    common: AtomCommonHeader
    pci_info_offset: int
    pci_info_location: FieldSpan
    command_table_offset: int
    command_table_location: FieldSpan
    data_table_offset: int
    data_table_location: FieldSpan
    extended_function_code: int
    reserved: int
    rom_base: int
    pci_info_target: int
    command_table_target: Optional[int]
    data_table_target: Optional[int]
    pointer_references: Tuple[AtomPointerReference, ...]
    extension_span: Optional[Span] = None
    image_span: Optional[Span] = None

    @property
    def version(self) -> Tuple[int, int]:
        return (self.format_revision, self.content_revision)

    @property
    def command_master_offset(self) -> int:
        return self.command_table_offset

    @property
    def data_master_offset(self) -> int:
        return self.data_table_offset

    @property
    def command_master_target(self) -> Optional[int]:
        return self.command_table_target

    @property
    def data_master_target(self) -> Optional[int]:
        return self.data_table_target

    @property
    def command_master_location(self) -> FieldSpan:
        return self.command_table_location

    @property
    def data_master_location(self) -> FieldSpan:
        return self.data_table_location


@dataclass(frozen=True)
class AtomTableReference:
    """One non-null USHORT offset reference in a master list.

    ``length`` and ``length_location`` remain as optional compatibility fields
    but are always ``None`` for the proven USHORT layout.  ``target_span``
    covers the complete declared ``usStructureSize`` byte range.  This protects
    the declared table extent; it does not prove table-specific bytecode or
    pointer semantics.  ``supported`` describes that content, which remains
    unsupported unless a layout is proven.
    """

    kind: str
    index: int
    offset: int
    target_offset: int
    length: Optional[int]
    pointer_location: FieldSpan
    length_location: Optional[FieldSpan]
    target_span: Span
    header: AtomCommonHeader
    format_revision: int
    content_revision: int
    supported: bool = True
    unsupported_reason: Optional[str] = None

    @property
    def version(self) -> Tuple[int, int]:
        return (self.format_revision, self.content_revision)


# Descriptive alias for layout code that calls these nested references.
AtomNestedReference = AtomTableReference


@dataclass(frozen=True)
class AtomMasterTable:
    """Parsed master list; ``table_count`` includes null slots.

    ``entries`` contains only non-null references, while ``null_indices``
    records the zero USHORT slots.  ``entry_size`` is the fixed width of two
    bytes and is never read from the input.
    """

    kind: str
    offset: int
    structure_size: int
    format_revision: int
    content_revision: int
    table_count: int
    # Fixed USHORT width; never read from the input.
    entry_size: int
    span: Span
    common: AtomCommonHeader
    entries_span: Span
    entries: Tuple[AtomTableReference, ...]
    # Zero USHORT slots are valid empty entries and are not dereferenced.
    null_indices: Tuple[int, ...] = ()

    @property
    def version(self) -> Tuple[int, int]:
        return (self.format_revision, self.content_revision)

    @property
    def references(self) -> Tuple[AtomTableReference, ...]:
        return self.entries

    @property
    def tables(self) -> Tuple[AtomTableReference, ...]:
        return self.entries


@dataclass(frozen=True)
class AtomParseResult:
    """ATOM ROM header, command/data master lists, and nested revision metadata."""

    header: AtomRomHeader
    command_master: Optional[AtomMasterTable]
    data_master: Optional[AtomMasterTable]
    references: Tuple[AtomTableReference, ...]
    rom_base: int
    image_span: Optional[Span] = None

    @property
    def master_tables(self) -> Tuple[AtomMasterTable, ...]:
        return tuple(
            table for table in (self.command_master, self.data_master) if table is not None
        )

    @property
    def atom_header(self) -> AtomRomHeader:
        return self.header

    @property
    def unsupported_reasons(self) -> Tuple[str, ...]:
        """Reasons for nested references whose contents are not supported."""

        return tuple(
            f"{reference.kind} table {reference.index}: {reference.unsupported_reason}"
            for reference in self.references
            if reference.unsupported_reason is not None
        )


class _Reader:
    def __init__(self, data: object, limit: Optional[int] = None) -> None:
        if isinstance(data, memoryview):
            data = data.tobytes()
        elif isinstance(data, (bytes, bytearray)):
            data = bytes(data)
        else:
            raise TypeError("ATOM input must be bytes, bytearray, or memoryview")
        self.data = data
        if limit is None:
            limit = len(data)
        if not isinstance(limit, int) or limit < 0 or limit > len(data):
            raise ParseError("invalid ATOM parsing limit")
        self.limit = limit

    def check(self, offset: int, size: int, what: str, boundary: Optional[int] = None) -> None:
        end = self.limit if boundary is None else min(boundary, self.limit)
        if offset < 0 or size < 0 or offset > end or size > end - offset:
            available = max(0, end - offset) if offset >= 0 else 0
            raise ParseError(
                f"truncated {what}: need {size} byte(s), only {available} available",
                offset,
            )

    def u8(self, offset: int, what: str = "byte", boundary: Optional[int] = None) -> int:
        self.check(offset, 1, what, boundary)
        return self.data[offset]

    def u16(self, offset: int, what: str = "16-bit field", boundary: Optional[int] = None) -> int:
        self.check(offset, 2, what, boundary)
        return struct.unpack_from("<H", self.data, offset)[0]


def _normalize_image_span(image_span: object, limit: int) -> Optional[Span]:
    if image_span is None:
        return None
    if isinstance(image_span, Span):
        span = image_span
    elif isinstance(image_span, (tuple, list)) and len(image_span) == 2:
        span = Span(int(image_span[0]), int(image_span[1]), "atom-image")
    else:
        raise TypeError("image_span must be a Span or a (start, end) pair")
    if span.start < 0 or span.end > limit or span.end < span.start:
        raise ParseError("ATOM image span is outside the input")
    return span


def _boundary(reader: _Reader, image_span: Optional[Span]) -> int:
    return reader.limit if image_span is None else min(reader.limit, image_span.end)


def _parse_common(
    reader: _Reader, offset: int, *, boundary: Optional[int] = None
) -> AtomCommonHeader:
    end = reader.limit if boundary is None else min(boundary, reader.limit)
    reader.check(offset, ATOM_COMMON_HEADER_SIZE, "ATOM common header", end)
    structure_size = reader.u16(offset, "ATOM structure size", end)
    if structure_size < ATOM_COMMON_HEADER_SIZE:
        raise ParseError("ATOM structure size is smaller than its common header", offset)
    reader.check(offset, structure_size, "ATOM structure", end)
    format_revision = reader.u8(offset + 2, "ATOM table format revision", end)
    content_revision = reader.u8(offset + 3, "ATOM table content revision", end)
    return AtomCommonHeader(
        offset=offset,
        structure_size=structure_size,
        format_revision=format_revision,
        content_revision=content_revision,
        span=Span(offset, offset + structure_size, "atom-common-header"),
        size_field=FieldSpan(offset, 2),
        format_revision_field=FieldSpan(offset + 2, 1),
        content_revision_field=FieldSpan(offset + 3, 1),
    )


def parse_common_header(
    data: object, offset: int, *, limit: Optional[int] = None
) -> AtomCommonHeader:
    """Parse an ATOM common header without interpreting its contents."""

    return _parse_common(_Reader(data, limit), offset)


def _resolve_pointer(
    reader: _Reader,
    raw_offset: int,
    *,
    base: int,
    image_span: Optional[Span],
    field_offset: int,
    name: str,
    allow_zero: bool,
    minimum_size: int = 4,
) -> Optional[int]:
    if raw_offset == 0:
        if allow_zero:
            return None
        raise ParseError(f"ATOM {name} pointer is zero", field_offset)
    target = base + raw_offset
    boundary = _boundary(reader, image_span)
    if target < 0 or target + minimum_size > boundary:
        raise ParseError(f"ATOM {name} pointer is out of bounds", field_offset)
    if image_span is not None and target < image_span.start:
        raise ParseError(f"ATOM {name} pointer precedes its image", field_offset)
    reader.check(target, minimum_size, f"ATOM {name} target", boundary)
    return target


def _parse_rom_header(
    reader: _Reader,
    offset: int,
    *,
    rom_base: int,
    image_span: Optional[Span],
) -> AtomRomHeader:
    if rom_base < 0:
        raise ParseError("ATOM pointer base cannot be negative", offset)
    boundary = _boundary(reader, image_span)
    common = _parse_common(reader, offset, boundary=boundary)
    if common.format_revision not in _SUPPORTED_ROM_FORMAT_REVISIONS:
        raise UnsupportedFormat(
            f"unsupported ATOM ROM header format revision 0x{common.format_revision:02x}",
            offset + 2,
        )
    if common.structure_size < ATOM_ROM_HEADER_BASE_SIZE:
        raise ParseError(
            f"ATOM ROM header structure is truncated: declared size "
            f"0x{common.structure_size:x} is below 0x{ATOM_ROM_HEADER_BASE_SIZE:x}",
            offset,
        )
    expected_size = (
        ATOM_ROM_HEADER_BASE_SIZE
        if common.format_revision == 1
        else ATOM_ROM_HEADER_REVISION_2_SIZE
    )
    if common.structure_size != expected_size:
        raise UnsupportedFormat(
            f"unsupported ATOM ROM header size 0x{common.structure_size:x} "
            f"for format revision {common.format_revision}",
            offset,
        )
    if reader.data[offset + 4 : offset + 8] != ATOM_SIGNATURE:
        raise ParseError("invalid ATOM ROM header signature", offset + 4)

    # These are the fixed fields in the common revision 1/2 prefix.  The
    # revision 2 extension is retained but never interpreted here.
    pci_info_offset = reader.u16(offset + 0x1C, "ATOM PCI-info pointer", boundary)
    command_table_offset = reader.u16(
        offset + 0x1E, "ATOM command-master pointer", boundary
    )
    data_table_offset = reader.u16(offset + 0x20, "ATOM data-master pointer", boundary)
    extended_function_code = reader.u8(offset + 0x22, "ATOM extended function code", boundary)
    reserved = reader.u8(offset + 0x23, "ATOM reserved header byte", boundary)

    pci_info_location = FieldSpan(offset + 0x1C, 2)
    command_table_location = FieldSpan(offset + 0x1E, 2)
    data_table_location = FieldSpan(offset + 0x20, 2)
    pci_info_target = _resolve_pointer(
        reader,
        pci_info_offset,
        base=rom_base,
        image_span=image_span,
        field_offset=pci_info_location.offset,
        name="PCI-info",
        allow_zero=False,
    )
    command_table_target = _resolve_pointer(
        reader,
        command_table_offset,
        base=rom_base,
        image_span=image_span,
        field_offset=command_table_location.offset,
        name="command-master",
        allow_zero=True,
    )
    data_table_target = _resolve_pointer(
        reader,
        data_table_offset,
        base=rom_base,
        image_span=image_span,
        field_offset=data_table_location.offset,
        name="data-master",
        allow_zero=True,
    )
    # pci_info_target is known to be present because allow_zero=False.
    assert pci_info_target is not None

    references = (
        AtomPointerReference(
            "pci_info", "pci-info", pci_info_location, pci_info_offset, pci_info_target, rom_base
        ),
        AtomPointerReference(
            "command_master",
            "command-master",
            command_table_location,
            command_table_offset,
            command_table_target,
            rom_base,
        ),
        AtomPointerReference(
            "data_master",
            "data-master",
            data_table_location,
            data_table_offset,
            data_table_target,
            rom_base,
        ),
    )
    extension_span = None
    if common.structure_size > ATOM_ROM_HEADER_BASE_SIZE:
        extension_span = Span(
            offset + ATOM_ROM_HEADER_BASE_SIZE,
            offset + common.structure_size,
            "atom-rom-header-extension",
        )
    return AtomRomHeader(
        offset=offset,
        structure_size=common.structure_size,
        format_revision=common.format_revision,
        content_revision=common.content_revision,
        span=Span(offset, offset + common.structure_size, "atom-rom-header"),
        common=common,
        pci_info_offset=pci_info_offset,
        pci_info_location=pci_info_location,
        command_table_offset=command_table_offset,
        command_table_location=command_table_location,
        data_table_offset=data_table_offset,
        data_table_location=data_table_location,
        extended_function_code=extended_function_code,
        reserved=reserved,
        rom_base=rom_base,
        pci_info_target=pci_info_target,
        command_table_target=command_table_target,
        data_table_target=data_table_target,
        pointer_references=references,
        extension_span=extension_span,
        image_span=image_span,
    )


def parse_atom_header(
    data: object,
    offset: int,
    *,
    rom_base: int = 0,
    image_span: object = None,
    limit: Optional[int] = None,
) -> AtomRomHeader:
    """Parse one ATOM ROM header at an absolute input offset."""

    reader = _Reader(data, limit)
    span = _normalize_image_span(image_span, reader.limit)
    return _parse_rom_header(reader, offset, rom_base=rom_base, image_span=span)


def _parse_master(
    reader: _Reader,
    offset: int,
    *,
    kind: str,
    rom_base: int,
    image_span: Optional[Span],
    data_indices: AbstractSet[int] = frozenset(),
) -> AtomMasterTable:
    if kind not in ("command", "data"):
        raise ValueError("ATOM master-table kind must be 'command' or 'data'")
    if rom_base < 0:
        raise ParseError("ATOM pointer base cannot be negative", offset)
    boundary = _boundary(reader, image_span)
    common = _parse_common(reader, offset, boundary=boundary)
    if common.format_revision not in _SUPPORTED_MASTER_FORMAT_REVISIONS:
        raise UnsupportedFormat(
            f"unsupported ATOM {kind} master-list format revision "
            f"0x{common.format_revision:02x}",
            offset + 2,
        )

    # Command and data master containers use a four-byte common header
    # followed by USHORT offsets.  The declared structure size, not bytes at
    # +4/+5, determines the number of entries.  Nested table contents remain
    # separately revision-gated below.
    payload_size = common.structure_size - ATOM_MASTER_LIST_HEADER_SIZE
    if payload_size < 0 or payload_size % ATOM_MASTER_ENTRY_SIZE:
        raise ParseError(
            f"ATOM {kind} master-list payload is not a whole USHORT array",
            offset,
        )
    table_count = payload_size // ATOM_MASTER_ENTRY_SIZE
    entries = []
    null_indices = []
    for index in range(table_count):
        entry_offset = offset + ATOM_MASTER_LIST_HEADER_SIZE + index * ATOM_MASTER_ENTRY_SIZE
        raw_offset = reader.u16(entry_offset, "ATOM nested table offset", boundary)
        if raw_offset == 0:
            null_indices.append(index)
            continue
        target = _resolve_pointer(
            reader,
            raw_offset,
            base=rom_base,
            image_span=image_span,
            field_offset=entry_offset,
            name=f"{kind} nested-table",
            allow_zero=False,
        )
        assert target is not None
        nested_header = _parse_common(reader, target, boundary=boundary)
        payload = reader.data[target : nested_header.span.end]
        version = nested_header.version
        reason = None
        try:
            if len(payload) == ATOM_COMMON_HEADER_SIZE:
                raise atom_payload.UnsupportedPayload("common header only")
            if kind == "command":
                atom_payload.validate_command(payload, version, table_count, data_indices)
            else:
                atom_payload.validate_data(payload, index, version)
        except atom_payload.UnsupportedPayload as exc:
            reason = (
                "unsupported nested ATOM table content revision "
                f"format=0x{version[0]:02x}, content=0x{version[1]:02x}; "
                f"{exc}; table-specific layout not proven"
            )
        entries.append(
            AtomTableReference(
                kind=kind,
                index=index,
                offset=raw_offset,
                target_offset=target,
                # No table-length field exists in this master-list layout.
                length=None,
                pointer_location=FieldSpan(entry_offset, 2),
                length_location=None,
                # Use the declared structure size as the protected extent.
                target_span=Span(
                    target,
                    target + nested_header.structure_size,
                    f"atom-{kind}-table-header",
                ),
                header=nested_header,
                format_revision=nested_header.format_revision,
                content_revision=nested_header.content_revision,
                supported=reason is None,
                unsupported_reason=reason,
            )
        )

    return AtomMasterTable(
        kind=kind,
        offset=offset,
        structure_size=common.structure_size,
        format_revision=common.format_revision,
        content_revision=common.content_revision,
        table_count=table_count,
        entry_size=ATOM_MASTER_ENTRY_SIZE,
        span=Span(offset, offset + common.structure_size, f"atom-{kind}-master-list"),
        common=common,
        entries_span=Span(
            offset + ATOM_MASTER_LIST_HEADER_SIZE,
            offset + common.structure_size,
            "atom-master-entries",
        ),
        entries=tuple(entries),
        null_indices=tuple(null_indices),
    )


def parse_master_table(
    data: object,
    offset: int,
    *,
    kind: str = "command",
    rom_base: int = 0,
    image_span: object = None,
    limit: Optional[int] = None,
) -> AtomMasterTable:
    """Parse a command or data USHORT master list.

    Both container kinds use the same bounds-checked layout.  Nested table
    declared extents are retained. Data-slot-dependent commands require
    parsing both masters with :func:`parse_atom_rom`.
    """

    reader = _Reader(data, limit)
    span = _normalize_image_span(image_span, reader.limit)
    return _parse_master(
        reader, offset, kind=kind, rom_base=rom_base, image_span=span
    )


# Explicit alias used in planning code.
parse_atom_master_table = parse_master_table


def _pci_back_reference_is_valid(
    reader: _Reader,
    header: AtomRomHeader,
    *,
    image_span: Span,
    known_pci_offsets: Tuple[int, ...],
) -> bool:
    target = header.pci_info_target
    if target is None:
        return False
    if known_pci_offsets:
        return target in known_pci_offsets
    if target + len(PCIR_SIGNATURE) > image_span.end:
        return False
    return reader.data[target : target + len(PCIR_SIGNATURE)] == PCIR_SIGNATURE


def discover_atom_headers(
    data: object,
    *,
    image_span: object = None,
    rom_base: int = 0,
    known_pci_offsets: Iterable[int] = (),
    limit: Optional[int] = None,
    strict: bool = False,
) -> Tuple[AtomRomHeader, ...]:
    """Find unambiguous ATOM headers by signature and PCIR back-reference.

    Discovery never treats a bare ``ATOM`` string as sufficient.  A candidate
    must have a valid declared header and either point to a supplied PCIR
    offset or point to a PCIR signature.  With ``strict=True``, a plausible
    but malformed candidate is reported instead of being silently skipped.
    """

    reader = _Reader(data, limit)
    span = _normalize_image_span(image_span, reader.limit) or Span(0, reader.limit, "atom-image")
    known = tuple(known_pci_offsets)
    valid = []
    errors = []
    # A non-zero image base is the normal standalone-image interpretation.
    # Also try absolute-ROM-base pointers when they provide a different,
    # independently validated interpretation; ambiguity is rejected below.
    bases = [rom_base]
    if rom_base != 0:
        bases.append(0)
    search = reader.data[span.start : span.end]
    relative = search.find(ATOM_SIGNATURE)
    while relative >= 0:
        signature_offset = span.start + relative
        common_offset = signature_offset - len(ATOM_SIGNATURE)
        relative = search.find(ATOM_SIGNATURE, relative + 1)
        if common_offset < span.start or signature_offset + 4 > span.end:
            continue
        try:
            common = _parse_common(reader, common_offset, boundary=span.end)
            if common.structure_size < ATOM_ROM_HEADER_BASE_SIZE:
                continue
        except ParseError:
            continue
        candidate_headers = []
        candidate_errors = []
        for base in bases:
            try:
                header = _parse_rom_header(
                    reader, common_offset, rom_base=base, image_span=span
                )
                if not _pci_back_reference_is_valid(
                    reader, header, image_span=span, known_pci_offsets=known
                ):
                    continue
                candidate_headers.append(header)
            except ParseError as exc:
                candidate_errors.append(exc)
        if len(candidate_headers) > 1:
            # Different bases resolving to different PCIR targets are not a
            # safe basis for relocation decisions.
            targets = {header.pci_info_target for header in candidate_headers}
            if len(targets) > 1:
                errors.extend(
                    UnsupportedFormat("ambiguous ATOM pointer base", common_offset)
                    for _ in candidate_headers
                )
                continue
            candidate_headers = candidate_headers[:1]
        if candidate_headers:
            valid.extend(candidate_headers)
        elif candidate_errors and common.format_revision in _SUPPORTED_ROM_FORMAT_REVISIONS:
            errors.extend(candidate_errors)
        elif common.format_revision not in _SUPPORTED_ROM_FORMAT_REVISIONS:
            errors.append(
                UnsupportedFormat(
                    f"unsupported ATOM ROM header format revision "
                    f"0x{common.format_revision:02x}",
                    common_offset + 2,
                )
            )
    if strict and not valid and errors:
        raise errors[0]
    return tuple(valid)


def parse_atom_rom(
    data: object,
    header_offset: Optional[int] = None,
    *,
    rom_base: int = 0,
    image_span: object = None,
    known_pci_offsets: Iterable[int] = (),
    limit: Optional[int] = None,
) -> AtomParseResult:
    """Parse an ATOM ROM header and both USHORT master lists.

    If ``header_offset`` is omitted, exactly one structurally validated header
    must be discovered.  Zero command/data pointers mean that the corresponding
    master list is absent. Nested payloads are validated without executing them.
    """

    reader = _Reader(data, limit)
    span = _normalize_image_span(image_span, reader.limit)
    if header_offset is None:
        headers = discover_atom_headers(
            reader.data,
            image_span=span,
            rom_base=rom_base,
            known_pci_offsets=known_pci_offsets,
            limit=reader.limit,
            strict=True,
        )
        if not headers:
            raise ParseError("no valid ATOM ROM header found")
        if len(headers) != 1:
            raise UnsupportedFormat("multiple plausible ATOM ROM headers", headers[0].offset)
        header = headers[0]
        header_offset = header.offset
        rom_base = header.rom_base
    header = _parse_rom_header(
        reader, header_offset, rom_base=rom_base, image_span=span
    )
    command_master = None
    data_master = None
    if (
        header.command_table_target is not None
        and header.data_table_target == header.command_table_target
    ):
        raise UnsupportedFormat("ATOM command and data masters share one offset", header_offset)
    if header.data_table_target is not None:
        data_master = _parse_master(
            reader,
            header.data_table_target,
            kind="data",
            rom_base=rom_base,
            image_span=span,
        )
    if header.command_table_target is not None:
        data_indices = frozenset(entry.index for entry in data_master.entries) if data_master else frozenset()
        command_master = _parse_master(
            reader,
            header.command_table_target,
            kind="command",
            rom_base=rom_base,
            image_span=span,
            data_indices=data_indices,
        )
    references = tuple(
        reference
        for master in (command_master, data_master)
        if master is not None
        for reference in master.entries
    )
    return AtomParseResult(
        header=header,
        command_master=command_master,
        data_master=data_master,
        references=references,
        rom_base=rom_base,
        image_span=span,
    )


# Short alias for callers that use the module name as the operation.
parse_atom = parse_atom_rom


__all__ = [
    "ATOM_SIGNATURE",
    "ATOM_COMMON_HEADER_SIZE",
    "ATOM_ROM_HEADER_BASE_SIZE",
    "ATOM_ROM_HEADER_REVISION_2_SIZE",
    "AtomParseError",
    "UnsupportedAtomFormat",
    "AtomCommonHeader",
    "AtomPointerReference",
    "AtomRomHeader",
    "AtomTableReference",
    "AtomNestedReference",
    "AtomMasterTable",
    "AtomParseResult",
    "parse_common_header",
    "parse_atom_header",
    "parse_master_table",
    "parse_atom_master_table",
    "discover_atom_headers",
    "parse_atom_rom",
    "parse_atom",
]
