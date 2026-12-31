"""Read-only fit evaluation of a final, already-inserted PCI option ROM."""

from dataclasses import dataclass
from typing import Optional, Tuple

try:
    from . import rom
except ImportError:
    import rom


LIMIT = 0x20000


@dataclass(frozen=True)
class FitResult:
    status: str
    limit: int = LIMIT
    efi_image_end_offsets: Tuple[int, ...] = ()
    max_efi_end: Optional[int] = None
    reasons: Tuple[str, ...] = ()


def evaluate_fit(data: object) -> FitResult:
    """Accept only a structurally unambiguous final ROM with EFI images."""
    try:
        parsed = rom.parse_pci_rom(data)
        trailing, trailing_reasons = rom.scan_trailing_images(data, parsed)
    except (TypeError, rom.ParseError) as exc:
        return FitResult("unsupported", reasons=(str(exc),))

    images = parsed.images + trailing
    ends = tuple(image.end for image in images if image.is_efi)
    maximum = max(ends, default=None)
    reasons = list(parsed.unsupported_reasons + trailing_reasons)
    if not ends:
        reasons.append("no EFI image found")
    for image in images:
        if image.pcir.indicator & 0x7F:
            reasons.append(f"image {image.index}: unsupported PCIR image-indicator bits")
        if image.is_efi:
            try:
                rom.validate_efi_header(data, image)
            except rom.ParseError as exc:
                reasons.append(f"image {image.index}: {exc}")
    if reasons:
        return FitResult("unsupported", LIMIT, ends, maximum, tuple(reasons))
    over_limit = tuple(f"EFI image ends at 0x{end:x}, above 0x{LIMIT:x}" for end in ends if end > LIMIT)
    return FitResult("does-not-fit" if over_limit else "fits", LIMIT, ends, maximum, over_limit)
