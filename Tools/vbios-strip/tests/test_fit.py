from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

import cli
import fit
import relocate
from synthetic import put_pci_image


def make_final_rom(*efi_ends, suffix=0):
    raw = bytearray(efi_ends[-1] + suffix)
    start = put_pci_image(raw, 0, units=4, code_type=0, last=False)
    for index, end in enumerate(efi_ends, 1):
        start = put_pci_image(raw, start, units=(end - start) // 512, code_type=3,
                              last=index == len(efi_ends))
    return raw


class FitTests(unittest.TestCase):
    def test_exact_limit_and_one_block_over(self):
        at_limit = fit.evaluate_fit(make_final_rom(0x20000))
        self.assertEqual((at_limit.status, at_limit.limit), ("fits", 0x20000))
        self.assertEqual(at_limit.efi_image_end_offsets, (0x20000,))
        self.assertEqual(at_limit.max_efi_end, 0x20000)
        self.assertEqual(at_limit.reasons, ())
        over = fit.evaluate_fit(make_final_rom(0x20200))
        self.assertEqual((over.status, over.max_efi_end), ("does-not-fit", 0x20200))
        self.assertTrue(over.reasons)

    def test_efi_payload_can_precede_pcir(self):
        raw = bytearray(0x200)
        put_pci_image(raw, 0, pcir_relative=0x180, units=1, code_type=3, last=True)
        struct.pack_into("<H", raw, 0x16, 0x20)
        raw[0x20:0x22] = b"MZ"
        result = fit.evaluate_fit(raw)
        self.assertEqual(result.status, "fits")
        self.assertEqual(result.efi_image_end_offsets, (0x200,))
        self.assertEqual(result.reasons, ())

    def test_trailing_data_does_not_count_but_a_trailing_efi_image_does(self):
        raw = make_final_rom(0x20000, suffix=0x10000)
        raw[0x2FFFF] = 0x33
        self.assertEqual(fit.evaluate_fit(raw).status, "fits")
        put_pci_image(raw, 0x21000, units=1, code_type=3, last=True)
        result = fit.evaluate_fit(raw)
        self.assertEqual(result.status, "does-not-fit")
        self.assertEqual(result.efi_image_end_offsets, (0x20000, 0x21200))

    def test_no_cut_intermediate_and_over_limit_final(self):
        fixture = Path(__file__).resolve().parents[3] / "GOP" / "WX4130_GOP.rom"
        intermediate = relocate.relocate_image(fixture.read_bytes())
        self.assertEqual(intermediate.status, "no-cut-needed")
        before = fit.evaluate_fit(intermediate.output)
        self.assertEqual(before.status, "fits")
        end = before.max_efi_end
        final = bytearray(intermediate.output[:end])
        final.extend(bytes(0x20200 - len(final)))
        put_pci_image(final, end, units=(0x20200 - end) // 512, code_type=3, last=True)
        result = fit.evaluate_fit(final)
        self.assertEqual(result.status, "does-not-fit")
        self.assertEqual(result.efi_image_end_offsets, (*before.efi_image_end_offsets, 0x20200))

    def test_truncated_standalone_image_after_padding_is_unsupported(self):
        raw = make_final_rom(0x20000, suffix=0x600)
        start = 0x20400
        raw[start:start + 2] = b"\x55\xaa"
        self.assertEqual(fit.evaluate_fit(raw).status, "fits")
        put_pci_image(raw, start, units=2, code_type=3, last=True)
        result = fit.evaluate_fit(raw)
        self.assertEqual(result.status, "unsupported")
        self.assertIn("truncated PCI image", result.reasons[0])

    def test_malformed_efi_wrappers_in_chain_or_after_padding(self):
        for trailing in (False, True):
            for field, value, reason in (
                (2, 0, "EFI initialization size"),
                (4, 0, "EFI signature"),
                (0x0C, 2, "EFI compression type"),
                (0x16, 0x17, "EFI image header offset"),
                (0x16, 0x19, "EFI image header offset"),
                (0x16, 0x40, "EFI image header offset"),
                (0x16, 0x57, "EFI image header offset"),
                (0x16, 0x200, "EFI image header offset"),
            ):
                with self.subTest(trailing=trailing, field=field, value=value):
                    if trailing:
                        raw = make_final_rom(0x20000, suffix=0x600)
                        start = 0x20400
                        put_pci_image(raw, start, units=1, code_type=3, last=True)
                    else:
                        raw = make_final_rom(0xA00)
                        start = 0x800
                    struct.pack_into("<H", raw, start + field, value)
                    result = fit.evaluate_fit(raw)
                    self.assertEqual(result.status, "unsupported")
                    self.assertIn(reason, result.reasons[0])

    def test_malformed_empty_and_ambiguous_images(self):
        ambiguous = make_final_rom(0x20000, suffix=512)
        put_pci_image(ambiguous, 0x20000, units=1, code_type=3, last=False)
        for raw in (b"", b"\x55\xaa", ambiguous, make_final_rom(0x20000)[:-1]):
            with self.subTest(size=len(raw)):
                result = fit.evaluate_fit(raw)
                self.assertEqual(result.status, "unsupported")
                self.assertTrue(result.reasons)

    def test_cli_reports_fit_status_exit_code_and_no_output(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "final.rom"
            for raw, status, code in (
                (make_final_rom(0x20000), "fits", 0),
                (make_final_rom(0x20200), "does-not-fit", 1),
                (b"", "unsupported", 1),
            ):
                path.write_bytes(raw)
                for json_mode in (False, True):
                    with self.subTest(status=status, json_mode=json_mode):
                        args = [str(path), "--check-fit"] + (["--json"] if json_mode else [])
                        stdout, stderr = StringIO(), StringIO()
                        with redirect_stdout(stdout), redirect_stderr(stderr):
                            self.assertEqual(cli.main(args), code)
                        if json_mode:
                            report = json.loads(stdout.getvalue())
                            self.assertEqual(report["status"], status)
                            self.assertEqual(report["limit"], 0x20000)
                            self.assertEqual(report["exit_code"], code)
                            self.assertFalse(report["output_written"])
                        else:
                            stream = stderr if code else stdout
                            self.assertIn(f"status: {status}", stream.getvalue())
                            self.assertIn("limit: 0x20000", stream.getvalue())
                        self.assertEqual(path.read_bytes(), raw)
                        self.assertEqual(list(Path(tmp).iterdir()), [path])
