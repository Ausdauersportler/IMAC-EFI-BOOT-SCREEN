The files were uploaded here for educational purposes, read the wiki about the construction process. 
There are three ways to make this vBIOS versions usable:

1. add EDIDParser.ffs and CoreEG2.fss to the iMac firmware and flash it using a clip -> EFI boot picker on alt/option
2. convert the EDIDParser.efi and CoreEG2.efi into rom modules and add them to the vBIOS after getting some place by deleting VGA part (read the wiki) -> EFI boot picker on alt/option
3. add EDIDParser.efi and CoreEG2.efi to the OpenCore Driver section -> use the OpenCore boot screen by pressing ESC on boot, no alt/option

These EFI compatible vBIOS versions are based on Apples own EG2 driver (extracted from different MacBookPro and iMac firmware).
Most native experience when using these EG2 versions, no glitches and no display sync problems. 
Optimal choice for macOS only systems.

UEFI Windows support only with AMD GOP injection via OCLP. 
