"""Reassemble the publisher's 32-part GAIA trace ZIP for Python zipfile."""

import argparse
import struct
import zipfile
from pathlib import Path
from shutil import copyfileobj

END = b"PK\x05\x06"
CENTRAL = b"PK\x01\x02"


def reassemble(directory, output):
    # The split archive uses classic ZIP offsets relative to the start of each disk.
    parts = [directory / f"trace_split.z{number:02}" for number in range(1, 32)]
    parts.append(directory / "trace_split.zip")
    last = parts[-1].read_bytes()
    end = last.rfind(END)
    if end < 0 or len(last) != end + 22:
        raise ValueError("Expected the publisher's split ZIP end record")
    disk, central_disk, local_count, count, size, start, _ = struct.unpack_from(
        "<4H2IH", last, end + 4
    )
    if (
        disk != central_disk
        or disk != len(parts) - 1
        or local_count != count
        or start + size != end
    ):
        raise ValueError("Unexpected GAIA central directory")
    starts = [0]
    for part in parts:
        starts.append(starts[-1] + part.stat().st_size)
    directory_bytes = bytearray(last[start:end])
    index = 0
    for _ in range(count):
        if directory_bytes[index : index + 4] != CENTRAL or index + 46 > size:
            raise ValueError("Invalid central directory entry")
        name, extra, comment, source = struct.unpack_from("<4H", directory_bytes, index + 28)
        offset = struct.unpack_from("<I", directory_bytes, index + 42)[0]
        if source >= len(parts) or offset >= starts[source + 1] - starts[source]:
            raise ValueError("Invalid split offset")
        struct.pack_into("<H", directory_bytes, index + 34, 0)
        struct.pack_into("<I", directory_bytes, index + 42, starts[source] + offset)
        index += 46 + name + extra + comment
    if index != size:
        raise ValueError("Unexpected central directory extent")

    with output.open("xb") as target:
        for part in parts[:-1]:
            with part.open("rb") as source:
                copyfileobj(source, target, length=1024**2)
        target.write(last[:start])
        target.write(directory_bytes)
        target.write(struct.pack("<4s4H2IH", END, 0, 0, count, count, size, starts[-2] + start, 0))
    # Preserve the standard library's overlap and local-header validation.
    # ZIP CRCs are checked when the service extraction reads each member to EOF.
    with zipfile.ZipFile(output) as archive:
        for entry in archive.infolist():
            with archive.open(entry) as source:
                source.read(4096)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("parts", type=Path)
    parser.add_argument("output", type=Path)
    arguments = parser.parse_args()
    reassemble(arguments.parts, arguments.output)


if __name__ == "__main__":
    main()
