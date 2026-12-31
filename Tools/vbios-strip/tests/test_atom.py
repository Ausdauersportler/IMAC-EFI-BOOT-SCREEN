from __future__ import annotations

from pathlib import Path
import struct
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import atom
from synthetic import make_atom_rom, put_atom_header, put_master


class AtomParserTests(unittest.TestCase):
    def test_valid_header_masters_versions_and_nested_references(self) -> None:
        result = atom.parse_atom_rom(make_atom_rom(), 0x100)
        header = result.header

        self.assertEqual(header.version, (1, 1))
        self.assertEqual(header.pci_info_target, 0x80)
        self.assertEqual(header.command_table_target, 0x300)
        self.assertIsNone(header.data_table_target)
        self.assertEqual(header.pci_info_location.offset, 0x100 + 0x1C)
        self.assertEqual(header.command_table_location.offset, 0x100 + 0x1E)
        self.assertEqual(header.data_table_location.offset, 0x100 + 0x20)
        self.assertIsNotNone(result.command_master)
        self.assertIsNone(result.data_master)
        self.assertEqual(result.command_master.version, (1, 0))
        self.assertEqual(result.command_master.table_count, 1)
        self.assertEqual(result.command_master.entry_size, 2)
        self.assertEqual(result.command_master.null_indices, ())
        self.assertEqual(len(result.references), 1)

        command = result.command_master.entries[0]
        self.assertEqual((command.kind, command.target_offset, command.length), ("command", 0x500, None))
        self.assertEqual(command.version, (1, 2))
        self.assertEqual(command.pointer_location.offset, 0x304)
        self.assertIsNone(command.length_location)
        self.assertFalse(command.supported)
        self.assertIn("table-specific layout not proven", command.unsupported_reason)
        self.assertEqual(
            command.target_span,
            atom.Span(0x500, 0x504, "atom-command-table-header"),
        )
        self.assertEqual(result.command_master.entries_span, atom.Span(0x304, 0x306, "atom-master-entries"))
        self.assertEqual(len(result.unsupported_reasons), 1)

    def test_nested_declared_structure_size_is_protected_extent(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x500, 0x20)
        result = atom.parse_atom_rom(buffer, 0x100)
        reference = result.command_master.entries[0]

        self.assertEqual(reference.header.structure_size, 0x20)
        self.assertEqual(
            reference.target_span,
            atom.Span(0x500, 0x520, "atom-command-table-header"),
        )

    def test_discovery_requires_pcir_back_reference(self) -> None:
        buffer = make_atom_rom()
        headers = atom.discover_atom_headers(buffer, known_pci_offsets=(0x80,))
        self.assertEqual(len(headers), 1)
        self.assertEqual(headers[0].offset, 0x100)

        automatic = atom.parse_atom_rom(buffer)
        self.assertEqual(automatic.header.offset, 0x100)
        self.assertEqual(len(automatic.references), 1)

    def test_data_master_uses_the_same_ushort_slot_model(self) -> None:
        buffer = make_atom_rom(include_data_master=True)
        result = atom.parse_atom_rom(buffer, 0x100)

        self.assertIsNotNone(result.data_master)
        self.assertEqual(result.data_master.table_count, 1)
        self.assertEqual(result.data_master.entry_size, 2)
        self.assertEqual(result.data_master.entries[0].target_offset, 0x600)
        self.assertEqual(len(result.references), 2)
        self.assertEqual(len(result.unsupported_reasons), 2)
        self.assertTrue(all(not ref.supported for ref in result.references))

    def test_revision_two_command_and_data_masters_are_supported(self) -> None:
        buffer = make_atom_rom(include_data_master=True)
        put_master(
            buffer,
            0x300,
            [0x500, 0],
            format_revision=2,
            content_revision=1,
        )
        put_master(
            buffer,
            0x400,
            [0x600],
            format_revision=2,
            content_revision=1,
        )
        result = atom.parse_atom_rom(buffer, 0x100)

        self.assertEqual(result.command_master.version, (2, 1))
        self.assertEqual(result.data_master.version, (2, 1))
        self.assertEqual(result.command_master.table_count, 2)
        self.assertEqual(result.command_master.null_indices, (1,))
        self.assertEqual(len(result.command_master.entries), 1)
        self.assertEqual(result.data_master.table_count, 1)
        self.assertEqual(len(result.references), 2)
        self.assertTrue(all(ref.length is None for ref in result.references))

    def test_revision_two_header_preserves_extension(self) -> None:
        buffer = make_atom_rom()
        put_atom_header(
            buffer,
            0x100,
            pci_offset=0x80,
            command_offset=0x300,
            data_offset=0x400,
            format_revision=2,
            content_revision=2,
            structure_size=0x28,
        )
        header = atom.parse_atom_header(buffer, 0x100)

        self.assertEqual(header.version, (2, 2))
        self.assertEqual(header.structure_size, 0x28)
        self.assertEqual(header.extension_span, atom.Span(0x124, 0x128, "atom-rom-header-extension"))

    def test_unknown_revision_two_header_size_is_unsupported(self) -> None:
        buffer = make_atom_rom()
        put_atom_header(
            buffer,
            0x100,
            pci_offset=0x80,
            command_offset=0x300,
            data_offset=0x400,
            format_revision=2,
            content_revision=2,
            structure_size=0x24,
        )
        with self.assertRaises(atom.UnsupportedAtomFormat):
            atom.parse_atom_header(buffer, 0x100)

    def test_structure_size_determines_count_and_null_slots(self) -> None:
        buffer = make_atom_rom()
        put_master(buffer, 0x300, [0x500, 0, 0x500])
        result = atom.parse_atom_rom(buffer, 0x100)
        master = result.command_master

        self.assertEqual(master.structure_size, 10)
        self.assertEqual(master.table_count, 3)
        self.assertEqual(master.entry_size, 2)
        self.assertEqual(master.null_indices, (1,))
        self.assertEqual(len(master.entries), 2)
        self.assertEqual([entry.index for entry in master.entries], [0, 2])
        self.assertEqual(master.entries[1].pointer_location.offset, 0x308)

    def test_zero_master_pointers_mean_absent_lists(self) -> None:
        buffer = make_atom_rom()
        put_atom_header(
            buffer,
            0x100,
            pci_offset=0x80,
            command_offset=0,
            data_offset=0,
        )
        result = atom.parse_atom_rom(buffer, 0x100)

        self.assertIsNone(result.command_master)
        self.assertIsNone(result.data_master)
        self.assertEqual(result.references, ())

    def test_bad_atom_signature_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        buffer[0x104:0x108] = b"NOPE"
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_header(buffer, 0x100)

    def test_unknown_rom_format_revision_is_unsupported(self) -> None:
        buffer = make_atom_rom()
        buffer[0x102] = 0xFF
        with self.assertRaises(atom.UnsupportedAtomFormat):
            atom.parse_atom_header(buffer, 0x100)

    def test_unknown_master_format_revision_is_unsupported(self) -> None:
        buffer = make_atom_rom()
        buffer[0x302] = 0xFF
        with self.assertRaises(atom.UnsupportedAtomFormat):
            atom.parse_atom_rom(buffer, 0x100)

    def test_master_revision_three_is_unsupported(self) -> None:
        buffer = make_atom_rom()
        buffer[0x302] = 3
        with self.assertRaises(atom.UnsupportedAtomFormat):
            atom.parse_atom_rom(buffer, 0x100)

    def test_unknown_nested_content_revision_is_marked_unsupported(self) -> None:
        buffer = make_atom_rom()
        # Keep format revision 1 but make the content revision unknown.
        buffer[0x503] = 0xFF
        result = atom.parse_atom_rom(buffer, 0x100)
        reference = result.command_master.entries[0]

        self.assertFalse(reference.supported)
        self.assertIn("content=0xff", reference.unsupported_reason)
        self.assertIn("table-specific layout not proven", reference.unsupported_reason)
        self.assertEqual(len(result.unsupported_reasons), 1)
        self.assertIn("command table 0", result.unsupported_reasons[0])

    def test_truncated_atom_header_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_header(bytes(buffer[:0x110]), 0x100)

    def test_invalid_pci_pointer_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x100 + 0x1C, 0xFFFF)
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_header(buffer, 0x100)

    def test_invalid_command_master_pointer_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x100 + 0x1E, 0xFFFF)
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_header(buffer, 0x100)

    def test_invalid_nested_offset_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x304, 0xFFFF)
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_rom(buffer, 0x100)

    def test_odd_master_payload_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x300, 5)
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_rom(buffer, 0x100)

    def test_truncated_master_declaration_is_a_parse_error(self) -> None:
        buffer = make_atom_rom()
        struct.pack_into("<H", buffer, 0x300, 0xFFFF)
        with self.assertRaises(atom.AtomParseError):
            atom.parse_atom_rom(buffer, 0x100)

    def test_bare_atom_string_is_not_discovered(self) -> None:
        buffer = bytearray(0x200)
        buffer[0x100:0x104] = b"ATOM"
        self.assertEqual(atom.discover_atom_headers(buffer), ())


if __name__ == "__main__":
    unittest.main()
