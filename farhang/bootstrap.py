"""Bootstrap resampling in bulk, equal bit for bit to drawing one score at a time with ``random.choice``.

``resampled_means(groups, n, Words(seed))`` returns what this loop does, so published intervals don't move::

    rng = random.Random(seed)
    [[statistics.mean(rng.choice(group) for _ in group) for group in groups] for _ in range(n)]

``choice`` takes the top ``len(group).bit_length()`` bits of one 32-bit output of the generator, and the next output
when that is not a valid index. Scores take few distinct values, so a whole window of outputs is turned into one byte
each (0 for "draw again", else which score was drawn) with ``bytes.translate``, and a mean is a few ``bytes.count``.
"""

import random
from statistics import mean

_CHUNK = 1 << 14  # outputs generated at a time


class Words:
    """The 32-bit outputs of ``random.Random(seed)``, as their top and second bytes. Share one between calls that use
    the same seed, and the outputs are generated once."""

    def __init__(self, seed=0):
        self.seed = seed
        self._rng, self._top, self._second = random.Random(seed), bytearray(), bytearray()

    def window(self, start, count):
        while len(self._top) < start + count:
            raw = self._rng.getrandbits(32 * _CHUNK).to_bytes(4 * _CHUNK, "little")
            self._top += raw[3::4]
            self._second += raw[2::4]
        return self._top[start:start + count], self._second[start:start + count]


class _Group:
    """One list of scores, as lookup tables from an output's two bytes to the code of the score it draws."""

    def __init__(self, scores):
        self.size, bits = len(scores), len(scores).bit_length()
        ratios = [float(s).as_integer_ratio() for s in scores]
        self.scale = max(d for _, d in ratios)  # a power of two, so sums of the scaled scores are exact integers
        scaled = [n * (self.scale // d) for n, d in ratios]
        self.levels = sorted(set(scaled))
        code = {level: k for k, level in enumerate(self.levels, 1)}
        codes = [code[s] for s in scaled] + [0] * ((1 << bits) - self.size)
        # An index is the top byte (or its top ``bits`` bits) followed by ``low`` bits of the second byte.
        unused, low = max(0, 8 - bits), max(0, bits - 8)
        # Each lookup answers for 8 values of the low bits at once: a table over the top byte packs one bit of the
        # code for each of them, and a table over the second byte picks the right one.
        self.lookups = []
        for block in range(0, 1 << low, 8):
            rows = [[codes[(top >> unused << low) + k] for k in range(block, min(block + 8, 1 << low))]
                    for top in range(256)]
            pick = bytes(1 << (k & 7) if (k := second >> (8 - low)) & ~7 == block else 0 for second in range(256))
            for bit in range(len(self.levels).bit_length()):
                packed = bytes(sum((c >> bit & 1) << k for k, c in enumerate(row)) for row in rows)
                self.lookups.append((packed, pick, bytes([0]) + bytes([1 << bit]) * 255))

    def codes(self, top, second):
        """One byte per output: 0 for "draw again", else 1 + the position of the drawn score in ``levels``."""
        out = 0
        for packed, pick, mark in self.lookups:
            hit = int.from_bytes(top.translate(packed), "little") & int.from_bytes(second.translate(pick), "little")
            out |= int.from_bytes(hit.to_bytes(len(top), "little").translate(mark), "little")
        return out.to_bytes(len(top), "little")

    def mean(self, codes, start, end):
        total = sum(level * codes.count(k, start, end) for k, level in enumerate(self.levels, 1) if level)
        return total / (self.scale * self.size)  # integer division rounds correctly, as statistics.mean does


def resampled_means(groups, n, words):
    """``n`` rows, each with the mean of one resample of every group (see the module docstring)."""
    groups = list(groups)
    if any(len(g) > 65_535 or len(set(g)) > 255 for g in groups):  # more than two bytes can index, or one can code
        rng = random.Random(words.seed)
        return [[mean(rng.choice(g) for _ in g) for g in groups] for _ in range(n)]
    groups = [_Group(g) for g in groups]
    rows, position = [], 0
    count = 16 * sum(1 << g.size.bit_length() for g in groups)  # outputs for about 16 rows
    while len(rows) < n:
        top, second = words.window(position, count)
        coded = [g.codes(top, second) for g in groups]
        at = done = 0  # outputs used by the row being drawn, and by the finished rows
        while len(rows) < n:
            row = []
            for group, codes in zip(groups, coded):
                start, missing = at, group.size
                while missing and at < count:  # each pass reads only as many outputs as are still missing
                    at, missing = at + missing, codes.count(0, at, at + missing)
                if missing or at > count:
                    break
                row.append(group.mean(codes, start, at))
            else:
                rows.append(row)
                done = at
                continue
            break
        position += done
        count += 0 if done else count  # not even one row fitted
    return rows
