from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import struct
import sys
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import layout
import relocate
import rom
from synthetic import make_pci_rom
from test_layout import make_layout_rom, synthetic_start


class RelocationTests(unittest.TestCase):
    def test_exact_layout_lengths_checksum_and_trailing_bytes(self) -> None:
        raw = bytearray(make_pci_rom())
        raw[0x21] = 0x5A  # Make checksum repair observably necessary.
        original = bytes(raw)
        plan = layout.plan_layout(raw)
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)

        result = relocate.relocate_image(raw, plan=plan)

        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        self.assertIsNotNone(result.output)
        self.assertIsNot(result.output, raw)
        self.assertEqual(bytes(raw), original)
        self.assertEqual(len(result.output), len(original))
        cut = plan.cut
        legacy_end = plan.legacy_end
        tail_start = plan.tail_start
        d = cut.end - cut.start
        p = d % 0x200
        q = d - p
        expected = bytearray(
            original[: cut.start]
            + original[cut.end : legacy_end]
            + bytes(p)
            + original[legacy_end : tail_start]
            + bytes(q)
            + original[tail_start :]
        )
        new_legacy_end = legacy_end - q
        new_units = (new_legacy_end - plan.legacy_image.start) // 0x200
        expected[plan.legacy_image.start + 0x02] = new_units
        length_field = plan.legacy_image.pcir.image_length_field
        struct.pack_into("<H", expected, length_field.offset, new_units)
        checksum_offset = plan.legacy_image.start + 0x21
        checksum_sum = sum(expected[:new_legacy_end]) & 0xFF
        if checksum_sum:
            expected[checksum_offset] = (expected[checksum_offset] - checksum_sum) & 0xFF
        self.assertEqual(result.output, bytes(expected))
        self.assertEqual(result.new_legacy_end, new_legacy_end)
        self.assertEqual(result.new_efi_image_end_offsets, (tail_start - q,))
        self.assertEqual(result.output[tail_start:], original[tail_start:])
        self.assertEqual(sum(result.output[:new_legacy_end]) & 0xFF, 0)
        self.assertEqual(result.output[plan.legacy_image.start + 0x02], new_units)
        self.assertEqual(
            struct.unpack_from("<H", result.output, length_field.offset)[0], new_units
        )

    def test_arbitrary_cut_padding_and_region_specific_pointer_deltas(self) -> None:
        raw = make_layout_rom(data_offset=0x800)
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)

        d = plan.cut_length
        p = d % 0x200
        q = d - p
        self.assertNotEqual(p, 0)
        self.assertNotEqual(q, 0)
        self.assertEqual(len(result.output), len(raw))
        self.assertEqual(result.output[plan.legacy_end - d : plan.legacy_end - q], bytes(p))
        self.assertEqual(result.output[plan.tail_start - q : plan.tail_start], bytes(q))
        self.assertEqual(result.output[plan.tail_start :], bytes(raw[plan.tail_start :]))

        records = {record.name: record for record in result.relocations}
        command = records["image-0-command_master"]
        self.assertEqual((command.old_value, command.new_value), (0x600, 0x600 - d))
        self.assertEqual(command.delta, -d)
        nested = records["image-0-atom-command[0]"]
        self.assertEqual(nested.delta, -d)
        self.assertEqual(nested.source_delta, -d)
        self.assertEqual(nested.new_source_offset, 0x604 - d)
        self.assertEqual(nested.new_target_offset, 0x700 - d)

        # The EFI image's own PCI data pointer is in [legacy_end, tail_start):
        # both its source and base move by q, while its raw relative value stays
        # the same.  This exercises the second region and moved source fields.
        efi_pointer = records["image-1-pci-data-structure"]
        self.assertEqual(efi_pointer.delta, -q)
        self.assertEqual(efi_pointer.source_delta, -q)
        self.assertEqual(efi_pointer.old_value, efi_pointer.new_value)

        # The legacy PCI data pointer is before the cut and remains unchanged.
        legacy_pointer = records["image-0-pci-data-structure"]
        self.assertEqual(legacy_pointer.delta, 0)
        self.assertEqual(legacy_pointer.new_value, legacy_pointer.old_value)

    def test_preserved_tail_target_has_zero_delta(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        target = plan.tail_start + 0x20
        base = 0x700  # This parent is in [cut_end, legacy_end) and moves by d.
        old_raw = target - base
        struct.pack_into("<H", raw, 0x80, old_raw)
        # Add a graph-visible test pointer into the preserved suffix.
        graph = layout.build_reference_graph(raw)
        reference = layout.Reference(
            name="synthetic-tail-pointer",
            kind="pci-data-structure-pointer",
            span=rom.Span(target, target + 4, "test-tail-target"),
            source=rom.FieldSpan(0x80, 2),
            target_offset=target,
            raw_offset=old_raw,
            base=base,
            boundary=False,
        )
        graph = replace(graph, references=graph.references + (reference,))
        plan = replace(plan, reference_graph=graph)
        # Exercise the relocation primitive with an intentionally augmented
        # graph.  The public API separately rejects this inconsistent graph.
        result = relocate._relocate_planned(bytes(raw), plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        record = next(item for item in result.relocations if item.name == reference.name)
        self.assertEqual(record.delta, 0)
        self.assertEqual(record.new_target_offset, target)
        self.assertEqual(record.value_delta, plan.cut_length)
        self.assertEqual(record.new_value, old_raw + plan.cut_length)
        self.assertEqual(result.output[plan.tail_start :], bytes(raw[plan.tail_start :]))
        public_result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(public_result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(public_result.output)

    def test_moving_x86_rel16_target_is_updated_with_signed_arithmetic(self) -> None:
        raw = make_layout_rom(entry_target=0x700)
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        record = next(
            item for item in result.relocations
            if item.kind == "x86-initialization-entry-point"
        )
        d = plan.cut_length
        self.assertFalse(record.allowed_stale)
        self.assertEqual(record.delta, -d)
        self.assertEqual(record.new_target_offset, 0x700 - d)
        self.assertEqual(record.new_value, (0x700 - d) - 0x06)
        self.assertEqual(
            struct.unpack_from("<h", result.output, 0x04)[0], record.new_value
        )

    def test_efi_only_removed_x86_target_is_the_only_stale_exception(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        record = next(
            item for item in result.relocations
            if item.kind == "x86-initialization-entry-point"
        )
        self.assertTrue(record.allowed_stale)
        self.assertIsNone(record.new_target_offset)
        self.assertEqual(record.old_value, record.new_value)

        # A non-x86 pointer into the removed span is rejected even when a
        # hand-built plan tries to retain it.
        graph = plan.reference_graph
        bad_reference = layout.Reference(
            name="bad-removed-pointer",
            kind="atom-command-nested-table",
            span=rom.Span(0x300, 0x304, "removed-target"),
            source=rom.FieldSpan(0x80, 2),
            target_offset=0x300,
            raw_offset=0x300,
            base=0,
            boundary=False,
        )
        bad_graph = replace(graph, references=graph.references + (bad_reference,))
        bad_plan = replace(plan, reference_graph=bad_graph)
        refused = relocate.relocate_image(raw, plan=bad_plan)
        self.assertEqual(refused.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(refused.output)

    def test_no_cut_and_second_pass_are_exact_noops(self) -> None:
        raw = make_layout_rom(command_offset=0x200)
        original = bytes(raw)
        first = relocate.relocate_image(raw)
        self.assertEqual(first.status, layout.STATUS_NO_CUT, first.reasons)
        self.assertEqual(first.output, original)
        self.assertEqual(bytes(raw), original)

        strippable = make_layout_rom()
        planned = relocate.relocate_image(strippable, plan=layout.plan_layout(strippable, **synthetic_start()))
        self.assertEqual(planned.status, layout.STATUS_PLANNED, planned.reasons)
        second = relocate.relocate_image(planned.output)
        self.assertEqual(second.status, layout.STATUS_NO_CUT, second.reasons)
        self.assertEqual(second.output, planned.output)

    def test_malformed_pointer_after_planning_is_refused(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        raw[0x11E : 0x120] = b"\xff\xff"
        result = relocate._relocate_planned(bytes(raw), plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("raw value" in reason for reason in result.reasons))
        public_result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(public_result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(public_result.output)

    def test_unknown_graph_pointer_semantics_are_refused(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        graph = plan.reference_graph
        reference = layout.Reference(
            name="unknown-pointer",
            kind="unknown-pointer-class",
            span=rom.Span(0x700, 0x704, "target"),
            source=rom.FieldSpan(0x80, 2),
            target_offset=0x700,
            raw_offset=0x700,
            base=0,
            boundary=False,
        )
        bad_plan = replace(plan, reference_graph=replace(graph, references=graph.references + (reference,)))
        result = relocate._relocate_planned(bytes(raw), bad_plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("unknown pointer" in reason for reason in result.reasons))

    def test_unknown_field_without_pointer_metadata_is_not_ignored(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        reference = layout.Reference(
            name="mystery-field",
            kind="mystery",
            span=rom.Span(0x700, 0x704, "target"),
            source=rom.FieldSpan(0x80, 2),
            boundary=False,
        )
        graph = replace(
            plan.reference_graph,
            references=plan.reference_graph.references + (reference,),
        )
        result = relocate._relocate_planned(bytes(raw), replace(plan, reference_graph=graph))
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("unknown pointer" in reason for reason in result.reasons))

    def test_unknown_nested_payload_is_refused_but_header_only_is_allowed(self) -> None:
        header_only = make_layout_rom()
        allowed = relocate.relocate_image(header_only, plan=layout.plan_layout(header_only, **synthetic_start()))
        self.assertEqual(allowed.status, layout.STATUS_PLANNED, allowed.reasons)

        raw = make_layout_rom()
        struct.pack_into("<H", raw, 0x700, 8)
        raw[0x704:0x708] = b"\x01\x02\x03\x04"
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        refused = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(refused.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(refused.output)
        self.assertTrue(any("nested ATOM" in reason for reason in refused.reasons))

    def test_plan_from_another_length_is_refused(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        result = relocate.relocate_image(bytes(raw) + b"\x00", plan=plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)

    def test_nonzero_rom_start_and_memoryview_input(self) -> None:
        raw = bytes(0x100) + bytes(make_layout_rom())
        plan = layout.plan_layout(raw, start=0x100, **synthetic_start(0x224))
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        result = relocate.relocate_image(memoryview(raw), plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        d = plan.cut_length
        q = d - d % 0x200
        self.assertEqual(result.new_legacy_end, plan.legacy_end - q)
        self.assertEqual(result.new_efi_image_end_offsets, (plan.tail_start - q,))
        self.assertEqual(result.output[plan.tail_start :], raw[plan.tail_start :])

    def test_sub_512_cut_keeps_second_region_offsets(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_cut(raw, 0x124, 0x200, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)
        d = plan.cut_length
        self.assertLess(d, 0x200)
        self.assertEqual(result.new_legacy_end, plan.legacy_end)
        self.assertEqual(result.output[plan.legacy_end - d : plan.legacy_end], bytes(d))
        records = {record.name: record for record in result.relocations}
        self.assertEqual(records["image-1-pci-data-structure"].delta, 0)
        entry = records["image-0-x86-initialization-entry"]
        self.assertEqual(entry.delta, -d)
        self.assertFalse(entry.allowed_stale)

    def test_ushort_overflow_after_base_relocation_is_refused(self) -> None:
        raw = make_layout_rom(
            command_offset=0xF800,
            nested_offset=0xF900,
            legacy_units=0x80,
            total_length=0x40100,
        )
        struct.pack_into("<H", raw, 0x80, 0x2000)
        plan = layout.plan_layout(raw)
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        target = 0x12100
        reference = layout.Reference(
            name="overflow-pointer",
            kind="pci-data-structure-pointer",
            span=rom.Span(target, target + 4, "overflow-target"),
            source=rom.FieldSpan(0x80, 2),
            target_offset=target,
            raw_offset=0x2000,
            base=0x10100,
            boundary=False,
        )
        graph = replace(
            plan.reference_graph,
            references=plan.reference_graph.references + (reference,),
        )
        result = relocate._relocate_planned(bytes(raw), replace(plan, reference_graph=graph))
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("overflow" in reason for reason in result.reasons))

    def test_cut_cannot_contradict_preserved_preamble(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(
            raw,
            vga_start=0x200,
            vga_start_justification="synthetic aligned boundary",
        )
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        bad_span = rom.Span(0x124, 0x600, "vga-cut")
        bad_plan = replace(plan, cut=bad_span, requested_cut=bad_span)

        result = relocate.relocate_image(raw, plan=bad_plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("preamble" in reason for reason in result.reasons))

    def test_forged_x86_base_is_refused(self) -> None:
        raw = make_layout_rom(entry_target=0x700)
        plan = layout.plan_layout(raw, **synthetic_start())
        graph = plan.reference_graph
        original = next(
            reference
            for reference in graph.references
            if reference.kind == "x86-initialization-entry-point"
        )
        forged = replace(
            original,
            base=0x600,
            target_offset=0xCFA,
            span=rom.Span(0xCFA, 0xCFB, "forged-target"),
        )
        references = tuple(
            forged if reference.name == original.name else reference
            for reference in graph.references
        )
        bad_plan = replace(plan, reference_graph=replace(graph, references=references))

        result = relocate._relocate_planned(bytes(raw), bad_plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("instruction base" in reason for reason in result.reasons))
        public_result = relocate.relocate_image(raw, plan=bad_plan)
        self.assertEqual(public_result.status, layout.STATUS_UNSUPPORTED)

    def test_forged_nested_span_cannot_hide_payload(self) -> None:
        raw = make_layout_rom()
        struct.pack_into("<H", raw, 0x700, 8)
        raw[0x704:0x708] = b"\x01\x02\x03\x04"
        plan = layout.plan_layout(raw, **synthetic_start())
        self.assertEqual(plan.status, layout.STATUS_PLANNED, plan.reasons)
        graph = plan.reference_graph
        original = next(
            reference
            for reference in graph.references
            if reference.kind == "atom-command-nested-table"
        )
        forged = replace(
            original,
            span=rom.Span(original.span.start, original.span.start + 4, original.span.kind),
        )
        references = tuple(
            forged if reference.name == original.name else reference
            for reference in graph.references
        )
        bad_plan = replace(plan, reference_graph=replace(graph, references=references))

        result = relocate._relocate_planned(bytes(raw), bad_plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("raw structure size" in reason for reason in result.reasons))

    def test_stale_raw_pcir_length_is_refused(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        field = plan.legacy_image.pcir.image_length_field
        struct.pack_into("<H", raw, field.offset, 7)

        result = relocate._relocate_planned(bytes(raw), plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("raw PCIR" in reason for reason in result.reasons))
        public_result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(public_result.status, layout.STATUS_UNSUPPORTED)

    def test_pci_size_byte_and_no_cut_reasons_are_validated(self) -> None:
        raw = make_layout_rom()
        plan = layout.plan_layout(raw, **synthetic_start())
        raw[plan.legacy_image.start + 0x02] = 0xFF
        result = relocate._relocate_planned(bytes(raw), plan)
        self.assertEqual(result.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(result.output)
        self.assertTrue(any("image-size byte" in reason for reason in result.reasons))

        no_cut_raw = make_layout_rom(command_offset=0x200)
        no_cut = layout.plan_layout(no_cut_raw)
        self.assertEqual(no_cut.status, layout.STATUS_NO_CUT)
        refused = relocate.relocate_image(
            no_cut_raw,
            plan=replace(no_cut, reasons=("fatal structural reason",)),
        )
        self.assertEqual(refused.status, layout.STATUS_UNSUPPORTED)
        self.assertIsNone(refused.output)

    def test_output_pci_chain_reparses(self) -> None:
        raw = make_layout_rom(data_offset=0x800)
        plan = layout.plan_layout(raw, **synthetic_start())
        result = relocate.relocate_image(raw, plan=plan)
        self.assertEqual(result.status, layout.STATUS_PLANNED, result.reasons)

        parsed = rom.parse_pci_rom(result.output)
        self.assertEqual(len(parsed.images), len(plan.reference_graph.images))
        self.assertEqual(
            [image.code_type for image in parsed.images],
            [image.code_type for image in plan.reference_graph.images],
        )


if __name__ == "__main__":
    unittest.main()
