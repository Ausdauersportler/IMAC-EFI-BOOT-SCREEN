All vBIOS version stores here are based on the original PC card versions we found on the cards. 
The main adjustment was adding support for the internal eDP connected displays of iMac10,1 to iMac12,2.

Since a GOP BIOS does not support an EFI boot screen you need to install OpenCore via OCLP to get an emulated 
OpenCore boot picker.

If you add the EnableGop.ffs provided with each [OpenCore](https://github.com/acidanthera/opencorepkg) package to 
your iMac firmware you will get an EFI boot picker using the vBIOS available in this folder. The iMac9,1 would need a special version.

Windows UEFI support via OCLP/OpenCore. 
