"""Read-only regression tests for the confirmed AMD GOP ROM fixtures."""

from pathlib import Path
import struct
import unittest

import relocate
import rom


GOP = Path(__file__).resolve().parents[3] / "GOP"
CUT_START = 0x400


def _strip_oracle(raw, cut_end):
    def word(offset):
        return struct.unpack_from("<H", raw, offset)[0]

    pcir = word(0x18)
    legacy_end = word(pcir + 0x10) * 512
    efi_end = legacy_end
    while True:
        efi_pcir = efi_end + word(efi_end + 0x18)
        efi_end += word(efi_pcir + 0x10) * 512
        if raw[efi_pcir + 0x15] & 0x80:
            break
    delta = cut_end - CUT_START
    image_delta, padding = divmod(delta, 512)
    expected = bytearray(
        raw[:CUT_START] + raw[cut_end:legacy_end] + bytes(padding)
        + raw[legacy_end:efi_end] + bytes(image_delta * 512) + raw[efi_end:]
    )
    expected[2] -= image_delta
    struct.pack_into("<H", expected, pcir + 0x10, word(pcir + 0x10) - image_delta)
    atom_header = word(0x48)
    for master_field in (atom_header + 0x1E, atom_header + 0x20):
        master = word(master_field)
        struct.pack_into("<H", expected, master_field, master - delta)
        for entry in range(master + 4, master + word(master), 2):
            target = word(entry)
            if target:
                struct.pack_into("<H", expected, entry - delta, target - delta)
    expected[0x21] = (expected[0x21] - sum(expected[:legacy_end - image_delta * 512])) % 256
    return bytes(expected), efi_end


class FixtureTests(unittest.TestCase):
    def test_confirmed_roms_strip_to_independent_oracle_and_are_idempotent(self):
        fixtures = (
            ("W5170M-GOP.rom", 0x9D76, False),
            ("M5100-Elpida-GOP.rom", 0xA174, False),
            ("W6170M-GOP.rom", 0xA10E, True),
        )
        for name, cut_end, has_hidden_table in fixtures:
            with self.subTest(rom=name):
                raw = (GOP / name).read_bytes()
                before = rom.parse_vbios(raw)
                result = relocate.relocate_image(raw)
                self.assertEqual(result.status, "planned", result.reasons)
                self.assertEqual((result.plan.cut_start, result.plan.cut_end), (CUT_START, cut_end))
                expected, tail_start = _strip_oracle(raw, cut_end)
                self.assertEqual(result.output, expected)
                self.assertEqual(result.output[tail_start:0x40000], raw[tail_start:0x40000])

                parsed = rom.parse_vbios(result.output)
                self.assertFalse(parsed.unsupported_reasons)
                self.assertEqual(sum(result.output[:parsed.images[0].end]) & 0xFF, 0)
                old_atom, new_atom = before.atom_results[0], parsed.atom_results[0]
                delta = cut_end - CUT_START
                for old, new in zip(old_atom.master_tables, new_atom.master_tables):
                    self.assertEqual(new.offset, old.offset - delta)
                if has_hidden_table:
                    old, new = (next(ref for ref in atom.data_master.entries if ref.index == 0x22)
                                for atom in (old_atom, new_atom))
                    self.assertEqual(new.target_offset, old.target_offset - delta)
                    self.assertEqual(result.output[new.target_span.start:new.target_span.end],
                                     raw[old.target_span.start:old.target_span.end])

                again = relocate.relocate_image(result.output)
                self.assertEqual(again.status, "no-cut-needed", again.reasons)
                self.assertEqual(again.output, result.output)

    def test_wx4130_is_an_exact_noop(self):
        raw = (GOP / "WX4130_GOP.rom").read_bytes()
        result = relocate.relocate_image(raw)
        self.assertEqual(result.status, "no-cut-needed", result.reasons)
        self.assertEqual(result.output, raw)
