"""Engine sound: an FH2 engine bank (PG_<engine media>.bank) built from the AC car's own recordings.

FH2 plays media\\audio\\fmodanthem\\durango\\PG_<Data_Engine.MediaName>.bank (FMOD Studio 1.0x bank, FMT 46). We take a
stock PG bank as the template (its events hold the game's engine logic: rpm/load crossfades, blow-off, backfire...),
give every object it defines a fresh GUID (two banks with the same GUIDs cannot both load), add our own STDT string
table (event:/Master/PG_Cars/PG_<name>/PG_<name>_{Engine,Exhaust,Intake}, bank:/..., car buses) like add-on mods do,
and replace every sample (FSB5, XMA on stock banks) with PCM16 made from the AC bank:
  Engine_<rpm>  <- AC on-load engine loop (EngA) nearest in rpm, pitch-shifted to <rpm>
  Exhaust_<rpm> <- AC on-load exhaust loop (ExhL)            "
  Intake_<rpm>  <- AC second engine mic (EngB)                "
  *_LFE         <- the same, low-passed
  bov / blowoff, air / whistle loops, backfire / burble, shifter / clutch, damage <- the matching AC one-shots
Loops are resampled circularly (FFT), so a seamless AC loop stays seamless. Each sample's peak matches the stock
slot's peak (FSB5 chunk 13) so the game's mix stays balanced. The template's references to global objects (the car's
mixer buses live in MasterBank.bank) are kept, so our car routes through the template car's buses.
"""
import re
import struct
import uuid

import numpy as np

from . import fmodbank, fsb5

DEF_CHUNKS = {b'WAIB', b'TRNB', b'PMLB', b'PRMB', b'MUIB', b'GBSB', b'BEFB', b'SEFB', b'IBSB', b'MBSB', b'TLNB',
              b'EVIB', b'PEFB', b'CTRL', b'CURV', b'WAV ', b'MAP ', b'PLST', b'MODU', b'EVNT', b'CTRO', b'BNKI'}
RATE = 32000            # 44.1k gave a 22 MB bank that FH2 never finished loading; the working add-on bank is 8 MB


# ------------------------------------------------------------------------------------------- AC recordings
def ac_samples(ac_bank_bytes):
    """{name: (float array (frames, ch), rate)} from the AC car's sfx bank (FSB5 PCM16)"""
    fsb = ac_bank_bytes[ac_bank_bytes.find(b'FSB5'):]
    mode, ss, _ = fsb5.read(fsb)
    if mode != 2:
        raise ValueError(f'AC sound bank codec {mode} is not PCM16 (unsupported)')
    return {s.name: (fsb5.pcm16(s), s.freq) for s in ss}


def _rpm_groups(ac):
    """{'EngA': [(rpm, name)], 'EngB': [...], 'ExhL': [...], 'Exh0': [...]}"""
    out = {}
    for n in ac:
        m = re.match(r'^\d+\s+(EngA|EngB|ExhL|Exh0)_(\d+)', n)
        if m:
            out.setdefault(m.group(1), []).append((int(m.group(2)), n))
    for v in out.values():
        v.sort()
    return out


def _mono_or_stereo(a, ch):
    if a.shape[1] == ch:
        return a
    return np.repeat(a.mean(1, keepdims=True), ch, 1) if ch > a.shape[1] else a.mean(1, keepdims=True)


def _loop_to_rpm(a, rate, src_rpm, dst_rpm):
    """play the loop dst/src faster, circularly (keeps a seamless loop seamless), at RATE"""
    from scipy.signal import resample
    n = max(64, int(round(len(a) * (src_rpm / dst_rpm) * (RATE / rate))))
    return resample(a, n, axis=0)


def _lowpass(a, rate, hz=120.0):
    from scipy.signal import butter, sosfiltfilt
    return sosfiltfilt(butter(4, hz / (rate / 2), output='sos'), a, axis=0)


def _oneshot(a, rate):
    from scipy.signal import resample_poly
    if rate != RATE:
        a = resample_poly(a, RATE, rate, axis=0)
    fade = min(len(a) // 4, int(0.005 * RATE))
    if fade:
        a = a.copy(); a[-fade:] *= np.linspace(1, 0, fade)[:, None]
    return a


ONESHOT_MAX_S = 4.0      # AC banks also hold long loops (flutter_4 17 s, wind, transmission): never one-shots


def _pick(ac, patterns, k):
    """k-th AC sample matching the first pattern that has any short (one-shot sized) match"""
    for p in patterns:
        names = [n for n in sorted(ac) if re.search(p, n, re.I) and len(ac[n][0]) / ac[n][1] <= ONESHOT_MAX_S]
        if names:
            return names[k % len(names)]
    return None


def build_samples(template_samples, ac, log=print):
    """one PCM16 sample per template slot (same order and names)"""
    groups = _rpm_groups(ac)
    counters = {}
    out, report = [], {}
    for s in template_samples:
        name = s.name.split(' {')[0]
        peak = next((struct.unpack('<f', b)[0] for t, b in s.codec_chunks if t == 13), 0.7)
        m = re.search(r'(Engine|Exhaust|Intake)_(\d{4,5})', name)
        lfe = 'LFE' in name
        pcm = None
        if m:
            layer, rpm = m.group(1), int(m.group(2))
            pref = {'Engine': ['EngA', 'EngB'], 'Exhaust': ['ExhL', 'Exh0'], 'Intake': ['EngB', 'EngA']}[layer]
            src = next((groups[g] for g in pref if groups.get(g)), None)
            if src:
                r0, n0 = min(src, key=lambda rn: abs(np.log(rn[0] / rpm)))
                a, rate = ac[n0]
                pcm = _loop_to_rpm(a, rate, r0, rpm)
                kind = f'{layer} loops'
        else:
            low = name.lower()
            table = [(r'bov|blowoff', [r'bov', r'blowoff', r'flutter'], 'blow-off'),
                     (r'whistle', [r'whine', r'whistle', r'turbo'], 'turbo whistle'),
                     (r'air', [r'turbo_air', r'air', r'turbo'], 'turbo air'),
                     (r'backfire|burble|pop', [r'backfire'], 'backfire'),
                     (r'shifter|clutch', [r'gear_shift', r'shift'], 'gear shift'),
                     (r'damage|grind', [r'missgear', r'grind', r'gear_shift'], 'gear damage')]
            for key, pats, kind in table:
                if re.search(key, low):
                    counters[kind] = counters.get(kind, -1) + 1
                    n0 = _pick(ac, pats, counters[kind])
                    if n0:
                        a, rate = ac[n0]
                        if kind in ('turbo whistle', 'turbo air'):      # loops: keep circular
                            from scipy.signal import resample
                            pcm = resample(a, int(round(len(a) * RATE / rate)), axis=0)
                        else:
                            pcm = _oneshot(a, rate)
                    break
            else:
                kind = 'unknown'
        if pcm is None:
            pcm = np.zeros((int(0.1 * RATE), 1), np.float32); kind = 'silent (no AC match)'
        if lfe:
            pcm = _lowpass(pcm, RATE)
        pcm = _mono_or_stereo(np.asarray(pcm, np.float32), s.channels)
        mx = float(np.abs(pcm).max()) or 1.0
        pcm = np.clip(pcm * (peak / mx), -1, 1)
        smp = fsb5.Sample(s.name, RATE, s.channels, len(pcm), loop=(0, len(pcm) - 1))
        smp.pcm = (pcm * 32767).astype(np.int16); smp.peak = peak
        out.append(smp)
        report[kind] = report.get(kind, 0) + 1
    log('  engine sound samples: ' + ', '.join(f'{v} {k}' for k, v in sorted(report.items())))
    return out


# ------------------------------------------------------------------------------------------- bank
def _leaves(c):
    if c.children is None:
        yield c
    else:
        for k in c.children:
            yield from _leaves(k)


def build_bank(template_bytes, ac_bank_bytes, name, template_name, master_strings=None, log=print):
    """-> bytes of PG_<name>.bank. template_name: the template bank's engine media name (e.g. 'SUB_Impreza22b_98');
    master_strings: MasterBank.strings.bank bytes (to name the template's car buses for our STDT)"""
    root = fmodbank.load_bank(template_bytes)
    fmt = root.find(b'FMT ').data
    if struct.unpack_from('<I', fmt)[0] != 46:
        raise ValueError('template bank is not an FH2 (FMT 46) bank')
    leaves = list(_leaves(root))
    # 1. fresh GUIDs for everything this bank defines
    remap = {}
    for c in leaves:
        if c.id in DEF_CHUNKS and len(c.data) >= 16 and c.data[:16].count(0) < 12:
            remap.setdefault(c.data[:16], uuid.uuid4().bytes_le)
    for c in leaves:
        if c.id in (b'SND ', b'STDT', b'SNDH', b'FMT '):
            continue
        d = c.data
        if any(g in d for g in remap):
            for g, n in remap.items():
                if g in d:
                    d = d.replace(g, n)
            c.data = d
    # 2. our string table: events + bank (+ the template car's buses under our name, for path lookups)
    entries = []
    tmpl_names = fmodbank.decode_stdt(master_strings_stdt(master_strings)) if master_strings else []
    tn = template_name
    for path, g in tmpl_names:
        if tn not in path:
            continue
        new_path = path.replace(tn, name)
        if path.startswith(('event:/', 'bank:/')):
            if g in remap:
                entries.append((new_path, remap[g]))
        elif path.startswith(('bus:/', 'vca:/')):
            # global objects (defined in MasterBank): our name -> the template car's object. The game looks the
            # car's VCA up by path (vca:/PG_<media>); without it the car is silent (v0.26). Add-on mods do the same.
            entries.append((new_path, g))
    if not any(p.startswith('event:/') for p, _ in entries):
        raise ValueError('could not name the template events (MasterBank.strings.bank missing or wrong template)')
    root.find(b'STDT').data = fmodbank.encode_stdt(entries)
    # 3. samples
    snd = root.find(b'SND ')
    tmpl_fsb = snd.data[snd.data.find(b'FSB5'):]
    _, tmpl_samples, _ = fsb5.read(tmpl_fsb)
    ac = ac_samples(ac_bank_bytes)
    new_fsb = fsb5.write_pcm16(build_samples(tmpl_samples, ac, log), uuid.uuid4().bytes + uuid.uuid4().bytes[:8])
    # 4. SND chunk: FSB 32-byte aligned in the FILE; SNDH = (u32 kept, u32 file offset of the FSB, u32 FSB size)
    sndh = root.find(b'SNDH')
    head = bytearray(sndh.data)
    snd.data = new_fsb
    raw = root.build()
    pos = raw.rfind(b'SND ') + 8                     # chunk data start
    pad = -pos % 32
    snd.data = b'\0' * pad + new_fsb
    struct.pack_into('<II', head, 4, pos + pad, len(new_fsb))
    sndh.data = bytes(head)
    out = root.build()
    assert out[pos + pad:pos + pad + 4] == b'FSB5'
    log(f'  engine sound bank: PG_{name}.bank, {len(tmpl_samples)} samples from the AC recordings '
        f'({len(out) / 1e6:.1f} MB, template {template_name}, {len(remap)} objects re-identified)')
    return out


def master_strings_stdt(master_bytes):
    return fmodbank.load_bank(master_bytes).find(b'STDT').data
