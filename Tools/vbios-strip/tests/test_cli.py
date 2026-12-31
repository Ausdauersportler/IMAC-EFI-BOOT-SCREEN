from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import cli
import layout
import relocate
from test_layout import make_layout_rom


class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary_directory.name)

    def tearDown(self) -> None:
        self._temporary_directory.cleanup()

    def write_input(self, data, name: str = "input.rom") -> Path:
        path = self.root / name
        path.write_bytes(bytes(data))
        return path

    def invoke(self, *arguments):
        stdout = io.StringIO()
        stderr = io.StringIO()
        argv = [os.fspath(argument) for argument in arguments]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = cli.main(argv)
        return status, stdout.getvalue(), stderr.getvalue()

    def planned_output(self, data) -> bytes:
        result = relocate.relocate_image(data)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        self.assertIsNotNone(result.output)
        return result.output

    def test_planned_success_writes_output_and_returns_zero(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        expected = self.planned_output(raw)
        output_path = self.root / "output.rom"

        status, stdout, stderr = self.invoke(input_path, output_path)

        self.assertEqual(status, 0, stderr)
        self.assertEqual(output_path.read_bytes(), expected)
        self.assertEqual(input_path.read_bytes(), bytes(raw))
        self.assertIn("status: planned", stdout)
        self.assertEqual(stderr, "")

    def test_no_cut_writes_exactly_unchanged_bytes(self) -> None:
        raw = make_layout_rom(command_offset=0x200)
        input_path = self.write_input(raw)
        output_path = self.root / "no-cut.rom"

        status, stdout, stderr = self.invoke(input_path, output_path)

        self.assertEqual(status, 0, stderr)
        self.assertEqual(output_path.read_bytes(), bytes(raw))
        self.assertEqual(input_path.read_bytes(), bytes(raw))
        self.assertIn("status: no-cut-needed", stdout)

    def test_second_strip_pass_is_an_unchanged_no_cut(self) -> None:
        first_input = self.write_input(make_layout_rom(), "first-input.rom")
        first_output = self.root / "first-output.rom"
        status, _, stderr = self.invoke(first_input, first_output)
        self.assertEqual(status, 0, stderr)
        first_bytes = first_output.read_bytes()

        second_output = self.root / "second-output.rom"
        status, stdout, stderr = self.invoke(
            first_output, second_output, "--json"
        )

        self.assertEqual(status, 0, stderr)
        self.assertEqual(second_output.read_bytes(), first_bytes)
        report = json.loads(stdout)
        self.assertEqual(report["status"], layout.STATUS_NO_CUT)
        self.assertEqual(report["input_sha256"], report["output_sha256"])

    def test_dry_run_writes_nothing_and_hashes_would_be_output(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        output_path = self.root / "dry-run.rom"
        expected = self.planned_output(raw)

        status, stdout, stderr = self.invoke(
            input_path, output_path, "--dry-run", "--json"
        )

        self.assertEqual(status, 0, stderr)
        self.assertFalse(output_path.exists())
        report = json.loads(stdout)
        self.assertEqual(report["status"], layout.STATUS_PLANNED)
        self.assertTrue(report["dry_run"])
        self.assertFalse(report["output_written"])
        self.assertEqual(
            report["input_sha256"], hashlib.sha256(bytes(raw)).hexdigest()
        )
        self.assertEqual(
            report["output_sha256"], hashlib.sha256(expected).hexdigest()
        )
        self.assertEqual(report["output_length"], len(expected))

    def test_dry_run_can_omit_output_path(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        expected = self.planned_output(raw)

        status, stdout, stderr = self.invoke(input_path, "--dry-run", "--json")

        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertIsNone(report["output"])
        self.assertEqual(
            report["output_sha256"], hashlib.sha256(expected).hexdigest()
        )
        self.assertEqual({path.name for path in self.root.iterdir()}, {input_path.name})

    def test_existing_output_is_refused_without_overwrite(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        output_path = self.root / "existing.rom"
        output_path.write_bytes(b"keep this output")

        status, _, stderr = self.invoke(input_path, output_path)

        self.assertNotEqual(status, 0)
        self.assertEqual(output_path.read_bytes(), b"keep this output")
        self.assertEqual(input_path.read_bytes(), bytes(raw))
        self.assertIn("already exists", stderr)
        self.assertEqual(
            {path.name for path in self.root.iterdir()},
            {input_path.name, output_path.name},
        )

    def test_input_output_same_file_variants_are_refused(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        original = bytes(raw)

        status, _, _ = self.invoke(input_path, input_path)
        self.assertNotEqual(status, 0)
        self.assertEqual(input_path.read_bytes(), original)

        hardlink = self.root / "hardlink.rom"
        os.link(input_path, hardlink)
        status, _, _ = self.invoke(input_path, hardlink)
        self.assertNotEqual(status, 0)
        self.assertEqual(input_path.read_bytes(), original)
        self.assertEqual(hardlink.read_bytes(), original)

        symlink = self.root / "symlink.rom"
        symlink.symlink_to(input_path)
        status, _, _ = self.invoke(input_path, symlink)
        self.assertNotEqual(status, 0)
        self.assertEqual(input_path.read_bytes(), original)
        self.assertEqual(symlink.read_bytes(), original)

    def test_unsupported_refusal_creates_no_output_and_is_nonzero(self) -> None:
        input_path = self.write_input(b"\x55\xaa\x00", "unsupported.rom")
        output_path = self.root / "refused.rom"
        original = input_path.read_bytes()

        status, stdout, _ = self.invoke(input_path, output_path, "--json")

        self.assertNotEqual(status, 0)
        self.assertFalse(output_path.exists())
        self.assertEqual(input_path.read_bytes(), original)
        report = json.loads(stdout)
        self.assertEqual(report["status"], layout.STATUS_UNSUPPORTED)
        self.assertTrue(report["reasons"])
        self.assertIsNone(report["output_sha256"])
        self.assertFalse(report["output_written"])
        self.assertEqual(
            {path.name for path in self.root.iterdir()}, {input_path.name}
        )

    def test_atomic_replace_failure_cleans_temporary_file(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        output_path = self.root / "atomic.rom"
        expected = self.planned_output(raw)
        replacements = []

        def fail_replace(source, destination) -> None:
            source_path = Path(source)
            replacements.append(
                (source_path.read_bytes(), source_path.parent, Path(destination))
            )
            raise OSError("simulated replace failure")

        with mock.patch.object(cli.os, "link", side_effect=fail_replace):
            status, _, stderr = self.invoke(input_path, output_path)

        self.assertNotEqual(status, 0)
        self.assertIn("simulated replace failure", stderr)
        self.assertFalse(output_path.exists())
        self.assertEqual(len(replacements), 1)
        temporary_bytes, temporary_parent, destination = replacements[0]
        self.assertEqual(temporary_bytes, expected)
        self.assertEqual(temporary_parent, output_path.parent)
        self.assertEqual(destination, output_path)
        self.assertEqual(
            {path.name for path in self.root.iterdir()}, {input_path.name}
        )

    def test_failed_write_clears_output_hash_in_json(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        output_path = self.root / "failed-write.rom"

        with mock.patch.object(cli.os, "link", side_effect=OSError("publish failed")):
            status, stdout, _ = self.invoke(input_path, output_path, "--json")

        self.assertEqual(status, 1)
        self.assertFalse(output_path.exists())
        report = json.loads(stdout)
        self.assertEqual(report["status"], "error")
        self.assertFalse(report["output_written"])
        self.assertIsNone(report["output_sha256"])
        self.assertIsNone(report["output_length"])
        self.assertIsNone(report["sha256"]["output"])
        self.assertIn("publish failed", report["error"])

    def test_json_report_contains_structural_fields_and_hashes(self) -> None:
        raw = make_layout_rom()
        input_path = self.write_input(raw)
        output_path = self.root / "report.rom"

        status, stdout, stderr = self.invoke(input_path, output_path, "--json")

        self.assertEqual(status, 0, stderr)
        report = json.loads(stdout)
        self.assertEqual(report["status"], layout.STATUS_PLANNED)
        self.assertEqual(
            report["input_sha256"], hashlib.sha256(bytes(raw)).hexdigest()
        )
        self.assertEqual(
            report["output_sha256"],
            hashlib.sha256(output_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(report["sha256"]["input"], report["input_sha256"])
        self.assertEqual(report["sha256"]["output"], report["output_sha256"])
        self.assertTrue(report["image_spans"])
        self.assertEqual(report["detected_image_spans"], report["image_spans"])
        for span in report["image_spans"]:
            self.assertEqual(span["length"], span["end"] - span["start"])
        self.assertIsNotNone(report["cut"])
        self.assertEqual(
            report["cut_length"], report["cut"]["end"] - report["cut"]["start"]
        )
        self.assertEqual(report["cut_span"], report["cut"])
        self.assertTrue(report["relocations"])
        self.assertEqual(report["relocated_pointers"], report["relocations"])
        self.assertIn("name", report["relocations"][0])
        self.assertTrue(report["preserved_trailing_spans"])
        self.assertEqual(report["trailing_spans"], report["preserved_trailing_spans"])
        self.assertIsNotNone(report["new_legacy_end"])
        self.assertEqual(
            report["new_efi_image_end_offsets"], report["efi_image_end_offsets"]
        )
        self.assertIsInstance(report["warnings"], list)
        self.assertIsInstance(report["reasons"], list)
        self.assertIsInstance(report["unsupported_reasons"], list)
        self.assertTrue(report["output_written"])

    def test_json_usage_error_emits_machine_readable_report(self) -> None:
        input_path = self.write_input(make_layout_rom())

        status, stdout, _ = self.invoke(input_path, "--json")

        self.assertEqual(status, 2)
        report = json.loads(stdout)
        self.assertEqual(report["status"], "error")
        self.assertEqual(report["exit_code"], 2)
        self.assertFalse(report["output_written"])

    def test_usage_error_has_exit_status_two(self) -> None:
        input_path = self.write_input(make_layout_rom())

        status, _, stderr = self.invoke(input_path)

        self.assertEqual(status, 2)
        self.assertIn("OUTPUT is required", stderr)
        self.assertEqual(
            {path.name for path in self.root.iterdir()}, {input_path.name}
        )


if __name__ == "__main__":
    unittest.main()
