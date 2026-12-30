"""Detect a shifted Fusion entity index in a locally generated independent F3D.

The design, including all BReps, must stay byte for byte identical. Write a
separate candidate only when every entity ID matches at its corrected offset.
A candidate is usable only after Fusion reimport and full assembly checks.
"""

import binascii
import copy
import struct
import subprocess
import zipfile

PREFIX = "FusionAssetName[Active]/FusionDesignSegmentType1/"
BULK = PREFIX + "BulkStream.dat"
META = PREFIX + "MetaStream.dat"


def compressed(stream, entry):
    stream.seek(entry.header_offset)
    header = stream.read(30)
    if header[:4] != b"PK\x03\x04" or entry.flag_bits & 1:
        raise ValueError("F3D 内のデータ形式が異なります。")
    stream.seek(sum(struct.unpack_from("<HH", header, 26)), 1)
    buf = stream.read(entry.compress_size)
    if len(buf) != entry.compress_size:
        raise ValueError("F3D のデータが不足しています。")
    return buf


def unpack(stream, entry):
    if entry.compress_type != 93 or entry.file_size > 192 * 1024**2:
        raise ValueError("F3D のストリームが対応範囲外です。")
    data = subprocess.run(
        ["zstd", "-q", "-d", "-c"],
        input=compressed(stream, entry),
        capture_output=True,
        timeout=60,
        check=True,
    ).stdout
    if len(data) != entry.file_size or binascii.crc32(data) != entry.CRC:
        raise ValueError("F3D の検査値が一致しません。")
    return data


def correct_offsets(data, index):
    def matches(uid, pos):
        if pos + 16 > len(data):
            return False
        n = struct.unpack_from("<I", data, pos)[0]
        return (
            1 <= n <= 4
            and data[pos + 4 : pos + 4 + n].isdigit()
            and struct.unpack_from("<Q", data, pos + 4 + n)[0] == uid
        )

    first = index.find(struct.pack("<QQQQ", 0, 0, 1, 38))
    if first < 0:
        return None
    position = first
    prev = -1
    shift = 0
    result = bytearray(index)
    while position + 16 <= len(index):
        uid, offset = struct.unpack_from("<QQ", index, position)
        if offset <= prev or offset >= len(data):
            break
        if not matches(uid, offset + shift):
            if (
                shift
                or prev < 0
                or not matches(uid, offset + 8)
                or b"BASEFEAT_PM_BODY_REF" not in data[prev:offset]
            ):
                return None
            shift = 8
        if shift:
            struct.pack_into("<Q", result, position + 8, offset + shift)
        position += 16
        prev = offset
    if not shift or len(data) - prev > 65536:
        return None
    return result


def repair_candidate(src, dst):
    with zipfile.ZipFile(src) as archive, src.open("rb") as stream:
        if len(set(archive.namelist())) != len(archive.infolist()):
            raise ValueError("F3D の項目が重複しています。")
        bulk = unpack(stream, archive.getinfo(BULK))
        meta = unpack(stream, archive.getinfo(META))
        result = correct_offsets(bulk, meta)
        if result is None:
            return False
        with zipfile.ZipFile(dst, "x") as output:
            output.comment = archive.comment
            for entry in archive.infolist():
                item = copy.copy(entry)
                if entry.filename == META:
                    buf = subprocess.run(
                        ["zstd", "-q", "-c"],
                        input=result,
                        capture_output=True,
                        timeout=60,
                        check=True,
                    ).stdout
                    item.CRC = binascii.crc32(result)
                    item.file_size = len(result)
                    item.compress_size = len(buf)
                else:
                    buf = compressed(stream, entry)
                item.header_offset = output.fp.tell()
                item.flag_bits &= ~8
                output.fp.write(item.FileHeader())
                output.fp.write(buf)
                output.filelist.append(item)
                output.NameToInfo[item.filename] = item
            output.start_dir = output.fp.tell()
    with zipfile.ZipFile(dst) as z, dst.open("rb") as stream:
        if (
            unpack(stream, z.getinfo(META)) != result
            or unpack(stream, z.getinfo(BULK)) != bulk
        ):
            raise ValueError("検証用 F3D の照合に失敗しました。")
    return True
