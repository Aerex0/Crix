"""Tiny pure-Python QR encoder (byte mode, ECC level L/M, versions 1-10).

Enough for a phone-remote URL in the terminal when ``qrencode`` is missing.
Algorithm after Project Nayuki's reference implementation (MIT).
"""

from __future__ import annotations

_ECL = {"L": (1, [7, 10, 15, 20, 26, 18, 20, 24, 30, 18], [1, 1, 1, 1, 1, 2, 2, 2, 2, 4]),
        "M": (0, [10, 16, 26, 18, 24, 16, 18, 22, 22, 26], [1, 1, 1, 2, 2, 4, 4, 4, 5, 5])}


def _raw_modules(ver: int) -> int:
    r = (16 * ver + 128) * ver + 64
    if ver >= 2:
        n = ver // 7 + 2
        r -= (25 * n - 10) * n - 55
        if ver >= 7:
            r -= 36
    return r


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree: int) -> list[int]:
    res = [0] * (degree - 1) + [1]
    root = 1
    for _ in range(degree):
        for j in range(degree):
            res[j] = _gf_mul(res[j], root)
            if j + 1 < degree:
                res[j] ^= res[j + 1]
        root = _gf_mul(root, 0x02)
    return res


def _rs_remainder(data: list[int], div: list[int]) -> list[int]:
    res = [0] * len(div)
    for b in data:
        factor = b ^ res.pop(0)
        res.append(0)
        for i, coef in enumerate(div):
            res[i] ^= _gf_mul(coef, factor)
    return res


def _alignment_positions(ver: int) -> list[int]:
    if ver == 1:
        return []
    size = ver * 4 + 17
    n = ver // 7 + 2
    step = (ver * 8 + n * 3 + 5) // (n * 4 - 4) * 2
    return list(reversed([size - 7 - i * step for i in range(n - 1)] + [6]))


def encode(text: str, ecl: str = "L") -> list[list[bool]]:
    """Return the QR matrix (True = dark) for ``text``."""
    data = text.encode("utf-8")
    fmt_ecl, ecc_per_block, num_blocks = _ECL[ecl]
    for ver in range(1, 11):
        cap = _raw_modules(ver) // 8 - ecc_per_block[ver - 1] * num_blocks[ver - 1]
        cc_bits = 8 if ver < 10 else 16
        if 4 + cc_bits + len(data) * 8 <= cap * 8:
            break
    else:
        raise ValueError("text too long for this QR encoder")
    eccl, nblk = ecc_per_block[ver - 1], num_blocks[ver - 1]

    bits: list[int] = []

    def put(val: int, n: int) -> None:
        bits.extend((val >> i) & 1 for i in reversed(range(n)))

    put(0b0100, 4)
    put(len(data), cc_bits)
    for b in data:
        put(b, 8)
    put(0, min(4, cap * 8 - len(bits)))
    put(0, (-len(bits)) % 8)
    pad = 0xEC
    while len(bits) < cap * 8:
        put(pad, 8)
        pad ^= 0xEC ^ 0x11
    codewords = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    # Error correction + interleaving
    raw = _raw_modules(ver) // 8
    n_short = nblk - raw % nblk
    short_len = raw // nblk
    div = _rs_divisor(eccl)
    blocks: list[list[int]] = []
    k = 0
    for i in range(nblk):
        dat = codewords[k:k + short_len - eccl + (0 if i < n_short else 1)]
        k += len(dat)
        ecc = _rs_remainder(dat, div)
        if i < n_short:
            dat = dat + [0]
        blocks.append(dat + ecc)
    final: list[int] = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len - eccl or j >= n_short:
                final.append(blk[i])

    size = ver * 4 + 17
    mod = [[False] * size for _ in range(size)]
    isf = [[False] * size for _ in range(size)]

    def setf(x: int, y: int, dark: bool) -> None:
        mod[y][x] = dark
        isf[y][x] = True

    for i in range(size):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < size and 0 <= y < size:
                    setf(x, y, max(abs(dx), abs(dy)) not in (2, 4))
    pos = _alignment_positions(ver)
    last = len(pos) - 1
    for i, ax in enumerate(pos):
        for j, ay in enumerate(pos):
            if (i, j) in ((0, 0), (0, last), (last, 0)):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setf(ax + dx, ay + dy, max(abs(dx), abs(dy)) != 1)

    def draw_format(mask: int) -> None:
        d = fmt_ecl << 3 | mask
        rem = d
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        b = (d << 10 | rem) ^ 0x5412
        g = lambda i: (b >> i) & 1 == 1  # noqa: E731
        for i in range(6):
            setf(8, i, g(i))
        setf(8, 7, g(6))
        setf(8, 8, g(7))
        setf(7, 8, g(8))
        for i in range(9, 15):
            setf(14 - i, 8, g(i))
        for i in range(8):
            setf(size - 1 - i, 8, g(i))
        for i in range(8, 15):
            setf(8, size - 15 + i, g(i))
        setf(8, size - 8, True)

    draw_format(0)  # reserve
    if ver >= 7:
        rem = ver
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        vb = ver << 12 | rem
        for i in range(18):
            bit = (vb >> i) & 1 == 1
            a, b2 = size - 11 + i % 3, i // 3
            setf(a, b2, bit)
            setf(b2, a, bit)

    i = 0
    total = len(final) * 8
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for vert in range(size):
            for j in range(2):
                x = right - j
                upward = ((right + 1) & 2) == 0
                y = size - 1 - vert if upward else vert
                if not isf[y][x] and i < total:
                    mod[y][x] = (final[i >> 3] >> (7 - (i & 7))) & 1 == 1
                    i += 1
        right -= 2

    masks = [
        lambda x, y: (x + y) % 2 == 0,
        lambda x, y: y % 2 == 0,
        lambda x, y: x % 3 == 0,
        lambda x, y: (x + y) % 3 == 0,
        lambda x, y: (x // 3 + y // 2) % 2 == 0,
        lambda x, y: x * y % 2 + x * y % 3 == 0,
        lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
        lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
    ]

    def apply(m: int) -> None:
        f = masks[m]
        for y in range(size):
            for x in range(size):
                if not isf[y][x] and f(x, y):
                    mod[y][x] = not mod[y][x]

    best, best_pen = 0, None
    for m in range(8):
        apply(m)
        draw_format(m)
        pen = _penalty(mod)
        if best_pen is None or pen < best_pen:
            best, best_pen = m, pen
        apply(m)  # undo (XOR)
    apply(best)
    draw_format(best)
    return mod


def _penalty(mod: list[list[bool]]) -> int:
    """Simplified penalty (runs, 2x2 blocks, balance); any mask is valid, this just picks a good one."""
    size = len(mod)
    pen = 0
    for lines in (mod, list(zip(*mod))):
        for row in lines:
            run, prev = 0, None
            for c in row:
                if c == prev:
                    run += 1
                else:
                    if run >= 5:
                        pen += run - 2
                    run, prev = 1, c
            if run >= 5:
                pen += run - 2
    for y in range(size - 1):
        for x in range(size - 1):
            c = mod[y][x]
            if c == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                pen += 3
    dark = sum(sum(r) for r in mod)
    pen += abs(dark * 20 - size * size * 10) // (size * size) * 10
    return pen


def render_text(text: str, border: int = 2) -> str:
    """Render with half-block characters; light modules are drawn, so it scans on dark terminals."""
    m = encode(text)
    size = len(m)
    n = size + 2 * border

    def light(x: int, y: int) -> bool:
        x -= border
        y -= border
        return not (0 <= x < size and 0 <= y < size and m[y][x])

    out = []
    for y in range(0, n, 2):
        row = []
        for x in range(n):
            top = light(x, y)
            bot = light(x, y + 1) if y + 1 < n else False
            row.append("█" if top and bot else "▀" if top else "▄" if bot else " ")
        out.append("".join(row))
    return "\n".join(out)
