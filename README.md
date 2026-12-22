<img src="assets/icon.svg" width="64" height="64" alt="">

# iso-injector

Add a kickstart file to an ESXi installer ISO so it installs unattended, without unpacking the ISO.

```sh
iso-injector VMware-VMvisor-Installer-8.0U3.iso ks.cfg
# writes VMware-VMvisor-Installer-8.0U3-ks.iso
```

The usual way is to extract the whole ISO, copy `ks.cfg` in, edit two `boot.cfg` files and rebuild the image with a long `mkisofs` command. iso-injector leaves the existing file data where it is and writes only what changed.

> **Status: early.** The tests pass on ISOs built to match the ESXi installer layout. It has not been booted with a real ESXi ISO yet. If you try one, please open an issue and say how it went.

> **Careful.** An ISO made with a typical kickstart erases the target disk without asking. Label it, and do not leave it attached to a machine you care about.

## Install

You need `bash` and `xorriso` (tested with 1.5.6).

```sh
sudo apt install xorriso        # or: dnf install xorriso, brew install xorriso
curl -fsSLO https://raw.githubusercontent.com/philzyk/iso-injector/main/iso-injector
chmod +x iso-injector
```

## Usage

```
iso-injector [options] <esxi.iso> <ks.cfg>

  -o, --output FILE   write the new ISO to FILE (default: <esxi>-ks.iso)
  -i, --in-place      change <esxi.iso> itself instead of writing a copy
  -f, --force         replace FILE if it already exists
```

The path of the finished ISO is printed on standard output; progress goes to standard error.

[`examples/ks.cfg`](examples/ks.cfg) is a small kickstart to start from.

## What changes in the ISO

- Your kickstart is added as `/KS.CFG`.
- `ks=cdrom:/KS.CFG` is added to the `kernelopt=` line of `/BOOT.CFG` (BIOS boot) and `/EFI/BOOT/BOOT.CFG` (UEFI boot). A `ks=` that is already there is replaced. Other options stay.

Everything else is kept: file names, volume label, and the BIOS and UEFI boot entries. Running it again on its own output replaces the kickstart.

## Two ways to write

| | New ISO (default) | `--in-place` |
|---|---|---|
| Original ISO | untouched | changed |
| Work done | one sequential copy | appends under 1 MB, whatever the ISO size |
| Result | one clean session, like the original | original data plus an appended session |

In place, the changed files and a new directory are appended to the ISO and the volume header at the start is pointed at them. If anything fails, the ISO is put back exactly as it was.

## Checks before it finishes

1. Every original file is still found under the same ISO 9660 name. Those are the names the boot loaders use.
2. The boot entries are the same as before.
3. The kickstart and both `boot.cfg` files, read back from the ISO, match what was meant to be written.

If a check fails, no output file is left behind.

## Limits

- ESXi installer ISOs only. For RHEL, Rocky, Alma or Fedora, use `mkksiso` from the lorax project.
- The kickstart itself is not validated.
- Anyone who has the ISO can read the kickstart, including the root password. Use `rootpw --iscrypted`.
- Developed on Linux. It should run on macOS with `brew install xorriso`, but that is untested.

## Tests

```sh
python3 tests/test_iso_injector.py
```

The tests build small ESXi-like ISOs with xorriso and read the results back with their own ISO 9660 reader, so the tool is not checking itself.

## License

[MIT](LICENSE)
