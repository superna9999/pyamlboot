<!--- SPDX-License-Identifier: GPL-2.0 OR MIT -->

# Description of burning firmware via the ADNL Protocol

ADNL is a new version of the firmware protocol. Unlike Optimus, in ADNL all commands are implemented through USB read/write, without additional USB requests (like `REQ_WRITE_MEM`, `REQ_TPL_CMD`).

Just like Optimus, the ADNL protocol is implemented in IPL (BootROM), SPL (BL2), and TPL (U-Boot) bootloaders.

The firmware algorithm is similar to the Optimus protocol:

1. **[IPL]** To load the new SPL into the device’s memory, first send the `download:00010000` command, followed by the file itself. The value `00010000` represents the size of the data being sent. Control is transferred to the new SPL with the `boot` command.
1. **[SPL]** Load and transfer control to the new TPL:
   1. Set the `burnsteps` variable to `0xc0040002` with the `setvar:burnsteps` command.
   1. Write the new TPL into the device's memory. The TPL is written using CBW (Control Block Word ?). CBW is a structure stored on the device that describes the data being received. CBW looks like this:
      | Offset | Name              |
      |--------|-------------------|
      | 0x00   | magic ('AMLC')    |
      | 0x04   | sequence          |
      | 0x08   | size              |
      | 0x0c   | offset            |
      | 0x10   | checksum_disabled |
      | 0x11   | done              |

      It is assumed that CBW is filled depending on burnsteps, which was set in the first step. CBW can be obtained with the getvar:cbw command. Thus, the writing algorithm looks like this:
      1. Get CBW by sending the `getvar:cbw` command.
      1. If the `done` field is not `0`, it means the new file is loaded into the device's memory.
      1. Write `size` bytes of data from the new BL2 at the `offset` from the CBW structure with the `download:<size>` command.
      1. Check the checksum of the data sent to the device by sending the `setvar:checksum` command.
      1. Go back to step 1.
   1. There is no direct command to transfer control to the new TPL. It is assumed that after the entire file is transferred, BL2 itself transfers control to it (possibly depending on `burnsteps`).
1. **[TPL]** Firmware of partitions:
   1. Send the [`oem disk_initial <erase>`](OPTIMUS.md#2-writing-partitions-to-disk).
   1. To provide information about the firmware partition, use the command: [`oem mwrite <image_size> <image_type> <media_type> <partition>`](OPTIMUS.md#2-writing-partitions-to-disk).
   1. Send the partition to the device in pieces in the following order::
      1. Send the `mwrite:verify=addsum` command.
      1. If the previous command returned the string `OKAY`, then the partition recording is successfully completed.
      1. If the previous command returned a string in the format `DATAOUT<size><offset>`, then read from the file at the `<offset>` of `<size>` bytes of data and send to the device.
      1. Read the checksum of the sent piece of data, and send the checksum (4 bytes) to the device.
      1. Go back to step 1.
   1. If necessary, check the checksum of the partition written to the device with the [`oem verify sha1sum <chksum>`](OPTIMUS.md#2-writing-partitions-to-disk).

## Protocol versions

The protocol version is reported by the BootROM in the identify reply. The flow above is protocol 5. Newer SoCs differ as follows:

### Protocol 6: BL2E stage

BL2 does not load U-Boot itself. After it has received its blocks, the device leaves the bus and enumerates again as **BL2E**. BL2E requests the rest of the bootloader (BL31, BL32, U-Boot) with CBWs, the same way BL2 does, and then runs U-Boot. BL2 and BL2E have no `burnsteps` variable, and take a block again if its checksum was wrong.

### Protocol 8: S7D BootROM

The BootROM reads the header of the bootloader before it takes the BL2:

1. Send the `firstsect` command. The device replies `DATA<size>`, send `<size>` bytes from the start of the bootloader image.
1. The **revision A** BootROM of S7D sends `firstsect:00000200` instead and takes a `BLOBHDR` sector. The bootloader embeds it at offset `0x43e00`. If the image starts with `@ML`, read the sector from there.

The `@AMLBOOT` header of the bootloader, at `bl2_max` from `platform.conf`, names the package it was built for (e.g. `S7D-s905a-2509091128`). The package of the device is byte `0xc` of chipinfo page 1; a bootloader built for another package must not be sent.

### CBW fields

The CBW returned by `getvar:cbw` is extended:

| Offset | Name              |
|--------|-------------------|
| 0x04   | magic ('AMLC')    |
| 0x08   | sequence (24 bit) |
| 0x0c   | size (24 bit)     |
| 0x10   | offset (24 bit)   |
| 0x14   | flags             |
| 0x15   | request type      |

Flags: bit 0 - no checksum is expected, bit 7 - the device sends data (not supported). Request type: `0` - send the data, `1` - done, `0xff` - busy, ask again later.

### TPL on S7D

1. `oem mwrite <size> <type> mem <name>` with media `mem` only loads an image into the memory of the device. Send, in this order, the `dtb` image, the `gpt` image and, if `oem sheader_need` replies `OKAY`, the `bootloader` image as `sheader`.
1. `oem disk_initial <erase>` creates the partitions from the `gpt` image if there is one, else from the device tree. Erase `0` erases nothing; it takes as long as the storage needs otherwise. With a GPT image and erase, `oem store rsv erase dtb` drops the saved device tree; without one, `oem store erase_gpt` and `oem store boot_erase bootloader 0` are sent. U-Boot may refuse these, which is not fatal.
1. Write the `gpt` image to the `store` media, then the partitions, the bootloader last. Without GPT the `_aml_dtb` partition is written first, with one it is written after the other partitions.
1. `oem save_setting` saves the environment.

### Reading partitions

`oem mread <size> normal <media> <partition>` starts a read. The device sends the data in blocks:

1. Send `mread:status=request`. The reply is `DATAIN0x<size>`, or `OKAY` after the last block.
1. Send `mread:status=upload` and read `<size>` bytes.
1. Send `mread:status=finish`, the reply is `OKAY`. Go back to step 1.

The device reads each block from its storage before it replies, so use a long timeout. The partition table is read this way from partition `gpt`.
