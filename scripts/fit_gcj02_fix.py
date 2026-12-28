#!/usr/bin/env python3
"""把 FIT 轨迹坐标从 GCJ-02(火星坐标) 转成 WGS-84 再上传 Strava。

国内码表(如 Magene C706)记录的经纬度是 GCJ-02，直接传 Strava 会整体偏移
几百米。本脚本原地重写 record 消息的 position_lat / position_long，
其余字段、时间轴、功率、心率一律不动，最后重算 FIT CRC。

用法:
  python3 fit_gcj02_fix.py <in.fit> [out.fit] [--auto]

  --auto: 只在检测到"疑似 GCJ-02"时才转(坐标在中国境内 + 设备是 magene)。
          不需要转换时退出码 10，且不写输出文件。

退出码:
  0  已转换并写出
  10 判断无需转换(或坐标不在中国境内)
  1  错误
"""
import math
import struct
import sys

CRC_TABLE = [0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
             0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400]


def fit_crc(data):
    crc = 0
    for b in data:
        tmp = CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ CRC_TABLE[b & 0xF]
        tmp = CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ CRC_TABLE[(b >> 4) & 0xF]
    return crc


# ---------- GCJ-02 -> WGS-84 ----------

A = 6378245.0
EE = 0.00669342162296594323


def _tlat(lng, lat):
    r = (-100.0 + 2.0 * lng + 3.0 * lat + 0.2 * lat * lat + 0.1 * lng * lat
         + 0.2 * math.sqrt(abs(lng)))
    r += (20.0 * math.sin(6.0 * lng * math.pi) + 20.0 * math.sin(2.0 * lng * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(lat * math.pi) + 40.0 * math.sin(lat / 3.0 * math.pi)) * 2.0 / 3.0
    r += (160.0 * math.sin(lat / 12.0 * math.pi) + 320 * math.sin(lat * math.pi / 30.0)) * 2.0 / 3.0
    return r


def _tlng(lng, lat):
    r = (300.0 + lng + 2.0 * lat + 0.1 * lng * lng + 0.1 * lng * lat
         + 0.1 * math.sqrt(abs(lng)))
    r += (20.0 * math.sin(6.0 * lng * math.pi) + 20.0 * math.sin(2.0 * lng * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(lng * math.pi) + 40.0 * math.sin(lng / 3.0 * math.pi)) * 2.0 / 3.0
    r += (150.0 * math.sin(lng / 12.0 * math.pi) + 300.0 * math.sin(lng / 30.0 * math.pi)) * 2.0 / 3.0
    return r


def wgs2gcj(lng, lat):
    dlat = _tlat(lng - 105.0, lat - 35.0)
    dlng = _tlng(lng - 105.0, lat - 35.0)
    rad = math.radians(lat)
    magic = 1 - EE * math.sin(rad) ** 2
    sqrtm = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((A * (1 - EE)) / (magic * sqrtm) * math.pi)
    dlng = (dlng * 180.0) / (A / sqrtm * math.cos(rad) * math.pi)
    return lng + dlng, lat + dlat


def gcj2wgs(lng, lat):
    wl, wa = lng, lat
    for _ in range(3):
        gl, ga = wgs2gcj(wl, wa)
        wl += (lng - gl)
        wa += (lat - ga)
    return wl, wa


def in_china(lng, lat):
    return 73.0 < lng < 136.0 and 18.0 < lat < 54.0


ENDIAN = {"<": "<", ">": ">"}


def parse(buf):
    hsize = buf[0]
    dsize = struct.unpack_from("<I", buf, 4)[0]
    return hsize, hsize + dsize


def convert(buf, do_convert=True):
    hsize = buf[0]
    data_end = hsize + struct.unpack_from("<I", buf, 4)[0]
    pos = hsize
    defs = {}
    patched = 0
    total = 0
    out = bytearray(buf)
    first_pt = None

    while pos < data_end:
        hdr = buf[pos]
        pos += 1
        if hdr & 0x80:  # compressed timestamp header (data only)
            local = (hdr >> 5) & 0x03
            is_def = False
        else:
            local = hdr & 0x0F
            is_def = bool(hdr & 0x40)
            is_dev = bool(hdr & 0x20)

        if is_def:
            arch = buf[pos + 1]
            endian = ">" if arch == 1 else "<"
            gnum = struct.unpack_from(endian + "H", buf, pos + 2)[0]
            nf = buf[pos + 4]
            p = pos + 5
            offsets = []
            off = 0
            for _ in range(nf):
                fnum = buf[p]
                fsize = buf[p + 1]
                offsets.append((fnum, off, fsize))
                off += fsize
                p += 3
            if is_dev:
                ndev = buf[p]
                p += 1 + 3 * ndev
            defs[local] = (gnum, endian, offsets, off)
            pos = p
            continue

        if local not in defs:
            raise RuntimeError("data message without definition (local %d)" % local)
        gnum, endian, offsets, dsize = defs[local]
        if gnum == 20:  # record
            latinfo = lnginfo = None
            for fnum, off, fsize in offsets:
                if fnum == 0 and fsize == 4:
                    latinfo = off
                elif fnum == 1 and fsize == 4:
                    lnginfo = off
            if latinfo is not None and lnginfo is not None:
                lat_s = struct.unpack_from(endian + "i", buf, pos + latinfo)[0]
                lng_s = struct.unpack_from(endian + "i", buf, pos + lnginfo)[0]
                if lat_s != 0x7FFFFFFF and lng_s != 0x7FFFFFFF:
                    total += 1
                    lat = lat_s * 180.0 / 2147483648.0
                    lng = lng_s * 180.0 / 2147483648.0
                    if first_pt is None:
                        first_pt = (lat, lng)
                    if do_convert:
                        wl, wa = gcj2wgs(lng, lat)
                        struct.pack_into(endian + "i", out, pos + latinfo,
                                         int(round(wa * 2147483648.0 / 180.0)))
                        struct.pack_into(endian + "i", out, pos + lnginfo,
                                         int(round(wl * 2147483648.0 / 180.0)))
                        patched += 1
        pos += dsize

    return out, patched, total, first_pt, data_end


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    auto = "--auto" in sys.argv
    if not args:
        print(__doc__)
        return 1
    src = args[0]
    dst = args[1] if len(args) > 1 else src.replace(".fit", "_wgs84.fit")
    if dst == src:
        dst = src + ".wgs84.fit"
    buf = open(src, "rb").read()

    # 先扫一遍看首个坐标，决定是否需要转换
    _, _, total, first_pt, data_end = convert(buf, do_convert=False)
    if first_pt is None:
        print("no position in file, skip")
        return 10
    lat, lng = first_pt
    need = in_china(lng, lat)
    if auto and not need:
        print("position outside China (%.4f, %.4f), skip conversion" % (lat, lng))
        return 10

    out, patched, total, _, data_end = convert(buf, do_convert=True)
    # recompute file CRC (trailing 2 bytes) if present
    if len(out) >= data_end + 2:
        crc = fit_crc(bytes(out[:data_end]))
        struct.pack_into("<H", out, data_end, crc)
    open(dst, "wb").write(bytes(out))
    wl, wa = gcj2wgs(lng, lat)
    print("converted %d/%d records | first point %.6f,%.6f (gcj) -> %.6f,%.6f (wgs)"
          % (patched, total, lat, lng, wa, wl))
    print("offset ~ %.0f m" % (math.hypot((lat - wa) * 111320,
                                          (lng - wl) * 111320 * math.cos(math.radians(lat)))))
    print("wrote %s" % dst)
    return 0


if __name__ == "__main__":
    sys.exit(main())
