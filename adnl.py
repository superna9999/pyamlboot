#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0 OR MIT
# -*- coding: utf-8 -*-

__license__ = "GPL-2.0"
__author__ = "Arseniy Krasnov"
__email__ = "avkrasnov@salutedevices.com"
__copyright__ = "Copyright (c) 2024, SaluteDevices"
__version__ = '0.0.1'

import hashlib
import io
import json
import logging
import os
import re
import time

from collections import namedtuple

from enum import IntEnum
from types import DynamicClassAttribute

import usb.core
import usb.util

ADNL_REPLY_OKAY = 'OKAY'
ADNL_REPLY_FAIL = 'FAIL'
ADNL_REPLY_INFO = 'INFO'
ADNL_REPLY_DATA = 'DATA'

USB_IO_TIMEOUT_MS = 5000
# Replies which are sent only after the device has written to its storage
USB_STORAGE_TIMEOUT_MS = 120000
USB_BULK_SIZE = 16384
USB_READ_LEN = 512

AMLOGIC_VENDOR_ID = 0x1b8e
AMLOGIC_PRODUCT_ID = 0xc004

BOOTROM_BURNSTEPS_0 = 0xC0040000
BOOTROM_BURNSTEPS_1 = 0xC0040001
BOOTROM_BURNSTEPS_2 = 0xC0040002
BOOTROM_BURNSTEPS_3 = 0xC0040003

TPL_BURNSTEPS_0 = 0xC0041030
TPL_BURNSTEPS_1 = 0xC0041031
TPL_BURNSTEPS_2 = 0xC0041032


class Stage(IntEnum):
    """
    Enum with boot stages of Amlogic SoC.
    """
    ROM = 0
    SPL = 8
    # Protocol 6 only: the second SPL stage, which loads the TPL
    BL2E = 12
    TPL = 16

    @DynamicClassAttribute
    def name(self):
        """
        Method provides custom mapping between Enum member and
        user-friendly name of the boot stage in terms of Amlogic.
        """
        name = {
            self.ROM: "BootROM",
            self.SPL: "BL2",
            self.BL2E: "BL2E",
            self.TPL: "U-Boot",
        }.get(self)

        if name:
            return name

        # If self (i.e. Enum member) is not found in the dict, then
        # get() would return None by default. Hence return default name
        # of Enum member in such case.
        return super().name


class SocFamily(IntEnum):
    """
    Map of SoC Family name to numeric ID.
    """
    A1 = 0x2c
    C1 = 0x30
    SC2 = 0x32
    C2 = 0x33
    T5 = 0x34
    T5D = 0x35
    T7 = 0x36
    S4 = 0x37
    S7D = 0x47


class FeatSecurebootMask(IntEnum):
    """
    Defines secureboot bit inside FEAT for different SoCs.
    """
    A1 = 0x1
    C1 = 0x1
    C2 = 0x1
    T5 = 0x10
    T5D = 0x10


class CBW:
    def __init__(self, msg) -> None:
        magic = msg[4:8].tobytes().decode()

        if magic != 'AMLC':
            raise RuntimeError('Unexpected CBW magic')

        # 24 bits each, the 4th byte is not set
        self._seq = int.from_bytes(msg[8:11], 'little')
        self._size = int.from_bytes(msg[12:15], 'little')
        self._offs = int.from_bytes(msg[16:19], 'little')
        # Flags: bit 0 - no checksum, bit 7 - device sends data
        if msg[20] & 0x80:
            raise RuntimeError('CBW requests an upload, not supported')
        self._need_checksum = not msg[20] & 1
        # Request type: 0 - send data, 1 - end, 0xff - busy, ask again later
        self._req = msg[21]
        if self._req not in (0, 1, 0xff):
            raise RuntimeError(f'Unexpected CBW request type {self._req:#x}')

    def seq(self):
        return self._seq

    def size(self):
        return self._size

    def done(self):
        return self._req == 1

    def busy(self):
        return self._req == 0xff

    def need_checksum(self):
        return self._need_checksum

    def offset(self):
        return self._offs


def adnl_get_prefix(msg):
    return msg[:4].tobytes().decode()


def adnl_checksum(buf):
    # This checksum is used to verify part of image, transmitted by
    # USB. It is not for verifying entire partition image.
    return sum(int.from_bytes(buf[i:i + 4], 'little')
               for i in range(0, len(buf), 4)) & 0xffffffff


def send_cmd(epout, epin, cmd, expected_res=ADNL_REPLY_OKAY,
             timeout=USB_IO_TIMEOUT_MS):
    '''
    Any command reply looks like:
        | header (4b) | payload |, where
    * header is a kind of ack for cmd, with values: OKAY, FAIL, INFO or DATA
    * payload depends on the cmd type
    '''
    epout.write(cmd, USB_IO_TIMEOUT_MS)
    msg = read_reply(epin, timeout)
    header = adnl_get_prefix(msg)

    if header != expected_res:
        raise RuntimeError(f'Unexpected reply:{header} to cmd:{cmd}')

    return msg


def read_reply(epin, timeout=USB_IO_TIMEOUT_MS):
    # U-Boot reports the progress of long commands with INFO replies before
    # the final one
    while True:
        msg = epin.read(USB_READ_LEN, timeout)
        if len(msg) < 4:
            raise RuntimeError(f'Too short reply: {len(msg)}')
        if adnl_get_prefix(msg) != ADNL_REPLY_INFO:
            return msg


def reply_str(msg):
    return msg.tobytes().split(b'\x00', 1)[0].decode()


Identity = namedtuple('Identity', 'protocol minor stage')


def adnl_identify(epout, epin):
    '''
    Identify command reply:
    * msg[4]  - protocol type: 3 - Optimus, 5 - ADNL, 6 - ADNL of SC2 and
                newer (BL2E stage), 8 - BootROM of S7D (first sector stage)
    * msg[5]  - minor version, e.g. the revision of the S7D BootROM
    * msg[7]  - stage of bootstrap, see stages dict
    * msg[11] - pages map
    '''
    msg = send_cmd(epout, epin, 'getvar:identify')
    # extra checks for this type of command
    if msg[4] not in (5, 6, 8):
        raise RuntimeError(f'Unexpected protocol {msg[4]} in reply to '
                           '"identify"')

    return Identity(msg[4], msg[5], Stage(msg[7]))


def send_cmd_identify(epout, epin):
    return adnl_identify(epout, epin).stage


def get_chipinfo(epout, epin, page, offset=None, nbytes=None):
    """
    Chipinfo is an information, consisting of several 'pages' with the size of
    64 bytes. First 4 bytes represent particular 'page', e.g.:
      * chipinfo-0: is index page (00: 58444E49 ... | 'X D N I')
      * chipinfo-1: is chip page  (00: 50494843 ... | 'P I H C')
      * chipinfo-3: is ROM page   (00: 564D4F52 ... | 'V M O R')

    By default, function returns whole 'page', otherwise - the requested
    'nbytes' from specified 'offset' inside the 'page'.
    """
    stage = send_cmd_identify(epout, epin)
    if stage not in (Stage.ROM, Stage.SPL):
        raise RuntimeError(f"chipinfo-{page} can't be queried from "
                           f"stage:{stage.name}. Programmer error.")

    if not 0 <= page <= 7:
        raise RuntimeError(f"page index:{page} is out of range [0, 7]")

    # Cut off header of reply msg
    msg = send_cmd(epout, epin, f"getvar:getchipinfo-{page}")[4:]
    if offset is None:
        offset = 0
    if nbytes is None:
        nbytes = msg.buffer_info()[1]
    if offset > 0 and offset + nbytes >= msg.buffer_info()[1]:
        raise RuntimeError("Bad parameters: out of bound access")

    return msg[offset : offset + nbytes]


def adnl_get_feat(epout, epin):
    """
    FEAT is 4 bytes value, residing in 'chipinfo-1'-page. Sometimes FEAT is
    printed out by bootROM or SPL into UART. This value consists of flags.
    """
    feat = get_chipinfo(epout, epin, 1, offset=0x24, nbytes=4)
    return int.from_bytes(feat, "little")


def adnl_get_soc_family_id(epout, epin):
    """
    SoC Family is 4 byte value from 'chipinfo-1'-page.
    """
    soc_fid = get_chipinfo(epout, epin, 1, offset=0x4, nbytes=4)
    return SocFamily(int.from_bytes(soc_fid, "little"))


def is_secureboot_enabled(epout, epin):
    stage = send_cmd_identify(epout, epin)

    if stage != Stage.ROM:
        raise RuntimeError(
            f"Non suitable stage:{stage.name} for 'secureboot' query"
        )

    feat = adnl_get_feat(epout, epin)
    soc_fid = adnl_get_soc_family_id(epout, epin)
    sb_mask = FeatSecurebootMask[soc_fid.name]

    logging.info("SoC family '%s' (%#x): FEAT is %#x, secureboot mask:%#x",
                 soc_fid.name, soc_fid, feat, sb_mask)

    return feat & sb_mask


def send_burnsteps(epout, epin, burnstep):
    send_cmd(epout, epin, 'setvar:burnsteps', ADNL_REPLY_DATA)

    # 'burnsteps' needs extra argument
    send_cmd(epout, epin, burnstep.to_bytes(4, 'little'))

def tpl_mwrite(epout, epin, item, media, part_name):
    # To send an image, first send the following command:
    # 'oem mwrite <image size> <normal|sparse> <store|mem> <partition name>'
    # Reply must be 'OKAY'. Media 'mem' only loads the image into the
    # device's memory: U-Boot takes the partition layout from the 'dtb'
    # and 'gpt' images and the secure header from the 'sheader' image.
    oem_cmd = (f'oem mwrite 0x{item.size():x} {item.file_type()} '
               f'{media} {part_name}')
    send_cmd(epout, epin, oem_cmd)

    while True:
        # Partition is sent step by step, each step starts from
        # command 'mwrite:verify=addsum', reply is 'DATAOUTX:Y'.
        # X is number of bytes, which device expects in this step.
        # Y is offset in the partition image. Both X and Y are in
        # hex format. If reply is 'OKAY' instead of 'DATAOUTX:Y',
        # then current step is done. After both 'X' and 'Y' are
        # received, 'X' number of bytes are sent by blocks, each
        # block is 16KB max. After 'X' bytes are transmitted,
        # control sum packet is sent. It is trimmed by 4 bytes.
        # Valid reply for checksum is 'OKAY'. Step is done, now
        # go to this step again to send rest of partition.
        # After entire parition is sent, checksum verification for
        # just transmitted partition is performed. To do this,
        # client sends 'oem verify sha1sum X', where 'X' is SHA1
        # hash for the whole parition image (currently only SHA1
        # is supported). In case of successful verification,
        # device replies 'OKAY'.

        epout.write('mwrite:verify=addsum', USB_IO_TIMEOUT_MS)
        strmsg = reply_str(read_reply(epin))

        if strmsg.startswith(ADNL_REPLY_OKAY):
            logging.info('Sending "%s" is done', part_name)
            break

        if not strmsg.startswith('DATAOUT'):
            raise RuntimeError(
                f'Unexpected reply to "mwrite:verify=addsum": {strmsg}')

        size_offs = strmsg[7:].split(':')
        size = int(size_offs[0], 16)
        offs = int(size_offs[1], 16)

        item.seek(offs)
        buf = item.read(size)
        sum_res = adnl_checksum(buf)
        buf_offs = 0

        while size > 0:
            to_send = min(size, USB_BULK_SIZE)
            epout.write(buf[buf_offs:buf_offs + to_send], USB_IO_TIMEOUT_MS)
            size -= to_send
            buf_offs += to_send

        bytes_sum = [(sum_res >> i) & 0xff for i in range(0, 32, 8)]

        # The device acks the checksum after it has written the data
        try:
            send_cmd(epout, epin, bytes_sum, timeout=USB_STORAGE_TIMEOUT_MS)
        except RuntimeError as e:
            raise RuntimeError('CRC error during tx') from e


def tpl_burn_partition(part_item, aml_img, epout, epin):
    part_name = part_item.sub_type()
    logging.info('Burning partition "%s" (%s, 0x%x bytes)', part_name,
                 part_item.file_type(), part_item.size())
    tpl_mwrite(epout, epin, part_item, 'store', part_name)

    if not part_item.is_verify():
        return

    # get 'VERIFY' entry for this partition, e.g. 'sha1sum <hex>'
    verify_item = aml_img.item_get('VERIFY', part_name)
    verify_item.seek(0)
    tpl_verify(epout, epin, verify_item.read().decode('utf-8'))


def tpl_verify(epout, epin, checksum):
    # Checksum of the last image written, 'sha1sum <hex>'
    logging.info('Verifying partition checksum using SHA1...')
    try:
        # The device reads the partition back meanwhile
        send_cmd(epout, epin, f'oem verify {checksum}',
                 timeout=USB_STORAGE_TIMEOUT_MS)
    except RuntimeError as e:
        raise RuntimeError('CRC error for partition') from e

    logging.info('OK')


class FileImage:
    '''
    Partition image file, an Android sparse image or a raw one. It is sent
    like the partition items of an Amlogic image.
    '''
    SPARSE_MAGIC = 0xed26ff3a

    def __init__(self, path):
        self._file = open(path, 'rb')
        self._size = os.fstat(self._file.fileno()).st_size
        magic = int.from_bytes(self._file.read(4), 'little')
        self._file_type = 'sparse' if magic == self.SPARSE_MAGIC else 'normal'

    def size(self):
        return self._size

    def file_type(self):
        return self._file_type

    def seek(self, offset):
        self._file.seek(offset)

    def read(self, size=-1):
        return self._file.read(size)

    def sha1sum(self):
        sha1 = hashlib.sha1()
        self._file.seek(0)
        while chunk := self._file.read(1 << 20):
            sha1.update(chunk)
        return sha1.hexdigest()


def tpl_disk_initial(epout, epin, erase_code):
    # Initializes the storage, see WipeFormat for the erase codes.
    # Code 0 erases nothing.
    logging.info('Initializing storage (erase %d)...', erase_code)
    # Erasing takes as long as the storage needs, 0 is no timeout
    send_cmd(epout, epin, f'oem disk_initial {erase_code}',
             timeout=0 if erase_code else USB_STORAGE_TIMEOUT_MS)


def tpl_flash_file(epout, epin, image, part_name):
    logging.info('Writing "%s" (%s, 0x%x bytes)', part_name,
                 image.file_type(), image.size())
    tpl_mwrite(epout, epin, image, 'store', part_name)
    # Of the file as sent, also for sparse images
    tpl_verify(epout, epin, f'sha1sum {image.sha1sum()}')


def tpl_mread(epout, epin, media, part_name, size, out):
    '''
    Reads 'size' bytes from the start of the partition into the file 'out'.
    The device sends the data in blocks:
      'mread:status=request' -> 'DATAIN0x<size>', or 'OKAY' after the end
      'mread:status=upload'  -> <size> bytes of data
      'mread:status=finish'  -> 'OKAY'
    '''
    send_cmd(epout, epin, f'oem mread 0x{size:x} normal {media} {part_name}',
             timeout=USB_STORAGE_TIMEOUT_MS)

    done = 0
    while True:
        # The device reads the block from its storage before it replies
        epout.write('mread:status=request', USB_IO_TIMEOUT_MS)
        strmsg = reply_str(read_reply(epin, USB_STORAGE_TIMEOUT_MS))

        if strmsg == ADNL_REPLY_OKAY:
            break
        if not strmsg.startswith('DATAIN'):
            raise RuntimeError(
                f'Unexpected reply to "mread:status=request": {strmsg}')

        block = int(strmsg[6:], 16)
        epout.write('mread:status=upload', USB_IO_TIMEOUT_MS)
        data = bytearray()
        while len(data) < block:
            data += epin.read(block - len(data), USB_IO_TIMEOUT_MS)
        out.write(data[:block])

        send_cmd(epout, epin, 'mread:status=finish')
        done += block
        logging.debug('%s: 0x%x/0x%x', part_name, done, size)

    if done != size:
        raise RuntimeError(f'Read 0x{done:x} bytes of "{part_name}" '
                           f'instead of 0x{size:x}')


def tpl_read_gpt(epout, epin):
    '''
    Returns the partitions of the GPT of the device: name -> (offset, size)
    '''
    lba = 512
    # Protective MBR, header and 128 entries
    buf = io.BytesIO()
    tpl_mread(epout, epin, 'store', 'gpt', 34 * lba, buf)
    gpt = buf.getbuffer()

    hdr = gpt[lba:2 * lba]
    if hdr[:8] != b'EFI PART':
        raise RuntimeError('No GPT on the device')
    entries = int.from_bytes(hdr[72:80], 'little') * lba
    count = int.from_bytes(hdr[80:84], 'little')
    entry_size = int.from_bytes(hdr[84:88], 'little')
    if entries + count * entry_size > len(gpt):
        raise RuntimeError(f'GPT has too many entries: {count}')

    parts = {}
    for i in range(count):
        entry = gpt[entries + i * entry_size:entries + (i + 1) * entry_size]
        if not any(entry[:16]):
            continue
        first = int.from_bytes(entry[32:40], 'little')
        last = int.from_bytes(entry[40:48], 'little')
        name = entry[56:128].tobytes().decode('utf-16-le').rstrip('\x00')
        parts[name] = (first * lba, (last - first + 1) * lba)

    return parts


def send_and_handle_cbw(epout, epin):
    # CBW seems to be Control Block Word. This structure is used
    # during SPL stage. Devices requests blocks of TPL image
    # using this structure.
    logging.info('Requesting CBW...')
    msg = send_cmd(epout, epin, 'getvar:cbw')
    logging.debug('CBW: %s', msg[4:24].tobytes().hex())

    return CBW(msg)


def platform_conf(aml_img):
    '''
    Item 'platform.conf' describes the SoCs the image is for: JSON with hex
    numbers, e.g. {"soc_ids":{"S7D":0x47},
    "package_ids":{"S7D":{"s905a":3,"s905x5m":1}},"bl2_max":{"S7D":0x43800}}
    '''
    item = next(aml_img.items('conf', 'platform'), None)
    if item is None:
        return None
    item.seek(0)
    text = re.sub(r'0x[0-9a-fA-F]+', lambda m: str(int(m[0], 16)),
                  item.read().decode())
    return json.loads(text)


def check_bootloader_package(epout, epin, item, aml_img, family):
    '''
    A bootloader is built for one package of the SoC, e.g. for the S905A or
    the S905X5M of S7D, which share the image format. Its '@AMLBOOT' header
    names it, e.g. 'S7D-s905a-2509091128'.
    '''
    conf = platform_conf(aml_img)
    if not conf:
        return
    soc = next((name for name, fid in conf['soc_ids'].items()
                if fid == family), None)
    if soc is None:
        raise RuntimeError(f'Image is not for SoC family {family:#x}')
    packages = conf.get('package_ids', {}).get(soc)
    bl2_max = conf.get('bl2_max', {}).get(soc)
    if not packages or bl2_max is None:
        return

    pkg_id = get_chipinfo(epout, epin, 1, offset=0xc, nbytes=1)[0]
    pkg = next((name for name, pid in packages.items() if pid == pkg_id),
               None)
    if pkg is None:
        raise RuntimeError(f'Unknown package {pkg_id} of SoC {soc}')

    item.seek(bl2_max)
    hdr = item.read(0x80)
    # Version 1 has no chip string
    if hdr[0x20:0x28] != b'@AMLBOOT' or hdr[0x28] < 2:
        return
    chip = hdr[0x2c:0x40].split(b'\x00', 1)[0].decode()
    if chip.split('-')[1:2] != [pkg]:
        raise RuntimeError(f'Bootloader is for {chip}, the device is a '
                           f'{soc} {pkg}')
    logging.info('Bootloader %s is for this %s %s', chip, soc, pkg)


def send_first_sector(epout, epin, item, rev_a):
    '''
    BootROMs of protocol 8 read the header of the bootloader first, from the
    first sector of the image. The revision A BootROM of S7D reads a
    'BLOBHDR' sector instead, the bootloaders embed one at 0x43e00.
    Returns the offset of the BL2 in the image.
    '''
    item.seek(0)
    sect = item.read(0x1000)
    cmd = 'firstsect'
    if rev_a:
        cmd = 'firstsect:00000200'
        if sect[:3] == b'@ML':
            item.seek(0x43e00)
            sect = item.read(0x1000)
        if sect[:7] != b'BLOBHDR':
            raise RuntimeError('Bootloader has no sector for the revision A '
                               'BootROM')

    msg = send_cmd(epout, epin, cmd, ADNL_REPLY_DATA)
    size = int(reply_str(msg)[4:], 16)
    if size > len(sect):
        raise RuntimeError(f'BootROM asks for 0x{size:x} bytes of first '
                           'sector')
    logging.info('Sending first sector (0x%x bytes)...', size)
    send_cmd(epout, epin, sect[:size])

    return 0x1000


def run_bootrom_stage(epout, epin, aml_img, has_secureboot, ident):
    (sub_type, boot_type) = (
        ("DDR_ENC", "secure") if has_secureboot else ("DDR", "normal")
    )

    logging.info("Device's %s boot is in progress...", boot_type)

    item = aml_img.item_get('USB', sub_type)

    logging.info('Running ROM stage...')
    # May be, sequence of commands below is not necessary,
    # but as from the device side there is closed ROM code
    # which replies to this commands, let's follow with these
    # commands as in vendor's code.
    send_cmd(epout, epin, 'getvar:serialno')
    send_cmd(epout, epin, 'getvar:getchipinfo-1')
    send_cmd(epout, epin, 'getvar:getchipinfo-0')
    send_cmd(epout, epin, 'getvar:getchipinfo-1')
    send_cmd(epout, epin, 'getvar:getchipinfo-2')
    send_cmd(epout, epin, 'getvar:getchipinfo-3')
    # BootROMs of protocol 6 and newer have no 'burnsteps' variable
    has_burnsteps = ident.protocol < 6
    if has_burnsteps:
        send_burnsteps(epout, epin, BOOTROM_BURNSTEPS_0)
    family = int.from_bytes(get_chipinfo(epout, epin, 1, offset=4, nbytes=4),
                            'little')
    if has_burnsteps:
        send_burnsteps(epout, epin, BOOTROM_BURNSTEPS_1)

    check_bootloader_package(epout, epin, item, aml_img, family)

    bl2_offs = 0
    if ident.protocol > 6:
        rev_a = family == SocFamily.S7D and ident.minor == 0
        bl2_offs = send_first_sector(epout, epin, item, rev_a)

    # Preparing to send SPL (e.g. BL2)
    msg = send_cmd(epout, epin, 'getvar:downloadsize')

    # Reply is null-terminated
    bl2_size = int(msg.tobytes().split(b'\x00', 1)[0][4:], 0)

    logging.info('Send download size:0x{:08x} for BL2'.format(bl2_size))
    # Despite another size of image, send only part of whole image with the
    # size, extracted by 'downloadsize' cmd - seems ROM code works only with
    # this value.
    send_cmd(epout, epin, 'download:{:08x}'.format(bl2_size), ADNL_REPLY_DATA)

    logging.info('Sending SPL image...')
    item.seek(bl2_offs)
    send_cmd(epout, epin, item.read(bl2_size))
    logging.info('Done')

    if has_burnsteps:
        send_burnsteps(epout, epin, BOOTROM_BURNSTEPS_2)

    logging.info('Send boot cmd')
    send_cmd(epout, epin, 'boot')


def run_bl2_stage(epout, epin, aml_img, has_secureboot, protocol):
    # This stage writes to sticky register, then sends U-boot image
    # to the device and runs it. U-boot sees value in this sticky reg
    # and enters USB gadget mode to continue ADNL burning process.
    logging.info('Running BL2 stage...')

    # The BL2 of protocol 6 has no 'burnsteps' variable
    if protocol < 6:
        logging.info('Send burnsteps after BL2')
        send_burnsteps(epout, epin, BOOTROM_BURNSTEPS_3)

    send_spl_payload(epout, epin, usb_item(aml_img, 'UBOOT', has_secureboot),
                     Stage.SPL, protocol)


def run_bl2e_stage(epout, epin, aml_img, has_secureboot, protocol):
    # Protocol 6: BL2 re-enumerates as BL2E, which requests the rest of the
    # bootloader (BL31, BL32, U-Boot) the same way, then runs U-Boot.
    logging.info('Running BL2E stage...')
    send_spl_payload(epout, epin, usb_item(aml_img, 'UBOOT', has_secureboot),
                     Stage.BL2E, protocol)


def usb_item(aml_img, sub_type, has_secureboot):
    return aml_img.item_get('USB', f'{sub_type}_ENC' if has_secureboot
                            else sub_type)


def send_spl_payload(epout, epin, item, stage, protocol):
    # The SPL requests the parts of the bootloader it needs with CBWs,
    # until the CBW reports it has all of them.
    # SPLs of protocol 6 and newer take a block again after a bad checksum.
    tries = 3 if protocol > 5 else 1
    while True:
        # request cbw
        cbw = send_and_handle_cbw(epout, epin)

        if cbw.done():
            logging.info('%s payload sending is done', stage.name)
            break

        if cbw.busy():
            # e.g. BL2 trains the DDR with the data it got
            time.sleep(0.5)
            if send_cmd_identify(epout, epin) != stage:
                raise RuntimeError(f'Device left {stage.name} stage')
            continue

        size, offset = cbw.size(), cbw.offset()
        if offset + size > item.size():
            raise RuntimeError(f'{stage.name} requests 0x{size:x} bytes at '
                               f'0x{offset:x}, beyond the bootloader')
        logging.info('%s requests 0x%x bytes at 0x%x', stage.name, size,
                     offset)

        item.seek(offset)
        buf = item.read(size)

        for attempt in range(1, tries + 1):
            for block in range(0, size, USB_BULK_SIZE):
                data = buf[block:block + USB_BULK_SIZE]
                send_cmd(epout, epin, f'download:{len(data):08x}',
                         ADNL_REPLY_DATA)
                try:
                    send_cmd(epout, epin, data)
                except RuntimeError as e:
                    raise RuntimeError('Data tx failed') from e

            if not cbw.need_checksum():
                break

            send_cmd(epout, epin, 'setvar:checksum', ADNL_REPLY_DATA)
            epout.write(adnl_checksum(buf).to_bytes(4, 'little'),
                        USB_IO_TIMEOUT_MS)
            if adnl_get_prefix(read_reply(epin)) == ADNL_REPLY_OKAY:
                break
            if attempt == tries:
                raise RuntimeError('CRC error during tx')
            logging.warning('%s: bad checksum, sending the block again',
                            stage.name)


def tpl_send_burnsteps(epout, epin, second_arg):
    send_cmd(epout, epin, f'oem setvar burnsteps {hex(second_arg)}')


def get_device_eps(dev):
    cfg = dev.get_active_configuration()
    intf = cfg[(0, 0)]
    direction = usb.util.endpoint_direction
    # match the first OUT endpoint
    epout = usb.util.find_descriptor(intf, custom_match=lambda e:
                                     direction(e.bEndpointAddress) ==
                                     usb.util.ENDPOINT_OUT)
    # match the first IN endpoint
    epin = usb.util.find_descriptor(intf, custom_match=lambda e:
                                    direction(e.bEndpointAddress) ==
                                    usb.util.ENDPOINT_IN)

    return [epout, epin]


def wait_for_stage(prev_ep, stages, timeout_s=30):
    # Each stage enables USB on its own, so the device drops off the bus
    # and enumerates again. Until then the previous stage may still answer.
    # The interface claimed through prev_ep must be released to open the
    # device again.
    usb.util.dispose_resources(prev_ep.device)
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        dev = usb.core.find(idVendor=AMLOGIC_VENDOR_ID,
                            idProduct=AMLOGIC_PRODUCT_ID, backend=None)
        if dev is not None:
            try:
                epout, epin = get_device_eps(dev)
                ident = adnl_identify(epout, epin)
            except usb.core.USBError:
                ident = None
            if ident and ident.stage in stages:
                logging.info('Device is in %s stage', ident.stage.name)
                return epout, epin, ident
            usb.util.dispose_resources(dev)

        logging.info('Waiting for the device...')
        time.sleep(1)

    raise RuntimeError('Device did not reach stage ' +
                       ' or '.join(s.name for s in stages))


def tpl_sheader_need(epout, epin):
    epout.write('oem sheader_need', USB_IO_TIMEOUT_MS)
    return adnl_get_prefix(read_reply(epin)) == ADNL_REPLY_OKAY


def tpl_oem_may_fail(epout, epin, cmd):
    # The vendor tool goes on when U-Boot refuses these
    epout.write(f'oem {cmd}', USB_IO_TIMEOUT_MS)
    msg = read_reply(epin, USB_STORAGE_TIMEOUT_MS)
    if adnl_get_prefix(msg) != ADNL_REPLY_OKAY:
        logging.warning('"oem %s" failed: %s', cmd, reply_str(msg))


def run_tpl_stage(epout, epin, reset, erase_code, aml_img):
    # This stage runs, when Uboot is executed on the device.
    # It burns partitions (rom and spl doesn't touch storage)
    # and verifies them.
    logging.info('Running TPL stage...')

    tpl_send_burnsteps(epout, epin, TPL_BURNSTEPS_0)

    # 'disk_initial' creates the partitions from the GPT image if there is
    # one, else from the device tree.
    dtb = next(aml_img.items('dtb'), None)
    if dtb:
        tpl_mwrite(epout, epin, dtb, 'mem', 'dtb')
    gpt = next(aml_img.items('bin', 'gpt'), None)
    if gpt:
        tpl_mwrite(epout, epin, gpt, 'mem', 'gpt')

    bootloader = next(aml_img.items('PARTITION', 'bootloader'), None)
    if bootloader and tpl_sheader_need(epout, epin):
        tpl_mwrite(epout, epin, bootloader, 'mem', 'sheader')

    tpl_send_burnsteps(epout, epin, TPL_BURNSTEPS_1)
    tpl_disk_initial(epout, epin, erase_code)
    if erase_code:
        if gpt:
            # The GPT defines the partitions from now on, not the device
            # tree saved in the reserved area
            tpl_oem_may_fail(epout, epin, 'store rsv erase dtb')
        else:
            tpl_oem_may_fail(epout, epin, 'store erase_gpt')
            tpl_oem_may_fail(epout, epin, 'store boot_erase bootloader 0')
    tpl_send_burnsteps(epout, epin, TPL_BURNSTEPS_2)

    if gpt:
        logging.info('Writing the GPT')
        tpl_mwrite(epout, epin, gpt, 'store', 'gpt')

    # Same order as the vendor tool: the device tree first without GPT,
    # else after the other partitions, the bootloader last.
    order = {'_aml_dtb': 2 if gpt else 0, 'bootloader': 3}
    for item in sorted(aml_img.items('PARTITION'),
                       key=lambda i: order.get(i.sub_type(), 1)):
        tpl_burn_partition(item, aml_img, epout, epin)

    if bootloader:
        logging.info('Sending save_setting...')
        send_cmd(epout, epin, 'oem save_setting')

    if reset:
        logging.info('Reset')
        send_cmd(epout, epin, 'reboot')


def adnl_boot_tpl(aml_img):
    '''
    Boots the bootloader of the image from USB, up to U-Boot in burning
    mode. Nothing is written to the storage of the device.
    Without image, the device must run U-Boot in burning mode already.
    Returns the endpoints of U-Boot, None if no device is found.
    '''
    logging.info('Looking for USB device...')

    try:
        dev = usb.core.find(idVendor=AMLOGIC_VENDOR_ID,
                            idProduct=AMLOGIC_PRODUCT_ID, backend=None)
    except usb.core.NoBackendError:
        logging.error('Please install libusb')
        raise

    if dev is None:
        logging.info('Device not found')
        return None

    logging.info('Setting up USB device')
    epout, epin = get_device_eps(dev)

    ident = adnl_identify(epout, epin)

    if aml_img is None:
        if ident.stage != Stage.TPL:
            raise RuntimeError(f'Device is in {ident.stage.name} stage, an '
                               'image is needed to boot its bootloader')
        return epout, epin

    if ident.stage == Stage.TPL:
        # Only the BootROM boots the bootloader of the image
        send_cmd(epout, epin, 'reboot-romusb')
        epout, epin, ident = wait_for_stage(epout, {Stage.ROM})

    # Images without encrypted bootloader items are for devices without
    # secure boot, there is nothing to choose then.
    has_secureboot = False
    if next(aml_img.items('USB', 'DDR_ENC'), None):
        has_secureboot = is_secureboot_enabled(epout, epin)

    # A previous run may have left the device in any of the stages below
    if ident.stage == Stage.ROM:
        run_bootrom_stage(epout, epin, aml_img, has_secureboot, ident)
        try:
            epout, epin, ident = wait_for_stage(epout, {Stage.SPL})
        except RuntimeError as e:
            raise RuntimeError(
                'BL2 has not been booted. Probably, you are trying to boot '
                'for example the unsigned BL2 on securebooted device. Check '
                'your image, please') from e

    if ident.stage == Stage.SPL:
        run_bl2_stage(epout, epin, aml_img, has_secureboot, ident.protocol)
        epout, epin, ident = wait_for_stage(epout, {Stage.BL2E, Stage.TPL})

    if ident.stage == Stage.BL2E:
        run_bl2e_stage(epout, epin, aml_img, has_secureboot, ident.protocol)
        epout, epin, ident = wait_for_stage(epout, {Stage.TPL})

    return epout, epin


def do_adnl_burn(reset, erase_code, aml_img):
    logging.basicConfig(level=logging.INFO,
                        format='[ANDL] %(message)s')

    eps = adnl_boot_tpl(aml_img)
    if eps is None:
        return

    run_tpl_stage(*eps, reset, erase_code, aml_img)

    logging.info('Done, amazing!')
