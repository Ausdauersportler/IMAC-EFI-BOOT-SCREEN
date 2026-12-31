from __future__ import annotations

from pathlib import Path
import struct
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import layout
import rom
from synthetic import put_common, put_master, put_pci_image, put_atom_header


ROOT = Path(__file__).resolve().parents[3]


def synthetic_start(start: int = 0x124):
    """Explicit test-only structural boundary for synthetic images."""

    return {
        "vga_start": start,
        "vga_start_justification": f"synthetic fixture defines VGA blob at 0x{start:x}",
    }


def make_layout_rom(
    *,
    command_offset: int = 0x600,
    data_offset: int = 0,
    nested_offset: int = 0x700,
    hidden_offset: int = 0,
    entry_target: int = 0x300,
    total_length: int = 0x2000,
    legacy_units: int = 8,
    efi_units: int = 2,
    pcir_relative: int = 0x40,
    atom_offset: int = 0x100,
    pcir_revision: int = 0,
) -> bytearray:
    """Build a deterministic x86+EFI ROM with known ATOM references."""

    buffer = bytearray(total_length)
    legacy_end = put_pci_image(
        buffer,
        0,
        pcir_relative=pcir_relative,
        units=legacy_units,
        code_type=0,
        last=False,
        revision=pcir_revision,
    )
    if entry_target is not None:
        buffer[0x03] = 0xE9
        struct.pack_into("<h", buffer, 0x04, entry_target - 0x06)
    put_atom_header(
        buffer,
        atom_offset,
        pci_offset=pcir_relative,
        command_offset=command_offset,
        data_offset=data_offset,
    )
    put_common(buffer, nested_offset, size=4, content_revision=2)
    put_master(buffer, command_offset, [nested_offset])
    if data_offset:
        if hidden_offset:
            # Data-table slot 0x22 (decimal 34) is the hidden-table case.
            put_master(buffer, data_offset, [0] * 0x22 + [hidden_offset])
            put_common(buffer, hidden_offset, size=4, content_revision=3)
        else:
            put_master(buffer, data_offset, [nested_offset])
    efi_end = put_pci_image(
        buffer,
        legacy_end,
        pcir_relative=0x1C,
        units=efi_units,
        code_type=3,
        last=True,
    )
    for index in range(efi_end, total_length):
        buffer[index] = (index * 37 + 11) & 0xFF
    return buffer


class LayoutPlanningTests(unittest.TestCase):
    def test_computed_aligned_start_allows_arbitrary_result_length(self) -> None:
        # header_end=0x124, so the computed start is 0x200.  The command
        # reference at 0x605 makes the resulting length intentionally unaligned.
        plan = layout.plan_layout(make_layout_rom(command_offset=0x605))

        self.assertEqual(plan.status, layout.STATUS_PLANNED)
        self.assertEqual(plan.preamble_span, rom.Span(0, 0x200, "legacy-preamble"))
        self.assertEqual(plan.vga_start, 0x200)
        self.assertEqual(
            plan.vga_start_justification,
            layout.AUTOMATIC_VGA_START_JUSTIFICATION,
        )
        self.assertEqual(plan.first_reference_offset, 0x605)
        self.assertEqual((plan.cut_start, plan.cut_end), (0x200, 0x605))
        self.assertEqual(plan.cut_length, 0x405)
        self.assertFalse(plan.aligned)
        self.assertFalse(plan.explicit)

    def test_explicit_unaligned_start_uses_largest_arbitrary_span(self) -> None:
        plan = layout.plan_layout(make_layout_rom(), **synthetic_start())

        self.assertEqual(plan.status, layout.STATUS_PLANNED)
        self.assertTrue(plan.ok)
        self.assertEqual(plan.preamble_span, rom.Span(0, 0x124, "legacy-preamble"))
        self.assertEqual(plan.vga_start, 0x124)
        self.assertEqual(
            plan.vga_start_justification,
            "synthetic fixture defines VGA blob at 0x124",
        )
        self.assertEqual(plan.first_reference_offset, 0x600)
        self.assertEqual((plan.cut_start, plan.cut_end), (0x124, 0x600))
        self.assertEqual(plan.cut_length, 0x4DC)
        self.assertNotEqual(plan.cut_length % 0x200, 0)
        self.assertFalse(plan.aligned)
        self.assertFalse(plan.explicit)
        self.assertEqual(plan.reasons, ())

    def test_explicit_unaligned_start_requires_justification_and_preserves_headers(self) -> None:
        data = make_layout_rom()
        missing = layout.plan_layout(data, vga_start=0x124)
        too_early = layout.plan_layout(
            data,
            vga_start=0x100,
            vga_start_justification="invalid synthetic boundary before ATOM header",
        )

        self.assertEqual(missing.status, layout.STATUS_UNSUPPORTED)
        self.assertIn("justification", missing.reason)
        self.assertEqual(too_early.status, layout.STATUS_UNSUPPORTED)
        self.assertIn("preserve all known headers", too_early.reason)
        self.assertIsNone(missing.cut_start)
        self.assertIsNone(too_early.cut_end)

    def test_explicit_arbitrary_cut_remains_supported(self) -> None:
        data = make_layout_rom()
        automatic = layout.plan_layout(data, **synthetic_start())
        explicit = layout.plan_cut(data, 0x124, 0x325, **synthetic_start())

        self.assertEqual(automatic.cut_length, 0x4DC)
        self.assertEqual(explicit.status, layout.STATUS_PLANNED)
        self.assertEqual((explicit.cut_start, explicit.cut_end), (0x124, 0x325))
        self.assertEqual(explicit.cut_length, 0x201)
        self.assertFalse(explicit.aligned)
        self.assertTrue(explicit.explicit)
        self.assertTrue(any("arbitrary-byte" in warning for warning in explicit.warnings))

    def test_explicit_aligned_cut_remains_supported(self) -> None:
        plan = layout.plan_cut(make_layout_rom(), 0x124, 0x524, **synthetic_start())

        self.assertEqual(plan.status, layout.STATUS_PLANNED)
        self.assertEqual((plan.cut_start, plan.cut_end), (0x124, 0x524))
        self.assertEqual(plan.cut_length, 0x400)
        self.assertEqual(plan.cut_length % 0x200, 0)
        self.assertTrue(plan.aligned)
        self.assertTrue(plan.explicit)

    def test_nonzero_rom_start_and_parsed_result_reuse(self) -> None:
        data = bytes(0x100) + bytes(make_layout_rom())
        parsed = rom.parse_vbios(data, start=0x100)

        direct = layout.plan_layout(data, start=0x100, **synthetic_start(0x224))
        reused = layout.plan_layout(data, parsed=parsed, **synthetic_start(0x224))

        self.assertEqual(direct.status, layout.STATUS_PLANNED)
        self.assertEqual(direct.cut_length, 0x4DC)
        self.assertEqual(direct.cut_start, 0x224)
        self.assertEqual(direct.cut_end, 0x700)
        self.assertEqual(reused.status, direct.status)
        self.assertEqual(reused.cut, direct.cut)

    def test_computed_start_at_first_reference_is_no_cut(self) -> None:
        plan = layout.plan_layout(make_layout_rom(command_offset=0x200))

        self.assertEqual(plan.status, layout.STATUS_NO_CUT)
        self.assertTrue(plan.ok)
        self.assertIsNone(plan.cut)
        self.assertEqual(plan.cut_length, 0)
        self.assertEqual(plan.first_reference_offset, 0x200)
        self.assertEqual(plan.vga_start, 0x200)
        self.assertEqual(
            plan.vga_start_justification,
            layout.AUTOMATIC_VGA_START_JUSTIFICATION,
        )
        self.assertEqual(plan.preamble_span, rom.Span(0, 0x200, "legacy-preamble"))

    def test_computed_start_after_first_required_structure_is_no_cut(self) -> None:
        plan = layout.plan_layout(make_layout_rom(command_offset=0x180))

        self.assertEqual(plan.status, layout.STATUS_NO_CUT)
        self.assertTrue(plan.ok)
        self.assertIsNone(plan.cut)
        self.assertEqual(plan.vga_start, 0x200)
        self.assertEqual(plan.first_reference_offset, 0x180)
        self.assertTrue(
            any("no 512-byte-aligned cut" in warning for warning in plan.warnings)
        )

    def test_justified_sub_block_automatic_cut_is_allowed(self) -> None:
        plan = layout.plan_layout(
            make_layout_rom(command_offset=0x200),
            **synthetic_start(),
        )

        self.assertEqual(plan.status, layout.STATUS_PLANNED)
        self.assertEqual((plan.cut_start, plan.cut_end), (0x124, 0x200))
        self.assertEqual(plan.cut_length, 0xDC)
        self.assertFalse(plan.aligned)
        self.assertFalse(plan.explicit)

    def test_reference_inside_explicit_cut_is_rejected(self) -> None:
        plan = layout.plan_cut(make_layout_rom(), 0x124, 0x610, **synthetic_start())

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertFalse(plan.ok)
        self.assertIsNone(plan.cut)
        self.assertIsNotNone(plan.requested_cut)
        self.assertTrue(any("atom-command[0]" in reason or "master" in reason for reason in plan.reasons))
        graph = plan.reference_graph
        self.assertIsNotNone(graph)
        self.assertTrue(graph.intersecting_references(plan.requested_cut))

    def test_header_source_cannot_be_cut_even_with_entry_exception(self) -> None:
        graph = layout.build_reference_graph(make_layout_rom())
        validation = layout.validate_cut(graph, rom.Span(0x100, 0x130, "header-cut"))

        self.assertFalse(validation.ok)
        self.assertTrue(any("source field" in issue.reason for issue in validation.blocked_issues))

    def test_exception_is_not_transferable_to_another_reference_kind(self) -> None:
        reference = layout.Reference(
            name="other-pointer",
            kind="atom-nested-table",
            span=rom.Span(0x300, 0x301, "target"),
            source=rom.FieldSpan(0x100, 2),
            exception=layout.EFI_ONLY_INIT_EXCEPTION,
        )
        graph = layout.ReferenceGraph(data_length=0x1000, references=(reference,))

        validation = layout.validate_cut(graph, rom.Span(0x300, 0x301, "cut"))

        self.assertFalse(validation.ok)
        self.assertEqual(validation.allowed_stale, ())

    def test_explicit_cut_cannot_start_inside_preserved_preamble(self) -> None:
        plan = layout.plan_cut(make_layout_rom(), 0x100, 0x130, **synthetic_start())

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("justified VGA start" in reason for reason in plan.reasons))

    def test_multiple_legacy_images_are_ambiguous(self) -> None:
        buffer = bytearray(0x1200)
        put_pci_image(buffer, 0, units=2, code_type=0, last=False)
        put_pci_image(buffer, 0x400, units=2, code_type=0, last=False)
        put_pci_image(buffer, 0x800, units=1, code_type=3, last=True)

        plan = layout.plan_layout(buffer)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("multiple plausible legacy" in reason for reason in plan.reasons))

    def test_final_non_efi_image_makes_termination_unsupported(self) -> None:
        buffer = bytearray(0x400)
        put_pci_image(buffer, 0, units=1, code_type=0, last=True)

        plan = layout.plan_layout(buffer)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("trailing" in reason or "EFI" in reason for reason in plan.reasons))

    def test_missing_next_image_after_nonlast_pcir_is_unsupported(self) -> None:
        data = make_layout_rom()[:0x1000]

        plan = layout.plan_layout(data)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(plan.reasons)

    def test_trailing_span_and_fixed_offset_boundary_are_recorded(self) -> None:
        data = make_layout_rom(total_length=0x40100)
        plan = layout.plan_layout(data, **synthetic_start())

        self.assertEqual(plan.status, layout.STATUS_PLANNED)
        self.assertEqual(plan.tail_start, 0x1400)
        self.assertLessEqual(plan.cut_end, plan.legacy_end)
        self.assertLessEqual(plan.legacy_end, plan.tail_start)
        trailing = plan.reference_graph.trailing_spans[0]
        self.assertEqual((trailing.start, trailing.end), (0x1400, 0x40100))
        self.assertEqual(trailing.fixed_end, 0x40000)
        self.assertEqual(plan.preserved_trailing_spans[0].start, trailing.start)

    def test_direct_validation_rejects_trailing_intersection(self) -> None:
        data = make_layout_rom()
        graph = layout.build_reference_graph(data)
        proposed = rom.Span(0x1400, 0x1500, "bad-trailing-cut")

        validation = layout.validate_cut(graph, proposed)

        self.assertFalse(validation.ok)
        self.assertTrue(any(issue.reference.kind == "preserved-trailing" for issue in validation.blocked_issues))

    def test_nested_table_before_preamble_with_unknown_extent_is_refused(self) -> None:
        plan = layout.plan_layout(make_layout_rom(nested_offset=0x80))

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("full extent" in reason for reason in plan.reasons))

    def test_reserved_pcir_indicator_bits_are_refused(self) -> None:
        data = make_layout_rom()
        data[0x40 + 0x15] = 0x01

        plan = layout.plan_layout(data)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("indicator bits" in reason for reason in plan.reasons))

    def test_hidden_atom_data_table_0x22_is_explicitly_graphed(self) -> None:
        data = make_layout_rom(data_offset=0x800, hidden_offset=0x900)
        graph = layout.build_reference_graph(data)

        self.assertEqual(graph.status, "ok")
        self.assertEqual(graph.hidden_table_status, "identified")
        self.assertIsNotNone(graph.hidden_table_0x22)
        self.assertEqual(graph.hidden_table_0x22.span.start, 0x900)
        self.assertTrue(graph.hidden_table_0x22.hidden)

    def test_nonzero_revision_three_pointer_is_refused(self) -> None:
        data = make_layout_rom(pcir_revision=3)
        # PCIR is at 0x40; its revision-3 device-list pointer is at +0x08.
        struct.pack_into("<H", data, 0x48, 0x100)

        plan = layout.plan_layout(data)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("device-list" in reason for reason in plan.reasons))

    def test_far_jump_entry_encoding_is_refused_not_guessed(self) -> None:
        data = make_layout_rom()
        # EA would be a far jump, not the near-jump E9 encoding accepted here.
        data[0x03] = 0xEA

        plan = layout.plan_layout(data)

        self.assertEqual(plan.status, layout.STATUS_UNSUPPORTED)
        self.assertTrue(any("entry-point encoding" in reason for reason in plan.reasons))


class GopFixtureTests(unittest.TestCase):
    """Read-only checks for computed starts and reference-bounded layouts."""

    def check_fixture(
        self,
        name: str,
        expected_status: str,
        expected_start: int = None,
        expected_end: int = None,
    ) -> layout.LayoutPlan:
        path = ROOT / "GOP" / name
        if not path.exists():
            self.skipTest(f"fixture not present: {path}")
        plan = layout.plan_layout(path.read_bytes())
        self.assertEqual(plan.status, expected_status, plan.reasons)
        self.assertEqual(plan.cut_start, expected_start)
        self.assertEqual(plan.cut_end, expected_end)
        expected_length = (
            expected_end - expected_start
            if expected_start is not None and expected_end is not None
            else 0
        )
        self.assertEqual(plan.cut_length, expected_length)
        if expected_status == layout.STATUS_PLANNED:
            self.assertIsNotNone(plan.cut)
            self.assertEqual(plan.vga_start, expected_start)
            self.assertEqual(
                plan.vga_start_justification,
                layout.AUTOMATIC_VGA_START_JUSTIFICATION,
            )
            self.assertIsNotNone(plan.preamble_span)
            self.assertEqual(plan.preamble_span.end, expected_start)
        else:
            self.assertIsNone(plan.cut)
            self.assertIsNone(plan.requested_cut)
            if expected_status == layout.STATUS_UNSUPPORTED:
                self.assertIsNone(plan.vga_start)
                self.assertIsNone(plan.preamble_span)
        # Planning is read-only and retains the structural preservation data.
        self.assertIsNotNone(plan.reference_graph)
        self.assertIsNotNone(plan.tail_start)
        return plan

    def test_w5170m_computed_start_and_exact_boundary(self) -> None:
        plan = self.check_fixture(
            "W5170M-GOP.rom", layout.STATUS_PLANNED, 0x400, 0x9D76
        )
        self.assertEqual(plan.header_end, 0x244)
        self.assertEqual(plan.cut_length, 0x9976)

    def test_m5100_elpida_computed_start_and_exact_boundary(self) -> None:
        plan = self.check_fixture(
            "M5100-Elpida-GOP.rom", layout.STATUS_PLANNED, 0x400, 0xA174
        )
        self.assertEqual(plan.cut_length, 0x9D74)

    def test_w6170m_computed_start_and_hidden_table(self) -> None:
        plan = self.check_fixture(
            "W6170M-GOP.rom", layout.STATUS_PLANNED, 0x400, 0xA10E
        )
        self.assertEqual(plan.cut_length, 0x9D0E)
        self.assertEqual(plan.reference_graph.hidden_table_status, "identified")

    def test_wx4130_is_no_cut_control(self) -> None:
        plan = self.check_fixture("WX4130_GOP.rom", layout.STATUS_NO_CUT)
        self.assertEqual(plan.vga_start, 0x400)
        self.assertEqual(plan.preamble_span.end, 0x400)
        self.assertEqual(plan.first_reference_offset, 0x300)
        self.assertTrue(
            any("no 512-byte-aligned cut" in warning for warning in plan.warnings)
        )
        self.assertEqual(plan.reference_graph.hidden_table_status, "identified")
        self.assertEqual(len(plan.reference_graph.trailing_images), 1)

    def test_w5170m_entry_is_near_jump_not_a_vga_boundary(self) -> None:
        data = (ROOT / "GOP" / "W5170M-GOP.rom").read_bytes()
        graph = layout.build_reference_graph(data)
        reference = next(
            item for item in graph.references
            if item.kind == "x86-initialization-entry-point"
        )
        # Real bytes are E9 89 02: near jump, signed rel16 = 0x289,
        # base = 0x06, target = 0x28f.  This is not a far pointer and does
        # not prove the wiki-observed VGA blob start of 0x280.
        self.assertEqual(reference.raw_offset, 0x289)
        self.assertEqual(reference.base, 0x06)
        self.assertEqual(reference.target_offset, 0x28F)
        self.assertEqual(reference.exception, layout.EFI_ONLY_INIT_EXCEPTION)
        self.assertEqual(graph.header_end, 0x244)
        self.assertIsNone(graph.vga_start)


if __name__ == "__main__":
    unittest.main()
