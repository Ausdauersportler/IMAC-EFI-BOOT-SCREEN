This is the new repository for all EnableGop video bios aka vBIOS files. These versions provide an EFI boot picker after flashed into the chip of your MXM graphics card.

All vBIOS versions uploaded here are created to use in Apple iMac models, only. No support for any PC laptops here.
Supported iMac models:

| Apple iMac model name | iMac identifier | display control |
| ------------- |-------------------------|-----------------|
| Early 2009 iMac 21,5 | iMac9,1 | LVDS |
| Mid 2009 iMac 21,5 | iMac10,1 | LVDS |
| Mid 2010 iMac 21,5 | iMac11,2 | eDP |
| Mid 2011 iMac 21,5 | iMac12,1 | eDP |
| Late 2009 iMac 27 (Core 2 Duo)| iMac10,1 | eDP |
| Late 2009 iMac 27 (Core i)| iMac11,1 | eDP |
| Mid 2010 iMac 27 (Core i)| iMac11,3 | eDP |
| Mid 2011 iMac 27 (Core i)| iMac12,2 | eDP |

The first two models need LVDS, the iMac9,1 with an older firmware release needs a special EnableGop version. We put only all files together in a single folder, which support the model family as described below:

| folder name | vBIOS versions created for this model and display control technology and EnableGop driver  |
| ------------- |------------------------------------------------------------------------------------|
| iMac9,1:  | LVDS version for iMac9,1 with special EnableGop9,1 driver | 
| iMac10,1(LVDS): |  LVDS version for 21,5 inch iMac10,1 | 
| iMac10,1-iMac12.2: | eDP versions for all other eDP iMacs |

You cannot mix versions and use them in different iMac models. Find out which iMac model you own and navigate to the folder where the fitting files are located. Most importantly take a picture of your new graphics card before installing it and find out the VRAM vendor. It will help you to find and flash the correct version.

General file naming convention:

All file names begin with the graphics card marketing name chosen by the vendor, i.e. *WX4130* (AMD Radeon Pro WX 4130). The file name will also contain the *EnableGop* tag because this driver has been added, i.e *WX4130-EnableGop.rom*. 

Some files may contain VRAM vendor and type tags like *Elpida*, *Samsung*, and *Hynix*. 
Hynix memory comes on two different flavors, so tags like *AFR* and *BFR* may be included.
Some files just contain just an *ALT* name tag (same as above, but it provides just an alternative VRAM support version without naming special vendors). If the normal version causes problems try the *ALT* version.

Since not all GPU chips are really identical (binning ) some cards may run with higher VRAM or core clock speed settings. The WX4170 versions are forcing such higher clock speeds. If you experience any form of instability use the slightly lower clocked WX4150 versions, instead. One cannot change the GPU chip characteristics after production. We usually did not change power, voltage or clock settings to avoid any stability issues. But we cannot guarantee you got a card running well with vBIOS versions provided here.

Note:
The recent version of the EnableGop driver is V1.4 - I may update all vBIOS files in future, but I will only provide such updates if serious issues will be fixed. So far - as iMacs are concerned - no such issues are known. Each card works well even with the first public 1.1 release.
