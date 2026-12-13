#!/usr/bin/env python3
"""Pull UnRAID's GPL kernel-driver drop out of a release image without downloading it.

Reads the release zip over HTTP range requests, finds the squashfs member that
carries src/linux-<ver>-Unraid/, and walks the squashfs remotely, fetching only
the metadata blocks and data blocks it actually needs (~1-2 MB of a 1.2 GB zip).
"""

from __future__ import annotations

import argparse
import io
import json
import lzma
import os
import struct
import sys
import time
import urllib.request
import zlib
from dataclasses import dataclass

import zstandard

RELEASES_JSON = "https://releases.unraid.net/json"
UA = {"User-Agent": "nonraid-vendor-sync/1 (+https://github.com/qvr/nonraid)"}
SQUASHFS_MAGIC = 0x73717368
METADATA_MAX = 8192


class RangeReader:
    """Random-access reader over an HTTP object that honours Range."""

    def __init__(self, url: str, base: int = 0):
        self.url = url
        self.base = base
        self.bytes_fetched = 0
        self.requests = 0
        self._cache: dict[tuple[int, int], bytes] = {}

    def read(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        key = (offset, length)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        start = self.base + offset
        end = start + length - 1
        req = urllib.request.Request(self.url, headers={"Range": f"bytes={start}-{end}", **UA})
        # A cold CDN edge occasionally answers 200 with the whole object; retrying
        # after it has the origin response is enough. Never read a 200 body - it is
        # the full multi-gigabyte image.
        for attempt in range(4):
            with urllib.request.urlopen(req, timeout=60) as resp:
                if resp.status == 206:
                    data = resp.read()
                    break
                resp.close()
            if attempt == 3:
                raise RuntimeError(f"server keeps ignoring Range (status {resp.status}): {self.url}")
            time.sleep(2 * (attempt + 1))
        self.requests += 1
        self.bytes_fetched += len(data)
        self._cache[key] = data
        return data

    def sub(self, base: int) -> "RangeReader":
        child = RangeReader(self.url, self.base + base)
        child._cache = {}
        child._parent = self  # noqa: SLF001 - stats roll up manually
        return child


# ---------------------------------------------------------------- zip


@dataclass
class ZipEntry:
    name: str
    method: int
    comp_size: int
    uncomp_size: int
    local_header_offset: int


def zip_entries(reader: RangeReader, total_size: int) -> list[ZipEntry]:
    tail_len = min(65_536 + 22, total_size)
    tail = reader.read(total_size - tail_len, tail_len)
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise RuntimeError("no zip end-of-central-directory found (zip64 not handled)")
    cd_size, cd_off = struct.unpack("<II", tail[eocd + 12 : eocd + 20])
    cd = reader.read(cd_off, cd_size)
    out, p = [], 0
    while p < len(cd) and cd[p : p + 4] == b"PK\x01\x02":
        method = struct.unpack("<H", cd[p + 10 : p + 12])[0]
        csz, usz = struct.unpack("<II", cd[p + 20 : p + 28])
        nl, el, cl = struct.unpack("<HHH", cd[p + 28 : p + 34])
        lho = struct.unpack("<I", cd[p + 42 : p + 46])[0]
        name = cd[p + 46 : p + 46 + nl].decode("utf-8", "replace")
        out.append(ZipEntry(name, method, csz, usz, lho))
        p += 46 + nl + el + cl
    return out


def zip_member_offset(reader: RangeReader, entry: ZipEntry) -> int:
    """Absolute offset of a STORED member's payload."""
    if entry.method != 0:
        raise RuntimeError(f"{entry.name} is compressed (method {entry.method}); need STORED")
    hdr = reader.read(entry.local_header_offset, 30)
    if hdr[:4] != b"PK\x03\x04":
        raise RuntimeError(f"bad local header for {entry.name}")
    nl, el = struct.unpack("<HH", hdr[26:30])
    return entry.local_header_offset + 30 + nl + el


# ---------------------------------------------------------------- squashfs

SB = struct.Struct("<IIIIIHHHHHHQQQQQQQQ")


@dataclass
class Super:
    inodes: int
    block_size: int
    fragments: int
    compression: int
    flags: int
    root_inode: int
    bytes_used: int
    id_table_start: int
    xattr_id_table_start: int
    inode_table_start: int
    directory_table_start: int
    fragment_table_start: int
    lookup_table_start: int


class SquashFS:
    def __init__(self, reader: RangeReader):
        self.r = reader
        raw = reader.read(0, SB.size)
        f = SB.unpack(raw)
        if f[0] != SQUASHFS_MAGIC:
            raise RuntimeError("not a squashfs image at this offset")
        self.sb = Super(
            inodes=f[1], block_size=f[3], fragments=f[4], compression=f[5], flags=f[7],
            root_inode=f[11], bytes_used=f[12], id_table_start=f[13], xattr_id_table_start=f[14],
            inode_table_start=f[15], directory_table_start=f[16], fragment_table_start=f[17],
            lookup_table_start=f[18],
        )
        comp = self.sb.compression
        if comp == 6:  # zstd - 7.3.x
            dctx = zstandard.ZstdDecompressor()
            self._decompress = lambda d, n: dctx.decompress(d, max_output_size=n)
        elif comp == 4:  # xz - 7.0.x .. 7.2.x
            self._decompress = lambda d, n: lzma.decompress(d)
        elif comp == 1:  # gzip
            self._decompress = lambda d, n: zlib.decompress(d)
        else:
            raise RuntimeError(f"squashfs compression id {comp} unsupported")
        self._meta: dict[int, tuple[bytes, int]] = {}

    def metadata_block(self, offset: int) -> tuple[bytes, int]:
        """Return (uncompressed bytes, offset of next block)."""
        cached = self._meta.get(offset)
        if cached:
            return cached
        hdr = self.r.read(offset, 2)
        (h,) = struct.unpack("<H", hdr)
        size = h & 0x7FFF
        raw = self.r.read(offset + 2, size)
        block = raw if h & 0x8000 else self._decompress(raw, METADATA_MAX)
        result = (block, offset + 2 + size)
        self._meta[offset] = result
        return result

    def read_metadata(self, start: int, offset: int, length: int) -> bytes:
        """Read `length` bytes from the metadata stream beginning at block `start`+`offset`."""
        buf = io.BytesIO()
        pos, off = start, offset
        while buf.tell() < length:
            block, nxt = self.metadata_block(pos)
            buf.write(block[off:])
            pos, off = nxt, 0
        return buf.getvalue()[:length]

    # -- inodes -------------------------------------------------------

    def inode(self, ref: int) -> dict:
        blk = self.sb.inode_table_start + (ref >> 16)
        off = ref & 0xFFFF
        head = self.read_metadata(blk, off, 16)
        itype, mode, uid, gid, mtime, num = struct.unpack("<HHHHII", head)
        node = {"type": itype, "mode": mode, "inode": num, "ref": ref}
        if itype == 1:  # basic directory
            body = self.read_metadata(blk, off, 16 + 16)[16:]
            sblk, nlink, fsize, doff, parent = struct.unpack("<IIHHI", body)
            node.update(dir_start=sblk, dir_size=fsize, dir_offset=doff)
        elif itype == 8:  # extended directory
            body = self.read_metadata(blk, off, 16 + 24)[16:]
            nlink, fsize, sblk, parent, icount, doff, xattr = struct.unpack("<IIIIHHI", body)
            node.update(dir_start=sblk, dir_size=fsize, dir_offset=doff)
        elif itype == 2:  # basic file
            body = self.read_metadata(blk, off, 16 + 16)[16:]
            sblk, frag, boff, fsize = struct.unpack("<IIII", body)
            nblocks = self._nblocks(fsize, frag)
            sizes = struct.unpack(
                f"<{nblocks}I", self.read_metadata(blk, off, 16 + 16 + 4 * nblocks)[16 + 16 :]
            )
            node.update(start=sblk, frag=frag, frag_offset=boff, size=fsize, blocks=sizes)
        elif itype == 9:  # extended file
            body = self.read_metadata(blk, off, 16 + 40)[16:]
            sblk, fsize, sparse, nlink, frag, boff, xattr = struct.unpack("<QQQIIII", body)
            nblocks = self._nblocks(fsize, frag)
            sizes = struct.unpack(
                f"<{nblocks}I", self.read_metadata(blk, off, 16 + 40 + 4 * nblocks)[16 + 40 :]
            )
            node.update(start=sblk, frag=frag, frag_offset=boff, size=fsize, blocks=sizes)
        elif itype in (3, 10):  # symlink
            body = self.read_metadata(blk, off, 16 + 8)[16:]
            nlink, tsize = struct.unpack("<II", body)
            target = self.read_metadata(blk, off, 16 + 8 + tsize)[16 + 8 :]
            node.update(target=target.decode())
        return node

    def _nblocks(self, size: int, frag: int) -> int:
        bs = self.sb.block_size
        if frag == 0xFFFFFFFF:
            return (size + bs - 1) // bs
        return size // bs

    # -- directories --------------------------------------------------

    def listdir(self, node: dict) -> dict[str, int]:
        start = self.sb.directory_table_start + node["dir_start"]
        off = node["dir_offset"]
        size = node["dir_size"]
        if size <= 3:
            return {}
        raw = self.read_metadata(start, off, size - 3)
        entries: dict[str, int] = {}
        p = 0
        while p + 12 <= len(raw):
            count, sblk, inum = struct.unpack("<IiI", raw[p : p + 12])
            p += 12
            for _ in range(count + 1):
                if p + 8 > len(raw):
                    return entries
                eoff, ioff, etype, nsize = struct.unpack("<HhHH", raw[p : p + 8])
                p += 8
                name = raw[p : p + nsize + 1].decode("utf-8", "replace")
                p += nsize + 1
                entries[name] = (sblk << 16) | eoff
        return entries

    def lookup(self, path: str) -> dict:
        node = self.inode(self.sb.root_inode)
        for part in [p for p in path.strip("/").split("/") if p]:
            children = self.listdir(node)
            if part not in children:
                raise FileNotFoundError(path)
            node = self.inode(children[part])
        return node

    # -- fragments ----------------------------------------------------

    def _fragment(self, index: int) -> tuple[int, int]:
        if not hasattr(self, "_frag_index"):
            nblocks = (self.sb.fragments * 16 + METADATA_MAX - 1) // METADATA_MAX
            raw = self.r.read(self.sb.fragment_table_start, 8 * nblocks)
            self._frag_index = struct.unpack(f"<{nblocks}Q", raw)
        entries_per = METADATA_MAX // 16
        blk = self._frag_index[index // entries_per]
        block, _ = self.metadata_block(blk)
        p = (index % entries_per) * 16
        start, size, _unused = struct.unpack("<QII", block[p : p + 16])
        return start, size

    def read_file(self, node: dict) -> bytes:
        out = io.BytesIO()
        pos = node["start"]
        for bs in node["blocks"]:
            size = bs & 0xFFFFFF
            if size == 0:  # sparse block
                out.write(b"\0" * self.sb.block_size)
                continue
            raw = self.r.read(pos, size)
            out.write(raw if bs & 0x1000000 else self._decompress(raw, self.sb.block_size))
            pos += size
        if node["frag"] != 0xFFFFFFFF:
            fstart, fsize = self._fragment(node["frag"])
            raw = self.r.read(fstart, fsize & 0xFFFFFF)
            block = raw if fsize & 0x1000000 else self._decompress(raw, self.sb.block_size)
            tail = node["size"] - out.tell()
            out.write(block[node["frag_offset"] : node["frag_offset"] + tail])
        return out.getvalue()[: node["size"]]

    def walk(self, path: str):
        node = self.lookup(path)
        stack = [(path.rstrip("/"), node)]
        while stack:
            base, n = stack.pop()
            for name, ref in sorted(self.listdir(n).items()):
                child = self.inode(ref)
                full = f"{base}/{name}"
                if child["type"] in (1, 8):
                    stack.append((full, child))
                else:
                    yield full, child


# ---------------------------------------------------------------- release discovery


def vkey(v: str) -> tuple:
    """7.3.2 > 7.3.0 > 7.3.0-rc.2 > 7.2.8."""
    main_part, _, pre = v.partition("-")
    nums = tuple(int(x) if x.isdigit() else 0 for x in main_part.split("."))
    # no pre-release suffix sorts above any suffix
    return nums, (1, "") if not pre else (0, pre)


def releases(branch: str = "stable") -> list[dict]:
    url = f"{RELEASES_JSON}?branch={branch}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as resp:
        data = json.load(resp)
    out = [r for r in data if f"/dl/{branch}/" in r.get("url", "") and r.get("published", True)]
    out.sort(key=lambda r: vkey(r["version"]), reverse=True)
    return out


def range_url(rel: dict) -> str:
    """releases.unraid.net/dl/<branch>/<ver>/<token>/<file> ignores Range; the
    stable.dl.unraid.net mirror of the same path honours it."""
    path = rel["url"].split("?")[0].split("/dl/", 1)[1]
    branch, rest = path.split("/", 1)
    return f"https://{branch}.dl.unraid.net/{rest}"


# ---------------------------------------------------------------- main


VENDOR_FILES = (
    "config",
    "drivers_md_Kconfig.patch",
    "drivers_md_Makefile.patch",
    "raid6_choose_xor.patch",
    "drivers/md/md_unraid.c",
    "drivers/md/md_unraid.h",
    "drivers/md/unraid.c",
)


def open_release(rel: dict):
    """Return (SquashFS, src_root, member, readers) for a release's GPL source tree."""
    url = range_url(rel)
    top = RangeReader(url)
    by_name = {e.name: e for e in zip_entries(top, int(rel["size"]))}
    for member in ("bzmodules", "bzfirmware"):
        if member not in by_name:
            continue
        sub = RangeReader(url, zip_member_offset(top, by_name[member]))
        try:
            sqfs = SquashFS(sub)
            names = sqfs.listdir(sqfs.lookup("src"))
        except Exception:
            continue
        kdir = next((n for n in names if n.startswith("linux-") and n.endswith("-Unraid")), None)
        if kdir:
            return sqfs, f"src/{kdir}", member, (top, sub)
    raise RuntimeError("no src/linux-*-Unraid in bzmodules or bzfirmware")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--version", help="exact release version (default: newest matching --line)")
    ap.add_argument("--line", help="restrict to a release line, e.g. 7.3")
    ap.add_argument("--branch", default="stable", help="stable | next")
    ap.add_argument("--out", help="output directory (created); omit to only report")
    ap.add_argument("--all-files", action="store_true",
                    help="pull the whole src/ tree, not just the md-driver subset")
    args = ap.parse_args()

    rels = releases(args.branch)
    if args.line:
        rels = [r for r in rels if r["version"] == args.line or r["version"].startswith(args.line + ".")]
    if args.version:
        rels = [r for r in rels if r["version"] == args.version]
    if not rels:
        print("no matching release", file=sys.stderr)
        return 1
    rel = rels[0]

    sqfs, src_root, member, readers = open_release(rel)
    kver = src_root.split("linux-", 1)[1].removesuffix("-Unraid")
    print(f"release  {rel['version']}  ({rel['date']})  kernel {kver}")
    print(f"zip      {range_url(rel)}  [{int(rel['size'])/1e9:.2f} GB, md5 {rel['md5']}]")
    print(f"source   {member}:/{src_root}")

    found = {p.split("/", 2)[2]: n for p, n in sqfs.walk(src_root)}
    if ".config" in found and "config" not in found:
        found["config"] = found.pop(".config")  # 7.2.x and older name it .config

    wanted = sorted(found) if args.all_files else [f for f in VENDOR_FILES if f in found]
    missing = [] if args.all_files else [f for f in VENDOR_FILES if f not in found]
    for name in wanted:
        print(f"  {name:42} {found[name]['size']:>10}")
    for name in missing:
        print(f"  {name:42} {'MISSING':>10}", file=sys.stderr)

    if args.out:
        for name in wanted:
            dest = os.path.join(args.out, name)
            os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
            with open(dest, "wb") as fh:
                fh.write(sqfs.read_file(found[name]))
        print(f"wrote {len(wanted)} files to {args.out}")

    fetched = sum(r.bytes_fetched for r in readers)
    calls = sum(r.requests for r in readers)
    print(f"fetched {fetched:,} bytes in {calls} range requests "
          f"({fetched / int(rel['size']) * 100:.3f}% of the zip)")
    return 2 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
