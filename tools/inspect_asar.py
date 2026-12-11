"""Read-only inspection of selected files in a local Electron ASAR archive.

Does not execute JavaScript or unpack embedded connector payloads.
"""
import argparse
import json
from pathlib import Path
import re
import struct
import sys


class Asar:
    def __init__(self, path):
        self.path = Path(path)
        with self.path.open("rb") as stream:
            size, header_size, _, json_size = struct.unpack("<4I", stream.read(16))
            if size != 4 or not 0 < json_size <= header_size <= 64 * 1024 * 1024:
                raise ValueError("Invalid ASAR header")
            self.tree = json.loads(stream.read(json_size))
        self.base = 8 + header_size

    def entries(self, tree=None, prefix=""):
        for name, meta in (self.tree if tree is None else tree)["files"].items():
            path = prefix + name
            if "files" in meta:
                yield from self.entries(meta, path + "/")
            else:
                yield path, meta

    def read(self, name):
        meta = dict(self.entries())[name]
        offset, size = int(meta["offset"]), meta["size"]
        if offset < 0 or size < 0 or self.base + offset + size > self.path.stat().st_size:
            raise ValueError("Invalid ASAR entry bounds")
        with self.path.open("rb") as stream:
            stream.seek(self.base + offset)
            return stream.read(size).decode("utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--file", help="Exact archive member to inspect")
    parser.add_argument("--find", help="Regular expression to select matching lines")
    parser.add_argument("--context", type=int, default=3)
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int)
    args = parser.parse_args()
    archive = Asar(args.archive)
    if args.file is None:
        for path, meta in archive.entries():
            if args.find is None or re.search(args.find, path):
                print(f"{path}\t{meta.get('size', 0)}")
        return
    lines = archive.read(args.file).splitlines()
    indices = set()
    for i, line in enumerate(lines):
        if args.start <= i + 1 <= (args.end or len(lines)):
            if args.find is None or re.search(args.find, line, re.I):
                indices.update(range(max(0, i - (args.context if args.find else 0)),
                                     min(len(lines), i + 1 + (args.context if args.find else 0))))
    for i in sorted(indices):
        print(f"{i+1}: {lines[i]}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
