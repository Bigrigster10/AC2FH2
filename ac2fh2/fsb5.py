"""FSB5 sample container (FMOD): read/write, PCM16 for writing.
Header v1 (60 bytes): 'FSB5', u32 version 1, u32 samples, u32 sample-header bytes, u32 name-table bytes, u32 data bytes,
u32 codec (2 = PCM16, 10 = XMA, 15 = Vorbis), 8 zero bytes, 24-byte hash.
Sample header u64: bit0 more chunks, bits1-4 frequency index, bits5-6 channels (1/2/6/8), bits7-33 data offset / 32,
bits34-63 frames.
Chunks u32: bit0 more, bits1-24 size, bits25-31 type (3 = loop start/end frames, 13 = peak volume float, 4 = markers,
6 = XMA seek). Name table padded so the sample data starts 32-byte aligned.
Name table: u32 offsets, NUL-terminated names. Sample data 32-byte aligned."""
import struct

import numpy as np

FREQS = [4000, 8000, 11000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 96000]


class Sample:
    def __init__(self, name, freq, channels, frames, data=None, loop=None, codec_chunks=None):
        self.name, self.freq, self.channels, self.frames = name, freq, channels, frames
        self.data, self.loop, self.codec_chunks = data, loop, codec_chunks or []


def read(b):
    assert b[:4] == b'FSB5'
    ver, ns, shs, nts, ds, mode = struct.unpack_from('<6I', b, 4)
    hdr = 60 if ver == 1 else 64
    q = hdr
    raw = []
    for _ in range(ns):
        h = struct.unpack_from('<Q', b, q)[0]; q += 8
        nxt = h & 1; freq = FREQS[(h >> 1) & 0xF]; ch = (1, 2, 6, 8)[(h >> 5) & 3]
        off = ((h >> 7) & 0x7FFFFFF) * 32; frames = (h >> 34) & 0x3FFFFFFF
        loop, chunks = None, []
        while nxt:
            c = struct.unpack_from('<I', b, q)[0]; nxt = c & 1; sz = (c >> 1) & 0xFFFFFF; typ = (c >> 25) & 0x7F
            body = b[q + 4:q + 4 + sz]; q += 4 + sz
            if typ == 3:
                loop = struct.unpack_from('<II', body)
            elif typ == 1:
                ch = body[0]
            else:
                chunks.append((typ, body))
        raw.append([freq, ch, off, frames, loop, chunks])
    names_at = hdr + shs
    names = []
    for i in range(ns):
        if nts:
            o = struct.unpack_from('<I', b, names_at + 4 * i)[0]
            names.append(b[names_at + o:b.index(b'\0', names_at + o)].decode('utf-8', 'replace'))
        else:
            names.append(f'sample{i}')
    data_at = hdr + shs + nts
    out = []
    starts = sorted({r[2] for r in raw} | {ds})            # samples are not stored in index order
    for i, (freq, ch, off, frames, loop, chunks) in enumerate(raw):
        end = starts[starts.index(off) + 1]
        out.append(Sample(names[i], freq, ch, frames, b[data_at + off:data_at + end], loop, chunks))
    return mode, out, b[36:60]


def pcm16(s):
    """PCM16 sample -> float array (frames, channels) in -1..1"""
    a = np.frombuffer(s.data[:s.frames * s.channels * 2], '<i2').astype(np.float32) / 32768
    return a.reshape(-1, s.channels)


def write_pcm16(samples, hash24=b'\0' * 24):
    """samples: [Sample with .pcm = int16 array (frames, channels)] -> FSB5 bytes (codec 2)"""
    heads, data, names = bytearray(), bytearray(), bytearray()
    name_offs = []
    for s in samples:
        pcm = np.asarray(s.pcm, np.int16)
        if pcm.ndim == 1:
            pcm = pcm[:, None]
        frames, ch = pcm.shape
        assert ch in (1, 2) and s.freq in FREQS
        off = len(data)
        data += pcm.tobytes()
        data += b'\0' * (-len(data) % 32)
        chunks = []
        if s.loop is not None:
            chunks.append((3, struct.pack('<II', *s.loop)))
        peak = getattr(s, 'peak', None)
        if peak is None:
            peak = float(np.abs(pcm.astype(np.float32)).max() / 32767) if pcm.size else 0.0
        chunks.append((13, struct.pack('<f', peak)))
        h = (1 if chunks else 0) | (FREQS.index(s.freq) << 1) | ((ch - 1) << 5) | ((off // 32) << 7) | (frames << 34)
        heads += struct.pack('<Q', h)
        for k, (typ, body) in enumerate(chunks):
            heads += struct.pack('<I', (1 if k + 1 < len(chunks) else 0) | (len(body) << 1) | (typ << 25)) + body
        name_offs.append(len(names)); names += s.name.encode('utf-8') + b'\0'
    nt = bytearray(b''.join(struct.pack('<I', 4 * len(samples) + o) for o in name_offs)) + names
    nt += b'\0' * (-(60 + len(heads) + len(nt)) % 32)
    hdr = b'FSB5' + struct.pack('<6I', 1, len(samples), len(heads), len(nt), len(data), 2) + b'\0' * 8 + hash24
    return hdr + bytes(heads) + bytes(nt) + bytes(data)
