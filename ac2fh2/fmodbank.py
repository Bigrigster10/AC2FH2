"""FMOD Studio bank (FH2 = FMOD Studio 1.0x, bank format FMT 46) helpers: RIFF chunk tree, the STDT string table
(path <-> GUID) and the FSB5 sample container.

STDT (verified on FH2's MasterBank.strings.bank and an add-on car bank):
  u32 0
  array nodes : u16 (n*2+1), u16 8,  n x (u32 offset24|firstchar8, u32 index24|childcount8)
  array guids : u16 (g*2+1), u16 16, g x GUID (16 bytes, FMOD byte order)
  u16 pool length, pool bytes (NUL-terminated fragments)
  u16 g, g x u32 node index of each GUID
  u16 n, n x u32 parent node index (root -1)
A path = concatenation of the fragments from the root to a leaf. Root: offset 0xffffff, char 0. A node's char is the
lower-case first character of its fragment; for a leaf (childcount 0) index24 is its GUID index, otherwise the first
child's node index (children are consecutive).
"""
import struct
import uuid


# ------------------------------------------------------------------------------------------- RIFF chunks
class Chunk:
    def __init__(self, cid, data=b'', kind=None, children=None):
        self.id, self.data, self.kind, self.children = cid, data, kind, children

    def find(self, cid, kind=None):
        if self.children is None:
            return None
        for c in self.children:
            if c.id == cid and (kind is None or c.kind == kind):
                return c
            r = c.find(cid, kind)
            if r is not None:
                return r
        return None

    def build(self):
        if self.children is not None:
            body = self.kind + b''.join(c.build() for c in self.children)
        else:
            body = self.data
        out = self.id + struct.pack('<I', len(body)) + body
        return out + (b'\0' if len(body) & 1 else b'')


def parse_riff(b, off=0, end=None):
    end = len(b) if end is None else end
    out = []
    while off + 8 <= end:
        cid = b[off:off + 4]; ln = struct.unpack_from('<I', b, off + 4)[0]
        if cid in (b'RIFF', b'LIST'):
            out.append(Chunk(cid, kind=b[off + 8:off + 12], children=parse_riff(b, off + 12, off + 8 + ln)))
        else:
            out.append(Chunk(cid, data=b[off + 8:off + 8 + ln]))
        off += 8 + ln + (ln & 1)
    return out


def load_bank(data):
    root = parse_riff(data)
    assert len(root) == 1 and root[0].id == b'RIFF' and root[0].kind == b'FEV ', 'not an FMOD Studio bank'
    return root[0]


# ------------------------------------------------------------------------------------------- STDT
def _array(b, p, size):
    raw, es = struct.unpack_from('<HH', b, p)
    assert raw & 1 and es == size, f'unexpected STDT array header {raw} {es}'
    n = raw >> 1
    return n, p + 4


def decode_stdt(b):
    """-> [(path, guid bytes)]"""
    if not b:
        return []
    p = 4
    n, p = _array(b, p, 8)
    nodes = [struct.unpack_from('<II', b, p + 8 * i) for i in range(n)]; p += 8 * n
    g, p = _array(b, p, 16)
    guids = [b[p + 16 * i:p + 16 * i + 16] for i in range(g)]; p += 16 * g
    # the pool length field is a plain u16 in small tables (even); large ones (MasterBank.strings) use another
    # encoding -> locate the pool from the two fixed-size tables at the end instead
    tail = (2 + 4 * g) + (2 + 4 * n)
    t = len(b) - tail
    assert struct.unpack_from('<H', b, t)[0] == g & 0xffff and struct.unpack_from('<H', b, t + 2 + 4 * g)[0] == n & 0xffff, \
        'STDT layout not recognised'
    hdr = 2 if struct.unpack_from('<H', b, p)[0] == t - p - 2 else 4
    pool = b[p + hdr:t]
    g2n = struct.unpack_from(f'<{g}I', b, t + 2)
    parent = struct.unpack_from(f'<{n}i', b, t + 4 + 4 * g)

    def frag(i):
        off = nodes[i][0] & 0xffffff
        return b'' if off == 0xffffff else pool[off:pool.index(b'\0', off)]
    out = []
    for gi, ni in enumerate(g2n):
        parts, i = [], ni
        while i >= 0:
            parts.append(frag(i)); i = parent[i]
        out.append((b''.join(reversed(parts)).decode('utf-8'), guids[gi]))
    return out


def encode_stdt(entries):
    """[(path, guid bytes)] -> STDT bytes (radix trie, children consecutive, GUIDs in the given order)"""
    if not entries:
        return b''
    # radix trie over the byte strings
    def build(strings, depth):
        """strings: [(bytes, guid index)] sharing a prefix up to depth -> list of (fragment, children|guid index)"""
        groups = {}
        for s, gi in strings:
            groups.setdefault(s[depth:depth + 1].lower(), []).append((s, gi))
        out = []
        for key, items in groups.items():
            # longest common prefix from depth
            first = items[0][0]; L = len(first)
            for s, _ in items[1:]:
                L = min(L, len(s))
                j = depth
                while j < L and s[j] == first[j]:
                    j += 1
                L = j
            if len(items) == 1:
                out.append((first[depth:], items[0][1]))
            else:
                if L == depth:            # same first char, case differs: split on the exact byte instead
                    sub = {}
                    for s, gi in items:
                        sub.setdefault(s[depth:depth + 1], []).append((s, gi))
                    for _, its in sub.items():
                        out.extend(build(its, depth))
                    continue
                assert all(len(s) > L for s, _ in items), 'a path is a prefix of another path'
                out.append((first[depth:L], build(items, L)))
        return out
    entries = sorted(entries, key=lambda e: uuid.UUID(bytes_le=e[1]).bytes)   # GUID order, like FMOD's own tables
    data = [(p.encode('utf-8'), i) for i, (p, _) in enumerate(entries)]
    tree = build(data, 0)
    nodes, parent, pool, g2n = [None], [-1], bytearray(), [0] * len(entries)
    frag_at = {}

    def frag_off(f):
        if f not in frag_at:
            frag_at[f] = len(pool); pool.extend(f + b'\0')
        return frag_at[f]
    nodes[0] = (0xffffff, 0, 1, len(tree))
    queue = [(0, tree)]               # breadth first: children of a node are consecutive
    while queue:
        pi, kids = queue.pop(0)
        start = len(nodes)
        nodes[pi] = (nodes[pi][0], nodes[pi][1], start if not isinstance(kids, int) else kids, len(kids) if not isinstance(kids, int) else 0)
        for f, sub in kids:
            nodes.append((frag_off(f), f[:1].lower()[0] if f else 0, None, None)); parent.append(pi)
        for k, (f, sub) in enumerate(kids):
            ni = start + k
            if isinstance(sub, int):
                nodes[ni] = (nodes[ni][0], nodes[ni][1], sub, 0); g2n[sub] = ni
            else:
                queue.append((ni, sub))
    out = bytearray(struct.pack('<I', 0))
    out += struct.pack('<HH', len(nodes) * 2 + 1, 8)
    for off, ch, idx, cnt in nodes:
        out += struct.pack('<II', (off & 0xffffff) | (ch << 24), (idx & 0xffffff) | (cnt << 24))
    out += struct.pack('<HH', len(entries) * 2 + 1, 16)
    for _, g in entries:
        out += g
    if len(pool) & 1:
        pool.append(0)
    assert len(pool) < 0x10000, 'string table too large for the small-table format'
    out += struct.pack('<H', len(pool)) + pool
    out += struct.pack('<H', len(g2n)) + struct.pack(f'<{len(g2n)}I', *g2n)
    out += struct.pack('<H', len(parent)) + struct.pack(f'<{len(parent)}i', *parent)
    return bytes(out)


def guid_text(g):
    return str(uuid.UUID(bytes_le=g))
