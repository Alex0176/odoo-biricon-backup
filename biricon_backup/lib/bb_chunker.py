# SPDX-License-Identifier: AGPL-3.0-or-later
"""Chunking for Biricon Backup: fixed-size and line-based content-defined.

No Odoo import. Standard library only.

The line chunker cuts only at line ends ("\\n"); whether a line ends a chunk
depends on nothing but the bytes of that line, so inserted, deleted or moved
lines only change the chunks they touch.  See docs/FORMAT.md, section
"Chunking", for the reference algorithm and the test vector.
"""
import zlib

FEST = 4 * 1024 * 1024
MIN = 256 * 1024
D = 1024 * 1024
MAX = 4 * 1024 * 1024

STANDARD = {"fest": FEST, "zeilen": {"min": MIN, "d": D, "max": MAX}}


def zeilen_chunks(zeilen, min_=MIN, d=D, max_=MAX):
    """Reference implementation (specification). ``zeilen`` yields bytes per
    line including the trailing newline."""
    faktor = (1 << 32) // d
    buf, groesse = [], 0
    for z in zeilen:
        while len(z) > max_:
            if buf:
                yield b"".join(buf)
                buf, groesse = [], 0
            yield z[:max_]
            z = z[max_:]
        if groesse + len(z) > max_:
            yield b"".join(buf)
            buf, groesse = [], 0
        buf.append(z)
        groesse += len(z)
        if groesse >= min_ and zlib.crc32(z) < faktor * len(z):
            yield b"".join(buf)
            buf, groesse = [], 0
    if buf:
        yield b"".join(buf)


def strom_zeilen_chunks(lesen, min_=MIN, d=D, max_=MAX, block=1024 * 1024):
    """Line chunking of a byte stream; produces exactly the chunks of
    :func:`zeilen_chunks` applied to the lines of the stream, without creating
    one Python object per line.

    ``lesen(n)`` returns up to ``n`` bytes, ``b""`` at the end.
    Memory: at most ``max_ + block`` bytes buffered.
    """
    faktor = (1 << 32) // d
    crc32 = zlib.crc32
    buf = bytearray()   # starts at the beginning of the current chunk
    pos = 0             # buf[:pos] = complete lines already accepted
    ende = False
    while True:
        # locate the end of the next line, starting at pos
        if pos < min_ - 1:
            # no rule can fire for lines ending before min_: jump ahead
            suche_ab = max(pos, min_ - 1)
        else:
            suche_ab = pos
        nl = buf.find(b"\n", suche_ab) if len(buf) > suche_ab else -1
        if nl < 0:
            if not ende and len(buf) - pos <= max_:
                daten = lesen(block)
                if daten:
                    buf += daten
                else:
                    ende = True
                continue
            if len(buf) - pos > max_ or (ende and len(buf) > pos):
                # line without end in sight: find its start
                start = buf.rfind(b"\n", pos, max(pos, min(len(buf), suche_ab))) + 1
                if start <= 0:
                    start = pos
                if len(buf) - start > max_:
                    # overlong line: flush, then cut fixed pieces
                    if start:
                        yield bytes(buf[:start])
                        del buf[:start]
                    yield bytes(buf[:max_])
                    del buf[:max_]
                    pos = 0
                    continue
                if not ende:
                    daten = lesen(block)
                    if daten:
                        buf += daten
                    else:
                        ende = True
                    continue
                # last line without newline
                z_ende = len(buf)
            else:
                if buf:
                    yield bytes(buf)
                return
        else:
            z_ende = nl + 1
            start = buf.rfind(b"\n", pos, nl) + 1
            if start <= 0:
                start = pos
            if z_ende - start > max_:
                if start:
                    yield bytes(buf[:start])
                    del buf[:start]
                yield bytes(buf[:max_])
                del buf[:max_]
                pos = 0
                continue
        # line buf[start:z_ende], everything before start is accepted
        if z_ende > max_:
            yield bytes(buf[:start])
            del buf[:start]
            z_ende -= start
            start = 0
            pos = 0
        if z_ende >= min_:
            with memoryview(buf) as mv:
                treffer = crc32(mv[start:z_ende]) < faktor * (z_ende - start)
            if treffer:
                yield bytes(buf[:z_ende])
                del buf[:z_ende]
                pos = 0
                continue
        pos = z_ende


def feste_chunks(lesen, groesse=FEST):
    """Fixed-size chunking of a stream. ``lesen(n)`` may return short reads."""
    while True:
        teile, rest = [], groesse
        while rest:
            daten = lesen(rest)
            if not daten:
                break
            teile.append(daten)
            rest -= len(daten)
        if not teile:
            return
        yield teile[0] if len(teile) == 1 else b"".join(teile)
        if rest:
            return


def bytes_leser(daten):
    """``lesen`` callable over a bytes object."""
    mv = memoryview(daten)
    zustand = [0]

    def lesen(n):
        a = zustand[0]
        zustand[0] = a + n
        return bytes(mv[a:a + n])
    return lesen
