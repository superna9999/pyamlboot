#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0 OR MIT
# -*- coding: utf-8 -*-
'''
Lists, reads and writes single partitions of ADNL devices (Amlogic SC2 and
newer) through U-Boot in burning mode. Nothing else on the storage is
touched.
'''

import argparse
import logging
import os
import sys

from adnl import (USB_STORAGE_TIMEOUT_MS, FileImage, adnl_boot_tpl,
                  reply_str, send_cmd, tpl_disk_initial, tpl_flash_file,
                  tpl_mread, tpl_read_gpt)
from pyamlboot.amlimage import AmlImagePack

# Too big to back up, and their contents are recreated from other images
DUMP_SKIP = ('super', 'userdata')


def part_size_arg(arg):
    name, _, size = arg.partition(':')
    return name, int(size, 0) if size else None


def part_file_arg(arg):
    name, sep, path = arg.partition('=')
    if not sep or not name or not path:
        raise argparse.ArgumentTypeError(f'"{arg}" is not PART=FILE')
    return name, path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--img',
                        type=argparse.FileType('rb'),
                        help='aml_upgrade_package.img to boot the bootloader '
                        'from, if the device is not in U-Boot burning mode')
    parser.add_argument('--reset',
                        action='store_true',
                        help='Reboot the device at the end')
    sub = parser.add_subparsers(dest='cmd', required=True)
    sub.add_parser('list', help='List the partitions of the device')
    dump = sub.add_parser('dump', help='Read partitions into PART.img files')
    dump.add_argument('--out', default='.', help='Directory for the files')
    dump.add_argument('parts', nargs='*', type=part_size_arg,
                      metavar='PART[:SIZE]',
                      help='Partitions, all but ' + ', '.join(DUMP_SKIP) +
                      ' by default. SIZE is needed for the ones outside of '
                      'the GPT, e.g. bootloader, _aml_dtb')
    flash = sub.add_parser('flash', help='Write raw or sparse images into '
                           'partitions')
    flash.add_argument('parts', nargs='+', type=part_file_arg,
                       metavar='PART=FILE')
    env = sub.add_parser('env', help='Print U-Boot environment variables, '
                         'U-Boot cuts values after about 60 characters. '
                         'NAME=VALUE sets one, NAME= deletes it, the '
                         'environment is saved then')
    env.add_argument('vars', nargs='+', metavar='NAME[=VALUE]')
    slot = sub.add_parser('slot', help='Make an A/B slot the one to boot')
    slot.add_argument('slot', choices=('a', 'b'))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format='[%(asctime)s] %(message)s')

    # Before the device is touched
    images = []
    if args.cmd == 'flash':
        images = [(name, FileImage(path)) for name, path in args.parts]

    eps = adnl_boot_tpl(AmlImagePack(args.img) if args.img else None)
    if eps is None:
        return 1
    epout, epin = eps

    # Erases nothing, U-Boot only sets up the storage
    tpl_disk_initial(epout, epin, 0)
    if args.cmd in ('list', 'dump', 'flash'):
        gpt = tpl_read_gpt(epout, epin)

    if args.cmd == 'env':
        changed = False
        for var in args.vars:
            name, sep, value = var.partition('=')
            if sep:
                send_cmd(epout, epin, f'oem setenv {name} {value}')
                changed = True
            else:
                msg = send_cmd(epout, epin, f'oem env_get {name}')
                print(f'{name}={reply_str(msg)[4:]}')
        if changed:
            send_cmd(epout, epin, 'oem saveenv',
                     timeout=USB_STORAGE_TIMEOUT_MS)
    elif args.cmd == 'slot':
        # Into the A/B data of 'misc', U-Boot boots the slot from now on
        send_cmd(epout, epin, f'oem set_active_slot {args.slot}',
                 timeout=USB_STORAGE_TIMEOUT_MS)
    elif args.cmd == 'list':
        for name, (offset, size) in gpt.items():
            print(f'{name:20} offset 0x{offset:010x} size 0x{size:010x} '
                  f'({size >> 20} MiB)')
    elif args.cmd == 'dump':
        parts = args.parts or [(name, None) for name in gpt
                               if name not in DUMP_SKIP]
        os.makedirs(args.out, exist_ok=True)
        for name, size in parts:
            if size is None:
                if name not in gpt:
                    raise SystemExit(f'"{name}" is not in the GPT, give '
                                     'its size')
                size = gpt[name][1]
            path = os.path.join(args.out, f'{name}.img')
            logging.info('Reading "%s" (0x%x bytes) into %s', name, size,
                         path)
            with open(path, 'wb') as out:
                tpl_mread(epout, epin, 'store', name, size, out)
    elif args.cmd == 'flash':
        # Check them all before the first one is written
        for name, image in images:
            if name not in gpt:
                raise SystemExit(f'No partition "{name}" on the device')
            if image.file_type() == 'normal' and image.size() > gpt[name][1]:
                raise SystemExit(f'Image is bigger than "{name}": '
                                 f'0x{image.size():x} > 0x{gpt[name][1]:x}')
        for name, image in images:
            tpl_flash_file(epout, epin, image, name)

    if args.reset:
        logging.info('Reset')
        send_cmd(epout, epin, 'reboot')

    return 0


if __name__ == '__main__':
    sys.exit(main())
