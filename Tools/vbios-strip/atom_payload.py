"""Relocation validation for documented ATOM bytecode and data layouts."""

from typing import AbstractSet, Tuple


class UnsupportedPayload(ValueError):
    """The payload cannot be relocated safely."""


_COMMAND_REVISIONS = {
    1: range(1, 7),
    2: range(4),
    3: (1,),
}
_COMMAND_HEADER_SIZE = 6
_IMMEDIATE_WIDTHS = (4, 2, 2, 2, 1, 1, 1, 1)
_REGISTER, _WORKSPACE, _IMMEDIATE = 0, 2, 5
_DATA_PTR = 0x42
_SWITCH_CASE, _SWITCH_END = 0x63, 0x5A5A
_END_OF_TABLE, _CALL_TABLE, _SET_DATA_BLOCK = 91, 82, 102
_CURRENT_TABLE = 0xFF

# ATOM opcode families use the same operand encoding for each destination
# space (register, parameter, workspace, framebuffer, PLL, memory controller).
_DESTINATIONS = (0, 1, 2, 3, 6, 7)
_DESTINATION_OPS = {
    start + index: destination
    for start in (*range(1, 55, 6), 60, 74, 84, 92, 103, 109, 115)
    for index, destination in enumerate(_DESTINATIONS)
}
_DESTINATION_OPS.update({123: 1, 124: 2, 125: 1, 126: 2})


def _read(data: bytes, offset: int, size: int = 1) -> int:
    if not 0 <= offset <= len(data) - size:
        raise UnsupportedPayload(f"truncated or out-of-bounds field at +0x{offset:x}")
    return int.from_bytes(data[offset : offset + size], "little")


def _source_end(data: bytes, offset: int, attr: int) -> int:
    source = attr & 7
    if source == _IMMEDIATE:
        size = _IMMEDIATE_WIDTHS[(attr >> 3) & 7]
    else:
        size = 2 if source in (_REGISTER, 4) else 1  # register or indexed data
    _read(data, offset, size)
    return offset + size


def _decode_command(data: bytes, start: int, command_count: int,
                    data_indices: AbstractSet[int]) -> Tuple[int, Tuple[int, ...]]:
    opcode = _read(data, start)
    pc = start + 1
    if opcode in _DESTINATION_OPS:
        attr = _read(data, pc)
        destination = _DESTINATION_OPS[opcode]
        width = 2 if destination == _REGISTER else 1
        index = _read(data, pc + 1, width)
        pc += 1 + width
        if opcode <= 6 and destination == _WORKSPACE and index == _DATA_PTR and attr & 0x3F == _IMMEDIATE:
            raise UnsupportedPayload("immediate assigned to the ATOM data pointer")
        if opcode in range(92, 98):  # MASK has an additional immediate operand.
            pc = _source_end(data, pc, (attr & 0x38) | _IMMEDIATE)
        if 19 <= opcode <= 30:  # SHIFT_LEFT/RIGHT take a byte immediate.
            _read(data, pc)
            pc += 1
        elif not 84 <= opcode <= 89:  # CLEAR has no source.
            pc = _source_end(data, pc, attr)
    elif opcode == 66:  # SWITCH
        attr = _read(data, pc)
        pc = _source_end(data, pc + 1, attr)
        targets = []
        while _read(data, pc, 2) != _SWITCH_END:
            if _read(data, pc) != _SWITCH_CASE:
                raise UnsupportedPayload("invalid ATOM switch case marker")
            pc = _source_end(data, pc + 1, (attr & 0x38) | _IMMEDIATE)
            targets.append(_read(data, pc, 2))
            pc += 2
        return pc + 2, (*targets, pc + 2)
    elif 67 <= opcode <= 73:  # unconditional and conditional table-relative jumps
        target = _read(data, pc, 2)
        pc += 2
        return pc, (target,) if opcode == 67 else (target, pc)
    elif opcode == _END_OF_TABLE:
        return pc, ()
    elif opcode == _CALL_TABLE:
        if _read(data, pc) >= command_count:
            raise UnsupportedPayload("CALL_TABLE index is outside the command master")
        pc += 1
    elif opcode == _SET_DATA_BLOCK:
        index = _read(data, pc)
        if index == 0:
            raise UnsupportedPayload("SET_DATA_BLOCK selects the absolute ROM base")
        if index != _CURRENT_TABLE and index not in data_indices:
            raise UnsupportedPayload("SET_DATA_BLOCK does not select a populated data slot")
        pc += 1
    elif opcode == 59:  # SET_FB_BASE
        pc = _source_end(data, pc + 1, _read(data, pc))
    elif opcode == 122:  # PROCESS_DATA_SEGMENT: inline data, not instructions
        pc += 2 + _read(data, pc, 2)
    elif opcode in (55, 58):  # SET_ATI_PORT, SET_REG_BLOCK
        _read(data, pc, 2)
        pc += 2
    elif opcode in (56, 57, 80, 81, 98, 121):  # ports, delays, POST card, debug
        _read(data, pc)
        pc += 1
    elif opcode not in (90, 99):  # NOP, BEEP
        raise UnsupportedPayload(f"unknown or unproven opcode 0x{opcode:02x}")
    return pc, (pc,)


def validate_command(data: bytes, version: Tuple[int, int], command_count: int,
                     data_indices: AbstractSet[int]) -> None:
    """Decode reachable instructions and validate all control-flow targets."""
    format_revision, content_revision = version
    if content_revision not in _COMMAND_REVISIONS.get(format_revision, ()):
        raise UnsupportedPayload("unknown command table revision")

    pending = [_COMMAND_HEADER_SIZE]
    starts = set()
    occupied = bytearray(len(data))
    has_end = False
    while pending:
        start = pending.pop()
        if start in starts:
            continue
        if not _COMMAND_HEADER_SIZE <= start < len(data):
            raise UnsupportedPayload(f"instruction target +0x{start:x} is outside the command stream")
        end, targets = _decode_command(data, start, command_count, data_indices)
        if end > len(data) or any(occupied[start:end]):
            raise UnsupportedPayload(f"truncated or overlapping instruction at +0x{start:x}")
        starts.add(start)
        occupied[start:end] = b"\x01" * (end - start)
        has_end |= data[start] == _END_OF_TABLE
        pending.extend(targets)
    if not has_end:
        raise UnsupportedPayload("command table has no reachable end-of-table opcode")


# Standard master-data indices and revisions from AMD's packed ATOM layouts
# (atombios.h and pptable.h). Offsets below are fields within those layouts.
_FIXED_DATA_SIZES = {
    (0x04, (2, 2)): 108,  # FirmwareInfo v2.2 (no PM_RTS ROM location)
    (0x06, (1, 3)): 78,   # LCD_Info
    (0x0B, (1, 5)): 12,   # VRAM_UsageByFirmware (VRAM addresses)
    (0x11, (2, 1)): 24,   # SaveRestoreInfo (registers)
    (0x13, (1, 1)): 5,    # OEMInfo (I2C ID)
    (0x1B, (2, 3)): 109,  # TV_VideoMode
}
_DATA_ARRAY_STRIDES = {
    (0x03, (1, 2)): 28,   # StandardVESA_Timing (DTD)
    (0x05, (2, 1)): 3,    # PaletteData (RGB)
    (0x0A, (1, 1)): 27,   # GPIO_I2C_Info
    (0x0C, (1, 1)): 4,    # GPIO_Pin_LUT
    (0x0D, (1, 1)): 4,    # VESA_ToInternalModeLUT
    (0x1A, (3, 1)): 12,   # ASIC_InternalSS_Info
}
_RELATIVE_DATA_FIELDS = {
    (0x07, (3, 1)): (14, range(4, 14, 2)),  # DIGTransmitterInfo
    (0x07, (3, 2)): (18, range(4, 18, 2)),
    (0x0F, (6, 1)): (88, (9, 11, 13, 33, 35, 38, 42, 44, 54, 56, 58, 60, 62, 64, 78)),
    (0x16, (1, 3)): (18, range(6, 18, 2)),  # Object_Header v3
    (0x1C, (2, 1)): (20, (4, 6, 8)),       # VRAM_Info v2.1
}
_IIO_INSTRUCTION_LENGTHS = (1, 2, 3, 3, 3, 3, 4, 4, 4, 3)
_VOLTAGE_MODES = frozenset((0, 3, 4, 7, 8, 0x10, 0x11, 0x12))


def _validate_indirect_io(data: bytes) -> None:
    pc = 4
    while _read(data, pc) == 1:  # START plus method ID
        _read(data, pc, 2)
        pc += 2
        while True:
            opcode = _read(data, pc)
            if opcode == 1 or opcode >= len(_IIO_INSTRUCTION_LENGTHS):
                raise UnsupportedPayload("invalid indirect I/O opcode")
            size = _IIO_INSTRUCTION_LENGTHS[opcode]
            _read(data, pc, size)
            pc += size
            if opcode == 9:
                break
    if data[pc:] != b"\x00":
        raise UnsupportedPayload("invalid indirect I/O table terminator")


def _validate_relative_fields(data: bytes, minimum: int, fields) -> None:
    for field in fields:
        target = _read(data, field, 2)
        if target != 0 and not minimum <= target < len(data):
            raise UnsupportedPayload(f"relative data table field at +0x{field:x} is out of bounds")


def _validate_powerplay(data: bytes, header_size: int) -> None:
    if _read(data, 19, 2) != header_size:
        raise UnsupportedPayload("unknown PowerPlay header size")
    extended = _read(data, 44, 2)
    if extended:
        length = _read(data, extended, 2)
        if length not in range(10, 27, 2) or extended + length > len(data):
            raise UnsupportedPayload("unknown or truncated PowerPlay extended header")
        _validate_relative_fields(data, header_size, range(extended + 10, extended + length, 2))


def _validate_vram_info(data: bytes, header_size: int) -> None:
    if data[18] != 7:
        raise UnsupportedPayload("unknown VRAM module format")
    offset = header_size
    for _ in range(data[16]):
        length = _read(data, offset + 4, 2)
        if not 24 <= length <= len(data) - offset:
            raise UnsupportedPayload("truncated VRAM module")
        _validate_relative_fields(data, header_size, (offset + 21,))
        offset += length


def validate_data(data: bytes, index: int, version: Tuple[int, int]) -> None:
    """Allow only known data layouts without ROM-absolute payload pointers."""
    key = index, version
    if key in _FIXED_DATA_SIZES:
        if len(data) != _FIXED_DATA_SIZES[key]:
            raise UnsupportedPayload("unexpected fixed data table size")
        if index == 0x06 and _read(data, 32, 2):
            raise UnsupportedPayload("LCD info extension layout is not proven")
    elif key in _DATA_ARRAY_STRIDES:
        if len(data) <= 4 or (len(data) - 4) % _DATA_ARRAY_STRIDES[key]:
            raise UnsupportedPayload("incomplete data table array")
    elif key in _RELATIVE_DATA_FIELDS:
        minimum, fields = _RELATIVE_DATA_FIELDS[key]
        if len(data) < minimum:
            raise UnsupportedPayload("truncated data table header")
        _validate_relative_fields(data, minimum, fields)
        if index == 0x0F:
            _validate_powerplay(data, minimum)
        elif index == 0x1C:
            _validate_vram_info(data, minimum)
    elif key == (0x17, (1, 1)):
        _validate_indirect_io(data)
    elif key == (0x1F, (2, 1)):
        bins, vddc, vddci = (_read(data, field) for field in (4, 7, 12))
        for field, count in ((5, bins), (8, vddc), (10, bins * vddc),
                             (13, vddci), (15, bins * vddci)):
            start = _read(data, field, 2)
            if (count or start) and not 17 <= start <= len(data) - 2 * count:
                raise UnsupportedPayload("ASIC profiling array is out of bounds")
    elif key == (0x20, (3, 1)):
        offset = 4
        while offset < len(data):
            mode = _read(data, offset + 1)
            size = _read(data, offset + 2, 2)
            if mode not in _VOLTAGE_MODES or not 4 <= size <= len(data) - offset:
                raise UnsupportedPayload("unknown or truncated voltage object")
            offset += size
    elif key == (0x22, (1, 1)) and not any(data[4:]):
        # Only the empty (zero-filled) form of the hidden slot is understood.
        pass
    else:
        raise UnsupportedPayload("unknown data table layout or payload")
