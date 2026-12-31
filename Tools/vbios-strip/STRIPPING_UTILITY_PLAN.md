# Legacy VBIOS Stripping Utility — Implementation Plan

## Confirmed scope

- Python 3 standard library only
- Utility directory: `Tools/vbios-strip/` (Phases 1–6 implemented)
- Strip-only utility; EFI driver insertion remains separate
- Compact only the removable legacy VGA span; preserve all non-cut data
- Never flash hardware
- Keep the trailing region within `0x40000` (exclusive) that follows the EFI images at its original offsets, so absolute ROM-file pointers into that region remain valid
- No card-specific runtime profiles or hardcoded offsets
- Inserter inventory completed; upstream EnableGop `vBiosInsert.sh` is the only automated GPU inserter found; EG2 and AMDGOP require separate adapters or remain manual
- Stripping is idempotent: when no removable VGA span remains, report `no-cut-needed` and leave the image unchanged
- Initial test set:
  - Stripping: W5170M, M5100 Elpida, W6170M
  - No-strip control: WX4130
  - Validation-scope exclusions (not runtime blacklists): WX4150 and RX480 variants

**Validation scope versus runtime status:** Unsupported-by-decision variants are excluded from the initial strip-validation set only. Runtime decisions remain structural: a proven `no-cut-needed` result may return unchanged bytes, while an unsupported or unsafe structure returns `unsupported` with no output. No strip output is claimed for an excluded variant.

**Whole-process fit requirement:** `LIMIT = 0x20000` (128 KiB). This limit is evaluated only after the complete strip-and-insert process. Every EFI image in the final ROM must end at or below `LIMIT`; otherwise the whole process returns `does-not-fit`, and no final output is written or flashed. Intermediate stripper output is not failed solely for final-fit reasons. Preserved trailing data does not count toward EFI fit.

**Offset-preservation constraint:** The parser must identify the trailing region structurally. Every byte in that region within `0x40000` (exclusive) must remain at exactly the same offset after stripping. If the layout cannot satisfy this, return `unsupported` and write no output. Absolute ROM-file pointers into the preserved region remain unchanged; relative pointers whose parent moves still require base-aware handling.

**Safety constraint:** UMC/MemoryTraining analysis must not be used as justification for deleting `0x38000`. Compaction is acceptable only when preserved offsets remain unchanged and every affected pointer is either provably relocated or proven to remain valid. Otherwise, the utility must refuse the image. The sole explicit exception is the x86 legacy initialization entry point at `0x03`–`0x05`: it may remain stale only under the documented assumption that EFI firmware never invokes legacy BIOS initialization. It must not be treated as a general pointer-safety exemption.

## Phase 1 — Build a generic, bounds-checked ROM parser (implemented)

Implemented components:

```text
rom.py       PCI option-ROM and PCIR parsing
atom.py      ATOM headers, command/data master tables, and versions
tests/       Synthetic valid and malformed images
```

Current components are `layout.py` (cut planning), `relocate.py` (pointer/checksum rewriting), and `cli.py` (safe output and reports).

Phase 1 status: 35 synthetic tests pass. Read-only validation succeeded on all 27 ORIG/GOP ROMs, including both master containers and 2,106 nonzero nested targets. Nested table declared extents are bounds-checked and retained; table-specific bytecode and pointer semantics remain explicitly unsupported until their layouts are proven and are not inferred.

The parser produces structured objects such as:

- Image spans and their kinds
- PCIR header and length-field locations
- ATOM ROM/command/data table locations
- Nested table references
- Preserved trailing regions and their fixed-offset requirements
- EFI image end offsets for final fit evaluation
- Planned cut and relocation operations

All parsing must be bounds-checked. Runtime decisions must be based on **structure and format revisions**, not filenames, marketing names, device IDs, or card-specific offset tables.

## Phase 2 — Detect the removable VGA region (implemented)

The cut planner should:

1. Walk the PCI option-ROM image chain.
2. Validate `0x55AA` and `PCIR` signatures.
3. Distinguish legacy VGA images from EFI/GOP images using image structure and class information.
4. Identify the removable VGA span using only proven structural boundaries. By default, start at the lowest 512-byte boundary at or after the end of all known legacy headers (`ceil(header_end / 0x200) * 0x200`), preserving that complete prefix. Cut length and endpoints otherwise may be arbitrary bytes; choose the largest safe byte span before the first header-referenced structure and validate it against the reference graph. Automatic cuts are limited to the region before the first required post-header structure: if that structure begins before the aligned candidate, return `no-cut-needed` rather than skipping required structures or cutting later padding/tables. Explicit justified unaligned starts and aligned cuts remain supported as regression cases. If the known headers or references cannot be bounded safely, return `unsupported` rather than guessing.
5. Account for PCIR chain termination and image indicator bits.
6. Handle the documented hidden ATOM table `0x22`.
7. Build a reference graph of every legacy-header-addressable structure, including PCI/PCIR fields, the ATOM ROM header, command/data masters, nested tables, hidden table `0x22`, EFI images, and preserved trailing spans. Reject a proposed cut that intersects any referenced span unless removal of that reference is explicitly justified. The only permitted stale reference is the explicitly approved EFI-only legacy initialization entry point described in Confirmed scope.
8. Preserve all non-cut data and keep the identified trailing region within `0x40000` at fixed offsets.
9. Record EFI image spans and end offsets for final fit evaluation.

If no removable VGA span remains, return `no-cut-needed` as a successful no-op with unchanged output. Repeated invocation must not cut additional data. Final whole-process fit evaluation is deferred to the batch/insertion stage.

If there are multiple plausible VGA spans, unsupported image types, overlapping structures, or unclear PCIR termination, the planner returns `unsupported` with an explanation. It must not guess.

Phase 2 checkpoint: 64 tests passed at that stage. Read-only GOP planning produces cuts beginning at `0x400` for W5170M, M5100 Elpida, and W6170M. WX4130 returns `no-cut-needed`: its first required post-header structure starts at `0x300`, before the aligned `0x400` candidate, and its derived EnableGop image leaves the legacy section byte-identical. The planner does not advance past required ATOM tables or cut later `0xFF` padding.

## Phase 3 — Compact the removable span and preserve trailing offsets (implemented)

Let `tail_start` be the structurally identified start of the trailing region after the last EFI image, and let `legacy_end` be the end of the PCI image containing the cut. For a cut span `[cut_start, cut_end)`, require `cut_start < cut_end <= legacy_end <= tail_start`. Let `d = cut_end - cut_start`, `p = d mod 512`, and `q = d - p`.

The safe layout is:

```text
output = input[0:cut_start]
       + input[cut_end:legacy_end]
       + 0x00 padding of length p
       + input[legacy_end:tail_start]
       + 0x00 padding of length q
       + input[tail_start:]
```

The first padding keeps the legacy image length integral in 512-byte units. The second keeps subsequent PCI images aligned and leaves the trailing suffix at its original offsets. Data in `[cut_end, legacy_end)` shifts left by `d`; data in `[legacy_end, tail_start)` shifts left by `q`; data from `tail_start` onward stays in place. Output length is unchanged because `p + q = d`. For a 512-byte-multiple cut, `p = 0` and `q = d`, so the known aligned-cut layout is a special case. If `tail_start` cannot be identified unambiguously, if the cut overlaps the preserved region, or if the padding cannot be placed without invalidating the PCIR image chain, return `unsupported` and write no output.

All non-cut bytes are preserved. Record EFI image end offsets for final whole-process fit evaluation. Intermediate output is not failed for final-fit reasons. Structural errors and unsafe pointer handling still fail. Relocation must use the actual region-specific delta: `d` for targets in `[cut_end, legacy_end)`, `q` for targets in `[legacy_end, tail_start)`, and zero for preserved trailing targets.

The relocation engine must distinguish:

- Absolute ROM-file offsets
- Offsets relative to a parent table
- PCIR length fields
- ATOM master-table pointers
- Nested ATOM table offsets
- Pointer-like values inside ATOM bytecode
- Values that merely resemble offsets but are not pointers

Every pointer whose target moves is updated, including absolute and relative ATOM pointers and pointer-like values inside bytecode when the format is understood. Absolute ROM-file pointers into the preserved trailing region do not change because their targets do not move. This includes the RX480 UMC target at `0x38000` when that blob is in the preserved region: its `ucode_rom_startaddr` and any `MemoryTraining` immediate with that same absolute ROM target remain unchanged. Relative pointers into a fixed target may still need adjustment when their parent table moves. Unknown pointer semantics cause refusal.

If a pointer targets the removed VGA region, the image is rejected unless removal of that reference is explicitly justified. If a pointer’s meaning or base is unknown, the utility refuses the image.

Recompute every checksum whose coverage changes, including the legacy ROM checksum at `0x21`, and update both legacy image-length fields where applicable.

**Critical invariant:** all non-cut data is preserved, the preserved trailing region remains at its original offsets, and no stale pointer remains in relocated content except the explicitly documented EFI-only legacy initialization entry-point exception. Final EFI fit is evaluated only in the whole-process stage.

Phase 3 status: relocation, region-specific pointer updates, PCI/PCIR length updates, legacy checksum repair, preserved-suffix checks, and PCI-chain re-parsing are implemented. Supplied plans are revalidated against a fresh input graph. Nested command streams are decoded from the command header; relative control-flow targets and master indices are bounds-checked, and a ROM-base data-block selection or unknown instruction is refused. Nested data tables are checked against known index/revision layouts, including the zero-filled form of the hidden slot. Unproven nested payloads still prevent relocation. A `no-cut-needed` result remains an unchanged no-op.

## Phase 4 — Safe CLI and output behavior (implemented)

The CLI should provide:

- Read-only input handling
- Output path different from input path
- No overwrite by default
- Atomic output through a temporary file and atomic no-replace publication (hard link on supported POSIX filesystems; never overwrite an existing destination)
- `--dry-run`
- Machine-readable JSON report, including usage errors when `--json` is requested
- Distinct outcomes for success, no-cut-needed, and unsupported input; success and `no-cut-needed` are exit code 0, unsupported input and operational failures are exit code 1 with no output, and command-line usage errors are exit code 2

The report should include:

- Input and output SHA-256 hashes
- Detected image spans
- Cut span and length
- Relocated structures and pointers
- Preserved trailing spans
- EFI image end offsets for final fit evaluation
- Warnings and unsupported reasons

No best-effort output should be written after a safety refusal.

Phase 4 status: the CLI supports read-only input, alias/collision refusal, dry-run, JSON reports, atomic no-replace output, cleanup, and the documented exit codes. Failed non-dry-run writes clear actual-output hash metadata. The current full suite passes 97 tests, including synthetic end-to-end CLI and relocation cases.

## Phase 5 — Validation against the confirmed test set (implemented)

Reference images and expected results belong **only in tests**, not in runtime logic.

| Fixture | Test-only oracle |
|---|---|
| W5170M | Cut `[0x400, 0x9d76)`; command/data pointers `0x9d76`/`0x9e1c` become `0x0400`/`0x04a6` |
| M5100 Elpida | Cut `[0x400, 0xa174)`; pointers `0xa174`/`0xa21a` become `0x0400`/`0x04a6` |
| W6170M | Cut `[0x400, 0xa10e)`; pointers `0xa10e`/`0xa1b4` become `0x0400`/`0x04a6`; hidden slot `0x22` is preserved |
| WX4130 | No-strip control; legacy layout remains unchanged |
| WX4150 variants | Excluded from initial strip validation; no variant-specific runtime rules are assumed |
| RX480 variants | Excluded from initial strip validation; existing derived images are not golden strip outputs |

The EnableGop-derived images shorten the legacy image by `0x9a00`, `0x9e00`, and `0x9e00`, respectively, but also change the legacy preamble and, for W6170M, the Object_Info table. Their table offsets would require replacing bytes before `0x400`. The strip-only utility preserves that prefix and uses the Phase 2 structural cuts and Phase 3 padding instead. `tests/test_fixtures.py` independently constructs each expected strip-only image and verifies full byte equality, reparsing, the legacy checksum, fixed trailing offsets, and an unchanged second pass.

Additional tests should cover:

- PCIR length and termination updates
- ATOM master and nested offsets
- Hidden table `0x22`
- Checksum repair
- Trailing-data hash preservation
- Offset-preserving compaction preserves non-cut data and keeps trailing offsets unchanged
- Arbitrary byte cuts use `p = d mod 512` and `q = d - p` padding with region-specific pointer deltas
- The explicit EFI-only legacy initialization entry-point exception is tested without weakening other stale-pointer refusals
- Already stripped input returns `no-cut-needed` without additional cuts
- UMC absolute pointers remain unchanged when the UMC blob is preserved; relative pointers are handled by base semantics
- A layout that would move the preserved trailing region is refused
- Truncated and malformed ROMs
- Ambiguous VGA layouts
- Unknown ATOM revisions
- Unknown pointer classes
- Output collision, dry-run behavior, and idempotent repeated stripping

For WX4130, and for any already stripped image, the expected stripper behavior is a successful `no-cut-needed` report with unchanged output when no cut is needed. Final EFI fit is evaluated in Phase 6. Running the utility a second time must not remove additional data.

## Phase 6 — Final whole-process EFI fit evaluation (implemented)

After insertion, run `python3 cli.py CANDIDATE.rom --check-fit [--json]` on the staged final ROM before publishing it. The check is read-only and does not strip or insert. It reports each structurally identified EFI image end, including standalone EFI images after PCIR chain termination. Every EFI image must end at or below `LIMIT`. If any EFI image ends above `LIMIT`, the result is `does-not-fit`; malformed or ambiguous images return `unsupported`. Exit status is 0 for `fits`, 1 for either refusal. The fixed-offset trailing-region rule is independent of this EFI fit check; trailing data that is not an EFI image does not count.

Tests for this stage cover exact fit at `LIMIT`, an EFI image crossing or exceeding it, and an already stripped intermediate image whose final inserted EFI result is over-limit.

## Phase 7 — Lightweight AI model workflow

The work has used bounded child agents with the session's Mistral 5 nano model and low thinking effort selected by the user. Completed assignments are:

1. ROM/ATOM parser and unit tests
2. PCI/VGA cut planner
3. Offset-preserving compaction, pointer handling, and checksum handling (with conservative payload refusal)
4. CLI, reporting, and atomic output

Remaining assignments are:

5. Real-fixture validation after nested ATOM payload semantics are proven, then the final whole-process EFI fit validator and batch adapter
6. Independent final review against fixed-offset, pointer, final-fit, and refusal invariants

Each lightweight model should receive:

- A narrowly scoped file set
- An explicit API contract
- The relevant fixture tests
- The prohibition on card-specific runtime data
- The prohibition on trailing-data deletion
- The prohibition on flashing or external writes
- A requirement to return `unsupported` rather than infer undocumented pointer formats

Deterministic tests and independent review remain the source of truth.

## Validation-scope exclusions

WX4150 and RX480 variants are excluded from the initial strip-validation set by decision. This is not a runtime blacklist and no variant-specific cut or pointer rules are assumed. A structurally proven `no-cut-needed` result may return unchanged bytes; an unsupported or unsafe structure returns `unsupported` with no output. No strip output is claimed for these variants.
