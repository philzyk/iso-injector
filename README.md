<img src="assets/icon.svg" width="64" height="64" alt="">

# iso-injector

Add an answer file to an OS installer ISO so it installs unattended, without unpacking the ISO. Works with Linux, Windows and ESXi installers.

```sh
iso-injector debian-13.8.0-amd64-netinst.iso preseed.cfg
# writes debian-13.8.0-amd64-netinst-unattended.iso
```

The usual way is to extract the whole ISO, copy a file in, edit the boot menus and rebuild the image with a long command that differs for every OS. iso-injector recognises the installer, leaves the existing file data where it is and writes only what changed. A 6 GB Windows ISO takes about 5 seconds.

> **Careful.** The result installs by itself and, with a typical answer file, erases the target disk without asking. Label it, and do not leave it attached to a machine you care about.

## Supported installers

| Installer | Answer file | Tested by installing |
|---|---|---|
| Fedora, RHEL, Rocky, Alma, CentOS Stream | kickstart | Rocky 9.9 and 10.3 |
| Debian | preseed | Debian 13.8 |
| Ubuntu | autoinstall | Ubuntu Server 24.04.5 and 26.04.1 |
| openSUSE Leap 15, SLES 15 | AutoYaST | openSUSE Leap 15.6 |
| openSUSE Leap 16, SLES 16 | Agama profile (JSON or Jsonnet) or AutoYaST | openSUSE Leap 16.1, Jsonnet profile |
| Windows, Windows Server | autounattend.xml | Windows Server 2025 |
| VMware ESXi | kickstart | ESXi 8.0 U3m |

"Tested by installing" means a virtual machine with an empty disk went from the finished ISO to a working system with no key pressed, under both BIOS and UEFI. The Linux ISOs were tested as a CD and as a USB stick, Windows and ESXi as a CD. Other versions in the same row should work but have not been tried. All tests were on x86-64.

Not supported: live ISOs without an unattended installer, such as Fedora Workstation or Arch.

## Install

You need Python 3.8 or newer. Linux and ESXi ISOs also need `xorriso`, and the Fedora/RHEL family and SUSE 15 need `mtools`. Windows ISOs need nothing else.

```sh
sudo apt install xorriso mtools        # or: dnf install, brew install
curl -fsSLO https://raw.githubusercontent.com/philzyk/iso-injector/main/iso-injector
chmod +x iso-injector
```

## Usage

```
iso-injector [options] <iso> <answer file>

  -o, --output FILE   write the new ISO to FILE (default: <iso>-unattended.iso)
  -i, --in-place      change <iso> itself instead of writing a copy
  -f, --force         replace FILE if it already exists
```

The path of the finished ISO is printed on standard output; progress goes to standard error. Running it again on its own output replaces the answer file.

[`examples/`](examples) has a small answer file for each installer to start from. Each one was used for the tests above.

## What changes in the ISO

| Installer | File added | Boot menu |
|---|---|---|
| Fedora/RHEL family | `/ks.cfg` | `inst.ks=` added; the media check is removed, because the ISO no longer matches its checksum |
| Debian | `/preseed.cfg` | `auto=true priority=critical file=` added |
| Ubuntu | `/nocloud/user-data` if the file starts with `#cloud-config`, otherwise `/autoinstall.yaml` | `autoinstall` added |
| SUSE 15 | `/autoinst.xml` | `autoyast=` added; BIOS boot starts the installer instead of the hard disk |
| SUSE 16 | `/autoinst.json`, `.jsonnet` or `.xml`, chosen by content | `inst.auto=` added; BIOS boot starts the installer instead of the hard disk |
| Windows | `/autounattend.xml` | "Press any key to boot from CD or DVD" is turned off |
| ESXi | `/KS.CFG` | `ks=` added to `kernelopt=` |

Linux boot menus start by themselves after 5 seconds. Rescue entries are left alone. All other files, the volume label and the BIOS and UEFI boot entries are kept.

**The ISO installs every time it boots.** Start it once, from the firmware's boot menu, or put the disk before the ISO in the boot order: an empty disk falls through to the installer, and afterwards the installed system starts. If the ISO always comes first, the installation starts over after each reboot.

**USB sticks.** Linux ISOs can be written to a stick as before (`dd`, Etcher). A stick is a disk too, so an answer file that says "use the first disk" may pick the stick; the Debian and openSUSE 15 examples show how to skip it. Windows ISOs still need a tool such as Rufus, as the original does; that path is untested. ESXi reads the kickstart from a CD drive, real or virtual (`ks=cdrom:`), so a stick is not expected to work.

## Two ways to write

| | New ISO (default) | `--in-place` |
|---|---|---|
| Original ISO | untouched | changed |
| Work done | one sequential copy | appends 10 KB (Windows) to about 20 MB |

In place, if anything fails or is interrupted, the ISO is put back exactly as it was. A power cut or `kill -9` in the middle can still damage it, so keep a copy.

## Checks before it finishes

For Linux and ESXi: every original file is still there, the boot entries and volume label are the same, and every changed file reads back as written. For Windows: the root folder still has all its entries, and the new file reads back as written. If a check fails, no output file is left behind.

## Limits

- The answer file itself is not validated.
- Anyone who has the ISO can read the answer file, including passwords. Use password hashes where the installer allows it.
- After `--in-place` on an ISO that already had an answer file, the old file is no longer listed but its bytes are still in the image. Write a new ISO if that matters.
- Developed on Linux. macOS is untested.

## Tests

```sh
python3 tests/test_iso_injector.py
```

The tests build small look-alike ISOs and read the results back separately from the tool's own code where possible.

## License

[MIT](LICENSE)
