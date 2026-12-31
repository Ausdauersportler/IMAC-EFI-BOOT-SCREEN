"""Deterministic, synthetic structures for parser unit tests."""

from __future__ import annotations

import struct
from typing import List, Optional


def put_pcir(
    buffer: bytearray,
    offset: int,
    *,
    units: int = 1,
    code_type: int = 0,
    last: bool = True,
    revision: int = 0,
) -> None:
    """Write a minimal standards-shaped PCIR structure."""

    length = 0x1C if revision == 3 else 0x18
    buffer[offset : offset + 4] = b"PCIR"
    struct.pack_into("<H", buffer, offset + 0x0A, length)
    buffer[offset + 0x0C] = revision
    buffer[offset + 0x0D : offset + 0x10] = b"\x03\x00\x00"
    struct.pack_into("<H", buffer, offset + 0x10, units)
    struct.pack_into("<H", buffer, offset + 0x12, 0)
    buffer[offset + 0x14] = code_type
    buffer[offset + 0x15] = 0x80 if last else 0
    struct.pack_into("<H", buffer, offset + 0x16, 0)
    if revision == 3:
        struct.pack_into("<H", buffer, offset + 0x18, 0)
        struct.pack_into("<H", buffer, offset + 0x1A, 0)


def put_pci_image(
    buffer: bytearray,
    start: int,
    *,
    pcir_relative: int = 0x40,
    units: int,
    code_type: int,
    last: bool,
    revision: int = 0,
) -> int:
    buffer[start : start + 2] = b"\x55\xaa"
    if code_type == 3:
        struct.pack_into("<HIHHH", buffer, start + 2, units, 0x0EF1, 11, 0x8664, 0)
        payload = pcir_relative + (0x1C if revision == 3 else 0x18)
        struct.pack_into("<H", buffer, start + 0x16, payload)
    else:
        buffer[start + 0x02] = units
    struct.pack_into("<H", buffer, start + 0x18, pcir_relative)
    put_pcir(
        buffer,
        start + pcir_relative,
        units=units,
        code_type=code_type,
        last=last,
        revision=revision,
    )
    return start + units * 0x200


def make_pci_rom(*, total_length: int = 0x1400) -> bytearray:
    """Two images: one x86 image followed by one final EFI image."""

    buffer = bytearray(total_length)
    first_end = put_pci_image(
        buffer, 0, units=4, code_type=0, last=False
    )
    assert first_end == 0x800
    second_end = put_pci_image(
        buffer, first_end, units=2, code_type=3, last=True
    )
    assert second_end == 0xC00
    # A deterministic suffix makes trailing-span tests independent of zeros.
    for index in range(second_end, total_length):
        buffer[index] = (index * 37 + 11) & 0xFF
    return buffer


def put_common(
    buffer: bytearray,
    offset: int,
    *,
    size: int = 4,
    format_revision: int = 1,
    content_revision: int = 0,
) -> None:
    struct.pack_into(
        "<HBB", buffer, offset, size, format_revision, content_revision
    )


def put_atom_header(
    buffer: bytearray,
    offset: int,
    *,
    pci_offset: int,
    command_offset: int,
    data_offset: int,
    format_revision: int = 1,
    content_revision: int = 1,
    structure_size: Optional[int] = None,
) -> None:
    if structure_size is None:
        structure_size = 0x24 if format_revision == 1 else 0x28
    put_common(
        buffer,
        offset,
        size=structure_size,
        format_revision=format_revision,
        content_revision=content_revision,
    )
    buffer[offset + 4 : offset + 8] = b"ATOM"
    struct.pack_into("<H", buffer, offset + 0x1C, pci_offset)
    struct.pack_into("<H", buffer, offset + 0x1E, command_offset)
    struct.pack_into("<H", buffer, offset + 0x20, data_offset)
    buffer[offset + 0x22] = 0xA0
    buffer[offset + 0x23] = 0


def put_master(
    buffer: bytearray,
    offset: int,
    entries: List[int],
    *,
    format_revision: int = 1,
    content_revision: int = 0,
    structure_size: Optional[int] = None,
) -> None:
    """Write a common header followed by USHORT offsets, including nulls."""

    if structure_size is None:
        structure_size = 4 + 2 * len(entries)
    put_common(
        buffer,
        offset,
        size=structure_size,
        format_revision=format_revision,
        content_revision=content_revision,
    )
    for index, target in enumerate(entries):
        struct.pack_into("<H", buffer, offset + 4 + index * 2, target)


def make_atom_rom(*, include_data_master: bool = False) -> bytearray:
    """Build a command-only ATOM image, optionally with a data-master fixture."""

    buffer = bytearray(0x800)
    put_pcir(buffer, 0x80, units=4, code_type=0, last=True)
    put_atom_header(
        buffer,
        0x100,
        pci_offset=0x80,
        command_offset=0x300,
        data_offset=0x400 if include_data_master else 0,
    )
    put_common(buffer, 0x500, size=4, format_revision=1, content_revision=2)
    put_common(buffer, 0x600, size=4, format_revision=1, content_revision=3)
    put_master(buffer, 0x300, [0x500])
    if include_data_master:
        put_master(buffer, 0x400, [0x600])
    return buffer


__all__ = [
    "put_pcir",
    "put_pci_image",
    "make_pci_rom",
    "put_common",
    "put_atom_header",
    "put_master",
    "make_atom_rom",
]
