from __future__ import annotations

from pathlib import Path
import struct
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import rom
from synthetic import (
    make_pci_rom,
    put_atom_header,
    put_common,
    put_master,
    put_pci_image,
)


class PciRomParserTests(unittest.TestCase):
    def test_valid_chain_spans_fields_and_trailing_metadata(self) -> None:
        result = rom.parse_pci_rom(make_pci_rom())

        self.assertEqual(len(result.images), 2)
        self.assertEqual(result.images[0].image_span, rom.Span(0, 0x800, "pci-image"))
        self.assertEqual(result.images[1].image_span, rom.Span(0x800, 0xC00, "pci-image"))
        self.assertEqual(result.images[0].kind, "x86")
        self.assertEqual(result.images[1].kind, "efi")
        self.assertEqual(result.images[0].pci_data_offset, 0x40)
        self.assertEqual(result.images[0].pcir.offset, 0x40)
        self.assertEqual(result.images[0].length_field_offset, 0x50)
        self.assertEqual(result.images[0].pcir_length_field.offset, 0x4A)
        self.assertEqual(result.efi_image_end_offsets, (0xC00,))
        self.assertEqual(result.trailing_status, "identified")
        self.assertEqual(len(result.trailing_spans), 1)
        trailing = result.trailing_spans[0]
        self.assertEqual((trailing.start, trailing.end), (0xC00, 0x1400))
        self.assertEqual(trailing.fixed_end, 0x1400)
        self.assertTrue(trailing.fixed_offset)

    def test_vbios_facade_attaches_only_back_referenced_atom_result(self) -> None:
        buffer = make_pci_rom()
        put_atom_header(
            buffer,
            0x100,
            pci_offset=0x40,
            command_offset=0x300,
            data_offset=0x380,
        )
        put_common(buffer, 0x500, size=4, content_revision=2)
        put_common(buffer, 0x580, size=4, content_revision=3)
        put_master(buffer, 0x300, [0x500])
        put_master(buffer, 0x380, [0x580])

        result = rom.parse_vbios(buffer)

        self.assertEqual(len(result.atom_results), 1)
        self.assertEqual(result.atom_headers[0].offset, 0x100)
        self.assertEqual(len(result.atom_results[0].references), 2)
        self.assertIsNotNone(result.atom_results[0].data_master)
        self.assertEqual(result.efi_image_end_offsets, (0xC00,))

    def test_revision_three_pcir_and_nonzero_image_start(self) -> None:
        buffer = bytearray(0x1000)
        put_pci_image(
            buffer,
            0x100,
            units=2,
            code_type=3,
            last=True,
            revision=3,
        )
        image = rom.parse_pci_image(buffer, 0x100)

        self.assertEqual(image.start, 0x100)
        self.assertEqual(image.end, 0x500)
        self.assertEqual(image.pcir.revision, 3)
        self.assertEqual(image.pcir.length, 0x1C)
        self.assertIsNotNone(image.pcir.max_runtime_image_length_field)
        self.assertIsNotNone(image.pcir.configuration_utility_field)
        self.assertIsNotNone(image.pcir.dmtf_clp_entry_point_field)

    def test_fixed_trailing_window_stops_at_0x40000(self) -> None:
        result = rom.parse_pci_rom(make_pci_rom(total_length=0x40100))
        trailing = result.trailing_spans[0]

        self.assertEqual(trailing.start, 0xC00)
        self.assertEqual(trailing.end, 0x40100)
        self.assertEqual(trailing.fixed_end, 0x40000)
        self.assertEqual(trailing.fixed_length, 0x40000 - 0xC00)

    def test_empty_post_efi_suffix_still_has_tail_start(self) -> None:
        result = rom.parse_pci_rom(make_pci_rom(total_length=0xC00))

        self.assertEqual(result.trailing_status, "empty")
        self.assertEqual(result.trailing_spans, ())
        self.assertEqual(result.tail_start, 0xC00)

    def test_legacy_only_final_image_does_not_guess_trailing_span(self) -> None:
        buffer = bytearray(0x400)
        put_pci_image(buffer, 0, units=1, code_type=0, last=True)
        result = rom.parse_pci_rom(buffer)

        self.assertEqual(result.trailing_status, "unsupported")
        self.assertEqual(result.trailing_spans, ())
        self.assertIn("ambiguous", result.unsupported_reasons[0])

    def test_bad_rom_signature_is_a_parse_error(self) -> None:
        buffer = make_pci_rom()
        buffer[0] = 0
        with self.assertRaises(rom.ParseError) as caught:
            rom.parse_pci_rom(buffer)
        self.assertEqual(caught.exception.offset, 0)

    def test_truncated_rom_header_is_a_parse_error(self) -> None:
        with self.assertRaises(rom.ParseError):
            rom.parse_pci_rom(make_pci_rom()[:0x10])

    def test_truncated_pcir_is_a_parse_error(self) -> None:
        buffer = make_pci_rom()
        with self.assertRaises(rom.ParseError):
            rom.parse_pcir(bytes(buffer[:0x50]), 0x40)

    def test_invalid_pcir_offset_is_a_parse_error(self) -> None:
        buffer = make_pci_rom()
        struct.pack_into("<H", buffer, 0x18, 0xFFFF)
        with self.assertRaises(rom.ParseError):
            rom.parse_pci_rom(buffer)

    def test_invalid_declared_image_length_is_a_parse_error(self) -> None:
        buffer = make_pci_rom()
        struct.pack_into("<H", buffer, 0x40 + 0x10, 0xFFFF)
        with self.assertRaises(rom.ParseError):
            rom.parse_pci_rom(buffer)

    def test_invalid_pcir_declared_length_is_a_parse_error(self) -> None:
        for declared_length in (0x10, 0x16):
            with self.subTest(declared_length=declared_length):
                buffer = make_pci_rom()
                struct.pack_into("<H", buffer, 0x40 + 0x0A, declared_length)
                with self.assertRaises(rom.ParseError):
                    rom.parse_pci_rom(buffer)

    def test_unknown_pcir_revision_is_unsupported(self) -> None:
        buffer = make_pci_rom()
        buffer[0x40 + 0x0C] = 0xFF
        with self.assertRaises(rom.UnsupportedFormat):
            rom.parse_pci_rom(buffer)

    def test_unknown_code_type_is_unsupported(self) -> None:
        buffer = make_pci_rom()
        buffer[0x40 + 0x14] = 0xFE
        with self.assertRaises(rom.UnsupportedFormat):
            rom.parse_pci_rom(buffer)

    def test_missing_required_next_image_is_truncation(self) -> None:
        buffer = make_pci_rom()[:0x800]
        with self.assertRaises(rom.ParseError):
            rom.parse_pci_rom(buffer)


if __name__ == "__main__":
    unittest.main()
