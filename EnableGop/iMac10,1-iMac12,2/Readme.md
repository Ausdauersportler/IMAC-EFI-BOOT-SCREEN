Repository for video bios files for the eDP family including the iMac10,1 (27 inch, only) , iMac11,1 (27 inch core2duo and Intel core-i) , 
iMac11,2 and iMac11,3, and finally iMac12m2 and iMac13, specifically. It will enable the EFI boot picker only on this particular iMac model
using a special adopted version of the [EnableGop] developed originally by [Mike Beaton](https://github.com/mikebeaton).

Please note the 21,5 inch iMac10,1 uses a different display connection (LVDS) and needs a different video BIOS you will find in a different folder.

Please also note that GCN cards (M4000, M5100, M6000, M6100, W5170M, W6170M, SX7100, W7170M) only service S3 sleep and wake in the 2011 iMacs when using a special iMac firmware supporting [IvyBridge](https://github.com/protocold/imac12x-ivy-firmware) and solving the GCN sleep/wake problem. So far only a W6170M in my iMac12,2 (IvyBridge 3570), a W5170M in one iMac12,1 (SandyBridge), and the M5100 in iMac12,2 (IvyBridge 3470) have been tested. Many thanks to [protocold](https://github.com/protocold) who published firmware 
