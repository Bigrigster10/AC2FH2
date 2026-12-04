"""Engine sound: an FH2 engine bank (PG_<engine media>.bank) built from the AC car's own recordings.

FH2 plays media\\audio\\fmodanthem\\durango\\PG_<Data_Engine.MediaName>.bank (FMOD Studio 1.0x bank, FMT 46). We take a
stock PG bank as the template (its events hold the game's engine logic: rpm/load crossfades, blow-off, backfire...),
give every object it defines a fresh GUID (two banks with the same GUIDs cannot both load) in the template GUIDs' own
order (FMOD Studio writes every object list sorted by GUID; so does the working add-on bank), add our own STDT string
table (event:/Master/PG_Cars/PG_<name>/PG_<name>_{Engine,Exhaust,Intake}, bank:/, vca:/ and the car buses) like add-on
mods do, and replace every sample (FSB5, XMA on stock banks) with PCM16 made from the AC bank. Nothing else changes:
check_against_template proves every other byte equals the template and check_bank checks the finished bank.

Which AC recording goes where is read from both banks' own mixing (fmodgraph), not guessed from names:
  template slots: Engine_/Exhaust_/Intake_<rpm> loops (event, track and auto-pitch reference of each); an exhaust track
    gated by ExhaustUpgradeLevel = the upgrade exhaust (silent on a stock car); *_LFE = low-frequency loop; the rest are
    one-shots (blow-off, turbo air / whistle loops, backfire / burble, shifter / clutch, damage)
  AC series: the loops on the rpm sheet of the exterior engine event, one series per track, gated by the AC sound
    designer's volume automation: 'always' on, on 'load' (throttle) only, or 'muted' (a constant -42 dB: switched off
    by its author, never used); rpm = each instrument's auto-pitch reference
  Exhaust (FH2's always-on layer: at idle the game's Engine layer sits ~40 dB below it by the stock design, so this
    is the idle/cruise sound) <- every always-on AC series mixed (engine AND exhaust mics) at the AC tracks' own levels
    (Series.level_db at the slot rpm, light throttle; AC's direction cone averaged since FH2 adds its own Angle)
  Engine (rises with rpm and throttle) <- the on-load AC series mixed at full throttle; on throttle at high rpm the two
    FH2 layers are equally loud, so together they play AC's whole full-throttle mix
  Intake (on load, from ~2500 rpm) <- the brightest engine series;  LFE <- the always-on exhaust series, low-passed
  upgrade Exhaust (stereo) <- the on-load (stereo) exhaust series
  Series recorded at other rpm points / lengths are mixed after pitching each to the slot rpm, fitted to the longest
  part's length (_fit_loop: repeated and the new wrap crossfaded).
Levels checked against a stock car: the 22B bank with its XMA samples decoded (ffmpeg xma2) and played in FMOD 1.06 with
MasterBank: our Engine/Exhaust/Intake events are within ~2-5 dB of the stock ones at every rpm/throttle tested.
Each slot gets an AC loop near its rpm (assign_loops: neighbouring slots get different loops where possible, as the
game crossfades them), pitch-shifted to the slot's recording rpm (the rpm in its name: the template's
auto-pitch reference can differ on purpose, the 22B LFE loop plays an octave down) by circular FFT resampling, which
keeps a seamless AC loop seamless. Each sample's peak matches the stock slot's peak (FSB5 chunk 13): stock banks ramp
the level with rpm and the game's mix is balanced on those levels. One-shots are cut to the stock slot's length (with
a short fade) so none outlasts what the game's timelines were made for.
"""
import math
import re
import struct
import uuid
from collections import Counter, defaultdict

import numpy as np

from . import fmodbank, fmodgraph, fsb5
from .fmodgraph import fmod_array

# Chunk types whose first 16 bytes are the GUID of the object they define (checked on stock banks: 100% FMOD v4 GUIDs).
# NOT CTRO / PLST: those start with array headers ('u16 2n+1, u16 element size', PLST after two u32) followed by GUID
# REFERENCES. v0.26-v0.28 treated them as definitions and overwrote 73 headers with random bytes, so FMOD could not
# parse the bank at all (FH2 left it unloaded: silent car).
DEF_CHUNKS = {b'WAIB', b'TRNB', b'PMLB', b'PRMB', b'MUIB', b'GBSB', b'BEFB', b'SEFB', b'IBSB', b'MBSB', b'TLNB',
              b'EVIB', b'PEFB', b'CTRL', b'CURV', b'WAV ', b'MAP ', b'MODU', b'EVNT', b'BNKI'}
NOT_METADATA = (b'SND ', b'STDT', b'SNDH', b'FMT ')
RATE = 44100            # PCM16 at the AC recordings' own rate (~11 MB; the working add-on bank is 8.3 MB at 48 kHz)
ONESHOT_MAX_S = 4.0     # AC banks also hold long loops (flutter_4 17 s, wind, transmission): never one-shots
TURBO_LOOP_MAX_S = 8.0
LOOP_KINDS = ('engine', 'intake', 'exhaust', 'exhaust_up', 'lfe')
_NOT_BOV = r'(?!.*(bov|blow|flutter|dump))'
ONESHOTS = [    # template sample name, AC sample names in order of preference, kind, plays as a loop
    (r'bov|blow_?off', [r'bov', r'blow_?off', r'dump', r'flutter'], 'blow-off', False),
    (r'whistle', [r'whine', r'whistle', r'spool', r'turbo' + _NOT_BOV], 'turbo whistle', True),
    (r'air', [r'turbo_air', r'turbo' + _NOT_BOV, r'(?<![a-z])air'], 'turbo air', True),
    (r'backfire|burble|pop', [r'backfire', r'(?<![a-z])pop', r'burble', r'crackle'], 'backfire', False),
    (r'shifter|clutch', [r'gear_?shift', r'shift'], 'gear shift', False),
    (r'damage|grind', [r'missgear', r'grind', r'gear_?shift'], 'gear damage', False),
]
LOOPED_ONESHOTS = {kind for _, _, kind, is_loop in ONESHOTS if is_loop}


# ------------------------------------------------------------------------------------------- recordings
def bank_fsb(bank_bytes):
    """the FSB5 block of a bank, located by its SNDH chunk (u32 flags, u32 file offset, u32 size)"""
    root = fmodbank.load_bank(bank_bytes)
    sndh = root.find(b'SNDH')
    if sndh is None or len(sndh.data) < 12:
        raise ValueError('bank has no SNDH chunk')
    _, off, size = struct.unpack_from('<III', sndh.data)
    fsb = bank_bytes[off:off + size]
    if fsb[:4] != b'FSB5' or len(fsb) != size:
        raise ValueError('SNDH does not point at the FSB5 sample data')
    return fsb


def ac_samples(ac_bank_bytes):
    """[(name, float array (frames, channels), rate)] in FSB order (= the bank's WAV indices), from the AC car's sfx
    bank (FSB5 PCM16)"""
    mode, ss, _ = fsb5.read(bank_fsb(ac_bank_bytes))
    if mode != 2:
        raise ValueError(f'AC sound bank codec {mode} is not PCM16 (unsupported)')
    return [(s.name, fsb5.pcm16(s), s.freq) for s in ss]


def _name_rpm(name):
    """the rpm in a loop's name ('12 ExhL_06218' -> 6218), None if there is none"""
    nums = re.findall(r'(?<!\d)(\d{3,5})(?!\d)', re.sub(r'^\d+\s+', '', name))
    return int(nums[-1]) if nums and 300 <= int(nums[-1]) <= 25000 else None


def _label(names):
    """common name of a series' loops: '1 EngB_00941', '2 EngB_01601' -> 'EngB'"""
    c = Counter(re.sub(r'[\s_-]*\d{3,5}[\s_-]*', ' ', re.sub(r'^\d+\s+', '', n)).strip(' _-') or n for n in names)
    return c.most_common(1)[0][0]


class Series:
    """loops of one AC track: loops = sorted [(rpm, sample name)]; volume = the track's volume automation
    [(parameter name, [(x, dB)])] (empty when the AC mixing is unknown)"""
    def __init__(self, label, kind, gate, loops, channels, volume=()):
        self.label, self.kind, self.gate, self.loops, self.channels = label, kind, gate, sorted(loops), channels
        self.volume = list(volume)

    def level_db(self, rpm, throttle):
        """the AC track's own volume at this rpm and throttle. Direction (AC 'Event Cone Angle': its engine mics are
        up to 18 dB quieter on one side of the car) is averaged in power over all directions, because FH2 applies its
        own Angle automation on top; other parameters (Distance...) at their lowest value = the car close by."""
        db = 0.0
        for param, pts in self.volume:
            if re.search(r'angle|cone', param, re.I):
                p = np.mean([10 ** (fmodgraph.curve_at(pts, a) / 10) for a in np.linspace(0, 180, 181)])
                db += 10 * math.log10(p)
                continue
            x = throttle if fmodgraph.THROTTLE.search(param) else rpm if re.search(r'rpm', param, re.I) else 0.0
            db += fmodgraph.curve_at(pts, x)
        return db

    def __repr__(self):
        return f'{self.label} ({len(self.loops)} loops, {self.gate})'


def _make_series(groups, ac_by_name, gates, volumes=None):
    out = []
    for key, loops in groups.items():
        names = [n for _, n in loops]
        if len(loops) < 2:
            continue
        kind = 'exhaust' if 2 * sum(bool(re.search(r'exh', n, re.I)) for n in names) > len(names) else 'engine'
        ch = Counter(ac_by_name[n][0].shape[1] for n in names).most_common(1)[0][0]
        out.append(Series(_label(names), kind, gates.get(key, 'always'), loops, ch, (volumes or {}).get(key, ())))
    return out


def _series_from_mix(ac_bank_bytes, ac, guids):
    """one Series per track of the exterior engine event's rpm sheet(s)"""
    g = fmodgraph.Graph(ac_bank_bytes, guids)
    ac_by_name = {n: (a, r) for n, a, r in ac}
    per_event = defaultdict(list)
    for param, ev, ents in g.sheets:
        if re.search(r'rpm', g.param_name.get(param, ''), re.I):
            per_event[ev] += g.sheet_samples(ents)
    if not per_event:
        return []

    def score(ev):
        short = g.names.get(ev, '').lower().rsplit('/', 1)[-1]
        return 'ext' in short, 'engine' in short, len(per_event[ev])
    groups, gates, volumes, seen = defaultdict(list), {}, {}, set()
    for w, i, _, _ in per_event[max(per_event, key=score)]:
        if not 0 <= i < len(ac):
            continue
        name, a, rate = ac[i]
        tr = g.track_of(w)
        if (tr, name) in seen or len(a) < 0.1 * rate:
            continue
        pitch = g.pitch_ref(w)
        rpm = pitch[0] if pitch and re.search(r'rpm', pitch[1], re.I) else _name_rpm(name)
        if not rpm or not 300 <= rpm <= 25000:
            continue
        seen.add((tr, name))
        groups[tr].append((float(rpm), name))
        volumes[tr] = g.track_volume(tr) if tr else []
        gates[tr] = fmodgraph.gate(volumes[tr]) if tr else 'always'
    return _make_series(groups, ac_by_name, gates, volumes)


def _series_from_names(ac):
    ac_by_name = {n: (a, r) for n, a, r in ac}
    groups = defaultdict(list)
    for name, a, rate in ac:
        rpm = _name_rpm(name)
        if rpm and len(a) >= 0.1 * rate and len(a) <= ONESHOT_MAX_S * 2 * rate:
            groups[re.sub(r'\d{3,5}', '#', re.sub(r'^\d+\s+', '', name))].append((float(rpm), name))
    return [s for s in _make_series(groups, ac_by_name, {}) if len(s.loops) >= 3]


def ac_series(ac_bank_bytes, ac, guids=None, log=print):
    """the AC car's engine loops as Series (see the module doc); falls back to grouping the loops by name when the
    bank's mixing is not understood"""
    try:
        series = _series_from_mix(ac_bank_bytes, ac, guids)
    except Exception as e:           # unknown AC bank layout: names are still usable
        log(f'  ! engine sound: the AC bank\'s mixing could not be read ({e}); grouping its loops by name')
        series = []
    return series or _series_from_names(ac)


# ------------------------------------------------------------------------------------------- template slots
class Slot:
    def __init__(self, name, kind, rpm, channels, seconds, peak, lfe):
        self.name, self.kind, self.rpm, self.channels = name, kind, rpm, channels
        self.seconds, self.peak, self.lfe = seconds, peak, lfe


def template_slots(graph, samples):
    """what each stock sample (FSB order) is: an rpm loop (kind in LOOP_KINDS, recording rpm), a one-shot kind from
    ONESHOTS, or None (left silent)"""
    out = []
    for i, s in enumerate(samples):
        name = s.name.split(' {')[0]
        peak = next((struct.unpack('<f', b)[0] for t, b in s.codec_chunks if t == 13 and len(b) == 4), 0.7)
        insts = graph.instruments_of_sample(i)
        pitch = next((p for p in (graph.pitch_ref(k) for k in insts) if p), None)
        tracks = [t for t in (graph.track_of(k) for k in insts) if t]
        upgrade = any(re.search(r'upgrade', p, re.I) for t in tracks for p, _ in graph.track_volume(t))
        m = re.search(r'(Engine|Exhaust|Intake)_(\d{3,5})', name)
        layer, rpm = None, None
        if m and int(m.group(2)) >= 300:
            layer, rpm = m.group(1).lower(), float(m.group(2))
        elif pitch and re.search(r'rpm', pitch[1], re.I) and pitch[0] >= 300:     # rpm loop named another way
            ev = next((graph.names.get(graph.event_of_track(t), '') for t in tracks), '')
            em = re.search(r'_(Engine|Exhaust|Intake)$', ev)
            layer, rpm = (em.group(1).lower() if em else 'engine'), pitch[0]
        lfe = 'lfe' in name.lower()
        if layer:
            kind = 'lfe' if lfe else 'exhaust_up' if layer == 'exhaust' and upgrade else layer
        else:
            kind = next((k for pat, _, k, _ in ONESHOTS if re.search(pat, name, re.I)), None)
        out.append(Slot(name, kind, rpm, s.channels, s.frames / s.freq, peak, lfe))
    return out


# ------------------------------------------------------------------------------------------- AC recording -> slot
def _mono_or_stereo(a, ch):
    if a.shape[1] == ch:
        return a
    return np.repeat(a.mean(1, keepdims=True), ch, 1) if ch > a.shape[1] else a.mean(1, keepdims=True)


def _loop_to_rpm(a, rate, src_rpm, dst_rpm):
    """the loop played dst/src faster, resampled circularly (a seamless loop stays seamless), at RATE"""
    from scipy.signal import resample
    n = max(64, int(round(len(a) * (src_rpm / dst_rpm) * (RATE / rate))))
    return resample(a, n, axis=0)


def _lowpass(a, rate, circular, hz=120.0, order=4):
    """Butterworth-magnitude low-pass; circular (FFT, for loops) or zero-phase linear (one-shots)"""
    if circular:
        f = np.fft.rfftfreq(len(a), 1 / rate)
        h = 1 / np.sqrt(1 + (f / hz) ** (2 * order))
        return np.fft.irfft(np.fft.rfft(a, axis=0) * h[:, None], n=len(a), axis=0)
    from scipy.signal import butter, sosfiltfilt
    return sosfiltfilt(butter(order, hz / (rate / 2), output='sos'), a, axis=0)


def _oneshot(a, rate, max_s, lfe=False):
    """at RATE (low-passed for an LFE slot), at most max_s long: 1 ms fade-in (no click on a non-zero start),
    fade-out 10 ms, or up to 150 ms when the AC sound is cut to the stock slot's length"""
    from scipy.signal import resample_poly
    if rate != RATE:
        g = math.gcd(RATE, rate)
        a = resample_poly(a, RATE // g, rate // g, axis=0)
    if lfe:
        a = _lowpass(a, RATE, circular=False)
    keep = max(1, int(max_s * RATE)) if max_s else len(a)
    cut = len(a) > keep
    a = np.array(a[:keep], np.float64)
    fin = min(len(a) // 8, int(0.001 * RATE))
    if fin:
        a[:fin] *= np.linspace(0, 1, fin)[:, None]
    fade = min(len(a) * 3 // 10, int((0.15 if cut else 0.01) * RATE))
    if fade:
        a[-fade:] *= np.linspace(1, 0, fade)[:, None]
    return a


def _centroid(a, rate):
    x = a.mean(1)
    p = np.abs(np.fft.rfft(x)) ** 2
    return float((np.fft.rfftfreq(len(x), 1 / rate) * p).sum() / max(p.sum(), 1e-20))


def assign_loops(slot_rpms, loop_rpms, repeat_cost=0.15):
    """source loop index for each slot, both sorted by rpm: monotonic (a higher slot never gets a lower loop), small
    pitch shifts (cost |log ratio|) and few neighbours sharing a loop (repeat_cost ~ a 16 % shift): the game crossfades
    neighbouring slots, and one recording crossfaded with itself at a drifting offset flanges"""
    n, m = len(slot_rpms), len(loop_rpms)
    cost = [[abs(math.log(loop_rpms[j] / slot_rpms[i])) for j in range(m)] for i in range(n)]
    best = [cost[0][:]] + [[math.inf] * m for _ in range(n - 1)]
    prev = [[-1] * m for _ in range(n)]
    for i in range(1, n):
        run, arg = math.inf, -1                      # min over k < j of best[i-1][k]
        for j in range(m):
            same = best[i - 1][j] + repeat_cost
            c, k = (run, arg) if run <= same else (same, j)
            best[i][j], prev[i][j] = c + cost[i][j], k
            if best[i - 1][j] < run:
                run, arg = best[i - 1][j], j
    j = min(range(m), key=lambda j: best[n - 1][j])
    out = [0] * n
    for i in range(n - 1, -1, -1):
        out[i] = j
        j = prev[i][j]
    return out


def _fit_loop(a, n, fade_s=0.08):
    """a seamless loop made exactly n frames long without changing its pitch: the loop repeated (seamless, so
    continuous) and its new wrap point crossfaded (equal power) over up to fade_s"""
    if len(a) == n:
        return a
    f = max(1, min(int(fade_s * RATE), n // 4, len(a) // 2))
    y = np.concatenate([a] * (-(-(n + f) // len(a))))[:n + f]
    out = np.array(y[:n], np.float64)
    t = (np.arange(f)[:, None] + 1) * (0.5 * np.pi / (f + 1))      # sin/cos gains: smooth at both ends
    out[:f] = y[:f] * np.sin(t) + y[n:n + f] * np.cos(t)
    return out


# throttle at which a layer's AC mix is balanced: FH2's Exhaust layer is the always-on one (its level barely moves
# with throttle; it carries idle and cruising), FH2's Engine layer rises with throttle and rpm (= AC's on-load mics)
MIX_THROTTLE = {'exhaust': 0.25, 'engine': 1.0}


class Sources:
    """picks and prepares the AC recording for each template slot"""
    def __init__(self, ac, series):
        self.ac = {n: (a, r) for n, a, r in ac}
        self.names = [n for n, _, _ in ac]
        self.series = series
        self.plan = self._plan()
        self.assigned = {}

    def assign(self, slots):
        """choose the source loop of every rpm slot, per kind and series (each kind is one crossfade chain in the
        game)"""
        for kind, group in self.plan.items():
            mine = sorted((s for s in slots if s.kind == kind), key=lambda s: s.rpm)
            for k, ser in enumerate(group if mine else ()):
                loops = ser.loops
                for s, j in zip(mine, assign_loops([s.rpm for s in mine], [r for r, _ in loops])):
                    self.assigned[(id(s), k)] = loops[j]

    def _plan(self):
        """kind -> [series mixed into it]. AC plays its always-on tracks all the time (idle, cruising, lifting) and
        adds its on-load tracks with throttle. FH2's Exhaust layer is the one heard at every throttle (at idle the
        game's Engine layer is ~40 dB below it, by the stock design), so it gets the AC always-on mix (engine AND
        exhaust mics, as AC balances them); FH2's Engine layer gets the AC on-load mix; LFE the always-on exhaust."""
        live = [s for s in self.series if s.gate != 'muted'] or list(self.series)
        if not live:
            return {}
        always = [s for s in live if s.gate == 'always'] or live
        load = [s for s in live if s.gate == 'load']
        eng = [s for s in live if s.kind == 'engine']
        exh = [s for s in live if s.kind == 'exhaust']
        biggest = lambda c: max(c, key=lambda s: len(s.loops))
        plan = {'exhaust': always,
                'engine': load or [biggest([s for s in always if s.kind == 'engine'] or always)],
                'intake': [max(eng, key=lambda s: _centroid(*self.ac[s.loops[-1][1]]))] if eng else [biggest(live)]}
        low = [s for s in always if s.kind == 'exhaust'] or exh or always
        plan['lfe'] = [max(low, key=lambda s: (s.channels == 1, len(s.loops)))]
        up = [s for s in exh if s.channels == 2 and s.gate == 'load'] or [s for s in exh if s.channels == 2] or exh
        plan['exhaust_up'] = [biggest(up or live)]
        return plan

    def describe(self):
        names = {'engine': 'Engine', 'intake': 'Intake', 'exhaust': 'Exhaust', 'exhaust_up': 'upgrade Exhaust',
                 'lfe': 'LFE'}
        txt = ', '.join(f'{names[k]} <- ' + ' + '.join(s.label for s in v) for k, v in self.plan.items())
        unused = [s for s in self.series if not any(s is t for v in self.plan.values() for t in v)]
        if unused:
            txt += '; unused: ' + ', '.join(map(repr, unused))
        return txt

    def loop(self, slot):
        group = self.plan.get(slot.kind)
        if not group:
            return None, None
        parts = []
        for k, ser in enumerate(group):
            r0, n0 = self.assigned.get((id(slot), k)) or min(ser.loops, key=lambda rn: abs(math.log(rn[0] / slot.rpm)))
            a, rate = self.ac[n0]
            gain = 10 ** (ser.level_db(slot.rpm, MIX_THROTTLE.get(slot.kind, 1.0)) / 20) if len(group) > 1 else 1.0
            a = _loop_to_rpm(a - a.mean(axis=0), rate, r0, slot.rpm)
            parts.append((a, gain))
        if len(parts) == 1:
            return parts[0][0], f'{slot.kind} loops'
        # mix at the AC track levels; parts recorded at other rpm points / lengths are fitted to the longest part's
        # length (the longest needs no new seam)
        n = max(len(a) for a, _ in parts)
        ch = max(a.shape[1] for a, _ in parts)
        mix = sum(_fit_loop(_mono_or_stereo(a, ch), n) * g for a, g in parts)
        return mix, f'{slot.kind} loops ({len(parts)} AC tracks mixed)'

    def oneshot(self, slot, k):
        kind = slot.kind
        pats, is_loop = next((p, lp) for _, p, kd, lp in ONESHOTS if kd == kind)
        limit = TURBO_LOOP_MAX_S if is_loop else ONESHOT_MAX_S
        loops = {n for s in self.series for _, n in s.loops}
        for p in pats:
            hits = [n for n in self.names if n not in loops and re.search(p, n, re.I)
                    and len(self.ac[n][0]) <= limit * self.ac[n][1]]
            if hits:
                a, rate = self.ac[hits[k % len(hits)]]
                if is_loop:                          # keep it a seamless loop
                    from scipy.signal import resample
                    a = resample(a, max(64, int(round(len(a) * RATE / rate))), axis=0)
                    return (_lowpass(a, RATE, circular=True) if slot.lfe else a), kind
                return _oneshot(a, rate, slot.seconds, slot.lfe), kind
        return None, None


def build_samples(slots, template_samples, sources, log=print):
    """one PCM16 sample per template slot (same order, names and channel counts)"""
    out, report, counters = [], Counter(), Counter()
    sources.assign(slots)
    for slot, s in zip(slots, template_samples):
        pcm, what = None, None
        if slot.kind in LOOP_KINDS:
            pcm, what = sources.loop(slot)
            if pcm is not None and slot.lfe:
                pcm = _lowpass(pcm, RATE, circular=True)
        elif slot.kind:
            pcm, what = sources.oneshot(slot, counters[slot.kind])
            counters[slot.kind] += 1
        if pcm is None:
            pcm, what = np.zeros((int(0.1 * RATE), 1)), 'silent (no AC match)'
        pcm = _mono_or_stereo(np.asarray(pcm, np.float64), s.channels)
        if slot.kind in LOOP_KINDS or slot.kind in LOOPED_ONESHOTS:
            # no DC offset in loops (AC exhaust recordings carry up to 14% of their peak; the game crossfades and
            # throttle-gates loops, which would turn the offsets into low thumps). Exact for a loop, seams unchanged.
            pcm = pcm - pcm.mean(axis=0)
        mx = float(np.abs(pcm).max())
        pcm = np.clip(pcm * (slot.peak / mx if mx > 0 else 0.0), -1, 1)
        smp = fsb5.Sample(s.name, RATE, s.channels, len(pcm), loop=(0, len(pcm) - 1))
        smp.pcm = np.round(pcm * 32767).astype(np.int16); smp.peak = slot.peak
        out.append(smp)
        report[what] += 1
    log('  engine sound samples: ' + ', '.join(f'{v} {k}' for k, v in sorted(report.items())))
    return out


# ------------------------------------------------------------------------------------------- bank
def _leaves(c):
    if c.children is None:
        yield c
    else:
        for k in c.children:
            yield from _leaves(k)


def _is_fmod_guid(b):
    u = uuid.UUID(bytes_le=bytes(b))
    return u.variant == uuid.RFC_4122 and u.version == 4


def timeline_objects(d):
    """GUIDs of the objects a TLNB (timeline) chunk defines inline. Layout (every timeline of the stock 22B bank and of
    the working add-on bank parses to the byte): own GUID, owning event GUID, then 5 arrays:
      instruments on the timeline (instrument GUID reference, u32 start, u32 length),
      2 arrays that are empty in every car bank seen,
      markers (GUID, u32 position, u16 name length, name; the nameless ones are transition markers, also TRNB chunks),
      tempo markers (GUID, u32, u32, u32, f32 bpm)."""
    _, p = fmod_array(d, 32)
    out = []
    for k in range(4):
        spans, p = fmod_array(d, p)
        if spans and k < 2:
            raise ValueError('timeline uses an array never seen in car banks (layout unknown)')
        for a, b in spans:
            if b - a < 16:
                raise ValueError('timeline marker too short')
            out.append(d[a:a + 16])
    if p != len(d):
        raise ValueError('timeline chunk layout not recognised')
    return out


def defined_objects(leaves):
    """GUIDs of every object a bank defines: the first 16 bytes of each DEF_CHUNKS chunk (CTRL/CURV and PMLB/PRMB come
    in pairs sharing one GUID) and the markers / tempo markers inside timelines"""
    ids = []
    for c in leaves:
        if c.id in DEF_CHUNKS:
            if len(c.data) < 16:
                raise ValueError(f'{c.id.decode()} chunk too short')
            ids.append(c.data[:16])
        if c.id == b'TLNB':
            ids += timeline_objects(c.data)
    return ids


def new_object_ids(leaves):
    """{template GUID: fresh GUID} for every object the bank defines. The working add-on bank (PG_BMW_P83_03)
    re-issued exactly these and kept every other GUID (references to the global mixer buses).
    The fresh GUIDs are handed out in the template GUIDs' byte order: FMOD Studio writes every object list sorted by
    GUID (all lists of the stock banks, the working add-on bank and AC banks; the runtime may binary-search them), so
    the lists stay sorted and any two objects compare exactly as they did in the template."""
    olds = sorted(set(defined_objects(leaves)))
    if not all(_is_fmod_guid(g) for g in olds):
        raise ValueError('template bank object id is not an FMOD GUID (not a stock bank?)')
    taken, news = set(olds), set()
    while len(news) < len(olds):
        g = uuid.uuid4().bytes_le
        if g not in taken:
            news.add(g)
    return dict(zip(olds, sorted(news)))


def object_lists(root):
    """the bank's object lists (the LISTs under PROJ: LCNT count, then one defining chunk or one LIST starting with its
    defining chunk per object) -> [(list kind, LCNT count or None, [object GUIDs in file order])]"""
    proj = next((c for c in root.children or () if c.id == b'LIST' and c.kind == b'PROJ'), None)
    out = []
    for l in (proj.children if proj is not None else ()):
        if l.children is None:
            continue
        count, ids = None, []
        for k in l.children:
            if k.children is None and k.id == b'LCNT':
                count = struct.unpack_from('<I', k.data)[0] if len(k.data) == 4 else -1
                continue
            head = k if k.children is None else (k.children[0] if k.children else None)
            if head is None or head.children is not None or head.id not in DEF_CHUNKS or len(head.data) < 16:
                ids.append(None)
            else:
                ids.append(head.data[:16])
        out.append((l.kind, count, ids))
    return out


def check_bank(bank_bytes, media=None, master_strings=None):
    """structural checks of an FH2 engine bank -> list of problems (empty = OK). media: our engine media name (checks
    the string table names our events, bank, VCA and player bus); master_strings: MasterBank.strings.bank bytes (checks
    that every object reference that is not defined in the bank is a named global object)."""
    problems = []
    try:
        root = fmodbank.load_bank(bank_bytes)
    except Exception as e:
        return [f'not an FMOD Studio bank ({e})']
    if root.build() != bank_bytes:
        problems.append('RIFF chunk tree does not rebuild to the same bytes')
    fmt = root.find(b'FMT ')
    if fmt is None or len(fmt.data) < 4 or struct.unpack_from('<I', fmt.data)[0] != 46:
        problems.append('not an FH2 bank (FMT 46)')
    leaves = list(_leaves(root))
    try:
        local = set(defined_objects(leaves))
    except ValueError as e:
        return problems + [f'object layout: {e}']
    # object lists: LCNT = number of objects; objects sorted by GUID byte order, as FMOD Studio writes them
    for kind, count, ids in object_lists(root):
        name = kind.decode('latin-1')
        if ids and None in ids:
            problems.append(f'{name} list holds something that is not an object')
            continue
        if ids and count != len(ids):
            problems.append(f'{name} list count {count} does not match its {len(ids)} objects')
        if any(a >= b for a, b in zip(ids, ids[1:])):
            problems.append(f'{name} objects are not sorted by GUID')
    # arrays of references: CTRO = controller GUIDs, PLST = u32 mode, u32 1, (wave instrument GUID, f32 weight)
    for c in leaves:
        try:
            if c.id == b'CTRO':
                spans, p = fmod_array(c.data, 0); size = 16
            elif c.id == b'PLST':
                if len(c.data) < 10:
                    raise ValueError('too short')
                spans, p = fmod_array(c.data, 8); size = 20
            else:
                continue
            if p != len(c.data) or any(b - a != size for a, b in spans):
                raise ValueError('array does not fill the chunk')
            if any(c.data[a:a + 16] not in local for a, b in spans):
                raise ValueError('refers to an object the bank does not define')
        except (ValueError, struct.error) as e:
            problems.append(f'{c.id.decode()} chunk broken: {e}')
    if master_strings:
        named = {g: p for p, g in fmodbank.decode_stdt(master_strings_stdt(master_strings))}
        # input buses route to a global bus (or nowhere: null), sends go to global buses
        glob = [c.data[18:34] for c in leaves if c.id == b'IBSB'] + [c.data[20:36] for c in leaves if c.id == b'SEFB']
        bad = [g for g in glob if g != bytes(16) and g not in local and not named.get(g, '').startswith('bus:/')]
        if bad:
            problems.append(f'{len(bad)} bus references are neither defined in the bank nor global buses')
        clash = [named[g] for g in local if named.get(g, '').startswith(('bus:/', 'vca:/', 'snapshot:/'))]
        if clash:
            problems.append(f'bank redefines global objects: {clash[:3]}')
    # string table: our events, bank, VCA and player bus by path
    stdt = root.find(b'STDT')
    try:
        names = fmodbank.decode_stdt(stdt.data) if stdt is not None else []
    except Exception as e:
        names = []; problems.append(f'string table unreadable ({e})')
    if names:
        keys = [uuid.UUID(bytes_le=g).bytes for _, g in names]
        if keys != sorted(keys):
            problems.append('string table GUIDs not sorted')
        evnt = {c.data[:16] for c in leaves if c.id == b'EVNT'}
        bnki = root.find(b'BNKI')
        for path, g in names:
            if path.startswith('event:/') and g not in evnt:
                problems.append(f'string table event {path} is not an event of this bank')
            if path.startswith('bank:/') and (bnki is None or g != bnki.data[:16]):
                problems.append(f'string table bank {path} is not this bank')
            if path.startswith(('bus:/', 'vca:/')) and g in local:
                problems.append(f'string table {path} points at a local object')
    if media:
        paths = {p for p, _ in names}
        want = [f'event:/Master/PG_Cars/PG_{media}/PG_{media}_{k}' for k in ('Engine', 'Exhaust', 'Intake')]
        want += [f'bank:/PG_{media}', f'vca:/PG_{media}', f'bus:/ANTHEM/01_PLAYER_CAR/PG_{media}']
        miss = [w for w in want if w not in paths]
        if miss:
            problems.append(f'string table lacks {miss}')
    # samples: SNDH -> FSB5 at the end of the SND chunk; one WAV per sample
    snd, sndh = root.find(b'SND '), root.find(b'SNDH')
    try:
        if snd is None or sndh is None or len(sndh.data) != 12:
            raise ValueError('no SND/SNDH chunk')
        _, off, size = struct.unpack_from('<III', sndh.data)
        start = _data_offset(root, snd)
        if off % 32 or off < start or off + size != start + len(snd.data):
            raise ValueError(f'SNDH offset {off} / size {size} do not match the SND chunk')
        mode, ss, _ = fsb5.read(bank_fsb(bank_bytes))
        wav = sorted(struct.unpack_from('<I', c.data, 22)[0] for c in leaves if c.id == b'WAV ')
        if wav != list(range(len(ss))):
            raise ValueError(f'{len(wav)} WAV entries for {len(ss)} samples')
        for s in ss:
            if s.frames <= 0 or (s.loop and not s.loop[0] <= s.loop[1] < s.frames):
                raise ValueError(f'sample {s.name} has bad length / loop points')
            if mode == 2 and len(s.data) < s.frames * s.channels * 2:
                raise ValueError(f'sample {s.name} data shorter than its length')
    except (ValueError, AssertionError, struct.error, IndexError) as e:
        problems.append(f'sample data: {e}')
    return problems


def _id_pattern(remap):
    return re.compile(b'|'.join(re.escape(g) for g in remap))


def apply_object_ids(leaves, remap):
    """replace every occurrence of a remapped GUID (definitions and references) in one pass per chunk"""
    pat = _id_pattern(remap)
    for c in leaves:
        if c.id not in NOT_METADATA:
            c.data = pat.sub(lambda m: remap[m.group(0)], c.data)


def check_against_template(tmpl_leaves, new_leaves, remap):
    """our bank must equal the template byte for byte except (a) remapped GUIDs, (b) STDT, SND, SNDH.
    Returns the number of GUID occurrences replaced; raises ValueError on any other difference."""
    if [(c.id, c.kind) for c in tmpl_leaves] != [(c.id, c.kind) for c in new_leaves]:
        raise ValueError('chunk layout differs from the template')
    pat = _id_pattern(remap)
    replaced = 0
    for a, b in zip(tmpl_leaves, new_leaves):
        if a.id in (b'SND ', b'STDT', b'SNDH'):
            continue
        if len(a.data) != len(b.data):
            raise ValueError(f'{a.id.decode()} chunk changed size')
        expect = bytearray(a.data)
        for m in pat.finditer(a.data):
            expect[m.start():m.end()] = remap[m.group(0)]
            replaced += 1
        if bytes(expect) != b.data:
            i = next(k for k in range(len(b.data)) if expect[k] != b.data[k])
            raise ValueError(f'{a.id.decode()} chunk differs from the template at byte {i} outside any object GUID')
        if pat.search(b.data):
            raise ValueError(f'{a.id.decode()} chunk still holds a template GUID')
    return replaced


def _data_offset(root, target):
    """file offset of target's data in root.build() (RIFF: 8-byte chunk headers, LIST adds a 4-byte kind)"""
    def walk(c, pos):
        if c is target:
            return pos + 8, None
        if c.children is None:
            n = len(c.data)
            return None, pos + 8 + n + (n & 1)
        p = pos + 12
        for k in c.children:
            hit, p = walk(k, p)
            if hit is not None:
                return hit, None
        return None, p
    hit, _ = walk(root, 0)
    if hit is None:
        raise ValueError('chunk not in bank')
    return hit


def _template_names(template_name, master_strings):
    """the template car's paths in MasterBank.strings ([(path, guid)]): its 3 events, bank, VCA and buses. The car's
    name must be a whole part of the path (no stock car name contains another, but be exact anyway)."""
    pat = re.compile(r'(?<![A-Za-z0-9])' + re.escape(template_name) + r'(?![A-Za-z0-9])')
    return pat, [(p, g) for p, g in fmodbank.decode_stdt(master_strings_stdt(master_strings)) if pat.search(p)]


def build_bank(template_bytes, ac_bank_bytes, name, template_name, master_strings, ac_guids=None, log=print):
    """-> bytes of PG_<name>.bank, checked (raises ValueError when anything does not check out).
    template_name: the template bank's engine media name (e.g. 'SUB_Impreza22b_98');
    master_strings: MasterBank.strings.bank bytes (names the template's events, VCA and buses);
    ac_guids: text of the AC car's sfx/GUIDs.txt (names the AC events; optional)"""
    if not master_strings:
        raise ValueError('MasterBank.strings.bank is needed to name the engine events')
    root = fmodbank.load_bank(template_bytes)
    fmt = root.find(b'FMT ')
    if fmt is None or len(fmt.data) < 4 or struct.unpack_from('<I', fmt.data)[0] != 46:
        raise ValueError('template bank is not an FH2 (FMT 46) bank')
    problems = check_bank(template_bytes)
    if problems:
        raise ValueError('template bank fails the checks: ' + '; '.join(problems[:3]))
    leaves = list(_leaves(root))
    tmpl_leaves = list(_leaves(fmodbank.load_bank(template_bytes)))
    pat, names = _template_names(template_name, master_strings)
    # 0. what each stock sample is (read from the template's own mixing)
    _, tmpl_samples, _ = fsb5.read(bank_fsb(template_bytes))
    graph = fmodgraph.Graph(template_bytes, {g: p for p, g in names})
    if graph.n_wav != len(tmpl_samples):
        raise ValueError('template bank: sample table and WAV entries disagree')
    slots = template_slots(graph, tmpl_samples)
    if not any(s.kind == 'engine' for s in slots):
        raise ValueError('template bank has no Engine_<rpm> loops (not a car engine bank?)')
    # 1. fresh GUIDs for everything this bank defines (definitions and every reference to them)
    remap = new_object_ids(leaves)
    apply_object_ids(leaves, remap)
    replaced = check_against_template(tmpl_leaves, leaves, remap)
    # 2. our string table: the template car's events and bank under our name (re-identified objects); its VCA and
    #    buses (global objects defined in MasterBank) under our name too: the game looks the car's VCA up by path
    #    (vca:/PG_<media>) and add-on mods name their reused buses the same way
    entries = []
    for path, g in names:
        new_path = pat.sub(lambda m: name, path)
        if path.startswith(('event:/', 'bank:/')):
            if g in remap:
                entries.append((new_path, remap[g]))
        elif path.startswith(('bus:/', 'vca:/')):
            entries.append((new_path, g))
    if not any(p.startswith('event:/') for p, _ in entries):
        raise ValueError(f'MasterBank.strings.bank does not name the events of {template_name}')
    root.find(b'STDT').data = fmodbank.encode_stdt(entries)
    # 3. samples from the AC recordings
    ac = ac_samples(ac_bank_bytes)
    series = ac_series(ac_bank_bytes, ac, fmodgraph.guids_txt(ac_guids) if ac_guids else None, log)
    if sum(len(s.loops) for s in series) < 4:
        raise ValueError('the AC sound bank has no usable engine loops')
    sources = Sources(ac, series)
    log('  engine sound mapping: ' + sources.describe())
    new_fsb = fsb5.write_pcm16(build_samples(slots, tmpl_samples, sources, log),
                               uuid.uuid4().bytes + uuid.uuid4().bytes[:8])
    # 4. SND chunk = zero padding + FSB5, the FSB starting 32-byte aligned in the FILE (like every stock bank);
    #    SNDH = (u32 kept, u32 file offset of the FSB, u32 FSB size). STDT is final here, so the offset is too.
    snd, sndh = root.find(b'SND '), root.find(b'SNDH')
    head = bytearray(sndh.data)
    snd.data = b''
    pos = _data_offset(root, snd)
    pad = -pos % 32
    snd.data = b'\0' * pad + new_fsb
    struct.pack_into('<II', head, 4, pos + pad, len(new_fsb))
    sndh.data = bytes(head)
    out = root.build()
    if bank_fsb(out) != new_fsb:
        raise ValueError('SNDH does not point at the new samples')
    problems = check_bank(out, name, master_strings)
    if problems:
        raise ValueError('finished bank fails the checks: ' + '; '.join(problems[:4]))
    log(f'  engine sound bank: PG_{name}.bank, {len(tmpl_samples)} samples from the AC recordings '
        f'({len(out) / 1e6:.1f} MB, template {template_name}, {len(remap)} objects re-identified, '
        f'{replaced} references updated, all checks passed)')
    return out


def master_strings_stdt(master_bytes):
    return fmodbank.load_bank(master_bytes).find(b'STDT').data
