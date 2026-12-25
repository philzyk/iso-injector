#!/usr/bin/env python3
"""Tests for iso-injector. Needs xorriso; run with: python3 tests/test_iso_injector.py

The ISOs are built here to mimic real installers. ESXi images are read back with the
small ISO 9660 reader below instead of xorriso, and Windows images with a separate UDF
reader, so the tool is not checking itself.
"""
import binascii
import hashlib
import importlib.machinery
import importlib.util
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "iso-injector"
SECTOR = 2048
sys.dont_write_bytecode = True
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
class EsxiTest(unittest.TestCase):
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
        # VMware's ISO gives its UEFI boot image a load size of 1 block. xorriso always writes
        # the full size, so set the value by hand, in the second entry of the boot catalog.
        with open(iso, "r+b") as f:
            f.seek(17 * 2048 + 71)
            catalog = struct.unpack("<I", f.read(4))[0] * 2048
            f.seek(catalog + 64)
            assert f.read(2) == b"\x91\xef", "the UEFI section is not where the test expects it"
            f.seek(catalog + 96 + 6)
            f.write(struct.pack("<H", 1))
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
            [(0x00, True, 0, 4, "/ISOLINUX.BIN;1"), (0xEF, True, 0, 1, "/EFIBOOT.IMG;1")])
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
                out = self.tmp / (name + "-unattended.iso")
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

    def test_refuses_a_file_that_is_not_an_iso(self):
        junk = self.tmp / "junk.iso"
        junk.write_bytes(os.urandom(100000))
        for args in (["-o", self.tmp / "out.iso"], ["--in-place"]):
            run = self.inject(*args, junk, self.ks)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("is not an ISO 9660 image", run.stderr)
            self.assertNotIn("Traceback", run.stderr)

    def test_refuses_an_iso_that_is_not_an_esxi_installer(self):
        iso = self.build("other", flags=["--norock"], esxi=False)
        digest = sha256(iso)
        for args in (["-o", self.tmp / "out.iso"], ["--in-place"]):
            run = self.inject(*args, iso, self.ks)
            self.assertNotEqual(run.returncode, 0)
            self.assertIn("not an installer this tool knows", run.stderr)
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

        self.assertEqual(sorted(p.name for p in self.tmp.glob("*.iso*")), ["odd.iso"])


GRUB = """set default="1"
set timeout=60
menuentry 'Install' {
\tlinux %(kernel)s %(args)s
\tinitrd /initrd
}
menuentry 'Rescue' {
\tlinux %(kernel)s %(args)s inst.rescue rescue/enable=true rescue=1
}
"""
AGAMA = """# Agama generated grub2 config file
set default=0
set timeout=60
menuentry "Boot from Hard Disk" --class os {
\tchainloader (hd0)+1
}
menuentry "Install Leap 16.1 (x86_64)" --class os {
\tlinux ($root)/boot/x86_64/loader/linux ${isoboot} splash=silent
\tinitrd ($root)/boot/x86_64/loader/initrd
}
menuentry "Rescue System" --class os {
\tlinux ($root)/boot/x86_64/loader/linux ${isoboot} inst.rescue systemd.mask=agama.service
}
"""
LINUX = {
    "agama": dict(
        files={"/LiveOS/squashfs.img": "x", "/boot/x86_64/loader/linux": "k"}, grub=AGAMA,
        bios=None, isolinux=None, grubs=["/boot/grub2/grub.cfg"], answer="/autoinst.jsonnet",
        line="linux ($root)/boot/x86_64/loader/linux ${isoboot} splash=silent "
             "inst.auto=file:///run/initramfs/live/autoinst.jsonnet",
        append=None, default='set default="Install Leap 16.1 (x86_64)"'),
    "rhel": dict(
        files={"/.discinfo": "1", "/images/pxeboot/vmlinuz": "k"},
        grub=GRUB % dict(kernel="/images/pxeboot/vmlinuz", args="inst.stage2=hd:LABEL=TEST rd.live.check quiet"),
        bios="default vesamenu.c32\ntimeout 600\nlabel linux\n  kernel vmlinuz\n"
             "  append initrd=initrd.img inst.stage2=hd:LABEL=TEST quiet\n",
        isolinux="/isolinux/isolinux.cfg", grubs=["/EFI/BOOT/grub.cfg"], answer="/ks.cfg",
        line="linux /images/pxeboot/vmlinuz inst.stage2=hd:LABEL=TEST quiet inst.ks=hd:LABEL=TEST:/ks.cfg",
        append="append initrd=initrd.img inst.stage2=hd:LABEL=TEST quiet inst.ks=hd:LABEL=TEST:/ks.cfg"),
    "suse": dict(
        files={"/boot/x86_64/loader/linux": "k"},
        grub=GRUB % dict(kernel="/boot/x86_64/loader/linux", args="splash=silent"),
        bios="default harddisk\nlabel linux\n  kernel linux\n  append initrd=initrd splash=silent\ntimeout\t\t600\n",
        isolinux="/boot/x86_64/loader/isolinux.cfg", grubs=["/EFI/BOOT/grub.cfg"], answer="/autoinst.xml",
        line="linux /boot/x86_64/loader/linux splash=silent autoyast=label://TEST/autoinst.xml",
        append="append initrd=initrd splash=silent autoyast=label://TEST/autoinst.xml"),
    "debian": dict(
        files={"/.disk/info": "Debian", "/install.amd/vmlinuz": "k"},
        grub=(GRUB % dict(kernel="/install.amd/vmlinuz", args="vga=788 --- quiet")).replace("set timeout=60\n", ""),
        bios="default vesamenu.c32\ntimeout 0\nlabel install\n  kernel /install.amd/vmlinuz\n"
             "  append vga=788 initrd=/install.amd/initrd.gz --- quiet\ntimeout 300\nontimeout /install.amd/vmlinuz x\n",
        isolinux="/isolinux/isolinux.cfg", grubs=["/boot/grub/grub.cfg"], answer="/preseed.cfg",
        line="linux /install.amd/vmlinuz vga=788 auto=true priority=critical file=/cdrom/preseed.cfg --- quiet",
        append="append vga=788 initrd=/install.amd/initrd.gz auto=true priority=critical "
               "file=/cdrom/preseed.cfg --- quiet"),
    "ubuntu": dict(
        files={"/casper/vmlinuz": "k", "/casper/install-sources.yaml": "x"},
        grub=GRUB % dict(kernel="/casper/vmlinuz", args=" ---"),
        bios=None, isolinux=None, grubs=["/boot/grub/grub.cfg"], answer="/autoinstall.yaml",
        line="linux /casper/vmlinuz autoinstall ---", append=None),
}


@unittest.skipUnless(shutil.which("xorriso") and shutil.which("mcopy"), "xorriso or mtools is not installed")
class LinuxTest(unittest.TestCase):
    setUp = EsxiTest.setUp
    inject = EsxiTest.inject

    def build(self, name):
        how, tree = LINUX[name], self.tmp / name
        files = dict(how["files"], **{g: how["grub"] for g in how["grubs"]})
        files["/boot/bios.img"] = "b" * 4096
        if how["bios"]:
            files[how["isolinux"]] = how["bios"]
        files["/md5sum.txt"] = "".join(f"{hashlib.md5(d.encode()).hexdigest()}  .{f}\n" for f, d in files.items())
        for path, data in files.items():
            target = tree / path[1:]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data)
        fat = tree / "boot/efi.img"
        with open(fat, "wb") as f:
            f.truncate(1440 * 1024)
        for cmd in (["mformat", "-i", fat, "-f", "1440", "::"], ["mmd", "-i", fat, "::/EFI", "::/EFI/BOOT"]):
            subprocess.run(cmd, check=True, capture_output=True)
        if "/EFI/BOOT/grub.cfg" in files:
            subprocess.run(["mcopy", "-i", fat, tree / "EFI/BOOT/grub.cfg", "::/EFI/BOOT/"], check=True)
        iso = self.tmp / f"{name}.iso"
        subprocess.run(["xorriso", "-as", "mkisofs", "-J", "-R", "-V", "TEST", "-b", "boot/bios.img", "-c", "boot/cat",
                        "-no-emul-boot", "-boot-load-size", "4", "-eltorito-alt-boot", "-e", "boot/efi.img",
                        "-no-emul-boot", "-o", iso, tree], check=True, capture_output=True)
        return iso

    def names(self, iso):
        listing = subprocess.run(["xorriso", "-indev", iso, "-find", "/"], check=True, capture_output=True)
        return {line[1:-1] for line in listing.stdout.decode().splitlines() if line.startswith("'/")}

    def read(self, iso, path):
        target = self.tmp / "read"
        target.unlink(missing_ok=True)
        subprocess.run(["xorriso", "-osirrox", "on", "-indev", iso, "-extract", path, target],
                       check=True, capture_output=True)
        return target.read_bytes()

    def check(self, name, iso):
        how = LINUX[name]
        self.assertEqual(self.read(iso, how["answer"]), KICKSTART)
        for path in how["grubs"]:
            text = self.read(iso, path).decode()
            self.assertIn("\t" + how["line"] + "\n", text)
            self.assertRegex(text, r"(?m)^set timeout=5$")
            self.assertIn(how.get("default", ""), text)
            rescue = next(l for l in text.splitlines() if "inst.rescue" in l)
            self.assertIn(rescue, how["grub"])
        if how["bios"]:
            text = self.read(iso, how["isolinux"]).decode()
            self.assertIn("  " + how["append"] + "\n", text)
            self.assertRegex(text, r"(?m)^timeout\s+50$")
            self.assertNotRegex(text, r"ontimeout|harddisk|timeout\s+(?!50\n)\d")
        if "/EFI/BOOT/grub.cfg" in how["grubs"]:
            (self.tmp / "efi.img").write_bytes(self.read(iso, "/boot/efi.img"))
            inner = subprocess.run(["mtype", "-i", self.tmp / "efi.img", "::/EFI/BOOT/grub.cfg"], capture_output=True)
            self.assertEqual(inner.stdout, self.read(iso, "/EFI/BOOT/grub.cfg"))
        for line in self.read(iso, "/md5sum.txt").decode().splitlines():
            digest, path = line.split("  .")
            self.assertEqual(hashlib.md5(self.read(iso, path)).hexdigest(), digest, path)

    def test_new_iso_in_place_and_again(self):
        for name in LINUX:
            with self.subTest(name):
                iso, out = self.build(name), self.tmp / "out.iso"
                run = self.inject("-f", "-o", out, iso, self.ks)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.check(name, out)
                again = self.tmp / "again.iso"
                run = self.inject("-f", "-o", again, out, self.ks)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.check(name, again)
                run = self.inject("--in-place", iso, self.ks)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.check(name, iso)

    def test_ubuntu_cloud_config_goes_to_nocloud(self):
        iso, out = self.build("ubuntu"), self.tmp / "out.iso"
        self.ks.write_bytes(b"#cloud-config\nautoinstall: {version: 1}\n")
        run = self.inject("-o", out, iso, self.ks)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.read(out, "/nocloud/user-data"), self.ks.read_bytes())
        self.assertEqual(self.read(out, "/nocloud/meta-data"), b"")
        self.assertIn(rb"linux /casper/vmlinuz autoinstall ds=nocloud\;s=/cdrom/nocloud/ ---",
                      self.read(out, "/boot/grub/grub.cfg"))

        # A later run with the other format must not leave the first answer file in effect.
        plain, back = self.tmp / "plain.iso", self.tmp / "back.iso"
        (self.tmp / "plain.yaml").write_bytes(b"autoinstall: {version: 1}\n")
        self.assertEqual(self.inject("-o", plain, out, self.tmp / "plain.yaml").returncode, 0)
        self.assertIn(b"\tlinux /casper/vmlinuz autoinstall ---\n", self.read(plain, "/boot/grub/grub.cfg"))
        self.assertEqual(self.names(plain) & {"/nocloud", "/nocloud/user-data", "/autoinstall.yaml"},
                         {"/autoinstall.yaml"})
        self.assertEqual(self.inject("-o", back, plain, self.ks).returncode, 0)
        self.assertEqual(self.read(back, "/boot/grub/grub.cfg"), self.read(out, "/boot/grub/grub.cfg"))
        self.assertEqual(self.names(back) & {"/nocloud", "/nocloud/user-data", "/autoinstall.yaml"},
                         {"/nocloud", "/nocloud/user-data"})

    def test_agama_names_the_profile_by_its_format(self):
        iso = self.build("agama")
        for content, name in ((b'{"product": {"id": "x"}}', "json"), (b"<?xml version='1.0'?><profile/>", "xml")):
            self.ks.write_bytes(content)
            run = self.inject("--in-place", iso, self.ks)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual({n for n in self.names(iso) if n.startswith("/autoinst")}, {"/autoinst." + name})
            self.assertIn(f"inst.auto=file:///run/initramfs/live/autoinst.{name}\n".encode(),
                          self.read(iso, "/boot/grub2/grub.cfg"))


def descriptor(tag, location, body, size=None):
    """A UDF descriptor with a valid tag."""
    head = struct.pack("<HHBBHHHI", tag, 2, 0, 0, 0, binascii.crc_hqx(body, 0), len(body), location)
    head = head[:4] + bytes([sum(head) & 0xFF]) + head[5:]
    data = head + body
    return data.ljust(size or -(-len(data) // SECTOR) * SECTOR, b"\0")


class WindowsTest(unittest.TestCase):
    setUp = EsxiTest.setUp
    inject = EsxiTest.inject
    START = 300

    def build(self):
        """A UDF image laid out like Microsoft's: ISO 9660 stub, one partition, short extents."""
        blocks, start = {}, self.START
        tree = {"setup.exe": b"MZ" * 1500, "sources": {"boot.wim": b"W" * 5000},
                "boot": {"bcd": b"B" * 100, "bootfix.bin": b"F" * 1024, "etfsboot.com": b"E" * 4096},
                "efi": {"microsoft": {"boot": {"efisys.bin": b"P" * 4096, "efisys_noprompt.bin": b"Q" * 4096}}}}
        self.free, self.where, count = 2, {}, [0, 0]

        def take(n):
            self.free += n
            return self.free - n

        def entry(icb, kind, data, at):
            count[kind == 4] += 1
            body = bytearray(160)
            body[11] = kind
            struct.pack_into("<QQ", body, 40, len(data), -(-len(data) // SECTOR))
            struct.pack_into("<II", body, 152, 0, 8)
            blocks[start + icb] = descriptor(261, icb, bytes(body) + struct.pack("<II", len(data), at))
            blocks[start + at] = data.ljust(-(-len(data) // SECTOR) * SECTOR, b"\0")

        def record(name, icb, at, flags):
            raw = b"\x10" + name.encode("utf-16-be") if name else b""
            body = struct.pack("<HBBIIHHIH", 1, flags, len(raw), SECTOR, icb, 0, 0, 0, 0) + raw
            return descriptor(257, at, body, (16 + len(body) + 3) & ~3)

        def folder(node, icb, parent, path):
            at = take(1)
            data = record("", parent, at, 10)
            for name, child in node.items():
                child_icb = take(1)
                data += record(name, child_icb, at, 2 if isinstance(child, dict) else 0)
                if isinstance(child, dict):
                    folder(child, child_icb, icb, path + name + "/")
                else:
                    where = take(-(-len(child) // SECTOR))
                    self.where[path + name] = start + where
                    entry(child_icb, 5, child, where)
            entry(icb, 4, data, at)

        folder(tree, 1, 1, "/")
        end = start + self.free
        length = end + 1 - start
        fileset = bytearray(496)
        struct.pack_into("<II", fileset, 384, SECTOR, 1)
        blocks[start] = descriptor(256, 0, bytes(fileset))
        for base in (257, 273):
            volume = bytearray(430)
            struct.pack_into("<I", volume, 196, SECTOR)
            struct.pack_into("<IIII", volume, 232, SECTOR, 0, 0, 0)
            struct.pack_into("<II", volume, 248, 6, 1)
            struct.pack_into("<II", volume, 416, SECTOR, 290)
            volume[424:430] = bytes([1, 6, 1, 0, 0, 0])
            part = bytearray(496)
            struct.pack_into("<III", part, 168, 1, start, length)
            blocks[base], blocks[base + 1] = descriptor(6, base, bytes(volume)), descriptor(5, base + 1, bytes(part))
            blocks[base + 2] = descriptor(8, base + 2, bytes(496))
        integrity = bytearray(120)
        struct.pack_into("<Q", integrity, 24, 100)
        struct.pack_into("<IIII", integrity, 56, 1, 46, 0, length)
        struct.pack_into("<II", integrity, 104, *count)
        blocks[290] = descriptor(9, 290, bytes(integrity))
        anchor = struct.pack("<4I", 16 * SECTOR, 257, 16 * SECTOR, 273).ljust(496, b"\0")
        blocks[256], blocks[end] = descriptor(2, 256, anchor), descriptor(2, end, anchor)

        volume = bytearray(b"\x01CD001\x01").ljust(SECTOR, b"\0")
        struct.pack_into("<I", volume, 80, end + 1)
        catalog = bytearray(SECTOR)
        catalog[0], catalog[32] = 1, 0x88
        catalog[64:68] = bytes([0x91, 0xEF, 1, 0])
        catalog[96] = 0x88
        struct.pack_into("<I", catalog, 104, self.where["/efi/microsoft/boot/efisys.bin"])
        blocks.update({16: bytes(volume), 17: (b"\x00CD001\x01EL TORITO SPECIFICATION".ljust(71, b"\0")
                                               + struct.pack("<I", 22)).ljust(SECTOR, b"\0"),
                       18: b"\xffCD001\x01", 19: b"\0BEA01\x01", 20: b"\0NSR02\x01", 21: b"\0TEA01\x01", 22: bytes(catalog)})
        iso = self.tmp / "win.iso"
        with open(iso, "wb") as f:
            for lba, data in blocks.items():
                f.seek(lba * SECTOR)
                f.write(data)
            f.truncate((end + 1) * SECTOR)
        return iso

    def read(self, iso):
        """{path: data} of a UDF image, checking every descriptor on the way."""
        raw = iso.read_bytes()

        def get(lba, tag, location, at=0):
            d = raw[lba * SECTOR + at:]
            size = struct.unpack_from("<H", d, 10)[0]
            self.assertEqual(struct.unpack_from("<H", d)[0], tag)
            self.assertEqual(struct.unpack_from("<I", d, 12)[0], location)
            self.assertEqual(struct.unpack_from("<H", d, 8)[0], binascii.crc_hqx(d[16:16 + size], 0))
            self.assertEqual(d[4], (sum(d[:16]) - d[4]) & 0xFF)
            return d[:SECTOR]

        end = len(raw) // SECTOR
        self.assertEqual(len(raw) % SECTOR, 0)
        self.assertEqual(struct.unpack_from("<I", raw, 16 * SECTOR + 80)[0], end)
        get(256, 2, 256)
        get(end - 1, 2, end - 1)
        for lba in (258, 274):
            start, length = struct.unpack_from("<II", get(lba, 5, lba), 188)
            self.assertEqual(start + length, end)
        self.integrity = get(290, 9, 290)
        self.assertEqual(struct.unpack_from("<I", self.integrity, 84)[0], length)
        files = {}

        def walk(icb, path, is_folder):
            d = get(start + icb, 261, icb)
            size, at = struct.unpack_from("<II", d, 176)
            self.assertEqual(struct.unpack_from("<Q", d, 56)[0], size)
            data = raw[(start + at) * SECTOR:][:size]
            if not is_folder:
                files[path] = data
                return
            pos = 0
            while pos < size:
                get(start + at, 257, at + pos // SECTOR, pos)
                flags, n = data[pos + 18], data[pos + 19]
                child = struct.unpack_from("<I", data, pos + 24)[0]
                if not flags & 8:
                    walk(child, path + "/" + data[pos + 39:pos + 38 + n].decode("utf-16-be"), bool(flags & 2))
                pos += (38 + n + 3) & ~3
        walk(1, "", True)
        self.assertEqual(struct.unpack_from("<I", self.integrity, 120)[0], len(files))
        self.boot = struct.unpack_from("<I", raw, 22 * SECTOR + 104)[0]
        return files

    def test_new_iso_again_and_in_place(self):
        iso, out, again = self.build(), self.tmp / "out.iso", self.tmp / "again.iso"
        before, digest = self.read(iso), sha256(iso)
        # Without bootfix.bin the BIOS boot manager does not wait for a key.
        before["/boot/bootfix.off"] = before.pop("/boot/bootfix.bin")
        self.assertEqual(self.boot, self.where["/efi/microsoft/boot/efisys.bin"])
        self.assertEqual(self.read(iso).keys() ^ before.keys(), {"/boot/bootfix.bin", "/boot/bootfix.off"})
        self.assertEqual(self.inject("-o", out, iso, self.ks).stderr.count("error"), 0)
        self.assertEqual(sha256(iso), digest)
        self.assertEqual(self.read(out), dict(before, **{"/autounattend.xml": KICKSTART}))
        self.assertEqual(self.boot, self.where["/efi/microsoft/boot/efisys_noprompt.bin"])
        self.ks.write_bytes(b"x" * 5000)
        self.assertEqual(self.inject("-o", again, out, self.ks).returncode, 0)
        self.assertEqual(self.read(again), dict(before, **{"/autounattend.xml": b"x" * 5000}))
        self.assertEqual(self.inject("--in-place", iso, self.ks).returncode, 0)
        self.assertEqual(self.read(iso), self.read(again))

    def test_backup_undoes_every_write(self):
        loader = importlib.machinery.SourceFileLoader("iso_injector", str(TOOL))
        spec = importlib.util.spec_from_loader("iso_injector", loader)
        tool = importlib.util.module_from_spec(spec)
        loader.exec_module(tool)
        iso = self.build()
        digest, backup = sha256(iso), tool.Backup(iso)
        tool.inject_windows(iso, KICKSTART)
        self.assertNotEqual(sha256(iso), digest)
        backup.restore()
        self.assertEqual(sha256(iso), digest)


if __name__ == "__main__":
    unittest.main()
