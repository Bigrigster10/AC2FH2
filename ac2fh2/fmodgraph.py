"""What plays where in an FMOD Studio bank: sample -> instrument -> track -> event, each track's volume automation and
each instrument's auto-pitch reference. Works on FH2 banks (FMT 46) and Assetto Corsa car banks (FMT 80).

Layouts (byte offsets in the chunk data; checked on the stock 22B bank, the working Williams add-on bank and an AC car
bank, every chunk of each):
  WAV   GUID, ..., u32 FSB sample index @22
  WAIB  wave instrument: GUID, its WAV GUID @20 (FMT 46) / @16 (FMT 80)
  MUIB  multi instrument GUID; PLST (its playlist): u32, u32, array of (instrument GUID, f32 weight)
  INST  properties of the instrument before it (in the same WAIT / MUIT list): [0:16] timeline it sits on (null on a
        parameter sheet or inside a playlist), [53:69] auto-pitch parameter, f32 @69 auto-pitch reference value (1.0 =
        auto-pitch off), [83:99] track it plays on (null inside a playlist: the playlist's track)
  GBSB  track: GUID, output @18 (parent track GBSB or the event's master MBSB)
  EVNT (FMT 46) / EVTB (FMT 80)  event: GUID, master bus MBSB @64
  PRMB  parameter: GUID, u32, u8, u16 name length @21, name @23
  PMLB  parameter sheet: GUID (= its parameter), owner event @32, array @48 of (instrument GUID, f32 start, f32 length)
  CTRL  automation: GUID, target object @16, parameter @32, u32 property @64 (0 on a track = its volume)
  CURV  curve of the automation with the same GUID: array @32 of points (f32 x, f32 y, f32 shape, u32), volume in dB
"""
import re
import struct
import uuid
from collections import defaultdict

from . import fmodbank


def _walk(c):
    yield c
    for k in c.children or ():
        yield from _walk(k)


def fmod_array(d, p):
    """FMOD serialised array at offset p -> ([(start, end) of each element], offset after the array).
    u16 h: odd = n (h >> 1) fixed-size elements, a u16 element size follows when n > 0;
           even = n variable-size elements, each prefixed by its u16 size."""
    if p + 2 > len(d):
        raise ValueError('array header past the end of its chunk')
    h, = struct.unpack_from('<H', d, p); p += 2
    n, spans = h >> 1, []
    if h & 1:
        if n:
            if p + 2 > len(d):
                raise ValueError('array header past the end of its chunk')
            size, = struct.unpack_from('<H', d, p); p += 2
            spans = [(p + i * size, p + (i + 1) * size) for i in range(n)]; p += n * size
    else:
        for _ in range(n):
            if p + 2 > len(d):
                raise ValueError('array element past the end of its chunk')
            size, = struct.unpack_from('<H', d, p); p += 2
            spans.append((p, p + size)); p += size
    if p > len(d):
        raise ValueError('array runs past the end of its chunk')
    return spans, p


def guids_txt(text):
    """AC sfx/GUIDs.txt ('{guid} path' per line) -> {guid bytes (FMOD order): path}"""
    out = {}
    for line in text.splitlines():
        m = re.match(r'\s*\{([0-9a-fA-F-]{36})\}\s+(\S.*?)\s*$', line)
        if m:
            out[uuid.UUID(m.group(1)).bytes_le] = m.group(2)
    return out


class Instrument:
    def __init__(self, guid, inst, multi=None):
        self.guid, self.multi = guid, multi
        self.timeline = inst[0:16] if len(inst) >= 99 else bytes(16)
        self.pitch_param = inst[53:69] if len(inst) >= 99 else bytes(16)
        self.pitch_ref = struct.unpack_from('<f', inst, 69)[0] if len(inst) >= 99 else 1.0
        self.track = inst[83:99] if len(inst) >= 99 else bytes(16)


class Graph:
    def __init__(self, bank_bytes, names=None):
        """names: {guid: path} (MasterBank.strings for FH2 banks, GUIDs.txt for AC banks), optional"""
        root = fmodbank.load_bank(bank_bytes)
        fmt = root.find(b'FMT ')
        self.fmt = struct.unpack_from('<I', fmt.data)[0] if fmt is not None and len(fmt.data) >= 4 else None
        self.names = names or {}
        nodes = list(_walk(root))
        leaves = [c for c in nodes if c.children is None]
        by = defaultdict(list)
        for c in leaves:
            by[c.id].append(c.data)
        wav = {d[:16]: struct.unpack_from('<I', d, 22)[0] for d in by[b'WAV '] if len(d) >= 26}
        self.n_wav = len(wav)
        # wave instrument -> sample index
        self.sample_of = {}
        for d in by[b'WAIB']:
            for off in ((20, 16) if self.fmt == 46 else (16, 20)):
                if d[off:off + 16] in wav:
                    self.sample_of[d[:16]] = wav[d[off:off + 16]]
                    break
        # instruments (INST follows its WAIB / MUIB in the same list) and playlists
        self.instruments, self.playlist = {}, {}
        for l in nodes:
            if l.children is None or l.kind not in (b'WAIT', b'MUIT'):
                continue
            kids = {k.id: k.data for k in l.children if k.children is None}
            head = kids.get(b'WAIB') if l.kind == b'WAIT' else kids.get(b'MUIB')
            if head is None or len(head) < 16 or b'INST' not in kids:
                continue
            self.instruments[head[:16]] = Instrument(head[:16], kids[b'INST'])
            if l.kind == b'MUIT' and b'PLST' in kids and len(kids[b'PLST']) >= 10:
                pl = kids[b'PLST']
                try:
                    spans, _ = fmod_array(pl, 8)
                except ValueError:
                    spans = []
                self.playlist[head[:16]] = [pl[a:a + 16] for a, b in spans if b - a >= 16]
        for m, members in self.playlist.items():
            for g in members:
                if g in self.instruments and self.instruments[g].multi is None:
                    self.instruments[g].multi = m
        # tracks, events, parameters
        self.track_out = {d[:16]: d[18:34] for d in by[b'GBSB'] if len(d) >= 34}
        self.events = {}
        for cid in (b'EVNT', b'EVTB'):
            for d in by[cid]:
                if len(d) >= 80:
                    self.events[d[:16]] = d[64:80]            # event -> master bus
        self.event_of_master = {mb: ev for ev, mb in self.events.items()}
        self.param_name = {}
        for d in by[b'PRMB']:
            if len(d) >= 23:
                n = struct.unpack_from('<H', d, 21)[0]
                self.param_name[d[:16]] = d[23:23 + n].decode('utf-8', 'replace')
        self.sheets = []                                       # (parameter, owner event, [(instrument, start, length)])
        for d in by[b'PMLB']:
            if len(d) < 50:
                continue
            try:
                spans, p = fmod_array(d, 48)
            except ValueError:
                continue
            if p != len(d) or any(b - a != 24 for a, b in spans):
                continue
            ents = [(d[a:a + 16],) + struct.unpack_from('<2f', d, a + 16) for a, b in spans]
            self.sheets.append((d[:16], d[32:48], ents))
        # volume automation of tracks: target -> [(parameter name, [(x, y dB)])]
        curves = {}
        for d in by[b'CURV']:
            try:
                spans, _ = fmod_array(d, 32)
                curves[d[:16]] = [struct.unpack_from('<2f', d, a) for a, b in spans if b - a >= 8]
            except ValueError:
                pass
        self.volume = defaultdict(list)
        for d in by[b'CTRL']:
            if len(d) < 68 or d[16:32] not in self.track_out or struct.unpack_from('<I', d, 64)[0] != 0:
                continue
            pts = curves.get(d[:16])
            if pts:
                self.volume[d[16:32]].append((self.param_name.get(d[32:48], '?'), sorted(pts)))

    # ----------------------------------------------------------------------------------------- queries
    def track_of(self, g):
        """track an instrument plays on (its playlist's track when it sits in a multi instrument)"""
        seen = set()
        while g in self.instruments and g not in seen:
            seen.add(g)
            ins = self.instruments[g]
            if ins.track in self.track_out:
                return ins.track
            g = ins.multi
        return None

    def track_chain(self, t):
        """the track and its parent tracks"""
        out = []
        while t in self.track_out and t not in out:
            out.append(t)
            t = self.track_out[t]
        return out

    def event_of_track(self, t):
        chain = self.track_chain(t)
        if not chain:
            return None
        return self.event_of_master.get(self.track_out[chain[-1]])

    def track_volume(self, t):
        """volume automation of the track and its parents: [(parameter name, points)]"""
        return [v for k in self.track_chain(t) for v in self.volume.get(k, [])]

    def pitch_ref(self, g):
        """auto-pitch reference value of an instrument (or of its playlist), None when auto-pitch is off"""
        seen = set()
        while g in self.instruments and g not in seen:
            seen.add(g)
            ins = self.instruments[g]
            if ins.pitch_param in self.param_name and ins.pitch_ref > 1.0:
                return ins.pitch_ref, self.param_name[ins.pitch_param]
            g = ins.multi
        return None

    def instruments_of_sample(self, i):
        return [g for g, s in self.sample_of.items() if s == i and g in self.instruments]

    def sheet_samples(self, ents):
        """(instrument, start, length) entries -> [(wave instrument, sample index, start, length)], playlists expanded"""
        out = []
        for g, start, length in ents:
            todo, seen = [g], set()
            while todo:
                k = todo.pop()
                if k in seen:
                    continue
                seen.add(k)
                if k in self.sample_of:
                    out.append((k, self.sample_of[k], start, length))
                todo += self.playlist.get(k, [])
        return out


# ------------------------------------------------------------------------------------------- volume curve helpers
def curve_at(pts, x):
    if not pts:
        return 0.0
    if x <= pts[0][0]:
        return pts[0][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (y1 - y0) * ((x - x0) / (x1 - x0) if x1 > x0 else 1.0)
    return pts[-1][1]


THROTTLE = re.compile(r'throttle|load|gas|accel|pedal', re.I)


def gate(volume):
    """how a track's volume automation gates it: 'muted' (some curve never rises above -40 dB, e.g. a constant
    -42 dB 'Distance' the AC sound designer used to switch a layer off), 'load' (throttle curve from <= -24 dB closed to
    >= 18 dB louder open: only heard on throttle), else 'always'"""
    for _, pts in volume:
        if max(y for _, y in pts) <= -40.0:
            return 'muted'
    for name, pts in volume:
        if THROTTLE.search(name) and len(pts) >= 2:
            lo, hi = pts[0][1], pts[-1][1]
            if lo <= -24.0 and hi - lo >= 18.0:
                return 'load'
    return 'always'
