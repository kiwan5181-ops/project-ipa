#!/usr/bin/env python3
"""
convert_local.py - SATU FILE: convert zip skin Android MLBB -> iOS langsung di Termux.

    python convert_local.py            # tampilkan daftar zip di folder input, pilih nomor
    python convert_local.py a          # convert semua zip di folder input
    python convert_local.py skin.zip   # convert satu zip (path bebas)

Input  : /sdcard/androscript
Output : /sdcard/andiosmlbb   (nama hasil: IOS_<namazip>.zip, tidak menimpa file lama)
Ganti lewat env IN_DIR / OUT_DIR kalau perlu.

Semua .unity3d di dalam zip dicari rekursif, folder sedalam apa pun. File lain (.bnk dll),
nama file dan struktur folder tidak diubah. Yang sudah iOS dilewati, yang gagal dibiarkan asli.
Kalau /sdcard tidak bisa dibuka, jalankan sekali: termux-setup-storage

Yang diubah di isi .unity3d (hasil diff bundle Android vs iOS):
  1. SerializedFile target platform Android(13) -> iOS(9)
  2. External list: tambah bundle shader iOS (cab-c51a...), Material shader dipindah ke sana
  3. External bundle yang CAB-nya beda di iOS (CAB_RENAME, mis. basedepend/Shadow) diganti in place
  4. Texture2D/Cubemap ETC1/RGB24 -> RGBA32; ASTC dibiarkan
  5. AssetBundle name + dependency: android -> ios
  6. Output ditulis tanpa kompresi (UnityFS valid)
"""
import struct, sys, os, io, re, shutil, tempfile, zipfile, contextlib, lzma

# ---------------------------------------------------------------- constants
ANDROID, IOS = 13, 9

# Android shader bundle (CAB name) -> iOS shader bundle. Learned from one working
# Android/iOS pair (Xavier): its shader lived in cab-f2f4... on Android and in
# cab-c51a... on iOS. Assumed to hold for every shader in that bundle (UNVERIFIED
# for other shaders). Add more pairs here when you learn them.
CAB_REMAP = {
    'cab-f2f459222c9238e5954e6e42f2874ba6': 'cab-c51a95c1f896c430e497cc777a3c7df1',
}

# External bundle yang CAB-nya BERBEDA antara Android dan iOS tapi isinya sama (pathID sama).
# Diganti in place (index external tetap), jadi semua PPtr ke bundle itu ikut benar.
# Bukti: texture _Diffuse shadow (pathID 8705767237819308036) ada di cab-7b2a... pada bundle
# Android dan di cab-a587... pada bundle iOS resmi (hero_zeo_skin03_add).
CAB_RENAME = {
    # basedepend (texture/material Shadow): bukti pathID texture shadow 8705767237819308036 sama di kedua platform
    'cab-7b2a9984cf339e2f66d7322b293afc6b': 'cab-a587695b23aa646b1c0da24e6e8afd8c',
    # bundle shader: bukti pathID shader shadow 3678508393665975095 sama di kedua platform.
    # Diganti in place supaya SEMUA referensi (material, particle, renderer, preload AssetBundle) ikut.
    'cab-f2f459222c9238e5954e6e42f2874ba6': 'cab-c51a95c1f896c430e497cc777a3c7df1',
    # bundle shader PBS hero (zeo_skin09_pbs dll). Bukti: 59 pasang bundle Android vs iOS resmi (Ling Neobeast),
    # external di index yang sama dan Material identik byte-per-byte, hanya CAB-nya yang beda.
    'cab-5f26fc3129a78f73abb063d831f1b182': 'cab-1e47521cacd95ab7d22feb2afed22e90',
}
# CAB yang valid di iOS (hasil rename di atas). Selain ini (dan bukan default-res) dilaporkan sebagai tidak dikenal.
KNOWN_IOS_CABS = set(CAB_RENAME.values())   # ditambah semua CAB bersama iOS di bawah
# Nama internal AssetBundle: 'asli' = nama internal bundle Android dengan /android/ -> /ios/ (sama seperti bundle iOS
# hasil mod yang jalan), 'file' = pakai nama file (huruf kecil).
AB_NAME_MODE = os.environ.get('AB_NAME_MODE', 'asli')

# Daftar pathID shader yang BENAR-BENAR ada di bundle shader iOS (dibaca dari ShaderVariants.unity3d dan
# ShaderVariants_add.unity3d iOS asli). Dipakai untuk mengecek tiap Material hasil convert.
SHADER_DB_B64 = {
    'cab-c51a95c1f896c430e497cc777a3c7df1':
        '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',
    'cab-1e47521cacd95ab7d22feb2afed22e90':
        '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'
        'qp4IJqF/QjrwTaMI/H+FzOOE',
}

def _load_shader_db():
    import base64, zlib
    out = {}
    for cab, b in SHADER_DB_B64.items():
        raw = zlib.decompress(base64.b64decode(b)); out[cab] = set(struct.unpack('<%dq' % (len(raw) // 8), raw))
    return out
SHADER_DB = _load_shader_db()

# pathID semua objek di bundle bersama iOS asli (ShaderVariants, _add, BaseDepend, InBattleDepend, dll).
# Dipakai buat MENCOCOKKAN otomatis external Android yang belum dikenal: pathID objek sama di kedua platform.
IOS_SHARED_B64 = {
    'cab-1e47521cacd95ab7d22feb2afed22e90':
        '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'
        'CPx/nw0BwQ==',
    'cab-45cb4d780b1368baca822e1fc99a9e2c':
        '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',
    'cab-6258bf19826dace3fbe77b57c3fa3bfb':
        'eNoB4AAf/71ukdCpW9OEo6Qc4ZRoUYaoozjI5+v7mPaJg9c4pXuh8U2T+DrY+aNjy8/O1l6srYI7/AE0ile3fH9d6bN82bx569Gk'
        'uWtCw+zIgPRddA3XDRzcf+yNt9dntb041Ggz5mzGWbqDiK3zoj+/+8MKMgnU9JEwrmBlOg0XzYWT7UpE4MvfRD6pm0XPUrcPhEBW'
        'SE2kG/Xf4AxNaOPkFo6YOGO0J5s5Vv7iaLygjKLs1BVrqvPCfbqnsmu6yeLgE0TPbGDhvY/3Zp91JU1GcyeAP3fVlNuwmr/zd2Pq'
        'SkwpioB89Ap+DA==',
    'cab-a54850da71b036bf8b20048dc43593d6':
        'eNoBKADX/2PLz87WXqyttXuQD9GUaAXXNfT+XxgraKu/lzYrj/xuih1kdwBfLXrFIhPl',
    'cab-a587695b23aa646b1c0da24e6e8afd8c':
        'eNoBkARv+3/aDytYi0GAxd90i1SNc4CEGBU1bS+jgMsKto0pdFeFkQp/NMl1lYWp5RA3mrMghyt/JdccCziH6X/KGkOXoIwS6r8V'
        'XEM1jxGJnQxylfePCX99QYRFZJNcUyKK+axBlX62TkiJr3WY2bnTbG93IpnjgPzTF1ozmvJRJ0brTJ2bJ1mfD83p0puWbNd1wkEM'
        'nSKJFAEBGuGdJY8zKkoTFZ6ZTF2rqEe4n/f3ZaSIZQCggY6AWheFXaGc/I2MmiqOoUAUB1/q+7qhFEw8MxKy2aS5pMUQfKrPpXg6'
        '9s6nPIeoDMvRHoFNV6oWrL2tibV7qksV90VI7YmsY8vPztZerK0Q1YBdnQrVrQVBwUyCNSqxMQ6SGTCXELV3m5NmZRqxt9Hqd1fp'
        '6b+4MeuEFmYxormGfJT/bfQUui69QtEpnFG8Jqm/Sv435bx1imc5JOZpvoMLeOu+SyvEMed1Z1lxbcjv2O6pGWeCymGiszRUCDXM'
        'Orr9i/8blMzlX89tGOiIz0FYDHpF++nPqbXyGSVf2tKH4+hsEUwK133lYbiS9Z/bAphaHjKWrd3Douy1UfPE3dEcP19qNeLeMp/p'
        '031iKOKvExxGwA3x4nsMX/GuEP/m0BICnKRyf+eL8JCAbEBD6LDKEeMRdnrooe/vRLFae+kOHI/8kBgW63Zqo7HFpjTt6C9HwDmR'
        '4PABclfQ6O6h8kxxCFdZscPyCriaC5LDDPQc54zQQoTT+6N7d9ueOCf8SAHfirMpOv9MmmqS4uiXABCcDbh5HZABAbfvyPDvbwMB'
        'WF1v0Ml/A048S+kNV0YEMWt//sG1aQXnczZzeqT7Cd1cRKzsx8AKak0yAX50Rgzc64IlttXXDLSiHU5PfOcMlvAu+Kp6FBLF8Ngg'
        'ZV6kE+74zVHSnZ8U9siPai83PhVvjNY0g/z/FskHrS1FpnsYE4BgcxHEEBvCbiCH6hWjG84XipN3fpEc2TiyBAAeTB0Ti2hMF4P7'
        'Ik4Pc5x9F6QnBupCIZqZfiiQMf7DC7uNLF9w+w9fSRItnyPLL5NP4zECjJimLohQMjy2afIKkx8zB8j5JT7VLzXiWU+rJQW3Njcu'
        'lMx4K5c3kGgEKWhiRzr2Dyq2ERB8OpnDxJb6UFQ8FoWOTLfFwj3xffeILdDQPjr032t8rJ4/onTeNjqepEJ3PWgh+kKyRfkmuxNU'
        '/+9GBrhepQdT70yg8Zg/exwtTcTdy+epKC9Otv9hBecytk748WejfW27T3kGuSdYiG5Q8j4ZvSOwI1YRs+xBphCAWRcDIhqU1Z1Z'
        'Eu1w0gOH+ln2W+CFy2HnXHQiAOPyCuFdMYMNdnpz7V2DMFd4IXZgXyIf43eRRVBgWuxBPL+ddWCz9QW9lkpJZK5V4lgUq7xk7PTN'
        'fbe5emY0xkRkfb3iapORpMhSm0pr6GEg0qHeGm6rOiWLOuCrbqu/lzYrj/xugaP9j14fR3KfNYwVlsVYcmzqNceI6+Ny8ATlk+FU'
        'yncEGHR7LRnReHshaLrkUlB7j16fctSk2ny59dVWHoH2fJlHp1FrXrl+4uXHX2Jk/3/iojzy',
    'cab-b850bc9f774ae1931203001c27d3e5b3':
        'eNoBKADX/2PLz87WXqytS1yMZd8sIrSH1LAiZe/fvPWkh995mOnq0BJk9H+ZtQPpgBfb',
    'cab-c51a95c1f896c430e497cc777a3c7df1':
        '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',
    'cab-cde50eaa06d8bbf7b9e750c64ee1d193':
        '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'
        'f/Q=',
}

def _load_shared():
    import base64, zlib
    out = {}
    for cab, b in IOS_SHARED_B64.items():
        raw = zlib.decompress(base64.b64decode(b)); out[cab] = frozenset(struct.unpack('<%dq' % (len(raw) // 8), raw))
    return out
IOS_SHARED = _load_shared()
KNOWN_IOS_CABS |= set(IOS_SHARED)
AUTO_MAP = os.environ.get('NO_AUTO_MAP') != '1'

def auto_match(pids):
    """Cari bundle bersama iOS yang memuat SEMUA pathID ini. Return (cab, None) kalau unik, (None, alasan) kalau tidak."""
    if not pids: return None, 'tidak ada referensi objek'
    cand = [c for c, S in IOS_SHARED.items() if all(p in S for p in pids)]
    if len(cand) == 1: return cand[0], None
    if not cand: return None, 'tidak ada bundle iOS yang memuat semua %d objek' % len(pids)
    return None, 'ambigu: cocok ke %d bundle (%s)' % (len(cand), ', '.join(c[4:12] for c in cand))

# Index file iOS asli (hasil scan_bundles.py). Opsional: kalau ada, tiap bundle dicocokkan dengan file iOS yang namanya sama.
IOS_INDEX = os.environ.get('IOS_INDEX', '/sdcard/andiosmlbb/index_all.json')
# Daftar SEMUA file Art iOS asli (83090 file, dari game iOS user). Dipakai buat ngecek tiap bundle mod: slot/nama itu ada di game iOS atau tidak.
IOS_FILES_B64 = (
    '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'
    'HPtwuQn/UBAAAAY5cQeRQXOzADAAAAAARZWg=='
)
_IDX = {}
def folder_key(path):
    """Nama folder pengelompok: 'Art/android/h/x' -> 'h', 'UI/android/x' -> 'ui', 'N/x' -> 'n' (android/ios dilewati)."""
    parts = [x.lower() for x in path.replace('\\', '/').split('/')][:-1]
    while parts and parts[-1] in ('android', 'ios'): parts.pop()
    return parts[-1] if parts else ''
def ios_index():
    if _IDX: return _IDX
    import json
    _IDX.update({'names': {}, 'ab': {}, 'heroes': set(), 'n': 0, 'folders': set()})
    try:
        import base64, lzma as _lz
        for rel in _lz.decompress(base64.b64decode(''.join(IOS_FILES_B64))).decode().split('\n'):
            _IDX['names'].setdefault(os.path.basename(rel).lower(), rel); _IDX['folders'].add(folder_key(rel))
    except Exception:
        pass
    try:
        d = json.load(open(IOS_INDEX))      # opsional: hasil scan_bundles.py (nama internal, hero, dll) menambah/menimpa
    except Exception:
        _IDX['n'] = len(_IDX['names']); return _IDX
    for r in d.get('all', []):
        _IDX['names'].setdefault(os.path.basename(r['file']).lower(), r['file'])
        _IDX['folders'].add(folder_key(r['file']))
    for r in d.get('deep', []):
        for sf in r.get('sf', []):
            ab = sf.get('ab')
            if ab:
                _IDX['ab'][os.path.basename(r['file']).lower()] = ab['name']
                for k in ab.get('container', []):
                    mm = re.search(r'prefabs/hero/([^/]+)/', k)
                    if mm: _IDX['heroes'].add(mm.group(1).lower())
    _IDX['n'] = len(_IDX['names'])
    return _IDX

# ------------------------------------------------------------------ LZMA
def lzma_unity(raw, usize):
    """Unity LZMA block: 5 byte props (lc/lp/pb + dict size) lalu stream mentah tanpa header ukuran."""
    pb = raw[0]; lc = pb % 9; r = pb // 9; lp = r % 5; pbits = r // 5
    dic, = struct.unpack('<I', raw[1:5])
    f = [{'id': lzma.FILTER_LZMA1, 'dict_size': dic, 'lc': lc, 'lp': lp, 'pb': pbits}]
    return lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=f).decompress(raw[5:], max_length=usize)

# ------------------------------------------------------------------- LZ4
def lz4_block(src, usize):
    out = bytearray(); i = 0; n = len(src)
    while i < n:
        t = src[i]; i += 1
        l = t >> 4
        if l == 15:
            while True:
                b = src[i]; i += 1; l += b
                if b != 255: break
        out += src[i:i + l]; i += l
        if i >= n: break
        off = src[i] | (src[i + 1] << 8); i += 2
        m = t & 15
        if m == 15:
            while True:
                b = src[i]; i += 1; m += b
                if b != 255: break
        m += 4
        s = len(out) - off
        for k in range(m): out.append(out[s + k])
    return bytes(out)

# ---------------------------------------------------------------- UnityFS
def find_fs(d):
    """Posisi 'UnityFS\\0' di awal file. Beberapa bundle punya 1-8 byte sampah di depan; -1 kalau bukan UnityFS."""
    k = d[:16].find(b'UnityFS\0')
    return k

def read_bundle(path):
    d = open(path, 'rb').read()
    k = find_fs(d)
    if k < 0:
        raise SystemExit("Bukan UnityFS bundle (header tidak dikenal). Mungkin dienkripsi.")
    if k: d = d[k:]                                   # buang byte sampah di depan (hasil iOS asli tidak punya)
    p = 8
    ver, = struct.unpack('>I', d[p:p + 4]); p += 4
    read_bundle.last_ver = ver
    e = d.index(b'\0', p); p = e + 1                  # "5.x.x"
    e = d.index(b'\0', p); unity = d[p:e]; p = e + 1  # engine version
    size, cb, ub, fl = struct.unpack('>QIII', d[p:p + 20]); p += 20
    if ver >= 7: p = (p + 15) // 16 * 16
    if fl & 0x80: biraw = d[-cb:]; dstart = p
    else: biraw = d[p:p + cb]; dstart = p + cb
    if fl & 0x200: dstart = (dstart + 15) // 16 * 16
    ct = fl & 0x3f
    if ct in (2, 3): bi = lz4_block(biraw, ub)
    elif ct == 1: bi = lzma_unity(biraw, ub)
    elif ct == 0: bi = biraw
    else: raise SystemExit("Kompresi blockinfo %d belum didukung" % ct)
    q = 16
    n, = struct.unpack('>I', bi[q:q + 4]); q += 4
    blocks = []
    for _ in range(n):
        u, c, f = struct.unpack('>IIH', bi[q:q + 10]); q += 10; blocks.append((u, c, f))
    m, = struct.unpack('>I', bi[q:q + 4]); q += 4
    nodes = []
    for _ in range(m):
        o, s, f = struct.unpack('>QQI', bi[q:q + 20]); q += 20
        e = bi.index(b'\0', q); nodes.append((bi[q:e].decode(), o, s, f)); q = e + 1
    data = bytearray(); p = dstart
    for u, c, f in blocks:
        raw = d[p:p + c]; p += c
        t = f & 0x3f
        if t == 0: data += raw
        elif t in (2, 3): data += lz4_block(raw, u)
        elif t == 1: data += lzma_unity(raw, u)
        else: raise SystemExit("Kompresi data block %d belum didukung (LZMA?)" % t)
    files = [(name, bytes(data[o:o + s]), f) for name, o, s, f in nodes]
    return unity, files

def write_bundle(path, unity, files, fmt_ver=None):
    fmt_ver = fmt_ver or getattr(read_bundle, 'last_ver', 7)
    data = b''.join(c for _, c, _ in files)
    bi = bytearray(b'\0' * 16)
    bi += struct.pack('>I', 1) + struct.pack('>IIH', len(data), len(data), 0)
    bi += struct.pack('>I', len(files))
    off = 0
    for name, c, f in files:
        bi += struct.pack('>QQI', off, len(c), f) + name.encode() + b'\0'; off += len(c)
    hdr = b'UnityFS\0' + struct.pack('>I', fmt_ver) + b'5.x.x\0' + unity + b'\0'
    al = fmt_ver >= 7                                  # format 7 meratakan header ke 16 byte, format 6 tidak
    total = (((len(hdr) + 20 + 15) // 16 * 16) if al else (len(hdr) + 20)) + len(bi) + len(data)
    hdr += struct.pack('>QIII', total, len(bi), len(bi), 0x40)
    if al: hdr += b'\0' * ((16 - len(hdr) % 16) % 16)
    out = hdr + bytes(bi) + data
    assert len(out) == total, (len(out), total)
    open(path, 'wb').write(out)

# ------------------------------------------------------- SerializedFile
class R:
    def __init__(s, b, p=0): s.b = b; s.p = p
    def i32(s): v, = struct.unpack('<i', s.b[s.p:s.p + 4]); s.p += 4; return v
    def u32(s): v, = struct.unpack('<I', s.b[s.p:s.p + 4]); s.p += 4; return v
    def i64(s): v, = struct.unpack('<q', s.b[s.p:s.p + 8]); s.p += 8; return v
    def u8(s): v = s.b[s.p]; s.p += 1; return v
    def al(s): s.p = (s.p + 3) // 4 * 4
    def st(s):
        n = s.u32(); v = s.b[s.p:s.p + n].decode('utf8', 'replace'); s.p += n; s.al(); return v

class SF:
    def __init__(self, raw):
        self.raw = raw
        mdsize, fsize, ver, doff = struct.unpack('>IIII', raw[:16])
        if ver not in (17, 19, 20, 21) or raw[16] != 0:
            raise SystemExit("SerializedFile version %d belum didukung (didukung: 17 / Unity 2017.4, 19-21 / Unity 2019.4)" % ver)
        self.ver = ver; self.doff = doff
        r = R(raw, 20)
        e = raw.index(b'\0', r.p); self.unity = raw[r.p:e].decode(); r.p = e + 1
        self.tp_pos = r.p; self.target = r.i32(); tt = r.u8()
        n = r.i32(); self.types = []
        for _ in range(n):
            cid = r.i32(); r.u8(); r.p += 2
            if cid == 114: r.p += 16
            r.p += 16
            if tt:
                nn = r.u32(); sl = r.u32(); r.p += nn * (32 if ver >= 19 else 24) + sl
                if ver >= 21: dc = r.i32(); r.p += dc * 4
            self.types.append(cid)
        n = r.i32(); self.objs = []
        for _ in range(n):
            r.al(); pos = r.p
            pid = r.i64(); st = r.u32(); sz = r.u32(); ti = r.i32()
            self.objs.append([pid, st, sz, self.types[ti], pos])
        cnt = r.i32()
        for _ in range(cnt): r.i32(); r.al(); r.i64()
        self.ext_pos = r.p
        cnt = r.i32(); self.ext = []
        for _ in range(cnt):
            s = r.p
            r.p = raw.index(b'\0', r.p) + 1; r.p += 20; r.p = raw.index(b'\0', r.p) + 1
            self.ext.append(raw[s:r.p])
        self.ext_end = r.p
        self.pre = raw[20:self.ext_pos]       # metadata before externals
        self.post = raw[self.ext_end:20 + mdsize]  # ref types + user info
        self.data = {o[0]: raw[doff + o[1]:doff + o[1] + o[2]] for o in self.objs}

    def build(self, newdata, newext, target):
        pre = bytearray(self.pre)
        struct.pack_into('<i', pre, self.tp_pos - 20, target)
        # rebuild object table inside pre with new offsets
        order = sorted(self.objs, key=lambda o: o[1])
        cur = 0; newpos = {}
        body = bytearray()
        for o in order:
            cur = (cur + 7) // 8 * 8
            body += b'\0' * (cur - len(body))
            d = newdata[o[0]]
            newpos[o[0]] = (cur, len(d)); body += d; cur += len(d)
        for o in self.objs:
            st, sz = newpos[o[0]]
            struct.pack_into('<II', pre, o[4] - 20 + 8, st, sz)
        md = bytes(pre) + struct.pack('<i', len(newext)) + b''.join(newext) + self.post
        doff = (20 + len(md) + 15) // 16 * 16
        hdr = struct.pack('>IIII', len(md), doff + len(body), self.ver, doff) + b'\0\0\0\0'
        return hdr + md + b'\0' * (doff - 20 - len(md)) + bytes(body)

# ------------------------------------------------------------ AssetBundle
def parse_ab(b):
    r = R(b); d = {}
    d['name'] = r.st()
    d['preload'] = [(r.i32(), r.i64()) for _ in range(r.i32())]
    d['container'] = []
    for _ in range(r.i32()):
        k = r.st(); d['container'].append((k, r.i32(), r.i32(), r.i32(), r.i64()))
    d['main'] = (r.i32(), r.i32(), r.i32(), r.i64())
    d['runtime'] = r.u32(); d['abname'] = r.st()
    d['deps'] = [r.st() for _ in range(r.i32())]
    d['streamed'] = r.u8(); r.al()
    d['layout'] = r.i32(); d['pathflags'] = r.i32(); d['scene'] = r.i32()
    if r.p != len(b) and any(b[r.p:]): raise SystemExit("AssetBundle object punya field tak dikenal (sisa %d byte)" % (len(b) - r.p))   # sisa nol = padding
    return d

def _pst(s):
    b = s.encode(); b = struct.pack('<I', len(b)) + b
    return b + b'\0' * ((4 - len(b) % 4) % 4)

def build_ab(d):
    o = _pst(d['name']) + struct.pack('<i', len(d['preload']))
    for f, p in d['preload']: o += struct.pack('<iq', f, p)
    o += struct.pack('<i', len(d['container']))
    for k, a, b, f, p in d['container']: o += _pst(k) + struct.pack('<iiiq', a, b, f, p)
    o += struct.pack('<iiiq', *d['main']) + struct.pack('<I', d['runtime']) + _pst(d['abname'])
    o += struct.pack('<i', len(d['deps'])) + b''.join(_pst(x) for x in d['deps'])
    o += bytes([d['streamed']]) + b'\0\0\0'
    o += struct.pack('<iii', d['layout'], d['pathflags'], d['scene'])
    return o

# --------------------------------------------------------------- textures
_T = [(2, 8), (5, 17), (9, 29), (13, 42), (18, 60), (24, 80), (33, 106), (47, 183)]
def _c(v): return 0 if v < 0 else 255 if v > 255 else v
_CLT = [0] * 256 + list(range(256)) + [255] * 256     # clamp lewat tabel (indeks v + 256, v dari -256 sampai 511)

def decode_etc1(data, w, h):
    bw = (w + 3) // 4; bh = (h + 3) // 4
    out = bytearray(w * h * 4); pos = 0
    for by in range(bh):
        for bx in range(bw):
            blk = data[pos:pos + 8]; pos += 8
            b0, b1, b2, fl = blk[0], blk[1], blk[2], blk[3]
            if fl & 2:
                r1, g1, bb1 = b0 >> 3, b1 >> 3, b2 >> 3
                dr, dg, db = b0 & 7, b1 & 7, b2 & 7
                dr -= 8 if dr > 3 else 0; dg -= 8 if dg > 3 else 0; db -= 8 if db > 3 else 0
                r2, g2, bb2 = (r1 + dr) & 31, (g1 + dg) & 31, (bb1 + db) & 31
                c1 = [(r1 << 3) | (r1 >> 2), (g1 << 3) | (g1 >> 2), (bb1 << 3) | (bb1 >> 2)]
                c2 = [(r2 << 3) | (r2 >> 2), (g2 << 3) | (g2 >> 2), (bb2 << 3) | (bb2 >> 2)]
            else:
                c1 = [(b0 >> 4) * 17, (b1 >> 4) * 17, (b2 >> 4) * 17]
                c2 = [(b0 & 15) * 17, (b1 & 15) * 17, (b2 & 15) * 17]
            t1 = _T[(fl >> 5) & 7]; t2 = _T[(fl >> 2) & 7]
            msb = (blk[4] << 8) | blk[5]; lsb = (blk[6] << 8) | blk[7]
            for y in range(4):
                for x in range(4):
                    px = bx * 4 + x; py = by * 4 + y
                    if px >= w or py >= h: continue
                    k = x * 4 + y
                    idx = (((msb >> k) & 1) << 1) | ((lsb >> k) & 1)
                    s2 = (y >= 2) if (fl & 1) else (x >= 2)
                    c = c2 if s2 else c1; t = t2 if s2 else t1
                    m = (t[0], t[1], -t[0], -t[1])[idx]
                    o = (py * w + px) * 4
                    out[o] = _CLT[c[0] + m + 256]; out[o + 1] = _CLT[c[1] + m + 256]; out[o + 2] = _CLT[c[2] + m + 256]; out[o + 3] = 255
    return bytes(out)

# ---- ETC2 / EAC (pure Python; dipakai untuk texture Android yang tidak didukung iOS)
_DIST = (3, 6, 11, 16, 23, 32, 41, 64)
_EAC = ((-3, -6, -9, -15, 2, 5, 8, 14), (-3, -7, -10, -13, 2, 6, 9, 12), (-2, -5, -8, -13, 1, 4, 7, 12),
        (-2, -4, -6, -13, 1, 3, 5, 12), (-3, -6, -8, -12, 2, 5, 7, 11), (-3, -7, -9, -11, 2, 6, 8, 10),
        (-4, -7, -8, -11, 3, 6, 7, 10), (-3, -5, -8, -11, 2, 4, 7, 10), (-2, -6, -8, -10, 1, 5, 7, 9),
        (-2, -5, -8, -10, 1, 4, 7, 9), (-2, -4, -8, -10, 1, 3, 7, 9), (-2, -5, -7, -10, 1, 4, 6, 9),
        (-3, -4, -7, -10, 2, 3, 6, 9), (-1, -2, -3, -10, 0, 1, 2, 9), (-4, -6, -8, -9, 3, 5, 7, 8),
        (-3, -5, -7, -9, 2, 4, 6, 8))

def _x4(v): return (v << 4) | v
def _x5(v): return (v << 3) | (v >> 2)
def _x6(v): return (v << 2) | (v >> 4)
def _x7(v): return (v << 1) | (v >> 6)

def _etc2_rgb_block(b):
    """8 byte blok ETC2 RGB8 -> 16 tuple (r,g,b), indeks y*4+x."""
    b0, b1, b2, b3, b4, b5, b6, b7 = b
    msb = (b4 << 8) | b5; lsb = (b6 << 8) | b7
    px = [None] * 16
    mode = 0                                           # 0 = ETC1 (individual/diff), 1 = T, 2 = H, 3 = planar
    if b3 & 2:
        r1 = b0 >> 3; g1 = b1 >> 3; bb1 = b2 >> 3
        dr = b0 & 7; dg = b1 & 7; db = b2 & 7
        dr -= 8 if dr > 3 else 0; dg -= 8 if dg > 3 else 0; db -= 8 if db > 3 else 0
        r2 = r1 + dr; g2 = g1 + dg; bb2 = bb1 + db
        if r2 < 0 or r2 > 31: mode = 1
        elif g2 < 0 or g2 > 31: mode = 2
        elif bb2 < 0 or bb2 > 31: mode = 3
    if mode == 0:
        if b3 & 2:
            c1 = (_x5(r1), _x5(g1), _x5(bb1)); c2 = (_x5(r2), _x5(g2), _x5(bb2))
        else:
            c1 = ((b0 >> 4) * 17, (b1 >> 4) * 17, (b2 >> 4) * 17)
            c2 = ((b0 & 15) * 17, (b1 & 15) * 17, (b2 & 15) * 17)
        t1 = _T[(b3 >> 5) & 7]; t2 = _T[(b3 >> 2) & 7]; flip = b3 & 1
        for y in range(4):
            for x in range(4):
                k = x * 4 + y
                idx = (((msb >> k) & 1) << 1) | ((lsb >> k) & 1)
                second = (y >= 2) if flip else (x >= 2)
                c = c2 if second else c1; t = t2 if second else t1
                m = (t[0], t[1], -t[0], -t[1])[idx]
                px[y * 4 + x] = (_CLT[c[0] + m + 256], _CLT[c[1] + m + 256], _CLT[c[2] + m + 256])
        return px
    if mode == 3:                                      # planar
        ro = (b0 >> 1) & 0x3f
        go = ((b0 & 1) << 6) | ((b1 >> 1) & 0x3f)
        bo = ((b1 & 1) << 5) | (b2 & 0x18) | ((b2 & 3) << 1) | (b3 >> 7)
        rh = ((b3 & 0x7c) >> 1) | (b3 & 1)
        gh = b4 >> 1
        bh = ((b4 & 1) << 5) | (b5 >> 3)
        rv = ((b5 & 7) << 3) | (b6 >> 5)
        gv = ((b6 & 0x1f) << 2) | (b7 >> 6)
        bv = b7 & 0x3f
        ro, go, bo = _x6(ro), _x7(go), _x6(bo); rh, gh, bh = _x6(rh), _x7(gh), _x6(bh); rv, gv, bv = _x6(rv), _x7(gv), _x6(bv)
        for y in range(4):
            for x in range(4):
                px[y * 4 + x] = (_c((x * (rh - ro) + y * (rv - ro) + 4 * ro + 2) >> 2),
                                 _c((x * (gh - go) + y * (gv - go) + 4 * go + 2) >> 2),
                                 _c((x * (bh - bo) + y * (bv - bo) + 4 * bo + 2) >> 2))
        return px
    if mode == 1:                                      # T
        c0 = (_x4(((b0 >> 3) & 3) << 2 | (b0 & 3)), _x4(b1 >> 4), _x4(b1 & 15))
        c1 = (_x4(b2 >> 4), _x4(b2 & 15), _x4(b3 >> 4))
        d = _DIST[(((b3 >> 2) & 3) << 1) | (b3 & 1)]
        paint = (c0, tuple(_c(v + d) for v in c1), c1, tuple(_c(v - d) for v in c1))
    else:                                              # H
        n0 = ((b0 >> 3) & 15, ((b0 & 7) << 1) | ((b1 >> 4) & 1), (b1 & 8) | ((b1 & 3) << 1) | (b2 >> 7))
        n1 = ((b2 >> 3) & 15, ((b2 & 7) << 1) | (b3 >> 7), (b3 >> 3) & 15)
        di = (b3 & 4) | ((b3 & 1) << 1)
        if (n0[0] << 8 | n0[1] << 4 | n0[2]) >= (n1[0] << 8 | n1[1] << 4 | n1[2]): di |= 1
        d = _DIST[di]
        c0 = tuple(_x4(v) for v in n0); c1 = tuple(_x4(v) for v in n1)
        paint = (tuple(_c(v + d) for v in c0), tuple(_c(v - d) for v in c0),
                 tuple(_c(v + d) for v in c1), tuple(_c(v - d) for v in c1))
    for y in range(4):
        for x in range(4):
            k = x * 4 + y
            px[y * 4 + x] = paint[(((msb >> k) & 1) << 1) | ((lsb >> k) & 1)]
    return px

def _eac_alpha_block(b):
    """8 byte blok EAC alpha -> 16 nilai, indeks y*4+x."""
    base = b[0]; mult = b[1] >> 4; tbl = _EAC[b[1] & 15]
    bits = int.from_bytes(b[2:8], 'big')
    out = [0] * 16
    for p in range(16):                                # p = x*4+y
        v = base + tbl[(bits >> (45 - 3 * p)) & 7] * mult
        out[(p & 3) * 4 + (p >> 2)] = 0 if v < 0 else 255 if v > 255 else v
    return out

def decode_etc2(data, w, h, alpha8):
    """ETC2 RGB8 (alpha8=False, blok 8 byte) atau ETC2 RGBA8 (alpha8=True, blok 16 byte) -> RGBA32."""
    bw = (w + 3) // 4; bh = (h + 3) // 4; bs = 16 if alpha8 else 8
    out = bytearray(w * h * 4); pos = 0
    for by in range(bh):
        for bx in range(bw):
            blk = data[pos:pos + bs]; pos += bs
            if alpha8:
                al = _eac_alpha_block(blk[:8]); px = _etc2_rgb_block(blk[8:])
            else:
                al = None; px = _etc2_rgb_block(blk)
            for y in range(4):
                py = by * 4 + y
                if py >= h: break
                for x in range(4):
                    qx = bx * 4 + x
                    if qx >= w: break
                    c = px[y * 4 + x]; o = (py * w + qx) * 4
                    out[o] = c[0]; out[o + 1] = c[1]; out[o + 2] = c[2]
                    out[o + 3] = al[y * 4 + x] if al else 255
    return bytes(out)

# ---------------------------------------------------------------- ASTC LDR decoder (pure Python)
_ASTC_RANGES = (2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24, 32, 40, 48, 64, 80, 96, 128, 160, 192, 256)
def _astc_q(r):
    """range -> (trits, quints, extra bits n)"""
    if r % 3 == 0 and (r // 3) & (r // 3 - 1) == 0: return 1, 0, (r // 3).bit_length() - 1
    if r % 5 == 0 and (r // 5) & (r // 5 - 1) == 0: return 0, 1, (r // 5).bit_length() - 1
    return 0, 0, r.bit_length() - 1
_ASTC_Q = {r: _astc_q(r) for r in _ASTC_RANGES}
def _ise_bits(cnt, r):
    t, q, n = _ASTC_Q[r]
    return n * cnt + ((8 * cnt + 4) // 5 if t else 0) + ((7 * cnt + 2) // 3 if q else 0)

def _trit5(T):
    if (T >> 2) & 7 == 7:
        C = (((T >> 5) & 7) << 2) | (T & 3); t4 = t3 = 2
    else:
        C = T & 31
        if (T >> 5) & 3 == 3: t4 = 2; t3 = (T >> 7) & 1
        else: t4 = (T >> 7) & 1; t3 = (T >> 5) & 3
    if C & 3 == 3:
        t2 = 2; t1 = (C >> 4) & 1; c3 = (C >> 3) & 1; t0 = (c3 << 1) | (((C >> 2) & 1) & (1 - c3))
    elif (C >> 2) & 3 == 3:
        t2 = 2; t1 = 2; t0 = C & 3
    else:
        t2 = (C >> 4) & 1; t1 = (C >> 2) & 3; c1 = (C >> 1) & 1; t0 = (c1 << 1) | ((C & 1) & (1 - c1))
    return (t0, t1, t2, t3, t4)
_TRIT = [_trit5(i) for i in range(256)]
def _quint3(Q):
    if (Q >> 1) & 3 == 3 and (Q >> 5) & 3 == 0:
        q2 = ((Q & 1) << 2) | ((((Q >> 4) & 1) & (1 - (Q & 1))) << 1) | (((Q >> 3) & 1) & (1 - (Q & 1)))
        return (4, 4, q2)
    if (Q >> 1) & 3 == 3:
        q2 = 4; C = (((Q >> 3) & 3) << 3) | ((3 - ((Q >> 5) & 3)) << 1) | (Q & 1)
    else:
        q2 = (Q >> 5) & 3; C = Q & 31
    if C & 7 == 5: q1 = 4; q0 = (C >> 3) & 3
    else: q1 = (C >> 3) & 3; q0 = C & 7
    return (q0, q1, q2)
_QUINT = [_quint3(i) for i in range(128)]

def _ise_decode(v, cnt, r):
    """-> list of (d, m): d = trit/quint value (0 kalau tidak ada), m = bit rendah"""
    t, q, n = _ASTC_Q[r]; mk = (1 << n) - 1; out = []; pos = 0
    if t:
        while len(out) < cnt:
            ms = []; T = 0
            m = (v >> pos) & mk; pos += n; ms.append(m); T = (v >> pos) & 3; pos += 2
            m = (v >> pos) & mk; pos += n; ms.append(m); T |= ((v >> pos) & 3) << 2; pos += 2
            m = (v >> pos) & mk; pos += n; ms.append(m); T |= ((v >> pos) & 1) << 4; pos += 1
            m = (v >> pos) & mk; pos += n; ms.append(m); T |= ((v >> pos) & 3) << 5; pos += 2
            m = (v >> pos) & mk; pos += n; ms.append(m); T |= ((v >> pos) & 1) << 7; pos += 1
            tt = _TRIT[T]
            for i in range(5): out.append((tt[i], ms[i]))
    elif q:
        while len(out) < cnt:
            ms = []
            m = (v >> pos) & mk; pos += n; ms.append(m); Q = (v >> pos) & 7; pos += 3
            m = (v >> pos) & mk; pos += n; ms.append(m); Q |= ((v >> pos) & 3) << 3; pos += 2
            m = (v >> pos) & mk; pos += n; ms.append(m); Q |= ((v >> pos) & 3) << 5; pos += 2
            qq = _QUINT[Q]
            for i in range(3): out.append((qq[i], ms[i]))
    else:
        for i in range(cnt):
            out.append((0, (v >> pos) & mk)); pos += n
    return out[:cnt]

def _bpat(pat, m):
    v = 0
    for ch in pat:
        v <<= 1
        if ch != '0': v |= (m >> (ord(ch) - 97)) & 1
    return v
_CCT = {1: (204, '000000000'), 2: (93, 'b000b0bb0'), 3: (44, 'cb000cbcb'), 4: (22, 'dcb000dcb'), 5: (11, 'edcb000ed'), 6: (5, 'fedcb000f')}
_CCQ = {1: (113, '000000000'), 2: (54, 'b0000bb00'), 3: (26, 'cb000cbcb'), 4: (13, 'dcb000dcb'), 5: (6, 'edcb000ed')}
_CWT = {1: (50, '0000000'), 2: (23, 'b000b0b'), 3: (11, 'cb000cb')}
_CWQ = {1: (28, '0000000'), 2: (13, 'b0000b0')}
def _unq_col(dm, r):
    t, q, n = _ASTC_Q[r]; d, m = dm
    if not t and not q:
        if n == 8: return m
        res = 0; sh = 8 - n
        while sh > -n:
            res |= (m << sh) if sh >= 0 else (m >> -sh); sh -= n
        return res & 255
    C, p = (_CCT if t else _CCQ)[n]
    A = 0x1FF if m & 1 else 0
    T = (d * C + _bpat(p, m)) ^ A
    return (A & 0x80) | (T >> 2)
def _unq_wt(dm, r):
    t, q, n = _ASTC_Q[r]; d, m = dm
    if not t and not q:
        if n == 1: v = 63 * m
        elif n == 2: v = m * 21
        elif n == 3: v = m * 9
        elif n == 4: v = (m << 2) | (m >> 2)
        elif n == 5: v = (m << 1) | (m >> 4)
        else: v = m
    elif n == 0:
        v = (0, 32, 63)[d] if t else (0, 16, 32, 47, 63)[d]
    else:
        C, p = (_CWT if t else _CWQ)[n]
        A = 0x7F if m & 1 else 0
        T = (d * C + _bpat(p, m)) ^ A
        v = (A & 0x20) | (T >> 2)
    return v + 1 if v > 32 else v

def _hash52(p):
    M = 0xFFFFFFFF
    p ^= p >> 15; p = (p * 0xEEDE0891) & M
    p ^= p >> 5; p = (p + (p << 16)) & M
    p ^= p >> 7; p ^= p >> 3; p = (p ^ (p << 6)) & M; p ^= p >> 17
    return p
_PART_CACHE = {}
def _partition_map(seed, pc, bx, by):
    key = (seed, pc, bx, by); r = _PART_CACHE.get(key)
    if r is not None: return r
    small = bx * by < 31
    sd = seed + (pc - 1) * 1024; rnum = _hash52(sd)
    s = [(rnum >> (4 * i)) & 15 for i in range(8)]
    s += [(rnum >> 18) & 15, (rnum >> 22) & 15, (rnum >> 26) & 15, ((rnum >> 30) | (rnum << 2)) & 15]
    s = [x * x for x in s]
    if sd & 1:
        sh1 = 4 if sd & 2 else 5; sh2 = 6 if pc == 3 else 5
    else:
        sh1 = 6 if pc == 3 else 5; sh2 = 4 if sd & 2 else 5
    sh3 = sh1 if sd & 0x10 else sh2
    s[0] >>= sh1; s[1] >>= sh2; s[2] >>= sh1; s[3] >>= sh2; s[4] >>= sh1; s[5] >>= sh2; s[6] >>= sh1; s[7] >>= sh2
    s[8] >>= sh3; s[9] >>= sh3; s[10] >>= sh3; s[11] >>= sh3
    res = []
    for y in range(by):
        for x in range(bx):
            xx = x << 1 if small else x; yy = y << 1 if small else y
            a = (s[0] * xx + s[1] * yy + (rnum >> 14)) & 63
            b = (s[2] * xx + s[3] * yy + (rnum >> 10)) & 63
            c = (s[4] * xx + s[5] * yy + (rnum >> 6)) & 63
            d = (s[6] * xx + s[7] * yy + (rnum >> 2)) & 63
            if pc < 4: d = 0
            if pc < 3: c = 0
            if a >= b and a >= c and a >= d: res.append(0)
            elif b >= c and b >= d: res.append(1)
            elif c >= d: res.append(2)
            else: res.append(3)
    _PART_CACHE[key] = res
    return res

def _bts(a, b):
    b >>= 1; b |= a & 0x80; a >>= 1; a &= 0x3F
    if a & 0x20: a -= 0x40
    return a, b
def _cl(x): return 0 if x < 0 else (255 if x > 255 else x)
def _bc(r, g, b, a): return ((r + b) >> 1, (g + b) >> 1, b, a)

def _endpoints(cem, v):
    """-> (e0, e1) masing-masing (r,g,b,a); None kalau mode HDR"""
    if cem == 0: return (v[0], v[0], v[0], 255), (v[1], v[1], v[1], 255)
    if cem == 1:
        l0 = (v[0] >> 2) | (v[1] & 0xC0); l1 = min(255, l0 + (v[1] & 0x3F))
        return (l0, l0, l0, 255), (l1, l1, l1, 255)
    if cem == 4: return (v[0], v[0], v[0], v[2]), (v[1], v[1], v[1], v[3])
    if cem == 5:
        v1, v0 = _bts(v[1], v[0]); v3, v2 = _bts(v[3], v[2])
        return (v0, v0, v0, v2), (_cl(v0 + v1),) * 3 + (_cl(v2 + v3),)
    if cem == 6:
        s = v[3]; return (v[0] * s >> 8, v[1] * s >> 8, v[2] * s >> 8, 255), (v[0], v[1], v[2], 255)
    if cem == 10:
        s = v[3]; return (v[0] * s >> 8, v[1] * s >> 8, v[2] * s >> 8, v[4]), (v[0], v[1], v[2], v[5])
    if cem in (8, 12):
        a0, a1 = (v[6], v[7]) if cem == 12 else (255, 255)
        e0 = (v[0], v[2], v[4], a0); e1 = (v[1], v[3], v[5], a1)
        if v[1] + v[3] + v[5] >= v[0] + v[2] + v[4]: return e0, e1
        return _bc(v[1], v[3], v[5], a1), _bc(v[0], v[2], v[4], a0)
    if cem in (9, 13):
        v1, v0 = _bts(v[1], v[0]); v3, v2 = _bts(v[3], v[2]); v5, v4 = _bts(v[5], v[4])
        a0 = a1 = 255
        if cem == 13:
            v7, v6 = _bts(v[7], v[6]); a0 = v6; a1 = _cl(v6 + v7)
        b0 = (v0, v2, v4, a0); b1 = (v0 + v1, v2 + v3, v4 + v5, a1)
        if v1 + v3 + v5 < 0: b0, b1 = _bc(*b1), _bc(*b0)
        return tuple(_cl(x) for x in b0), tuple(_cl(x) for x in b1)
    return None

_INFILL = {}
def _infill(bx, by, nx, ny):
    key = (bx, by, nx, ny); r = _INFILL.get(key)
    if r is not None: return r
    ds = (1024 + bx // 2) // (bx - 1) if bx > 1 else 0; dt = (1024 + by // 2) // (by - 1) if by > 1 else 0
    res = []
    for t in range(by):
        for s in range(bx):
            gs = (ds * s * (nx - 1) + 32) >> 6; gt = (dt * t * (ny - 1) + 32) >> 6
            js, fs, jt, ft = gs >> 4, gs & 15, gt >> 4, gt & 15
            w11 = (fs * ft + 8) >> 4; w10 = ft - w11; w01 = fs - w11; w00 = 16 - fs - ft + w11
            v0 = js + jt * nx
            res.append((v0, min(v0 + 1, nx * ny - 1), min(v0 + nx, nx * ny - 1), min(v0 + nx + 1, nx * ny - 1), w00, w01, w10, w11))
    _INFILL[key] = res
    return res

_BAD = (255, 0, 255, 255)
_WQ = (2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24, 32)
def _astc_block(blk, bx, by):
    """16 byte -> list (bx*by) of (r,g,b,a)"""
    bits = int.from_bytes(blk, 'little'); n = bx * by
    mode = bits & 0x7FF
    if (bits & 0x1FF) == 0x1FC:                                 # void extent
        if bits & 0x200: return [_BAD] * n
        c = ((bits >> 72) & 255, (bits >> 88) & 255, (bits >> 104) & 255, (bits >> 120) & 255)
        return [c] * n
    bm = mode; base_q = (bm >> 4) & 1; H = (bm >> 9) & 1; D = (bm >> 10) & 1; A = (bm >> 5) & 3
    if bm & 3:
        base_q |= (bm & 3) << 1; B = (bm >> 7) & 3; k = (bm >> 2) & 3
        if k == 0: X, Y = B + 4, A + 2
        elif k == 1: X, Y = B + 8, A + 2
        elif k == 2: X, Y = A + 2, B + 8
        else:
            B &= 1
            if bm & 0x100: X, Y = B + 2, A + 2
            else: X, Y = A + 2, B + 6
    else:
        k = (bm >> 2) & 3; base_q |= k << 1
        if k == 0: return [_BAD] * n
        B = (bm >> 9) & 3; k2 = (bm >> 7) & 3
        if k2 == 0: X, Y = 12, A + 2
        elif k2 == 1: X, Y = A + 2, 12
        elif k2 == 2: X, Y = A + 6, B + 6; D = 0; H = 0
        else:
            if A == 0: X, Y = 6, 10
            elif A == 1: X, Y = 10, 6
            else: return [_BAD] * n
    wr = _WQ[(base_q - 2) + 6 * H] if 0 <= (base_q - 2) + 6 * H < 12 else None
    if wr is None or X > bx or Y > by: return [_BAD] * n
    nw = X * Y * (1 + D)
    if nw > 64: return [_BAD] * n
    wbits = _ise_bits(nw, wr)
    if wbits < 24 or wbits > 96: return [_BAD] * n
    pc = ((bits >> 11) & 3) + 1
    if D and pc == 4: return [_BAD] * n
    if pc == 1:
        cems = [(bits >> 13) & 15]; cfg = 17; hi = 0
    else:
        base = (bits >> 23) & 3
        if base == 0:
            cems = [(bits >> 25) & 15] * pc; cfg = 29; hi = 0
        else:
            hi = 3 * pc - 4
            et = ((bits >> 23) & 63) | (((bits >> (128 - wbits - hi)) & ((1 << hi) - 1)) << 6)
            bc = (et & 3) - 1; cems = []
            for i in range(pc):
                cls = bc + ((et >> (2 + i)) & 1)
                cems.append(cls * 4 + ((et >> (2 + pc + 2 * i)) & 3))
            cfg = 29
    ccs = 0; dp_bits = 0
    if D:
        dp_bits = 2; ccs = (bits >> (128 - wbits - hi - 2)) & 3
    nvals = sum((c >> 2) * 2 + 2 for c in cems)
    avail = 128 - wbits - hi - dp_bits - cfg
    cr = None
    for r in reversed(_ASTC_RANGES):
        if _ise_bits(nvals, r) <= avail: cr = r; break
    if cr is None or nvals > 18: return [_BAD] * n
    cvals = _ise_decode((bits >> cfg) & ((1 << _ise_bits(nvals, cr)) - 1), nvals, cr)
    cvals = [_unq_col(x, cr) for x in cvals]
    eps = []; p = 0
    for c in cems:
        k = (c >> 2) * 2 + 2
        e = _endpoints(c, cvals[p:p + k]); p += k
        if e is None: return [_BAD] * n
        eps.append(e)
    rev = int(format(bits, '0128b')[::-1], 2)
    wv = _ise_decode(rev & ((1 << wbits) - 1), nw, wr)
    wv = [_unq_wt(x, wr) for x in wv]
    if D: w0 = wv[0::2]; w1 = wv[1::2]
    else: w0 = wv; w1 = None
    inf = _infill(bx, by, X, Y)
    pm = _partition_map((bits >> 13) & 1023, pc, bx, by) if pc > 1 else None
    out = []
    for i in range(n):
        a, b, c, d, f00, f01, f10, f11 = inf[i]
        wt0 = (w0[a] * f00 + w0[b] * f01 + w0[c] * f10 + w0[d] * f11 + 8) >> 4
        if w1 is not None: wt1 = (w1[a] * f00 + w1[b] * f01 + w1[c] * f10 + w1[d] * f11 + 8) >> 4
        e0, e1 = eps[pm[i] if pm else 0]
        px = []
        for ch in range(4):
            w = wt1 if (w1 is not None and ch == ccs) else wt0
            px.append(((e0[ch] * 257) * (64 - w) + (e1[ch] * 257) * w + 32 >> 6) >> 8)
        out.append(tuple(px))
    return out

def decode_astc(data, w, h, bx, by):
    nbx = (w + bx - 1) // bx; nby = (h + by - 1) // by
    o = bytearray(w * h * 4); row = w * 4
    for byi in range(nby):
        for bxi in range(nbx):
            off = (byi * nbx + bxi) * 16
            px = _astc_block(data[off:off + 16], bx, by)
            x0 = bxi * bx; y0 = byi * by; ww = min(bx, w - x0)
            for yy in range(min(by, h - y0)):
                base = (y0 + yy) * row + x0 * 4; k = yy * bx
                for xx in range(ww):
                    o[base + xx * 4:base + xx * 4 + 4] = bytes(px[k + xx])
    return bytes(o)

_ASTC_BD = {48: 4, 49: 5, 50: 6, 51: 8, 52: 10, 53: 12, 54: 4, 55: 5, 56: 6, 57: 8, 58: 10, 59: 12}
ASTC_KEEP = os.environ.get('ASTC_KEEP', '') == '1'      # ASTC_KEEP=1 -> tekstur ASTC dibiarkan (tidak diubah ke RGBA32)

_TEX_CACHE = {}; _TEX_CACHE_SZ = [0]
def to_rgba(fmt, data, w, h):
    """Dengan cache: texture yang sama persis (sering ada di banyak bundle satu mod) cuma di-decode sekali."""
    if fmt in (34, 45, 47) or 48 <= fmt <= 59:
        import hashlib
        key = (fmt, w, h, hashlib.md5(data).digest())
        r = _TEX_CACHE.get(key)
        if r is not None: return r
        r = _to_rgba(fmt, data, w, h)
        if _TEX_CACHE_SZ[0] + len(r) < 96 * 1048576:
            _TEX_CACHE[key] = r; _TEX_CACHE_SZ[0] += len(r)
        return r
    return _to_rgba(fmt, data, w, h)

def _to_rgba(fmt, data, w, h):
    if fmt == 4: return data[:w * h * 4]
    if fmt == 3:
        o = bytearray(w * h * 4)
        o[0::4] = data[0:w * h * 3:3]; o[1::4] = data[1:w * h * 3:3]; o[2::4] = data[2:w * h * 3:3]
        o[3::4] = b'\xff' * (w * h); return bytes(o)
    if fmt == 34: return decode_etc1(data, w, h)
    if 48 <= fmt <= 59:
        bd = _ASTC_BD[fmt]; return decode_astc(data, w, h, bd, bd)
    if fmt == 45: return decode_etc2(data, w, h, False)
    if fmt == 47: return decode_etc2(data, w, h, True)
    n = w * h
    if fmt == 1:                                       # Alpha8 -> RGBA (putih + alpha)
        o = bytearray(n * 4); o[0::4] = b'\xff' * n; o[1::4] = b'\xff' * n; o[2::4] = b'\xff' * n; o[3::4] = data[:n]
        return bytes(o)
    if fmt == 63:                                      # R8 -> RGBA (R, 0, 0, 255)
        o = bytearray(n * 4); o[0::4] = data[:n]; o[3::4] = b'\xff' * n
        return bytes(o)
    if fmt == 14:                                      # BGRA32 -> RGBA32
        d = data[:n * 4]; o = bytearray(n * 4)
        o[0::4] = d[2::4]; o[1::4] = d[1::4]; o[2::4] = d[0::4]; o[3::4] = d[3::4]
        return bytes(o)
    if fmt in (2, 7, 13):                              # ARGB4444 / RGB565 / RGBA4444 (16-bit little endian)
        o = bytearray(n * 4)
        for i in range(n):
            v = data[2 * i] | (data[2 * i + 1] << 8)
            if fmt == 7:
                r, g, b_, a = (v >> 11) & 31, (v >> 5) & 63, v & 31, 255
                r, g, b_ = (r << 3) | (r >> 2), (g << 2) | (g >> 4), (b_ << 3) | (b_ >> 2)
            else:
                c = [(v >> 12) & 15, (v >> 8) & 15, (v >> 4) & 15, v & 15]
                c = [x * 17 for x in c]
                if fmt == 2: a, r, g, b_ = c           # A R G B
                else: r, g, b_, a = c                  # R G B A
            o[4 * i:4 * i + 4] = bytes((r, g, b_, a))
        return bytes(o)
    if fmt == 5:                                       # ARGB32 (urutan byte A,R,G,B) -> RGBA32
        d = data[:w * h * 4]; o = bytearray(w * h * 4)
        o[0::4] = d[1::4]; o[1::4] = d[2::4]; o[2::4] = d[3::4]; o[3::4] = d[0::4]
        return bytes(o)
    # optional fallback (UNTESTED): texture2ddecoder, returns BGRA
    try:
        import texture2ddecoder as t
    except ImportError:
        raise SystemExit("Format texture %d belum didukung dan texture2ddecoder tidak ada "
                         "(pip install texture2ddecoder)" % fmt)
    fn = {45: t.decode_etc2, 46: t.decode_etc2a1, 47: t.decode_etc2a8,
          10: t.decode_bc1, 12: t.decode_bc3}.get(fmt)
    if fn is None and 48 <= fmt <= 59:
        bd = {48: 4, 49: 5, 50: 6, 51: 8, 52: 10, 53: 12, 54: 4, 55: 5, 56: 6, 57: 8, 58: 10, 59: 12}[fmt]
        bgra = t.decode_astc(data, w, h, bd, bd)
    elif fn is None:
        raise SystemExit("Format texture %d belum didukung" % fmt)
    else:
        bgra = fn(data, w, h)
    o = bytearray(bgra); o[0::4], o[2::4] = bgra[2::4], bgra[0::4]
    return bytes(o)

def mip0_size(fmt, w, h):
    if 48 <= fmt <= 59:
        bd = _ASTC_BD[fmt]; return ((w + bd - 1) // bd) * ((h + bd - 1) // bd) * 16
    blk = lambda bs: ((w + 3) // 4) * ((h + 3) // 4) * bs
    return {4: w * h * 4, 5: w * h * 4, 14: w * h * 4, 3: w * h * 3, 1: w * h, 63: w * h, 2: w * h * 2, 7: w * h * 2, 13: w * h * 2, 34: blk(8), 45: blk(8), 46: blk(8), 47: blk(16), 10: blk(8), 12: blk(16)}.get(
        fmt) or ((w + 3) // 4) * ((h + 3) // 4) * 16

def _legacy_tex(unity):
    """Unity < 2018.2 (mis. 2017.4): Texture2D belum punya m_StreamingMipmaps + prioritas -> field berikutnya maju 4 byte."""
    try:
        y, mi = [int(x) for x in str(unity).split('.')[:2]]
        return y < 2018 or (y == 2018 and mi < 2)
    except Exception:
        return False

def convert_texture(b, resS, unity='2019.4.33f1'):
    """Texture2D / Cubemap. Returns (name,w,h,fmt,newbytes or None). None = leave object untouched (ASTC)."""
    n, = struct.unpack('<I', b[:4]); name = b[4:4 + n].decode('utf8', 'replace')
    p0 = (4 + n + 3) // 4 * 4
    d = 4 if _legacy_tex(unity) else 0
    w, h, cis, fmt, mips = struct.unpack('<iiiii', b[p0 + 8:p0 + 28])
    faces, = struct.unpack('<i', b[p0 + 36 - d:p0 + 40 - d])  # m_ImageCount (6 for Cubemap)
    if 48 <= fmt <= 59 and ASTC_KEEP:                          # ASTC dibiarkan kalau ASTC_KEEP=1
        return name, w, h, fmt, None
    isz, = struct.unpack('<I', b[p0 + 76 - d:p0 + 80 - d])
    if isz > 0:
        raw = b[p0 + 80 - d:p0 + 80 - d + isz]
        q = (p0 + 80 - d + isz + 3) // 4 * 4
        so, ss, pl = struct.unpack('<III', b[q:q + 12]); tail_start = (q + 12 + pl + 3) // 4 * 4
    else:
        so, ss, pl = struct.unpack('<III', b[p0 + 80 - d:p0 + 92 - d])
        path = b[p0 + 92 - d:p0 + 92 - d + pl].decode().split('/')[-1].lower()
        src = next((v for k, v in resS.items() if k.lower() == path), None)
        if src is None: raise SystemExit("resS '%s' untuk texture '%s' tidak ketemu" % (path, name))
        raw = src[so:so + ss]; tail_start = (p0 + 92 - d + pl + 3) // 4 * 4
    tail = b[tail_start:]                                      # e.g. Cubemap m_SourceTextures
    fs = mip0_size(fmt, w, h)
    if faces > 1:
        # Cubemap dengan banyak mip: data tersimpan per sisi (face), tiap sisi berisi rantai mip0..mipN.
        # Yang dipakai iOS cukup mip0 tiap sisi -> hasilnya 1 mip RGBA32 (sama seperti kasus mips == 1).
        chain = sum(mip0_size(fmt, max(w >> i, 1), max(h >> i, 1)) for i in range(max(mips, 1)))
        if mips <= 1: stride = fs
        elif len(raw) == faces * chain: stride = chain
        else: raise SystemExit("Cubemap '%s' punya %d mip dengan ukuran data tak terduga (%d byte, harusnya %d)" % (name, mips, len(raw), faces * chain))
        rgba = b''.join(to_rgba(fmt, raw[i * stride:i * stride + fs], w, h) for i in range(faces))
    else:
        rgba = to_rgba(fmt, raw[:fs], w, h)
    new = (b[:p0 + 16] + struct.pack('<iii', len(rgba), 4, 1) + b[p0 + 28:p0 + 76 - d]
           + struct.pack('<I', len(rgba)) + rgba + b'\0' * ((4 - len(rgba) % 4) % 4) + b'\0' * 12 + tail)
    return name, w, h, fmt, new

def ext_cab(e):
    """CAB name of an external entry (None for 'library/unity default resources')."""
    path = e[21:-1].decode('utf8', 'replace')
    return path.split('/')[-1].lower() if path.startswith('archive:') else None

def make_ext(cab):
    return bytes(21) + ('archive:/%s/%s' % (cab, cab)).encode() + b'\0'

# ------------------------------------------------- shader buatan mod (tanpa Metal)
# Mod Android kadang membawa Shader sendiri di dalam bundle. Shader itu hanya berisi program GLES3/Vulkan,
# jadi di iOS (Metal) hasilnya PINK. Material yang memakainya dialihkan ke shader bawaan game iOS.
SV_IOS_CAB = 'cab-c51a95c1f896c430e497cc777a3c7df1'            # ShaderVariants iOS
SV_IOS_DEP = 'assets/streamingassets/art/ios/shadervariants.unity3d'
HERO_FALLBACK_PID = -6906728255754866884     # shader karakter hero (dipakai material skin hero di iOS)
FX_FALLBACK_PID = -1512467570639130089       # MLBBBuiltin/Legacy Shaders/Particles/Alpha Blended Premultiply

def _shader_platforms(dd):
    """Kumpulkan id platform kompilasi (mis. 9=GLES3, 14=Metal, 18=Vulkan) yang ada di data Shader."""
    found = set()
    n = len(dd)
    for p0 in range(0, n - 12, 4):
        k = struct.unpack_from('<I', dd, p0)[0]
        if 1 <= k <= 6 and p0 + 8 + 4 * k <= n:
            vals = [struct.unpack_from('<I', dd, p0 + 4 + 4 * i)[0] for i in range(k)]
            if all(1 <= v <= 40 for v in vals) and len(set(vals)) == k and struct.unpack_from('<I', dd, p0 + 4 + 4 * k)[0] == k:
                found.update(vals)
    return found

def nometal_shader_kind(dd):
    """None kalau shader aman buat iOS (ada Metal / tidak terbaca); 'hero' atau 'fx' kalau tidak ada Metal."""
    plat = _shader_platforms(dd)
    if not plat or 14 in plat: return None
    if any(t in dd for t in (b'_HeroHeight', b'_OutlineWidth', b'_Aura', b'_ShadowColor')): return 'hero'
    return 'fx'

# ------------------------------------------------------------------ main

# ---- referensi bundle iOS asli (opsional): dipakai buat external yang nggak dikenal, mis. bundle hero dasar (hero_xxx.unity3d)
def _ref_dir(): return os.environ.get('IOS_REF') or os.path.join(os.environ.get('IN_DIR', '/sdcard/androscript'), 'iosref')
_REF_CACHE = {}
def _ref_info(path):
    """(nama CAB lowercase, frozenset pathID) dari satu bundle iOS asli; None kalau gagal dibaca."""
    if path in _REF_CACHE: return _REF_CACHE[path]
    r = None
    try:
        _u, fl = read_bundle(path)
        for n_, c_, f_ in fl:
            if n_.endswith('.resS') or n_.endswith('.resource') or not _looks_ser(c_): continue
            sf_ = SF(c_); r = (n_.lower(), frozenset(o[0] for o in sf_.objs)); break
    except BaseException: r = None
    _REF_CACHE[path] = r
    return r

def _ref_candidates(dep_names):
    import glob
    out = []
    if os.path.isdir(_ref_dir()):
        for root_, _d, fs_ in os.walk(_ref_dir()):
            out += [os.path.join(root_, f_) for f_ in fs_ if f_.lower().endswith('.unity3d')]
    for dn in dep_names:
        b_ = os.path.basename(dn)
        if not b_.lower().endswith('.unity3d') or b_.lower().startswith(('shadervariants', 'basedepend')): continue
        out += glob.glob('/var/mobile/Containers/Data/Application/*/Documents/dragon2017/assets/Art/ios/*/' + b_)
    seen = set(); res = []
    for x in out:
        if x not in seen: seen.add(x); res.append(x)
    return res

def ref_match(pids, dep_names):
    """Cari CAB di bundle iOS asli (folder iosref / game di iPhone) yang memuat SEMUA pathID. Return (cab, None) atau (None, alasan)."""
    if len(pids) < 2: return None, 'referensi objek terlalu sedikit buat dicocokkan aman'
    cand = _ref_candidates(dep_names)
    if not cand: return None, 'tidak ada file iOS referensi (taruh hero_xxx.unity3d dari game iOS di folder %s)' % _ref_dir()
    hit = []
    for pth in cand:
        inf = _ref_info(pth)
        if inf and all(p in inf[1] for p in pids): hit.append((inf[0], pth))
    if len(hit) == 1: return hit[0][0], os.path.basename(hit[0][1])
    if not hit: return None, 'file iOS referensi ada (%d) tapi tidak ada yang memuat semua %d objek' % (len(cand), len(pids))
    return None, 'ambigu: cocok ke %d file referensi' % len(hit)


_SEEN_CABS = set()
def _uniq_cab(newfiles, tag, force=None):
    """Dua bundle dengan nama CAB sama nggak bisa dimuat bareng di Unity (yang kedua gagal load -> loading nyangkut).
    Bundle iOS asli nggak pernah kembar, jadi CAB yang sudah dipakai file lain di zip ini diganti yang baru (panjang sama, aman)."""
    import hashlib
    for i, (n, c, f) in enumerate(list(newfiles)):
        if n.endswith('.resS') or not n.lower().startswith('cab-') or not _looks_ser(c): continue
        key = n.lower()
        if force is None:
            if key not in _SEEN_CABS:
                _SEEN_CABS.add(key); continue
        elif not force:
            continue
        new = 'CAB-' + hashlib.md5((key + '|' + tag).encode()).hexdigest()
        while new.lower() in _SEEN_CABS: new = 'CAB-' + hashlib.md5(new.encode()).hexdigest()
        _SEEN_CABS.add(new.lower())
        ob, nb = n.encode(), new.encode()
        newfiles[:] = [((x.replace(n, new) if x.startswith(n) else x), y.replace(ob, nb) if len(ob) == len(nb) else y, z) for x, y, z in newfiles]
        print("  PERINGATAN CAB KEMBAR: %s sudah dipakai bundle lain di zip ini, diganti %s (Unity menolak 2 bundle dengan CAB sama)" % (n, new))
        break

def convert(inp, outp, abname=None, skip_ios=False, force_uniq=None):
    """Return 'converted', atau 'ios' kalau skip_ios=True dan bundle memang sudah iOS (output tidak ditulis)."""
    unity, files = read_bundle(inp)
    resS = {n: c for n, c, f in files if n.endswith('.resS')}
    if skip_ios:
        tg = [SF(c).target for n, c, f in files if n not in resS and _looks_ser(c)]
        if tg and all(t == IOS for t in tg):
            print("SKIP: bundle sudah iOS"); return 'ios'
    newfiles = []; refs_left = False
    for name, content, flags in files:
        if name in resS: continue
        if not _looks_ser(content):
            newfiles.append((name, content, flags)); continue
        sf = SF(content)
        print("[%s] Unity %s, platform=%d, %d objek" % (name, sf.unity, sf.target, len(sf.objs)))
        if sf.target != ANDROID:
            print("  PERINGATAN: ini bukan bundle Android (target=%d)" % sf.target)
        # ---- externals: Android shader bundle(s) -> iOS shader bundle(s), matched by CAB name
        cabs = [ext_cab(e) for e in sf.ext]
        print("  externals asli:", [c or 'default-res' for c in cabs])
        rename = {} if os.environ.get('NO_STATIC_MAP') == '1' else dict(CAB_RENAME)   # NO_STATIC_MAP=1: hanya buat tes auto-map
        if AUTO_MAP:
            ab_pre = {}; ab_deps_ = []
            for o in sf.objs:
                if o[3] == 142:
                    try:
                        ab_ = parse_ab(sf.data[o[0]])
                        ab_deps_ = list(ab_.get('deps') or [])
                        for f_, p_ in ab_['preload']:
                            if f_ > 0: ab_pre.setdefault(f_, set()).add(p_)
                    except Exception: pass
            for i_, c_ in enumerate(cabs):
                if c_ and c_ not in rename and c_ not in KNOWN_IOS_CABS:
                    tgt_, why_ = auto_match(ab_pre.get(i_ + 1, set()))
                    if tgt_:
                        rename[c_] = tgt_
                        print("  AUTO-MAP: external %s tidak dikenal -> dicocokkan lewat pathID ke %s (%d objek, semua ada di bundle iOS itu)"
                              % (c_, tgt_, len(ab_pre[i_ + 1])))
                    else:
                        rc_, rw_ = ref_match(ab_pre.get(i_ + 1, set()), ab_deps_)
                        if rc_:
                            rename[c_] = rc_
                            print("  AUTO-MAP (file iOS asli %s): external %s -> %s (%d objek cocok semua)" % (rw_, c_, rc_, len(ab_pre[i_ + 1])))
                        else:
                            print("  CATATAN   auto-map gagal untuk %s: %s | referensi iOS: %s" % (c_, why_, rw_))
        ext = list(sf.ext); idx_map = {}
        for cab in cabs:
            if cab and cab not in rename and cab not in KNOWN_IOS_CABS:
                print("  CATATAN   EXTERNAL TIDAK DIKENAL %s: belum ada padanan iOS di script, dibiarkan (kemungkinan rusak di iOS)" % cab)
        for i, cab in enumerate(cabs):
            if cab in rename:
                tgt = rename[cab]
                if tgt in cabs:
                    print("  externals: %s sudah ada target iOS-nya, dilewati" % cab); continue
                ext[i] = ext[i][:21] + ('archive:/%s/%s' % (tgt, tgt)).encode() + b'\0'
                print("  externals: %s -> %s (diganti in place)" % (cab, tgt))
        for i, cab in enumerate(cabs):
            if cab in CAB_REMAP:
                tgt = CAB_REMAP[cab]
                cur = [ext_cab(e) for e in ext]
                if tgt not in cur:
                    ext.append(make_ext(tgt)); print("  externals: +%s (iOS)" % tgt)
                    cur.append(tgt)
                idx_map[i + 1] = cur.index(tgt) + 1
        # ---- shader buatan mod (tanpa Metal) di dalam bundle -> dialihkan ke shader bawaan iOS
        bad_sh = {}; sv_idx = None
        for pid_, st_, sz_, cid_, pos_ in sf.objs:
            if cid_ == 48:
                k_ = nometal_shader_kind(sf.data[pid_])
                if k_: bad_sh[pid_] = k_
        if bad_sh:
            cur_ = [ext_cab(e) for e in ext]
            if SV_IOS_CAB not in cur_:
                ext.append(make_ext(SV_IOS_CAB)); cur_.append(SV_IOS_CAB)
            sv_idx = cur_.index(SV_IOS_CAB) + 1
            print("  PERINGATAN SHADER BUATAN MOD: %d shader di dalam bundle ini hanya punya GLES/Vulkan (tanpa Metal), di iOS jadi PINK. "
                  "Material yang memakainya dialihkan ke shader bawaan game iOS." % len(bad_sh))
        newdata = {}
        for pid, st, sz, cid, pos in sf.objs:
            b = sf.data[pid]
            if cid in (28, 89):
                tname, w, h, fmt, nb = convert_texture(b, resS, sf.unity)
                kind = "Texture2D" if cid == 28 else "Cubemap  "
                if nb is None:
                    print("  %s %-28s %dx%d fmt %d (ASTC, dibiarkan)" % (kind, tname, w, h, fmt))
                else:
                    print("  %s %-28s %dx%d fmt %d -> RGBA32" % (kind, tname, w, h, fmt)); b = nb
            elif cid == 21:
                r = R(b); mname = r.st(); fo = r.p
                fid, spid = struct.unpack('<iq', b[fo:fo + 12])
                replaced = False
                if fid == 0 and spid in bad_sh and sv_idx:
                    kind_ = bad_sh[spid]; npid = HERO_FALLBACK_PID if kind_ == 'hero' else FX_FALLBACK_PID
                    if npid in SHADER_DB.get(SV_IOS_CAB, ()):
                        b = b[:fo] + struct.pack('<iq', sv_idx, npid) + b[fo + 12:]
                        replaced = True
                        print("  Material  %-34s shader buatan mod (%s) -> shader bawaan iOS pathID %d" % (mname, kind_, npid))
                    else:
                        print("  PERINGATAN Material %s: shader buatan mod, tapi shader pengganti tidak ditemukan di bundle iOS" % mname)
                if replaced: pass
                elif fid in idx_map:
                    b = b[:fo] + struct.pack('<i', idx_map[fid]) + b[fo + 4:]
                    print("  Material  %-34s shader fileID %d -> %d" % (mname, fid, idx_map[fid]))
                elif fid > 0 and fid <= len(cabs) and cabs[fid - 1] is not None and cabs[fid - 1] not in rename and cabs[fid - 1] not in KNOWN_IOS_CABS:
                    print("  CATATAN   Material %s: shader ada di %s (belum ada padanan iOS di script, dibiarkan)"
                          % (mname, cabs[fid - 1]))
                if not replaced and fid > 0 and fid <= len(cabs) and cabs[fid - 1] is not None:
                    tcab = rename.get(cabs[fid - 1], cabs[fid - 1])
                    if tcab in SHADER_DB and spid not in SHADER_DB[tcab]:
                        print("  PERINGATAN SHADER HILANG: material %s pakai shader pathID %d yang TIDAK ADA di bundle shader iOS %s"
                              % (mname, spid, tcab))
            elif cid == 142:
                ab = parse_ab(b)
                print("  AssetBundle name asli:", ab['name'], "| deps asli:", ab['deps'])
                heroes = sorted({mm.group(1) for k in ab['container'] for mm in [re.search(r'prefabs/hero/([^/]+)/', k[0])] if mm})
                if heroes: print("  HERO %s" % ', '.join(heroes))
                ix = ios_index(); fn = os.path.basename(outp).lower()
                if ix['n']:
                    if fn in ix['names']: print("  COCOK iOS: file bernama sama ada di index iOS (%s)" % ix['names'][fn])
                    elif folder_key(inp) in ix['folders']:
                        print("  PERINGATAN TIDAK ADA DI iOS: nama file %s tidak ditemukan di folder '%s' index iOS (bisa jadi slot ini tidak ada di game iOS, atau datanya belum kamu download penuh; file tetap dikonversi)"
                              % (os.path.basename(outp), folder_key(inp)))
                    else: print("  CATATAN   folder '%s' tidak ada di index iOS, nama file tidak bisa dicocokkan" % folder_key(inp))
                    for h in heroes:
                        if ix['heroes'] and h.lower() not in ix['heroes']:
                            print("  PERINGATAN HERO TIDAK ADA DI iOS: folder hero %s tidak ada di index iOS" % h)
                # Folder (art/ui/...) dan nama diambil dari nama internal asli, /android/ -> /ios/ (cocok dengan
                # 59 bundle iOS pembanding). Mode 'file' (env AB_NAME_MODE=file) memakai nama file huruf kecil.
                ios_name = abname
                if not ios_name:
                    if AB_NAME_MODE == 'file':
                        d = (os.path.dirname(ab['name']) + '/').replace('/android/', '/ios/')
                        if not d.startswith('assets/res_version/ios/'): d = 'assets/res_version/ios/art/ios/'
                        ios_name = d + os.path.basename(outp).lower()
                    else:
                        ios_name = ab['name'].replace('/android/', '/ios/')
                        if not ios_name.startswith('assets/'):
                            fol = 'ui' if '/ui/' in (inp.replace('\\', '/').lower() + '/') else 'art'
                            ios_name = 'assets/res_version/ios/%s/ios/' % fol + os.path.basename(outp).lower()
                            print("  PERINGATAN nama internal asli (%r) tidak dikenal, pakai nama cadangan %s" % (ab['name'], ios_name))
                        elif '/android/' not in ab['name']:
                            print("  CATATAN   nama internal asli tidak berpola /android/, dipertahankan apa adanya")
                iosab = ix['ab'].get(fn) if not abname else None
                if iosab and iosab.startswith('assets/') and iosab != ios_name:
                    print("  CATATAN   nama internal iOS asli untuk file ini: %s (dipakai, menggantikan %s)" % (iosab, ios_name))
                    ios_name = iosab
                ab['name'] = ios_name; ab['abname'] = ios_name
                ab['deps'] = [x.replace('/android/', '/ios/') for x in ab['deps']]
                if sv_idx and SV_IOS_DEP not in ab['deps']: ab['deps'].append(SV_IOS_DEP)
                b = build_ab(ab); print("  AssetBundle name ->", ios_name)
            if b'.resS' in b: refs_left = True
            newdata[pid] = b
        newfiles.append((name, sf.build(newdata, ext, IOS), flags))
    if refs_left:
        newfiles += [(n, c, 0) for n, c in resS.items()]
    _uniq_cab(newfiles, os.path.basename(outp), force_uniq)
    write_bundle(outp, unity, newfiles)
    print("OK ->", outp, os.path.getsize(outp), "bytes")
    return 'converted'

def _looks_ser(c):
    try:
        mdsize, fsize, ver, doff = struct.unpack('>IIII', c[:16])
        return fsize == len(c) and 9 <= ver <= 30
    except Exception:
        return False


MAX_UNZIPPED = int(os.environ.get('MAX_UNZIPPED', 2048 * 1024 * 1024))


# --------------------------------------------------------------- zip logic
def _safe_parts(name):
    parts = [p for p in name.replace('\\', '/').split('/') if p not in ('', '.')]
    if not parts or any(p == '..' for p in parts) or re.match(r'^[A-Za-z]:$', parts[0]):
        raise ValueError('path berbahaya di zip: %r' % name)
    return parts


def safe_extract(zpath, dest):
    """Ekstrak zip ke dest (anti zip-slip, anti zip-bomb). Return list path relatif ('/') sesuai urutan zip."""
    rels = []
    with zipfile.ZipFile(zpath) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise ValueError('isi zip terlalu besar (>%d MB)' % (MAX_UNZIPPED // 1048576))
        root = os.path.realpath(dest)
        for i in infos:
            parts = _safe_parts(i.filename)
            target = os.path.realpath(os.path.join(root, *parts))
            if not target.startswith(root + os.sep): raise ValueError('path berbahaya di zip: %r' % i.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(i) as src, open(target, 'wb') as out: shutil.copyfileobj(src, out)
            rels.append('/'.join(parts))
    return rels


def bundle_kind(path):
    """'fs' = UnityFS (didukung), 'old' = format Unity lama (tidak didukung), None = bukan bundle."""
    try:
        with open(path, 'rb') as f: h = f.read(24)
    except OSError:
        return None
    if find_fs(h) >= 0: return 'fs'
    if h.startswith((b'UnityWeb', b'UnityRaw', b'UnityArc')): return 'old'
    return None



# ------------------------------------------------------------------ Document (tabel resource) untuk skin 2nd form
# File Document/android (GameResAlternative, GameResConfig, BattleConfig) terikat versi game Android dan TIDAK boleh ditimpa ke iOS.
# GameResAlternative dibaca sebagai tabel rekaman (nama, id skin, nama pengganti). Rekaman milik mod (nama penggantinya ada sebagai
# file di zip) ditambahkan ke GameResAlternative iOS asli. Dua file lain nggak dipasang (pakai punya iOS), dan dicatat di laporan.
def _doc_name(rel):
    parts = rel.replace('\\', '/').split('/')
    if not any(x.lower() == 'document' for x in parts[:-1]): return None
    return parts[-1].lower().rsplit('.', 1)[0]

def _doc_base_path(name):
    import glob
    ds = [os.environ.get('DOC_BASE') or '', os.path.join(os.environ.get('IN_DIR', '/sdcard/androscript'), 'iosref'), _ref_dir()]
    for d in ds:
        if d and os.path.isdir(d):
            for root_, _d, fs_ in os.walk(d):
                for f_ in fs_:
                    if f_.lower() == name + '.unity3d': return os.path.join(root_, f_)
    pats = ['/var/mobile/Containers/Data/Application/*/Documents/dragon2017/assets/%s/ios/%s.unity3d',
            '/var/mobile/Containers/Data/Application/*/Documents/dragon2017/assets/streamingassets/%s/ios/%s.unity3d']
    for pt in pats:
        for dn in ('Document', 'document'):
            g = glob.glob(pt % (dn, name))
            if g: return g[0]
    return None

def _ta_split(b):
    l = struct.unpack_from('<I', b, 0)[0]; p = (4 + l + 3) // 4 * 4
    sz = struct.unpack_from('<I', b, p)[0]
    return b[:p], b[p + 4:p + 4 + sz]

def _ta_join(head, body):
    return head + struct.pack('<I', len(body)) + body + b'\0' * ((4 - len(body) % 4) % 4)

def _parse_alt(b):
    """Tabel GameResAlternative: header(21B)+u32 jumlah+u32 3+rekaman (len,nama,u32 id,len,pengganti). None kalau bentuknya lain."""
    try:
        if b[1:19] != b'mulonggame_table_1': return None
        n = struct.unpack_from('<I', b, 21)[0]
        if struct.unpack_from('<I', b, 25)[0] != 3: return None
        p = 29; recs = []
        while p < len(b):
            l = b[p]
            if l == 0 or p + 6 + l > len(b): return None
            nm = b[p + 1:p + 1 + l]; k = b[p + 1 + l:p + 5 + l]; l2 = b[p + 5 + l]
            al = b[p + 6 + l:p + 6 + l + l2]
            if len(al) != l2 or not all(32 <= c < 127 for c in nm + al): return None
            recs.append([nm, k, al]); p += 6 + l + l2
        if p != len(b) or n != len(recs): return None
        return recs
    except Exception:
        return None

def _build_alt(b, recs):
    out = bytearray(b[:21]) + struct.pack('<I', len(recs)) + struct.pack('<I', 3)
    for nm, k, al in recs: out += bytes([len(nm)]) + nm + k + bytes([len(al)]) + al
    return bytes(out)

def _ta_objs(files):
    for n, d, f in files:
        if n.endswith('.resS') or len(d) < 64 or not _looks_ser(d): continue
        sf = SF(d)
        names = {}
        for o in sf.objs:
            if o[3] == 49:
                h, body = _ta_split(sf.data[o[0]]); names[h[4:4 + struct.unpack_from('<I', h, 0)[0]].decode('latin1')] = (o[0], h, body)
        return n, d, f, sf, names
    raise SystemExit('bundle Document tidak berisi SerializedFile')

def merge_alt_doc(android_path, ios_path, out_path, shipped):
    """Return statistik. Tulis GameResAlternative iOS yang sudah ditambah rekaman milik mod ke out_path."""
    ua, fa = read_bundle(android_path)
    ui, fi = read_bundle(ios_path)
    _n, _d, _f, sfa, ta_a = _ta_objs(fa)
    nm_i, d_i, f_i, sfi, ta_i = _ta_objs(fi)
    newdata = dict(sfi.data); st = {'asset': 0, 'tambah': 0, 'ganti': 0, 'lewat': 0, 'nama': []}
    for name, (pid_a, h_a, body_a) in ta_a.items():
        if name not in ta_i: continue
        pid_i, h_i, body_i = ta_i[name]
        ra = _parse_alt(body_a); ri = _parse_alt(body_i)
        if ra is None or ri is None:
            if body_a != body_i: st['lewat'] += 1
            continue
        idx = {(r[0], r[1]): r for r in ri}; add = []; rep = 0
        for nm, k, al in ra:
            if (al.decode('latin1').lower() + '.unity3d') not in shipped: continue
            cur = idx.get((nm, k))
            if cur is None: add.append([nm, k, al])
            elif cur[2] != al: cur[2] = al; rep += 1
        if add or rep:
            newdata[pid_i] = _ta_join(h_i, _build_alt(body_i, ri + add))
            st['asset'] += 1; st['tambah'] += len(add); st['ganti'] += rep
            st['nama'] += [x[2].decode('latin1') for x in add[:3]]
    if st['asset'] == 0: return st
    newfiles = []
    for n, d, f in fi:
        if n == nm_i: newfiles.append((n, sfi.build(newdata, sfi.ext, sfi.target), f))
        else: newfiles.append((n, d, f))
    write_bundle(out_path, ui, newfiles)
    return st


def _peek_cab(path):
    """Nama CAB utama sebuah bundle, dibaca dari tabel node saja (tanpa membuka isi)."""
    try:
        d = open(path, 'rb').read(); k = find_fs(d)
        if k < 0: return None
        if k: d = d[k:]
        p = 8; ver, = struct.unpack('>I', d[p:p + 4]); p += 4
        p = d.index(b'\0', p) + 1; p = d.index(b'\0', p) + 1
        size, cb, ub, fl = struct.unpack('>QIII', d[p:p + 20]); p += 20
        if ver >= 7: p = (p + 15) // 16 * 16
        biraw = d[-cb:] if fl & 0x80 else d[p:p + cb]
        ct = fl & 0x3f
        bi = lz4_block(biraw, ub) if ct in (2, 3) else lzma_unity(biraw, ub) if ct == 1 else biraw
        q = 16; n, = struct.unpack('>I', bi[q:q + 4]); q += 4 + 10 * n
        m, = struct.unpack('>I', bi[q:q + 4]); q += 4
        for _ in range(m):
            q += 20; e = bi.index(b'\0', q); nm = bi[q:e].decode(); q = e + 1
            if nm.lower().startswith('cab-') and not nm.endswith(('.resS', '.resource')): return nm.lower()
    except Exception:
        return None
    return None

def _dup_cab_flags(srcs):
    """True untuk bundle yang CAB-nya sudah dipakai bundle sebelumnya (kembar), supaya diganti CAB baru."""
    seen = set(); out = []
    for s_ in srcs:
        c = _peek_cab(s_)
        if c and c in seen: out.append(True)
        else:
            out.append(False)
            if c: seen.add(c)
    return out

def _job(a):
    src, dst, force = a
    buf = io.StringIO(); st = None; err = None
    try:
        with contextlib.redirect_stdout(buf):
            st = convert(src, dst, skip_ios=True, force_uniq=force)
    except SystemExit as e:
        err = str(e.code)
    except BaseException as e:
        err = '%s: %s' % (type(e).__name__, e)
    return st, err, buf.getvalue()

def _run_jobs(args):
    """Jalankan convert() untuk tiap bundle. Paralel (fork) kalau bisa, kalau gagal jatuh ke serial. PAR=1 matikan paralel."""
    n = len(args); out = [None] * n
    try: workers = int(os.environ.get('PAR') or min(os.cpu_count() or 1, 4))
    except ValueError: workers = 1
    if workers > 1 and n >= 3:
        try:
            import multiprocessing as mp
            from concurrent.futures import ProcessPoolExecutor, as_completed
            done = 0
            with ProcessPoolExecutor(max_workers=workers, mp_context=mp.get_context('fork')) as ex_:
                futs = {ex_.submit(_job, a): i for i, a in enumerate(args)}
                for f in as_completed(futs):
                    out[futs[f]] = f.result(); done += 1
                    if done % 10 == 0 or done == n: print('  ... %d/%d bundle selesai' % (done, n), flush=True)
        except BaseException as e:
            print('  (paralel gagal: %s, lanjut satu-satu)' % type(e).__name__, flush=True)
    for i, a in enumerate(args):
        if out[i] is None:
            out[i] = _job(a)
            if (i + 1) % 10 == 0: print('  ... %d/%d bundle selesai' % (i + 1, n), flush=True)
    return out


# ------------------------------------------------------- BENTUK 2 LANGSUNG (skin 2 bentuk, mis. Lesley Legend)
# Aktif kalau env BENTUK2=1 (toggle "Bentuk 2 langsung" di app). Bundle hero bentuk 1 (prefabs/hero/...) diisi model
# bentuk 2 (effect/hero/...special...), file Document (pemicu transform lewat kill) dibuang.
BENTUK2 = os.environ.get('BENTUK2', '') == '1'

def _b2_info(path):
    unity, files = read_bundle(path)
    for n, c, f in files:
        if n.endswith('.resS') or not _looks_ser(c): continue
        sf = SF(c)
        abs_ = [parse_ab(sf.data[o[0]]) for o in sf.objs if o[3] == 142]
        if not abs_: continue
        return unity, files, abs_[0], sum(1 for o in sf.objs if o[3] == 137)
    return None

def _b2_swap(src_files, tab, tag):
    import hashlib
    out = []
    for n, c, f in src_files:
        if n.endswith('.resS') or not _looks_ser(c): out.append((n, c, f)); continue
        sf = SF(c); nd = {}
        for pid, st, sz, cid, pos in sf.objs:
            b = sf.data[pid]
            if cid == 142:
                ab = parse_ab(b)
                if len(ab['container']) != 1 or len(tab['container']) != 1:
                    raise SystemExit("container bundle tidak 1 entri, nggak bisa ditukar")
                ab['container'] = [(tab['container'][0][0],) + tuple(ab['container'][0][1:])]
                ab['name'] = tab['name']; ab['abname'] = tab['abname']
                b = build_ab(ab)
            nd[pid] = b
        out.append((n, sf.build(nd, sf.ext, sf.target), f))
    old = [n for n, c, f in out if n.lower().startswith('cab-')][0]
    new = 'CAB-' + hashlib.md5(('b2|' + tag).encode()).hexdigest()
    ob, nb = old.encode(), new.encode()
    return [((x.replace(old, new) if x.startswith(old) else x), y.replace(ob, nb), z) for x, y, z in out]

def bentuk2_apply(ex, rels):
    """Tukar isi bundle hero bentuk 1 dengan bentuk 2, in place di folder hasil ekstrak. Return daftar catatan."""
    src = []; tgt = []
    for rel in rels:
        base = os.path.basename(rel).lower()
        if not (rel.lower().endswith('.unity3d') and base.startswith('hero_') and not base.startswith('heroshow')): continue
        p = os.path.join(ex, *rel.split('/'))
        try: r = _b2_info(p)
        except SystemExit: continue
        if not r: continue
        unity, files, ab, smr = r
        if not smr or not ab['container']: continue
        key = ab['container'][0][0].lower()
        if '/effect/hero/' in key and 'special' in base: src.append((rel, p, unity, files, ab))
        elif '/prefabs/hero/' in key and '/effect/' not in key: tgt.append((rel, p, unity, files, ab))
    if not src or not tgt:
        return False, ["BENTUK 2: dilewati, pasangan bentuk 1 + bentuk 2 tidak ketemu (sumber %d, target %d). Zip dikonversi biasa (file Document tetap diproses)." % (len(src), len(tgt))]
    src.sort(key=lambda s: (not re.search(r'special_skin\d+_add\.unity3d$', s[0].lower()), not s[0].lower().endswith('_add.unity3d'), s[0]))
    notes = ["BENTUK 2: sumber model bentuk 2 = %s" % src[0][0]]
    for rel, p, unity, files, ab in tgt:
        nf = _b2_swap(src[0][3], ab, rel)
        write_bundle(p, unity, nf)
        notes.append("BENTUK 2: %s diisi model bentuk 2" % rel)
    return True, notes

def process_zip(src_zip, out_zip, work):
    """Konversi semua .unity3d di dalam zip. Return dict hasil."""
    ex = os.path.join(work, 'ex'); tmp = os.path.join(work, 'tmp')
    os.makedirs(ex); os.makedirs(tmp)
    rels = safe_extract(src_zip, ex)
    _SEEN_CABS.clear()
    res = {'converted': [], 'ios': [], 'failed': [], 'other': 0, 'notes': set(), 'log': {}}
    res['hidden'] = []
    res['doc'] = []; drop = set(); jobs = []
    b2on = False
    if BENTUK2:
        b2on, b2notes = bentuk2_apply(ex, rels); res['b2'] = b2on
        for line in b2notes: print('  ' + line); res['doc'].append(('(bentuk 2)', line))
    shipped = set(os.path.basename(r).lower() for r in rels if r.lower().endswith('.unity3d') and _doc_name(r) is None)
    for rel in rels:
        src = os.path.join(ex, *rel.split('/'))
        dn = _doc_name(rel)
        if dn is not None and b2on:
            drop.add(rel); res['doc'].append((rel, 'DIBUANG: mode bentuk 2 langsung (file ini pemicu transform lewat kill)')); continue
        if dn is not None:
            if dn == 'gameresalternative':
                base = _doc_base_path(dn)
                if not base:
                    drop.add(rel); res['doc'].append((rel, 'DIBUANG dari hasil: butuh GameResAlternative.unity3d iOS asli sebagai dasar. Taruh di folder iosref (sebelah zip Android) lalu convert ulang.'))
                    continue
                try:
                    tmpo = os.path.join(tmp, 'doc_alt.unity3d')
                    st = merge_alt_doc(src, base, tmpo, shipped)
                    if st['asset'] == 0:
                        drop.add(rel); res['doc'].append((rel, 'DIBUANG: tidak ada rekaman milik mod yang cocok dengan file di zip (iOS asli sudah cukup).'))
                    else:
                        os.replace(tmpo, src)
                        res['doc'].append((rel, 'DIGABUNG ke GameResAlternative iOS asli (%s): %d tabel diubah, +%d rekaman, %d diganti, %d tabel dilewati. Contoh: %s' % (base, st['asset'], st['tambah'], st['ganti'], st['lewat'], ', '.join(st['nama'][:3]))))
                except BaseException as e:
                    drop.add(rel); res['doc'].append((rel, 'DIBUANG: gagal digabung (%s)' % (e if not isinstance(e, SystemExit) else e.code)))
            else:
                drop.add(rel); res['doc'].append((rel, 'DIBUANG: %s terikat versi game Android, nggak aman ditimpa ke iOS (pakai punya iOS asli).' % os.path.basename(rel)))
            continue
        if not rel.lower().endswith('.unity3d'):
            kind = bundle_kind(src)                      # bundle yang ekstensinya bukan .unity3d tetap ketangkap
            if kind == 'old':
                res['failed'].append((rel, 'format bundle Unity lama (UnityWeb/UnityRaw), belum didukung')); res['log'][rel] = ''
                continue
            if kind != 'fs':
                res['other'] += 1; continue
            res['hidden'].append(rel)
        jd = os.path.join(tmp, 'j%d' % len(jobs)); os.makedirs(jd, exist_ok=True)   # tiap bundle punya folder sendiri, nama file asli tetap (dipakai buat nama internal)
        jobs.append((rel, src, os.path.join(jd, os.path.basename(src))))
    # ---- konversi semua bundle: paralel kalau CPU-nya lebih dari satu (decode tekstur ETC di Python murni itu berat)
    force = _dup_cab_flags([j[1] for j in jobs])
    results = _run_jobs([(src, dst, force[i]) for i, (rel, src, dst) in enumerate(jobs)])
    for i, (rel, src, dst) in enumerate(jobs):
        st, err, log = results[i]
        try:
            if err: res['failed'].append((rel, err))
            elif st == 'ios': res['ios'].append(rel)
            else: os.replace(dst, src); res['converted'].append(rel)
        finally:
            if os.path.exists(dst): os.remove(dst)
        res['log'][rel] = log
        for line in log.splitlines():
            if 'CATATAN' in line: res['notes'].add(line.strip())
    with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as zo:
        for rel in rels:
            if rel in drop: continue
            zo.write(os.path.join(ex, *rel.split('/')), rel)
    return res


def summary(res, n_unity):
    L = []
    if n_unity == 0:
        return "Nggak ada file .unity3d di zip ini."
    L.append("Selesai. %d file .unity3d ketemu: %d dikonversi, %d dilewati (sudah iOS), %d gagal."
             % (n_unity, len(res['converted']), len(res['ios']), len(res['failed'])))
    L.append("%d file lain (audio .bnk dll) nggak disentuh." % res['other'])
    if res.get('hidden'): L.append("Catatan: %d bundle ketangkap lewat isi file (ekstensi bukan .unity3d)." % len(res['hidden']))
    for rel, msg in res.get('doc', []):
        L.append("DOCUMENT %s: %s" % (os.path.basename(rel), msg))
    cover = {}
    for r in list(res['converted']) + list(res['ios']) + [r for r, _ in res['failed']]:
        cover[os.path.dirname(r)] = cover.get(os.path.dirname(r), 0) + 1
    heroes = {}; warn = {'SHADER HILANG': 0, 'TIDAK ADA DI iOS': 0}; warnfiles = {k: [] for k in warn}
    for rel, lg in res['log'].items():
        for ln in lg.splitlines():
            if ln.strip().startswith('HERO ') and 'TIDAK' not in ln:
                for h in ln.strip()[5:].split(', '): heroes[h] = heroes.get(h, 0) + 1
            for k in warn:
                if 'PERINGATAN ' + k in ln: warn[k] += 1; warnfiles[k].append(os.path.basename(rel))
    if heroes: L.append("Hero terdeteksi: " + ', '.join('%s (%d bundle)' % (h, n) for h, n in sorted(heroes.items())))
    if warn['SHADER HILANG']: L.append("!! %d material pakai shader yang tidak ada di iOS, contoh: %s" % (warn['SHADER HILANG'], ', '.join(sorted(set(warnfiles['SHADER HILANG']))[:3])))
    if warn['TIDAK ADA DI iOS']: L.append("!! %d bundle namanya tidak ada di index iOS: %s" % (warn['TIDAK ADA DI iOS'], ', '.join(sorted(set(warnfiles['TIDAK ADA DI iOS']))[:6])))
    L.append("\nCakupan per folder:\n" + '\n'.join('  %3d  %s' % (n, d or '(root)') for d, n in sorted(cover.items())))
    if res['converted']: L.append("\nDikonversi:\n" + '\n'.join('• ' + x for x in res['converted'][:15]))
    if len(res['converted']) > 15: L.append('…dan %d lainnya' % (len(res['converted']) - 15))
    if res['failed']:
        L.append("\nGagal (dibiarkan asli di zip):\n" + '\n'.join('• %s\n  %s' % (r, m[:150]) for r, m in res['failed'][:8]))
    return '\n'.join(L)

IN_DIR = os.environ.get('IN_DIR', '/sdcard/androscript')
OUT_DIR = os.environ.get('OUT_DIR', '/sdcard/andiosmlbb')


def list_zips():
    try:
        names = [n for n in os.listdir(IN_DIR) if n.lower().endswith('.zip') and os.path.isfile(os.path.join(IN_DIR, n))]
    except OSError as e:
        sys.exit("Folder input %s nggak bisa dibuka (%s).\nKalau di Termux, jalankan dulu: termux-setup-storage\n"
                 "Terus pastikan foldernya ada." % (IN_DIR, e.strerror or e))
    return sorted(names, key=lambda n: -os.path.getmtime(os.path.join(IN_DIR, n)))


def free_name(folder, base):
    p = os.path.join(folder, 'IOS_' + base + '.zip'); i = 2
    while os.path.exists(p):
        p = os.path.join(folder, 'IOS_%s_%d.zip' % (base, i)); i += 1
    return p


def write_report(dest_base, zname, res):
    L = ['Laporan convert: %s' % zname, '',
         'RINGKASAN: %d dikonversi | %d sudah iOS | %d gagal | %d file lain tidak disentuh' % (
             len(res['converted']), len(res['ios']), len(res['failed']), res['other'])]
    for tag in ('EXTERNAL TIDAK DIKENAL', 'CAB KEMBAR', 'nama cadangan', 'SHADER HILANG', 'TIDAK ADA DI iOS', 'HERO TIDAK ADA DI iOS'):
        n = sum(1 for lg in res['log'].values() for x in lg.splitlines() if tag in x)
        L.append('  baris peringatan "%s": %d' % (tag, n))
    for rel, msg in res.get('doc', []):
        L.append('  DOCUMENT %s: %s' % (rel, msg))
    L.append('')
    fails = dict(res['failed'])
    for rel, log in res['log'].items():
        st = 'GAGAL' if rel in fails else ('SUDAH iOS (dilewati)' if rel in res['ios'] else 'DIKONVERSI')
        L.append('[%s] %s' % (st, rel))
        if rel in fails: L.append('   alasan: %s' % fails[rel])
        L += ['   ' + x for x in log.splitlines()]
        L.append('')
    path = dest_base + '_laporan.txt'
    with open(path, 'w', encoding='utf-8') as f: f.write('\n'.join(L))
    return path


def convert_one(zpath):
    print('\n=== %s (%.1f MB)' % (os.path.basename(zpath), os.path.getsize(zpath) / 1048576))
    work = tempfile.mkdtemp(prefix='mlbb_')
    try:
        out = os.path.join(work, 'out.zip')
        try:
            res = process_zip(zpath, out, work)
        except zipfile.BadZipFile:
            print('Zip rusak / bukan zip valid, dilewati.'); return False
        except ValueError as e:
            print('Ditolak: %s' % e); return False
        n = len(res['converted']) + len(res['ios']) + len(res['failed'])
        print(summary(res, n))
        try:
            os.makedirs(OUT_DIR, exist_ok=True)
        except OSError as e:
            sys.exit("Folder output %s nggak bisa dibuat (%s). Jalankan: termux-setup-storage" % (OUT_DIR, e.strerror or e))
        dest = free_name(OUT_DIR, os.path.splitext(os.path.basename(zpath))[0] + ('_BENTUK2' if res.get('b2') else ''))
        rep_path = write_report(dest[:-4], os.path.basename(zpath), res)
        print('Laporan detail: %s' % rep_path)
        if not res['converted']:
            print('Nggak ada yang dikonversi, zip hasil nggak dibuat.'); return False
        shutil.move(out, dest)
        print('Tersimpan: %s (%.1f MB)' % (dest, os.path.getsize(dest) / 1048576))
        return True
    finally:
        shutil.rmtree(work, ignore_errors=True)


def main():
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg and arg.lower() != 'a':
        if not os.path.isfile(arg): sys.exit('File nggak ketemu: %s' % arg)
        return convert_one(arg)
    zips = list_zips()
    if not zips:
        sys.exit('Nggak ada file .zip di %s' % IN_DIR)
    if arg and arg.lower() == 'a':
        chosen = zips
    else:
        print('Zip di %s:' % IN_DIR)
        for i, n in enumerate(zips, 1):
            print('  %d. %s (%.1f MB)' % (i, n, os.path.getsize(os.path.join(IN_DIR, n)) / 1048576))
        raw = input('\nPilih nomor (pisah koma), a = semua, kosong = batal: ').strip().lower()
        if not raw: return
        if raw == 'a': chosen = zips
        else:
            try: chosen = [zips[int(x) - 1] for x in raw.replace(' ', '').split(',') if x]
            except (ValueError, IndexError): sys.exit('Pilihan nggak valid.')
    ok = sum(convert_one(os.path.join(IN_DIR, n)) for n in chosen)
    print('\nSelesai: %d dari %d zip berhasil dikonversi. Hasil di %s' % (ok, len(chosen), OUT_DIR))


if __name__ == '__main__':
    main()
