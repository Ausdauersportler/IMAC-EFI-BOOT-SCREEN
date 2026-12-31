"""Bounds-checked PCI option-ROM and PCIR structure parsing.

This module deliberately parses structures, not file names or device-specific
profiles.  Offsets in the returned objects are absolute offsets in the supplied
byte string.  The module is read-only; it never changes the input buffer.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import struct
from typing import Optional, Tuple


PCI_ROM_SIGNATURE = b"\x55\xaa"
PCIR_SIGNATURE = b"PCIR"
PCI_ROM_HEADER_SIZE = 0x1A
PCIR_BASE_SIZE = 0x16
PCIR_STANDARD_SIZE = 0x18
PCIR_REVISION_3_SIZE = 0x1C
PCI_IMAGE_UNIT = 0x200
TRAILING_FIXED_OFFSET_LIMIT = 0x40000

# Code types are part of the PCI structure, rather than a card classification.
_CODE_TYPE_NAMES = {
    0: "x86",
    1: "open-firmware",
    2: "pa-risc",
    3: "efi",
}
_SUPPORTED_PCIR_REVISIONS = frozenset((0, 1, 2, 3))


class ParseError(ValueError):
    """A malformed, truncated, or unsupported input structure.

    ``offset`` is the absolute input offset associated with the error, when
    one is known.  UnsupportedFormat is a ParseError so callers can handle all
    refusals uniformly while still distinguishing unsupported formats.
    """

    def __init__(self, message: str, offset: Optional[int] = None) -> None:
        self.offset = offset
        if offset is not None:
            message = f"{message} (offset 0x{offset:x})"
        super().__init__(message)


class UnsupportedFormat(ParseError):
    """The input uses a structure revision or code type not supported here."""


# Descriptive aliases for callers that prefer ROM-specific exception names.
RomParseError = ParseError
UnsupportedRomFormat = UnsupportedFormat


@dataclass(frozen=True)
class Span:
    """A half-open byte span: ``[start, end)``."""

    start: int
    end: int
    kind: str = "data"

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("invalid span bounds")

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class FieldSpan:
    """Location and width of a field in the input byte string."""

    offset: int
    size: int

    def __post_init__(self) -> None:
        if self.offset < 0 or self.size < 0:
            raise ValueError("invalid field bounds")

    @property
    def end(self) -> int:
        return self.offset + self.size


@dataclass(frozen=True)
class TrailingSpan:
    """A trailing suffix and the part whose offsets must remain fixed.

    ``end`` is the end of the complete suffix.  ``fixed_end`` is the exclusive
    end of the portion covered by the Phase 3 fixed-offset requirement (the
    0x40000 boundary).  Thus callers can preserve the complete suffix while
    knowing exactly which bytes have a fixed-offset constraint.
    """

    start: int
    end: int
    fixed_end: int
    kind: str = "trailing"
    fixed_offset: bool = True
    source: str = "after-last-efi-image"

    @property
    def length(self) -> int:
        return self.end - self.start

    @property
    def fixed_length(self) -> int:
        return max(0, self.fixed_end - self.start)

    @property
    def fixed_span(self) -> Span:
        return Span(self.start, self.fixed_end, "preserved-trailing")


# A name that reads well in layout-planning code.
PreservedSpan = TrailingSpan


@dataclass(frozen=True)
class PcirHeader:
    """Parsed PCI data structure and locations of fields used for layout."""

    offset: int
    length: int
    revision: int
    image_length_units: int
    code_type: int
    indicator: int
    is_last: bool
    span: Span
    length_field: FieldSpan
    pcir_length_field: FieldSpan
    revision_field: FieldSpan
    image_length_field: FieldSpan
    code_type_field: FieldSpan
    indicator_field: FieldSpan
    extension_span: Optional[Span] = None
    device_list_offset: Optional[int] = None
    device_list_field: Optional[FieldSpan] = None
    device_list_target: Optional[int] = None
    max_runtime_image_length: Optional[int] = None
    max_runtime_image_length_field: Optional[FieldSpan] = None
    configuration_utility_offset: Optional[int] = None
    configuration_utility_field: Optional[FieldSpan] = None
    dmtf_clp_entry_point_offset: Optional[int] = None
    dmtf_clp_entry_point_field: Optional[FieldSpan] = None

    @property
    def image_length(self) -> int:
        """Declared image length in bytes."""

        return self.image_length_units * PCI_IMAGE_UNIT

    @property
    def kind(self) -> str:
        return _CODE_TYPE_NAMES.get(self.code_type, "unsupported")

    @property
    def is_efi(self) -> bool:
        return self.code_type == 3


@dataclass(frozen=True)
class PciImage:
    """One PCI option-ROM image in a chain."""

    index: int
    start: int
    end: int
    pcir: PcirHeader
    header_span: Span
    image_span: Span

    @property
    def declared_length(self) -> int:
        return self.end - self.start

    @property
    def code_type(self) -> int:
        return self.pcir.code_type

    @property
    def kind(self) -> str:
        return self.pcir.kind

    @property
    def is_efi(self) -> bool:
        return self.pcir.is_efi

    @property
    def is_last(self) -> bool:
        return self.pcir.is_last

    @property
    def pci_data_offset(self) -> int:
        """PCIR pointer value relative to this image's start."""

        return self.pcir.offset - self.start

    @property
    def length_field(self) -> FieldSpan:
        """Location of the PCIR image-length field (in 512-byte units)."""

        return self.pcir.image_length_field

    @property
    def length_field_offset(self) -> int:
        return self.pcir.image_length_field.offset

    @property
    def pcir_length_field(self) -> FieldSpan:
        return self.pcir.pcir_length_field


@dataclass(frozen=True)
class RomParseResult:
    """Result of walking a PCI option-ROM chain."""

    data_length: int
    images: Tuple[PciImage, ...]
    trailing_spans: Tuple[TrailingSpan, ...]
    trailing_status: str
    unsupported_reasons: Tuple[str, ...] = ()
    # ATOM results are attached by parse_vbios when that optional facade is
    # used.  Keeping them as objects avoids a module import cycle.
    atom_results: Tuple[object, ...] = ()

    @property
    def length(self) -> int:
        return self.data_length

    @property
    def spans(self) -> Tuple[Span, ...]:
        return tuple(image.image_span for image in self.images)

    @property
    def image_spans(self) -> Tuple[Span, ...]:
        return self.spans

    @property
    def efi_image_end_offsets(self) -> Tuple[int, ...]:
        return tuple(image.end for image in self.images if image.is_efi)

    @property
    def tail_start(self) -> Optional[int]:
        if self.trailing_spans:
            return self.trailing_spans[0].start
        if self.trailing_status == "empty" and self.images and self.images[-1].is_efi:
            return self.images[-1].end
        return None

    @property
    def atom_headers(self) -> Tuple[object, ...]:
        return tuple(result.header for result in self.atom_results)


class _Reader:
    """Small bounds-checked reader used by both public parsing entry points."""

    def __init__(self, data: object, limit: Optional[int] = None) -> None:
        if isinstance(data, memoryview):
            data = data.tobytes()
        elif isinstance(data, (bytes, bytearray)):
            data = bytes(data)
        else:
            raise TypeError("ROM input must be bytes, bytearray, or memoryview")
        self.data = data
        if limit is None:
            limit = len(data)
        if not isinstance(limit, int) or limit < 0 or limit > len(data):
            raise ParseError("invalid ROM parsing limit")
        self.limit = limit

    def check(self, offset: int, size: int, what: str) -> None:
        if offset < 0 or size < 0 or offset > self.limit or size > self.limit - offset:
            available = max(0, self.limit - offset) if offset >= 0 else 0
            raise ParseError(
                f"truncated {what}: need {size} byte(s), only {available} available",
                offset,
            )

    def u8(self, offset: int, what: str = "byte") -> int:
        self.check(offset, 1, what)
        return self.data[offset]

    def u16(self, offset: int, what: str = "16-bit field") -> int:
        self.check(offset, 2, what)
        return struct.unpack_from("<H", self.data, offset)[0]


def _parse_pcir(
    reader: _Reader,
    offset: int,
    *,
    image_start: int = 0,
    image_end: Optional[int] = None,
) -> PcirHeader:
    if image_end is None:
        image_end = reader.limit
    if image_end > reader.limit or image_end < offset:
        raise ParseError("invalid PCI image boundary for PCIR structure", offset)
    if image_start < 0 or offset < image_start:
        raise ParseError("PCIR structure precedes its PCI image", offset)

    # Read the fixed prefix in stages so truncation is reported precisely.
    reader.check(offset, 0x0E, "PCIR fixed prefix")
    if reader.data[offset : offset + 4] != PCIR_SIGNATURE:
        raise ParseError("invalid PCIR signature", offset)
    pcir_length = reader.u16(offset + 0x0A, "PCIR structure length")
    revision = reader.u8(offset + 0x0C, "PCIR revision")
    if revision not in _SUPPORTED_PCIR_REVISIONS:
        raise UnsupportedFormat(
            f"unsupported PCIR structure revision 0x{revision:02x}",
            offset + 0x0C,
        )

    minimum_length = PCIR_REVISION_3_SIZE if revision == 3 else PCIR_STANDARD_SIZE
    if pcir_length < minimum_length:
        raise ParseError(
            f"PCIR structure length 0x{pcir_length:x} is smaller than "
            f"the required 0x{minimum_length:x}",
            offset + 0x0A,
        )
    reader.check(offset, pcir_length, "PCIR structure")
    if offset + pcir_length > image_end:
        raise ParseError("PCIR structure extends beyond its PCI image", offset)

    image_length_units = reader.u16(offset + 0x10, "PCIR image length")
    if image_length_units == 0:
        raise ParseError("PCI image length is zero", offset + 0x10)
    code_type = reader.u8(offset + 0x14, "PCIR code type")
    if code_type not in _CODE_TYPE_NAMES:
        raise UnsupportedFormat(
            f"unsupported PCI option-ROM code type 0x{code_type:02x}",
            offset + 0x14,
        )
    indicator = reader.u8(offset + 0x15, "PCIR image indicator")

    device_list_offset: Optional[int] = None
    device_list_field: Optional[FieldSpan] = None
    device_list_target: Optional[int] = None
    max_runtime_image_length: Optional[int] = None
    max_runtime_image_length_field: Optional[FieldSpan] = None
    configuration_utility_offset: Optional[int] = None
    configuration_utility_field: Optional[FieldSpan] = None
    dmtf_clp_entry_point_offset: Optional[int] = None
    dmtf_clp_entry_point_field: Optional[FieldSpan] = None

    if revision == 3:
        device_list_offset = reader.u16(offset + 0x08, "PCIR device-list pointer")
        device_list_field = FieldSpan(offset + 0x08, 2)
        if device_list_offset:
            device_list_target = offset + device_list_offset
            if device_list_target < 0 or device_list_target + 2 > image_end:
                raise ParseError("PCIR device-list pointer is out of bounds", offset + 0x08)
        max_runtime_image_length = reader.u16(
            offset + 0x16, "PCIR maximum runtime image length"
        )
        max_runtime_image_length_field = FieldSpan(offset + 0x16, 2)
        configuration_utility_offset = reader.u16(
            offset + 0x18, "PCIR configuration utility offset"
        )
        configuration_utility_field = FieldSpan(offset + 0x18, 2)
        dmtf_clp_entry_point_offset = reader.u16(
            offset + 0x1A, "PCIR DMTF CLP entry point"
        )
        dmtf_clp_entry_point_field = FieldSpan(offset + 0x1A, 2)
        known_end = PCIR_REVISION_3_SIZE
    else:
        known_end = PCIR_STANDARD_SIZE

    extension_span = None
    if offset + known_end < offset + pcir_length:
        extension_span = Span(
            offset + known_end,
            offset + pcir_length,
            "pcir-extension",
        )

    return PcirHeader(
        offset=offset,
        length=pcir_length,
        revision=revision,
        image_length_units=image_length_units,
        code_type=code_type,
        indicator=indicator,
        is_last=bool(indicator & 0x80),
        span=Span(offset, offset + pcir_length, "pcir"),
        length_field=FieldSpan(offset + 0x10, 2),
        pcir_length_field=FieldSpan(offset + 0x0A, 2),
        revision_field=FieldSpan(offset + 0x0C, 1),
        image_length_field=FieldSpan(offset + 0x10, 2),
        code_type_field=FieldSpan(offset + 0x14, 1),
        indicator_field=FieldSpan(offset + 0x15, 1),
        extension_span=extension_span,
        device_list_offset=device_list_offset,
        device_list_field=device_list_field,
        device_list_target=device_list_target,
        max_runtime_image_length=max_runtime_image_length,
        max_runtime_image_length_field=max_runtime_image_length_field,
        configuration_utility_offset=configuration_utility_offset,
        configuration_utility_field=configuration_utility_field,
        dmtf_clp_entry_point_offset=dmtf_clp_entry_point_offset,
        dmtf_clp_entry_point_field=dmtf_clp_entry_point_field,
    )


def parse_pcir(
    data: object,
    offset: int,
    *,
    image_start: int = 0,
    image_end: Optional[int] = None,
    limit: Optional[int] = None,
) -> PcirHeader:
    """Parse one PCIR structure at an absolute input offset."""

    return _parse_pcir(
        _Reader(data, limit), offset, image_start=image_start, image_end=image_end
    )


def _parse_pci_image(reader: _Reader, start: int, index: int) -> PciImage:
    reader.check(start, PCI_ROM_HEADER_SIZE, "PCI option-ROM header")
    if reader.data[start : start + 2] != PCI_ROM_SIGNATURE:
        raise ParseError("invalid PCI option-ROM 0x55AA signature", start)

    pci_data_offset = reader.u16(start + 0x18, "PCI data structure pointer")
    if pci_data_offset == 0:
        raise UnsupportedFormat("PCI option-ROM has no PCIR structure", start + 0x18)
    if pci_data_offset < 0x18:
        raise ParseError("PCI data structure pointer overlaps the ROM header", start + 0x18)

    pcir_offset = start + pci_data_offset
    pcir = _parse_pcir(
        reader, pcir_offset, image_start=start, image_end=reader.limit
    )
    image_end = start + pcir.image_length
    if image_end > reader.limit:
        raise ParseError(
            f"truncated PCI image: declared end 0x{image_end:x} exceeds "
            f"input end 0x{reader.limit:x}",
            start,
        )
    if pcir.offset + pcir.length > image_end:
        raise ParseError("PCIR structure lies outside the declared PCI image", pcir.offset)
    if pcir.device_list_target is not None and (
        pcir.device_list_target < start or pcir.device_list_target + 2 > image_end
    ):
        raise ParseError("PCIR device-list pointer lies outside the PCI image", pcir.offset + 0x08)

    return PciImage(
        index=index,
        start=start,
        end=image_end,
        pcir=pcir,
        header_span=Span(start, start + PCI_ROM_HEADER_SIZE, "pci-rom-header"),
        image_span=Span(start, image_end, "pci-image"),
    )


def parse_pci_image(
    data: object,
    start: int = 0,
    *,
    index: int = 0,
    limit: Optional[int] = None,
) -> PciImage:
    """Parse one PCI image, without requiring it to be the last in a chain."""

    return _parse_pci_image(_Reader(data, limit), start, index)


def validate_efi_header(data: object, image: PciImage) -> None:
    """Check the EFI option-ROM wrapper, not its executable contents."""
    reader = _Reader(data, image.end)
    start = image.start
    reader.check(start, PCI_ROM_HEADER_SIZE, "EFI option-ROM header")
    if reader.data[start + 4 : start + 8] != b"\xf1\x0e\x00\x00":
        raise ParseError("invalid EFI signature", start + 4)
    initialization_end = start + reader.u16(start + 2, "EFI initialization size") * PCI_IMAGE_UNIT
    if not image.pcir.span.end <= initialization_end <= image.end:
        raise ParseError("EFI initialization size is outside its PCI image bounds", start + 2)
    if reader.u16(start + 0x0C, "EFI compression type") not in (0, 1):
        raise ParseError("unsupported EFI compression type", start + 0x0C)
    payload = start + reader.u16(start + 0x16, "EFI image header offset")
    if not image.header_span.end <= payload < initialization_end:
        raise ParseError("EFI image header offset is outside its payload bounds", start + 0x16)
    if image.pcir.span.start <= payload < image.pcir.span.end:
        raise ParseError("EFI image header offset overlaps the PCIR structure", start + 0x16)


def _make_trailing_span(reader: _Reader, images: Tuple[PciImage, ...]) -> Tuple[Tuple[TrailingSpan, ...], str, Tuple[str, ...]]:
    last = images[-1]
    if not last.is_efi:
        return (
            (),
            "unsupported",
            ("trailing region is ambiguous because the final PCI image is not EFI",),
        )
    if last.end >= reader.limit:
        return (), "empty", ()
    fixed_end = min(reader.limit, TRAILING_FIXED_OFFSET_LIMIT)
    return (
        (TrailingSpan(last.end, reader.limit, fixed_end),),
        "identified",
        (),
    )


def parse_pci_rom(data: object, *, start: int = 0, limit: Optional[int] = None) -> RomParseResult:
    """Walk a PCI option-ROM chain and return structural spans and locations.

    A trailing span is reported only when the final image is EFI, which makes
    the start of the post-EFI suffix structurally unambiguous.  Legacy-only or
    otherwise ambiguous layouts are returned with ``trailing_status`` set to
    ``unsupported`` rather than being guessed at.
    """

    reader = _Reader(data, limit)
    if start < 0 or start >= reader.limit:
        raise ParseError("PCI option-ROM start is outside the input", start)

    images = []
    visited = set()
    current = start
    while True:
        if current in visited:
            raise ParseError("PCI image chain contains a loop", current)
        visited.add(current)
        image = _parse_pci_image(reader, current, len(images))
        images.append(image)
        if image.is_last:
            break
        next_start = image.end
        if next_start >= reader.limit:
            raise ParseError(
                "truncated PCI image chain: another image is required",
                next_start,
            )
        current = next_start

    image_tuple = tuple(images)
    trailing_spans, trailing_status, reasons = _make_trailing_span(reader, image_tuple)
    return RomParseResult(
        data_length=reader.limit,
        images=image_tuple,
        trailing_spans=trailing_spans,
        trailing_status=trailing_status,
        unsupported_reasons=reasons,
    )


def scan_trailing_images(data: object, parsed: RomParseResult) -> Tuple[Tuple[PciImage, ...], Tuple[str, ...]]:
    """Identify aligned, standalone EFI images after PCIR chain termination."""
    tail_start = parsed.tail_start
    if not parsed.images or tail_start is None:
        return (), ()
    reader = _Reader(data, parsed.data_length)
    alignment_base = parsed.images[0].start
    first = tail_start + ((alignment_base - tail_start) % PCI_IMAGE_UNIT)
    found = []
    reasons = []
    covered_until = tail_start
    for start in range(first, reader.limit, PCI_IMAGE_UNIT):
        if start < covered_until or reader.data[start : start + 2] != PCI_ROM_SIGNATURE:
            continue
        try:
            image = _parse_pci_image(reader, start, len(parsed.images) + len(found))
        except ParseError as exc:
            pcir_pointer = start + 0x18
            has_pcir = False
            if pcir_pointer + 2 <= reader.limit:
                pcir = start + reader.u16(pcir_pointer, "trailing PCI data structure pointer")
                has_pcir = reader.data[pcir : pcir + len(PCIR_SIGNATURE)] == PCIR_SIGNATURE
            if start == tail_start or has_pcir:
                reasons.append(f"trailing PCI signature is malformed: {exc}")
            continue
        if not image.is_last:
            reasons.append(f"PCI image at 0x{start:x} follows PCIR termination but is not last")
        if not image.is_efi:
            reasons.append(f"non-EFI PCI image at 0x{start:x} follows PCIR termination")
        found.append(image)
        covered_until = image.end
    return tuple(found), tuple(reasons)


def parse_vbios(
    data: object,
    *,
    start: int = 0,
    limit: Optional[int] = None,
    include_atom: bool = True,
) -> RomParseResult:
    """Parse PCI structures and attach unambiguous ATOM parse results.

    ATOM discovery is restricted to x86 PCI images and requires the ATOM
    header's PCI-info pointer to identify that image's PCIR structure.  If an
    ATOM candidate is malformed or ambiguous, the PCI result is still returned
    with an unsupported reason; no layout decision is inferred from it.
    """

    result = parse_pci_rom(data, start=start, limit=limit)
    if not include_atom:
        return result
    try:
        from . import atom as atom_parser
    except ImportError:  # Direct import from the vbios-strip directory.
        import atom as atom_parser

    atom_results = []
    reasons = list(result.unsupported_reasons)
    for image in result.images:
        if image.code_type != 0:
            continue
        try:
            headers = atom_parser.discover_atom_headers(
                data,
                image_span=image.image_span,
                rom_base=image.start,
                known_pci_offsets=(image.pcir.offset,),
                limit=result.data_length,
                strict=True,
            )
            if len(headers) > 1:
                reasons.append(f"ATOM image {image.index}: multiple plausible ROM headers")
                continue
            for header in headers:
                parsed_atom = atom_parser.parse_atom_rom(
                    data,
                    header.offset,
                    rom_base=header.rom_base,
                    image_span=image.image_span,
                    limit=result.data_length,
                )
                atom_results.append(parsed_atom)
                reasons.extend(
                    f"ATOM image {image.index}: {reason}"
                    for reason in parsed_atom.unsupported_reasons
                )
        except atom_parser.AtomParseError as exc:
            reasons.append(f"ATOM image {image.index}: {exc}")
    return replace(
        result,
        atom_results=tuple(atom_results),
        unsupported_reasons=tuple(reasons),
    )


# Straightforward aliases for callers using different PCI terminology.
parse_rom = parse_pci_rom
parse_option_rom = parse_pci_rom
parse_pci_option_rom = parse_pci_rom


__all__ = [
    "PCI_ROM_SIGNATURE",
    "PCIR_SIGNATURE",
    "PCI_ROM_HEADER_SIZE",
    "PCI_IMAGE_UNIT",
    "TRAILING_FIXED_OFFSET_LIMIT",
    "ParseError",
    "RomParseError",
    "UnsupportedFormat",
    "UnsupportedRomFormat",
    "Span",
    "FieldSpan",
    "TrailingSpan",
    "PreservedSpan",
    "PcirHeader",
    "PciImage",
    "RomParseResult",
    "parse_pcir",
    "parse_pci_image",
    "validate_efi_header",
    "parse_pci_rom",
    "scan_trailing_images",
    "parse_vbios",
    "parse_rom",
    "parse_option_rom",
    "parse_pci_option_rom",
]
