#!/usr/bin/env python3
"""Tests for iso-injector. Needs xorriso; run with: python3 tests/test_iso_injector.py

The ISOs are built here to mimic the ESXi installer layout (BIOS + UEFI El Torito
entries, boot-info-table, BOOT.CFG in two places). They are then read back with the
small ISO 9660 reader below instead of xorriso, so the tool is not checking itself.
"""
import hashlib
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "iso-injector"
SECTOR = 2048
KICKSTART = b"vmaccepteula\nrootpw Not-A-Real-Password1!\ninstall --firstdisk --overwritevmfs\nreboot\n"
BOOT_CFG = (
    "bootstate=0\ntitle=Loading ESXi installer\ntimeout=5\nprefix=\nkernel=/b.b00\n"
    "kernelopt={opts}\nmodules=/jumpstrt.gz --- /useropts.gz --- /k.b00 --- /s.v00\n"
    "build=8.0.3-0.0.24022510\nupdated=0\n"
)
FILES = [
    "ISOLINUX.CFG", "MBOOT.C32", "B.B00", "K.B00", "S.V00", "VMW_AHCI.V00", "JUMPSTRT.GZ",
    "USEROPTS.GZ", "IMGDB.TGZ", "EFI/BOOT/BOOTX64.EFI", "EFI/BOOT/CRYPTO64.EFI",
    "UPGRADE/METADATA.XML", "VMWARE-ESX-BASE-OSL.TXT",
]


def read_iso(path):
    """Volume flags, raw primary-tree names with content hashes, and El Torito entries."""
    info = {"rock_ridge": False, "joliet": False, "files": {}, "boot": []}
    with open(path, "rb") as f:
        def sectors(lba, count=1):
            f.seek(lba * SECTOR)
            return f.read(count * SECTOR)

        lba, pvd, catalog = 16, None, None
        while True:
            d = sectors(lba)
            assert d[1:6] == b"CD001", "not an ISO 9660 image"
            if d[0] == 1:
                pvd = d
            elif d[0] == 0 and d[7:30] == b"EL TORITO SPECIFICATION":
                catalog = struct.unpack_from("<I", d, 71)[0]
            elif d[0] == 2 and d[88:91] in (b"%/@", b"%/C", b"%/E"):
                info["joliet"] = True
            elif d[0] == 255:
                break
            lba += 1
        info["volume_id"] = pvd[40:72].decode("ascii").rstrip()

        def walk(extent, length, prefix):
            data, pos = sectors(extent, -(-length // SECTOR)), 0
            while pos < length:
                size = data[pos]
                if size == 0:  # records do not cross sector boundaries
                    pos = (pos // SECTOR + 1) * SECTOR
                    continue
                rec = data[pos:pos + size]
                pos += size
                name = rec[33:33 + rec[32]]
                where, nbytes = struct.unpack_from("<I", rec, 2)[0], struct.unpack_from("<I", rec, 10)[0]
                if name == b"\x00":
                    system_use = rec[33 + rec[32] + (1 - rec[32] % 2):]
                    if prefix == "/" and system_use[:2] == b"SP":
                        info["rock_ridge"] = True
                elif name == b"\x01":
                    pass
                elif rec[25] & 2:
                    walk(where, nbytes, prefix + name.decode("latin-1") + "/")
                else:
                    f.seek(where * SECTOR)
                    content = f.read(nbytes)
                    info["files"][prefix + name.decode("latin-1")] = {
                        "lba": where, "data": content, "sha256": hashlib.sha256(content).hexdigest()}

        walk(struct.unpack_from("<I", pvd, 158)[0], struct.unpack_from("<I", pvd, 166)[0], "/")

        if catalog is not None:
            cat = sectors(catalog)
            by_lba = {v["lba"]: k for k, v in info["files"].items()}

            def entry(raw, platform):
                image = struct.unpack_from("<I", raw, 8)[0]
                return {"platform": platform, "bootable": raw[0] == 0x88, "emulation": raw[1],
                        "load_sectors": struct.unpack_from("<H", raw, 6)[0], "file": by_lba.get(image)}

            platform = cat[1]
            info["boot"].append(entry(cat[32:64], platform))
            pos = 64
            while cat[pos] in (0x90, 0x91):
                last, platform, count = cat[pos] == 0x91, cat[pos + 1], struct.unpack_from("<H", cat, pos + 2)[0]
                for _ in range(count):
                    pos += 32
                    info["boot"].append(entry(cat[pos:pos + 32], platform))
                pos += 32
                if last:
                    break
    return info


def root_directory(path, lba):
    """The root directory record of the primary volume descriptor at this block, if there is one."""
    with open(path, "rb") as f:
        f.seek(lba * SECTOR)
        d = f.read(SECTOR)
    return d[156:190] if d[:6] == b"\x01CD001" else None


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("xorriso"), "xorriso is not installed")
class IsoInjectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="iso-injector-test."))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.ks = self.tmp / "my kickstart.cfg"
        self.ks.write_bytes(KICKSTART)

    def build(self, name, flags=(), lower=False, opts="runweasel cdromBoot", esxi=True):
        """An ISO laid out like the ESXi installer, the way VMware's own instructions build one."""
        tree = self.tmp / (name + ".tree")
        case = str.lower if lower else str
        content = {f: os.urandom(3000 + 37 * i) for i, f in enumerate(FILES)}
        content["ISOLINUX.BIN"] = os.urandom(24576)
        content["EFIBOOT.IMG"] = os.urandom(1 << 20)
        if esxi:
            content["BOOT.CFG"] = BOOT_CFG.format(opts=opts).encode()
            content["EFI/BOOT/BOOT.CFG"] = BOOT_CFG.format(opts=opts).replace("installer", "installer (UEFI)").encode()
        for rel, data in content.items():
            target = tree / case(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        iso = self.tmp / (name + ".iso")
        subprocess.run(
            ["xorriso", "-as", "mkisofs", "-relaxed-filenames", *flags, "-V", "ESXI-8.0U3-TEST",
             "-b", case("ISOLINUX.BIN"), "-c", case("BOOT.CAT"), "-no-emul-boot", "-boot-load-size", "4",
             "-boot-info-table", "-eltorito-alt-boot", "-e", case("EFIBOOT.IMG"), "-no-emul-boot",
             "-o", str(iso), str(tree)],
            check=True, capture_output=True)
        return iso

    def inject(self, *args):
        return subprocess.run([str(TOOL), *map(str, args)], capture_output=True, text=True)

    def assert_injected(self, original, result, kickstart=KICKSTART, appended=False,
                        opts="runweasel cdromBoot ks=cdrom:/KS.CFG"):
        before, after = read_iso(original), read_iso(result)
        self.assertEqual(after["volume_id"], before["volume_id"])
        self.assertEqual(after["rock_ridge"], before["rock_ridge"])
        self.assertEqual(after["joliet"], before["joliet"])

        # Every original file is still there under the exact same ISO 9660 name.
        self.assertEqual(set(after["files"]) - set(before["files"]) - {"/KS.CFG;1"}, set())
        self.assertEqual(set(before["files"]) - set(after["files"]), set())
        self.assertEqual(after["files"]["/KS.CFG;1"]["data"], kickstart)

        rewritten = {"/BOOT.CFG;1", "/EFI/BOOT/BOOT.CFG;1", "/BOOT.CAT;1", "/ISOLINUX.BIN;1", "/KS.CFG;1"}
        for name in set(before["files"]) - rewritten:
            self.assertEqual(after["files"][name]["sha256"], before["files"][name]["sha256"], name)

        # Only the kernelopt line of each boot.cfg changed.
        for name in ("/BOOT.CFG;1", "/EFI/BOOT/BOOT.CFG;1"):
            old = before["files"][name]["data"].decode().splitlines()
            new = after["files"][name]["data"].decode().splitlines()
            self.assertEqual([l for l in new if not l.startswith("kernelopt=")],
                             [l for l in old if not l.startswith("kernelopt=")])
            self.assertEqual([l for l in new if l.startswith("kernelopt=")], ["kernelopt=" + opts])

        # Both boot entries survive and point at the right files.
        self.assertEqual(
            [(b["platform"], b["bootable"], b["emulation"], b["load_sectors"], b["file"]) for b in after["boot"]],
            [(0x00, True, 0, 4, "/ISOLINUX.BIN;1"), (0xEF, True, 0, before["boot"][1]["load_sectors"], "/EFIBOOT.IMG;1")])
        self.assertEqual(before["boot"][1]["file"], "/EFIBOOT.IMG;1")

        # ISOLINUX.BIN is the same program, with its boot-info-table updated for the new position.
        old, new = before["files"]["/ISOLINUX.BIN;1"], after["files"]["/ISOLINUX.BIN;1"]
        self.assertEqual(new["data"][:8] + new["data"][64:], old["data"][:8] + old["data"][64:])
        pvd, position, length = struct.unpack_from("<III", new["data"], 8)
        self.assertEqual((position, length), (new["lba"], len(new["data"])))
        # ISOLINUX finds the file tree through this pointer. A new ISO has one descriptor set at
        # block 16; an ISO changed in place has a second one, in the part that was appended.
        self.assertEqual(root_directory(result, pvd), root_directory(result, 16))
        if not appended:
            self.assertEqual(pvd, 16)

    FLAVOURS = {
        "plain": dict(flags=["--norock"]),
        "rock-ridge-joliet": dict(flags=["-J", "-R"]),
        "lowercase-rock-ridge": dict(flags=["-J", "-R"], lower=True),
    }

    def test_writes_a_new_iso_and_leaves_the_input_alone(self):
        for name, how in self.FLAVOURS.items():
            with self.subTest(flavour=name):
                iso = self.build(name, **how)
                digest = sha256(iso)
                run = self.inject(iso, self.ks)
                self.assertEqual(run.returncode, 0, run.stderr)
                out = self.tmp / (name + "-ks.iso")
                self.assertEqual(run.stdout.strip(), str(out.resolve()))
                self.assertEqual(sha256(iso), digest)
                self.assert_injected(iso, out)

    def test_in_place_only_appends_and_rewrites_the_header(self):
        for name, how in self.FLAVOURS.items():
            with self.subTest(flavour=name):
                iso = self.build(name, **how)
                original = self.tmp / (name + ".orig")
                shutil.copy(iso, original)
                run = self.inject("--in-place", iso, self.ks)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assert_injected(original, iso, appended=True)
                old, new = original.read_bytes(), iso.read_bytes()
                self.assertEqual(new[65536:len(old)], old[65536:])

    def test_reinjecting_replaces_the_kickstart(self):
        iso = self.build("again", flags=["--norock"])
        first, second = self.tmp / "first.iso", self.tmp / "second.iso"
        self.assertEqual(self.inject("-o", first, iso, self.ks).returncode, 0)
        other = self.tmp / "other.cfg"
        other.write_bytes(b"vmaccepteula\n# another one\n")
        run = self.inject("-o", second, first, other)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assert_injected(iso, second, kickstart=other.read_bytes())

    def test_keeps_other_kernel_options_and_replaces_an_old_ks(self):
        iso = self.build("opts", flags=["--norock"], opts="cdromBoot runweasel ks=usb:/OLD.CFG allowLegacyCPU=true")
        out = self.tmp / "opts-out.iso"
        run = self.inject("--output", out, iso, self.ks)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assert_injected(iso, out, opts="cdromBoot runweasel allowLegacyCPU=true ks=cdrom:/KS.CFG")

    def test_existing_output_needs_force(self):
        iso = self.build("force", flags=["--norock"])
        out = self.tmp / "taken.iso"
        out.write_text("precious")
        run = self.inject("-o", out, iso, self.ks)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(out.read_text(), "precious")
        run = self.inject("--force", "-o", out, iso, self.ks)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assert_injected(iso, out)

    def test_refuses_an_iso_that_is_not_an_esxi_installer(self):
        iso = self.build("other", flags=["--norock"], esxi=False)
        digest = sha256(iso)
        for args in (["-o", self.tmp / "out.iso"], ["--in-place"]):
            run = self.inject(*args, iso, self.ks)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("not an ESXi installer ISO", run.stderr)
        self.assertFalse((self.tmp / "out.iso").exists())
        self.assertEqual(sha256(iso), digest)

    def test_a_failed_check_leaves_nothing_behind(self):
        # An image whose ISO 9660 name for a boot file disagrees with its Rock Ridge name
        # cannot be rewritten without renaming that file, so the tool must back out.
        iso = self.build("odd", flags=["-R"])
        data = iso.read_bytes()
        self.assertEqual(data.count(b"MBOOT.C32;1"), 1)
        iso.write_bytes(data.replace(b"MBOOT.C32;1", b"MBOOX.C32;1"))
        digest = sha256(iso)

        run = self.inject("-o", self.tmp / "out.iso", iso, self.ks)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("MBOOX.C32", run.stderr)
        self.assertEqual(sorted(p.name for p in self.tmp.glob("*.iso*")), ["odd.iso"])

        run = self.inject("--in-place", iso, self.ks)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("restored", run.stderr)
        self.assertEqual(sha256(iso), digest)


if __name__ == "__main__":
    unittest.main()
