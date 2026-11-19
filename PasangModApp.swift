import SwiftUI
import Compression
import Darwin

@main
struct PasangModApp: App {
    var body: some Scene {
        WindowGroup { ContentView() }
    }
}

// MARK: - Pembaca zip (tanpa library tambahan)

struct ZipItem {
    let name: String
    let method: Int
    let compSize: Int
    let size: Int
    let localOffset: Int
    let crc: UInt32
}

// CRC32 (untuk memastikan isi zip tidak rusak sebelum ditulis ke game)
let crcTable: [UInt32] = (0..<256).map { (i: Int) -> UInt32 in
    var c = UInt32(i)
    for _ in 0..<8 { c = (c & 1) != 0 ? (0xEDB88320 ^ (c >> 1)) : (c >> 1) }
    return c
}
func crc32of(_ d: Data) -> UInt32 {
    var c: UInt32 = 0xFFFFFFFF
    d.withUnsafeBytes { (b: UnsafeRawBufferPointer) in
        for x in b { c = crcTable[Int((c ^ UInt32(x)) & 0xFF)] ^ (c >> 8) }
    }
    return c ^ 0xFFFFFFFF
}

enum ZipError: Error { case bad(String) }

final class ZipFile {
    let data: Data
    var items: [ZipItem] = []

    init(url: URL) throws {
        data = try Data(contentsOf: url, options: .mappedIfSafe)
        try parse()
    }

    private func u16(_ o: Int) -> Int { Int(data[o]) | (Int(data[o + 1]) << 8) }
    private func u32(_ o: Int) -> Int {
        Int(data[o]) | (Int(data[o + 1]) << 8) | (Int(data[o + 2]) << 16) | (Int(data[o + 3]) << 24)
    }

    private func parse() throws {
        let n = data.count
        guard n > 22 else { throw ZipError.bad("file terlalu kecil") }
        var eocd = -1
        var i = n - 22
        let lowest = max(0, n - 22 - 65535)
        while i >= lowest {
            if data[i] == 0x50 && data[i + 1] == 0x4b && data[i + 2] == 0x05 && data[i + 3] == 0x06 { eocd = i; break }
            i -= 1
        }
        if eocd < 0 { throw ZipError.bad("bukan file zip") }
        let count = u16(eocd + 10)
        var p = u32(eocd + 16)
        for _ in 0..<count {
            guard p + 46 <= n, u32(p) == 0x02014b50 else { throw ZipError.bad("daftar isi zip rusak") }
            let method = u16(p + 10)
            let crc = UInt32(truncatingIfNeeded: u32(p + 16))
            let csize = u32(p + 20)
            let size = u32(p + 24)
            let nlen = u16(p + 28)
            let elen = u16(p + 30)
            let clen = u16(p + 32)
            let off = u32(p + 42)
            let nameData = data.subdata(in: (p + 46)..<(p + 46 + nlen))
            let name = String(decoding: nameData, as: UTF8.self)
            items.append(ZipItem(name: name, method: method, compSize: csize, size: size, localOffset: off, crc: crc))
            p += 46 + nlen + elen + clen
        }
    }

    func read(_ it: ZipItem) throws -> Data {
        let o = it.localOffset
        guard u32(o) == 0x04034b50 else { throw ZipError.bad("header file rusak: \(it.name)") }
        let start = o + 30 + u16(o + 26) + u16(o + 28)
        let comp = data.subdata(in: start..<(start + it.compSize))
        if it.method == 0 { return comp }
        if it.method != 8 { throw ZipError.bad("metode kompresi \(it.method) tidak didukung") }
        if it.size == 0 { return Data() }
        var out = Data(count: it.size)
        let size = it.size
        let csize = it.compSize
        let n: Int = out.withUnsafeMutableBytes { (dst: UnsafeMutableRawBufferPointer) -> Int in
            comp.withUnsafeBytes { (src: UnsafeRawBufferPointer) -> Int in
                compression_decode_buffer(
                    dst.bindMemory(to: UInt8.self).baseAddress!, size,
                    src.bindMemory(to: UInt8.self).baseAddress!, csize,
                    nil, COMPRESSION_ZLIB)
            }
        }
        if n != size { throw ZipError.bad("gagal dekompres: \(it.name)") }
        return out
    }
}

// MARK: - Logika pemasangan

struct PlanEntry {
    let item: ZipItem
    let rel: String
    let target: URL
    let kind: String
}

final class Model: ObservableObject {
    @Published var log: [String] = []
    @Published var gamePath: String = ""
    @Published var gameInfo: String = "Belum dicari. Tekan Cari Game."
    @Published var folderText: String = "/var/mobile/Documents/andiosmlbb"
    @Published var zips: [URL] = []
    @Published var selected: Set<URL> = []
    @Published var backups: [String] = []
    @Published var busy: Bool = false
    @Published var androidFolder: String = "/var/mobile/Documents/androscript"
    @Published var androidZips: [URL] = []
    @Published var androidSelected: Set<URL> = []
    @Published var outFolder: String = "/var/mobile/Documents/andiosmlbb"
    @Published var pythonInfo: String = "Belum dicek"
    var pythonPath: String? = nil

    private let fm = FileManager.default

    var appDocs: URL { fm.urls(for: .documentDirectory, in: .userDomainMask)[0] }
    var backupRoot: URL { appDocs.appendingPathComponent("backup") }

    func say(_ s: String) {
        DispatchQueue.main.async {
            self.log.append(s)
            if self.log.count > 500 { self.log.removeFirst(self.log.count - 500) }
        }
    }

    // 1. cari folder game: .../Application/<UUID>/Documents/dragon2017/assets
    func findGame() {
        let base = "/var/mobile/Containers/Data/Application"
        let apps = (try? fm.contentsOfDirectory(atPath: base)) ?? []
        var found: [String] = []
        for a in apps {
            let p = "\(base)/\(a)/Documents/dragon2017/assets"
            if fm.fileExists(atPath: p) { found.append(p) }
        }
        if found.isEmpty {
            gameInfo = "Folder game tidak ketemu. Pastikan app ini dipasang lewat TrollStore dan game pernah dibuka. Atau isi path manual di bawah."
            say("Game tidak ketemu di \(base)")
            return
        }
        gamePath = found[0]
        var info = found[0]
        let tops = ((try? fm.contentsOfDirectory(atPath: found[0])) ?? []).sorted()
        for t in tops {
            let ios = (try? fm.contentsOfDirectory(atPath: "\(found[0])/\(t)")) ?? []
            if let sub = ios.first(where: { $0.lowercased() == "ios" }) {
                let n = ((try? fm.contentsOfDirectory(atPath: "\(found[0])/\(t)/\(sub)")) ?? []).count
                info += "\n  \(t)/\(sub)  (\(n) isi)"
            }
        }
        if found.count > 1 { info += "\n(ada \(found.count) folder game, dipakai yang pertama)" }
        gameInfo = info
        say("Game ketemu: \(found[0])")
    }

    // 2. cari zip
    func loadZips() {
        var out: [URL] = []
        for dir in [folderText, "/var/mobile/Documents/andiosmlbb", "/var/mobile/Documents/androscript"] {
            let list = (try? fm.contentsOfDirectory(atPath: dir)) ?? []
            for f in list where f.lowercased().hasSuffix(".zip") {
                out.append(URL(fileURLWithPath: dir).appendingPathComponent(f))
            }
        }
        out = Array(Set(out))
        out.sort { $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending }
        zips = out
        selected = selected.intersection(Set(out))
        if selected.isEmpty { selected = Set(out.filter { $0.lastPathComponent.hasPrefix("IOS_") }) }
        say("Zip ditemukan: \(out.count), dipilih: \(selected.count)")
    }

    func loadBackups() {
        let list = (try? fm.contentsOfDirectory(atPath: backupRoot.path)) ?? []
        backups = list.filter { fm.fileExists(atPath: backupRoot.appendingPathComponent($0).appendingPathComponent("manifest.json").path) }.sorted()
    }

    // 'X/files/dragon2017/assets/Art/android/n/a.unity3d' -> 'Art/ios/n/a.unity3d'
    func mapPath(_ name: String) -> String? {
        var parts = name.split(separator: "/").map { String($0) }
        if let i = parts.firstIndex(where: { $0.lowercased() == "assets" }) {
            parts = Array(parts[(i + 1)...])
        } else if let i = parts.firstIndex(where: { ["art", "ui", "audio", "scenes", "astcinpack"].contains($0.lowercased()) }) {
            parts = Array(parts[i...])
        }
        parts = parts.map { $0.lowercased() == "android" ? "ios" : $0 }
        return parts.isEmpty ? nil : parts.joined(separator: "/")
    }

    private var dirCache: [String: [String]] = [:]
    private func listDir(_ p: String) -> [String] {
        if let c = dirCache[p] { return c }
        let l = (try? fm.contentsOfDirectory(atPath: p)) ?? []
        dirCache[p] = l
        return l
    }

    // Tiap file dipasang SATU PER SATU ke foldernya sendiri (Art/ios/<folder>/<file>). Folder tidak pernah diganti/dihapus.
    func buildPlan(_ zip: ZipFile, assets: URL) -> (plan: [PlanEntry], skipped: [String]) {
        dirCache = [:]
        var plan: [PlanEntry] = []
        var skipped: [String] = []
        for it in zip.items where !it.name.hasSuffix("/") {
            guard let rel = mapPath(it.name) else { skipped.append(it.name); continue }
            // file UI skillicon sengaja TIDAK dipasang (bikin ikon rusak)
            let low = rel.lowercased()
            if low.contains("/ui/") || low.hasPrefix("ui/"), (low as NSString).lastPathComponent.contains("skillicon") {
                skipped.append(rel + "  (skillicon UI dilewati)"); continue
            }
            let comps = rel.split(separator: "/").map { String($0) }
            // cocokkan tiap nama folder dengan yang sudah ada di game (huruf besar/kecil tidak dipermasalahkan)
            var cur = assets.path
            var resolved: [String] = []
            var missingFrom = -1
            for (i, c) in comps.enumerated() {
                if missingFrom >= 0 { resolved.append(c); continue }
                let l = listDir(cur)
                if l.contains(c) {
                    resolved.append(c); cur += "/" + c
                } else if let mt = l.first(where: { $0.lowercased() == c.lowercased() }) {
                    resolved.append(mt); cur += "/" + mt
                } else {
                    missingFrom = i; resolved.append(c)
                }
            }
            let rrel = resolved.joined(separator: "/")
            let t = assets.appendingPathComponent(rrel)
            if missingFrom < 0 {
                plan.append(PlanEntry(item: it, rel: rrel, target: t, kind: "timpa"))
            } else if missingFrom == comps.count - 1 {
                plan.append(PlanEntry(item: it, rel: rrel, target: t, kind: "baru"))
            } else if let ix = comps.firstIndex(where: { $0.lowercased() == "ios" }), missingFrom > ix {
                // folder kecil (mis. zzp1_a) belum ada di game, tapi folder 'ios' induknya ada -> dibuat
                plan.append(PlanEntry(item: it, rel: rrel, target: t, kind: "baru+folder"))
            } else {
                skipped.append(rel + "  (folder induk tidak ada di game)")
            }
        }
        return (plan, skipped)
    }

    // MARK: Convert (memanggil python3 + convert_local.py)

    func findPython() {
        let cands = ["/var/jb/usr/bin/python3", "/usr/bin/python3", "/var/jb/usr/local/bin/python3", "/opt/homebrew/bin/python3"]
        if let p = cands.first(where: { fm.isExecutableFile(atPath: $0) }) {
            pythonPath = p
            pythonInfo = "python3 ketemu: \(p)"
        } else {
            pythonPath = nil
            pythonInfo = "python3 TIDAK ketemu. Install python3 dari Sileo dulu."
        }
        say(pythonInfo)
    }

    func listZips(in dir: String) -> [String] {
        ((try? fm.contentsOfDirectory(atPath: dir)) ?? []).filter { $0.lowercased().hasSuffix(".zip") }
    }

    func loadAndroidZips() {
        var out: [URL] = []
        for dir in [androidFolder, appDocs.path] {
            for f in listZips(in: dir) where !f.hasPrefix("IOS_") {
                out.append(URL(fileURLWithPath: dir).appendingPathComponent(f))
            }
        }
        out = Array(Set(out))
        out.sort { $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending }
        androidZips = out
        androidSelected = androidSelected.intersection(Set(out))
        say("Zip Android ditemukan: \(out.count)")
    }

    // jalankan python3 dan alirkan outputnya ke log
    func runPython(_ py: String, args: [String], env: [String: String]) -> Int32 {
        var fds: [Int32] = [0, 0]
        if pipe(&fds) != 0 { say("pipe gagal"); return -1 }
        var fa: posix_spawn_file_actions_t? = nil
        posix_spawn_file_actions_init(&fa)
        posix_spawn_file_actions_adddup2(&fa, fds[1], 1)
        posix_spawn_file_actions_adddup2(&fa, fds[1], 2)
        posix_spawn_file_actions_addclose(&fa, fds[0])
        posix_spawn_file_actions_addclose(&fa, fds[1])
        var e = ProcessInfo.processInfo.environment
        for (k, v) in env { e[k] = v }
        e["PYTHONUNBUFFERED"] = "1"
        e["LANG"] = "en_US.UTF-8"
        e["PYTHONIOENCODING"] = "utf-8"
        let argv: [UnsafeMutablePointer<CChar>?] = ([py] + args).map { strdup($0) } + [nil]
        let envp: [UnsafeMutablePointer<CChar>?] = e.map { strdup("\($0.key)=\($0.value)") } + [nil]
        defer {
            for p in argv { free(p) }
            for p in envp { free(p) }
        }
        var pid: pid_t = 0
        let rc = posix_spawn(&pid, py, &fa, nil, argv, envp)
        posix_spawn_file_actions_destroy(&fa)
        close(fds[1])
        if rc != 0 {
            close(fds[0])
            say("Gagal menjalankan python (kode \(rc))")
            return Int32(rc)
        }
        var buf = [UInt8](repeating: 0, count: 4096)
        var pending = Data()
        while true {
            let n = read(fds[0], &buf, buf.count)
            if n <= 0 { break }
            pending.append(buf, count: n)
            while let idx = pending.firstIndex(of: 10) {
                let line = String(decoding: pending.subdata(in: 0..<idx), as: UTF8.self)
                pending.removeSubrange(0...idx)
                if !line.isEmpty { say(line) }
            }
        }
        if !pending.isEmpty { say(String(decoding: pending, as: UTF8.self)) }
        close(fds[0])
        var status: Int32 = 0
        waitpid(pid, &status, 0)
        return (status >> 8) & 0xff
    }

    // convert zip Android yang dipilih; thenInject = langsung pasang hasilnya
    func convertSelected(thenInject: Bool) {
        let chosen = androidSelected.sorted { $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending }
        if chosen.isEmpty { say("Pilih minimal satu zip Android dulu."); return }
        if pythonPath == nil { findPython() }
        guard let py = pythonPath else { return }
        if thenInject && gamePath.isEmpty { say("Cari game dulu (bagian 1)."); return }
        busy = true
        let out = outFolder
        DispatchQueue.global(qos: .userInitiated).async {
            defer { DispatchQueue.main.async { self.busy = false; self.loadBackups(); self.loadZips() } }
            do {
                try self.fm.createDirectory(atPath: out, withIntermediateDirectories: true)
                guard let src = Bundle.main.url(forResource: "convert_local", withExtension: "py") else {
                    self.say("convert_local.py tidak ada di dalam aplikasi."); return
                }
                let script = self.appDocs.appendingPathComponent("convert_local.py")
                try? self.fm.removeItem(at: script)
                try self.fm.copyItem(at: src, to: script)
                let startTime = Date().addingTimeInterval(-2)
                for (n, z) in chosen.enumerated() {
                    self.say("=== Convert [\(n + 1)/\(chosen.count)] \(z.lastPathComponent) ===")
                    let rc = self.runPython(py, args: ["-u", script.path, z.path], env: ["OUT_DIR": out, "IN_DIR": self.androidFolder, "HOME": self.appDocs.path])
                    if rc != 0 { self.say("python selesai dengan kode \(rc)") }
                }
                // zip hasil convert = yang dibuat/ditimpa sejak convert dimulai (nama sama dengan hasil lama pun dihitung)
                let fresh = self.listZips(in: out).filter { f in
                    let d = (try? self.fm.attributesOfItem(atPath: URL(fileURLWithPath: out).appendingPathComponent(f).path))?[.modificationDate] as? Date
                    return (d ?? .distantPast) >= startTime
                }.sorted()
                self.say("Hasil convert baru: \(fresh.count) zip di \(out)")
                if thenInject {
                    let urls = fresh.map { URL(fileURLWithPath: out).appendingPathComponent($0) }
                    if urls.isEmpty { self.say("Tidak ada zip hasil convert, pasang dibatalkan.") }
                    else { self.runListSync(urls, inject: true) }
                }
            } catch {
                self.say("ERROR: \(error)")
            }
        }
    }

    // 3. cek / inject (bulk: semua zip yang dipilih, berurutan)
    func run(inject: Bool) {
        let chosen = selected.sorted { $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending }
        if chosen.isEmpty { say("Pilih minimal satu zip dulu."); return }
        if gamePath.isEmpty { say("Cari game dulu."); return }
        busy = true
        DispatchQueue.global(qos: .userInitiated).async {
            defer { DispatchQueue.main.async { self.busy = false; self.loadBackups() } }
            self.runListSync(chosen, inject: inject)
        }
    }

    // dipanggil dari thread latar belakang
    func runListSync(_ chosen: [URL], inject: Bool) {
        let assets = URL(fileURLWithPath: gamePath)
        var total = 0
        var gagal = 0
        for (n, z) in chosen.enumerated() {
            say("=== [\(n + 1)/\(chosen.count)] \(z.lastPathComponent) ===")
            do {
                total += try process(z, assets: assets, inject: inject)
            } catch {
                gagal += 1
                say("ERROR \(z.lastPathComponent): \(error)")
            }
        }
        if inject {
            say("SELESAI SEMUA: \(chosen.count - gagal) zip berhasil, \(gagal) gagal, total \(total) file terpasang. Tutup lalu buka ulang game.")
        } else {
            say("(mode cek: tidak ada yang diubah)")
        }
    }

    // memproses satu zip, return jumlah file terpasang
    private func process(_ z: URL, assets: URL, inject: Bool) throws -> Int {
        let zip = try ZipFile(url: z)
        let (plan, skipped) = buildPlan(zip, assets: assets)
        let timpa = plan.filter { $0.kind == "timpa" }.count
        say("\(zip.items.count) entri | rencana \(plan.count) file (\(timpa) timpa, \(plan.count - timpa) baru), \(skipped.count) dilewati")
        // ringkasan per folder
        var perFolder: [String: Int] = [:]
        var newFolders = Set<String>()
        for e in plan {
            let dir = (e.rel as NSString).deletingLastPathComponent
            perFolder[dir, default: 0] += 1
            if e.kind == "baru+folder" { newFolders.insert(dir) }
        }
        for k in perFolder.keys.sorted().prefix(60) {
            say("  \(k): \(perFolder[k] ?? 0) file" + (newFolders.contains(k) ? " (folder baru)" : ""))
        }
        if perFolder.count > 60 { say("  ... dan \(perFolder.count - 60) folder lain") }
        for s in skipped.prefix(5) { say("  lewati: \(s)") }
        let baru = plan.filter { $0.kind != "timpa" }
        if !baru.isEmpty {
            say("  CATATAN: \(baru.count) file belum ada di game (nama baru). File ini terpasang, tapi game baru memakainya kalau slot-nya memang ada di iOS:")
            for e in baru.prefix(8) { say("    + \(e.rel)") }
            if baru.count > 8 { say("    ... dan \(baru.count - 8) lainnya") }
        }
        if !inject { return 0 }

        let name = z.deletingPathExtension().lastPathComponent
        let bdir = backupRoot.appendingPathComponent(name)
        // backup lama tanpa manifest = sisa yang sudah di-unpatch -> buang, supaya backup baru diambil dari file game yang sekarang
        var oldExisted: [String: Bool] = [:]
        var newDirs: [String] = []
        if let od = try? Data(contentsOf: bdir.appendingPathComponent("manifest.json")),
           let oo = (try? JSONSerialization.jsonObject(with: od)) as? [String: Any] {
            for f in (oo["files"] as? [[String: Any]]) ?? [] {
                if let r = f["rel"] as? String { oldExisted[r] = (f["existed"] as? Bool) ?? false }
            }
            newDirs = (oo["newdirs"] as? [String]) ?? []
        } else {
            try? fm.removeItem(at: bdir)
        }
        try fm.createDirectory(at: bdir, withIntermediateDirectories: true)
        var manifest: [[String: Any]] = []
        var failed: [String] = []
        var ok = 0
        // manifest SELALU ditulis (juga kalau ada error di tengah), supaya Unpatch tetap bisa jalan
        func saveManifest() {
            let obj: [String: Any] = ["assets": assets.path, "zip": z.lastPathComponent, "files": manifest, "newdirs": newDirs]
            if let json = try? JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted]) {
                try? json.write(to: bdir.appendingPathComponent("manifest.json"))
            }
        }
        defer { saveManifest() }

        for e in plan {
            do {
                // 1) baca + cek isi zip utuh (CRC), dan file unity3d harus berawalan "UnityFS"
                let data = try zip.read(e.item)
                if data.count != e.item.size { throw ZipError.bad("ukuran tidak cocok") }
                if e.item.crc != 0 && crc32of(data) != e.item.crc { throw ZipError.bad("CRC tidak cocok (zip rusak)") }
                if e.rel.lowercased().hasSuffix(".unity3d") && !(data.count > 7 && String(decoding: data.prefix(7), as: UTF8.self) == "UnityFS") {
                    throw ZipError.bad("bukan bundle UnityFS")
                }
                // 2) siapkan folder (folder baru: pemilik/izin ikut folder induknya)
                let parent = e.target.deletingLastPathComponent()
                if !fm.fileExists(atPath: parent.path) {
                    var missing: [URL] = []
                    var d = parent
                    while !fm.fileExists(atPath: d.path) { missing.append(d); d = d.deletingLastPathComponent() }
                    let pattrs = (try? fm.attributesOfItem(atPath: d.path)) ?? [:]
                    for m in missing.reversed() {
                        try fm.createDirectory(at: m, withIntermediateDirectories: false)
                        var ds: [FileAttributeKey: Any] = [.posixPermissions: 0o755]
                        if let u = pattrs[.ownerAccountID] { ds[.ownerAccountID] = u }
                        if let g = pattrs[.groupOwnerAccountID] { ds[.groupOwnerAccountID] = g }
                        try? fm.setAttributes(ds, ofItemAtPath: m.path)
                        let nd = String(m.path.dropFirst(assets.path.count + 1))
                        if !newDirs.contains(nd) { newDirs.append(nd) }
                    }
                }
                // 3) backup file asli (sekali saja)
                let existed = fm.fileExists(atPath: e.target.path)
                var attrs: [FileAttributeKey: Any] = [:]
                if existed {
                    attrs = (try? fm.attributesOfItem(atPath: e.target.path)) ?? [:]
                    let b = bdir.appendingPathComponent(e.rel)
                    if !fm.fileExists(atPath: b.path) {
                        try fm.createDirectory(at: b.deletingLastPathComponent(), withIntermediateDirectories: true)
                        try fm.copyItem(at: e.target, to: b)
                    }
                } else {
                    attrs = (try? fm.attributesOfItem(atPath: parent.path)) ?? [:]
                }
                // 4) tulis, lalu atur pemilik/izin supaya game (user mobile) bisa baca
                try data.write(to: e.target, options: .atomic)
                var set: [FileAttributeKey: Any] = [:]
                if let u = attrs[.ownerAccountID] { set[.ownerAccountID] = u }
                if let g = attrs[.groupOwnerAccountID] { set[.groupOwnerAccountID] = g }
                let perm = (attrs[.posixPermissions] as? NSNumber)?.intValue ?? 0o644
                set[.posixPermissions] = existed ? perm : 0o644
                try? fm.setAttributes(set, ofItemAtPath: e.target.path)
                // 5) cek hasil tulis
                let sz = ((try? fm.attributesOfItem(atPath: e.target.path))?[.size] as? NSNumber)?.intValue ?? -1
                if sz != data.count { throw ZipError.bad("ukuran hasil tulis \(sz) != \(data.count)") }
                manifest.append(["rel": e.rel, "existed": oldExisted[e.rel] ?? existed])
                ok += 1
                if ok % 50 == 0 { say("  ... \(ok) file") }
            } catch {
                failed.append(e.rel)
                say("  GAGAL pasang \(e.rel): \(error)")
            }
        }
        say("  \(ok) file terpasang" + (failed.isEmpty ? "" : ", \(failed.count) GAGAL (lihat baris GAGAL di atas)"))
        return ok
    }

    // 4. unpatch
    func unpatch(_ names: [String]) {
        busy = true
        DispatchQueue.global(qos: .userInitiated).async {
            defer { DispatchQueue.main.async { self.busy = false; self.loadBackups() } }
            for name in names {
                do { try self.unpatchOne(name) } catch { self.say("ERROR unpatch \(name): \(error)") }
            }
        }
    }

    // semua backup, yang terbaru dikembalikan lebih dulu (supaya hasil akhirnya kembali ke file asli)
    func unpatchAll() {
        let sorted = backups.sorted {
            let a = (try? fm.attributesOfItem(atPath: backupRoot.appendingPathComponent($0).appendingPathComponent("manifest.json").path)[.modificationDate] as? Date) ?? Date.distantPast
            let b = (try? fm.attributesOfItem(atPath: backupRoot.appendingPathComponent($1).appendingPathComponent("manifest.json").path)[.modificationDate] as? Date) ?? Date.distantPast
            return a > b
        }
        unpatch(sorted)
    }

    private func unpatchOne(_ name: String) throws {
        let bdir = backupRoot.appendingPathComponent(name)
        let d = try Data(contentsOf: bdir.appendingPathComponent("manifest.json"))
        guard let obj = try JSONSerialization.jsonObject(with: d) as? [String: Any],
              let assets = obj["assets"] as? String,
              let files = obj["files"] as? [[String: Any]] else { say("Manifest rusak: \(name)"); return }
        var restored = 0, removed = 0
        for f in files {
            guard let rel = f["rel"] as? String else { continue }
            let existed = (f["existed"] as? Bool) ?? false
            let t = URL(fileURLWithPath: assets).appendingPathComponent(rel)
            if existed {
                let b = bdir.appendingPathComponent(rel)
                if fm.fileExists(atPath: b.path) {
                    try? fm.removeItem(at: t)
                    try fm.copyItem(at: b, to: t)
                    restored += 1
                }
            } else if fm.fileExists(atPath: t.path) {
                try fm.removeItem(at: t)
                removed += 1
            }
        }
        // folder yang dulu dibuat oleh pemasangan ini dihapus HANYA kalau sudah kosong
        for d in ((obj["newdirs"] as? [String]) ?? []).sorted(by: { $0.count > $1.count }) {
            let path = URL(fileURLWithPath: assets).appendingPathComponent(d).path
            if ((try? fm.contentsOfDirectory(atPath: path)) ?? ["x"]).isEmpty { try? fm.removeItem(atPath: path) }
        }
        try? fm.removeItem(at: bdir)   // sudah dikembalikan -> backup dibuang, supaya tidak jadi data basi
        say("Unpatch \(name): \(restored) file asli dikembalikan, \(removed) file baru dihapus.")
    }
}

// MARK: - Tampilan

// ====================== TAMPILAN ======================
let accent = Color(red: 0.36, green: 0.42, blue: 1.0)
let accent2 = Color(red: 0.62, green: 0.36, blue: 1.0)

struct Card<Content: View>: View {
    let title: String
    let icon: String
    let content: Content
    init(_ title: String, icon: String, @ViewBuilder content: () -> Content) {
        self.title = title; self.icon = icon; self.content = content()
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 8) {
                Image(systemName: icon).foregroundColor(accent)
                Text(title).font(.system(size: 15, weight: .semibold))
                Spacer()
            }
            content
        }
        .padding(14)
        .background(Color(UIColor.secondarySystemGroupedBackground))
        .cornerRadius(16)
    }
}

struct BigButton: View {
    let title: String
    let icon: String
    var tint: Color = accent
    var filled: Bool = true
    let action: () -> Void
    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                Image(systemName: icon)
                Text(title).font(.system(size: 15, weight: .semibold)).lineLimit(1).minimumScaleFactor(0.8)
            }
            .frame(maxWidth: .infinity)
            .padding(.vertical, 12)
            .foregroundColor(filled ? .white : tint)
            .background(filled ? AnyView(LinearGradient(gradient: Gradient(colors: [tint, tint.opacity(0.75)]), startPoint: .topLeading, endPoint: .bottomTrailing)) : AnyView(tint.opacity(0.12)))
            .cornerRadius(12)
        }
        .buttonStyle(PlainButtonStyle())
    }
}

struct ZipRow: View {
    let url: URL
    let on: Bool
    let toggle: () -> Void
    var body: some View {
        Button(action: toggle) {
            HStack(spacing: 10) {
                Image(systemName: on ? "checkmark.circle.fill" : "circle")
                    .foregroundColor(on ? accent : .secondary).font(.system(size: 20))
                Image(systemName: "doc.zipper").foregroundColor(.secondary)
                Text(url.lastPathComponent).font(.system(size: 13)).lineLimit(2).foregroundColor(.primary)
                Spacer()
            }
            .padding(.vertical, 6)
        }
        .buttonStyle(PlainButtonStyle())
    }
}

struct PathField: View {
    let label: String
    @Binding var text: String
    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(label).font(.system(size: 11)).foregroundColor(.secondary)
            TextField("", text: $text)
                .font(.system(size: 12, design: .monospaced))
                .autocapitalization(.none).disableAutocorrection(true)
                .padding(10)
                .background(Color(UIColor.tertiarySystemGroupedBackground))
                .cornerRadius(10)
        }
    }
}

struct ContentView: View {
    @StateObject private var m = Model()
    @State private var tab = 0

    var body: some View {
        VStack(spacing: 0) {
            header
            TabView(selection: $tab) {
                convertTab.tabItem { Label("Convert", systemImage: "arrow.triangle.2.circlepath") }.tag(0)
                pasangTab.tabItem { Label("Pasang", systemImage: "square.and.arrow.down") }.tag(1)
                logTab.tabItem { Label("Log", systemImage: "text.alignleft") }.tag(2)
            }
            .accentColor(accent)
        }
        .onAppear {
            m.loadBackups(); m.findPython(); m.findGame(); m.loadAndroidZips(); m.loadZips()
        }
        .onChange(of: m.busy) { b in if b { tab = 2 } }
    }

    var header: some View {
        HStack(spacing: 12) {
            ZStack {
                RoundedRectangle(cornerRadius: 12).fill(Color.white.opacity(0.18)).frame(width: 42, height: 42)
                Image(systemName: "bolt.shield.fill").font(.system(size: 20, weight: .bold)).foregroundColor(.white)
            }
            VStack(alignment: .leading, spacing: 2) {
                Text("AKSA PROJECT").font(.system(size: 18, weight: .heavy, design: .rounded)).tracking(1.5).foregroundColor(.white)
                HStack(spacing: 6) {
                    Circle().fill(m.busy ? Color.orange : Color.green).frame(width: 7, height: 7)
                    Text(m.busy ? "Working..." : "Ready  \u{2022}  Made by Aksa")
                        .font(.system(size: 11, weight: .medium)).foregroundColor(.white.opacity(0.85))
                }
            }
            Spacer()
            if m.busy { ProgressView().progressViewStyle(CircularProgressViewStyle(tint: .white)) }
        }
        .padding(.horizontal, 16).padding(.vertical, 14)
        .background(
            LinearGradient(gradient: Gradient(colors: [Color(red: 0.07, green: 0.08, blue: 0.20), accent, accent2]),
                           startPoint: .leading, endPoint: .trailing).edgesIgnoringSafeArea(.top)
        )
    }

    var footer: some View {
        Text("Made by Aksa  \u{2022}  AKSA PROJECT")
            .font(.system(size: 11, weight: .medium, design: .rounded)).tracking(1)
            .foregroundColor(.secondary).frame(maxWidth: .infinity).padding(.top, 4).padding(.bottom, 12)
    }

    // ---------- TAB 1: CONVERT ----------
    var convertTab: some View {
        ScrollView {
            VStack(spacing: 14) {
                Card("Folder", icon: "folder") {
                    PathField(label: "Zip Android (sumber)", text: $m.androidFolder)
                    PathField(label: "Hasil convert (IOS_...zip)", text: $m.outFolder)
                    Text(m.pythonInfo).font(.system(size: 11, design: .monospaced)).foregroundColor(.secondary)
                }
                Card("Zip Android (\(m.androidZips.count))", icon: "doc.zipper") {
                    HStack {
                        Button("Pilih semua") { m.androidSelected = Set(m.androidZips) }
                        Spacer()
                        Button("Kosongkan") { m.androidSelected = [] }
                        Spacer()
                        Button("Scan ulang") { m.loadAndroidZips() }.disabled(m.busy)
                    }.font(.system(size: 13))
                    if m.androidZips.isEmpty { Text("Belum ada zip di folder itu.").font(.system(size: 13)).foregroundColor(.secondary) }
                    ForEach(m.androidZips, id: \.self) { z in
                        ZipRow(url: z, on: m.androidSelected.contains(z)) {
                            if m.androidSelected.contains(z) { m.androidSelected.remove(z) } else { m.androidSelected.insert(z) }
                        }
                    }
                }
                BigButton(title: "Convert (\(m.androidSelected.count) zip)", icon: "arrow.triangle.2.circlepath", filled: false) { m.convertSelected(thenInject: false) }
                    .disabled(m.busy || m.androidSelected.isEmpty)
                BigButton(title: "Convert + Pasang Otomatis", icon: "bolt.fill") { m.convertSelected(thenInject: true) }
                    .disabled(m.busy || m.androidSelected.isEmpty)
                footer
            }
            .padding(16)
        }
        .background(Color(UIColor.systemGroupedBackground).edgesIgnoringSafeArea(.all))
    }

    // ---------- TAB 2: PASANG ----------
    var pasangTab: some View {
        ScrollView {
            VStack(spacing: 14) {
                Card("Game", icon: "gamecontroller") {
                    Text(m.gameInfo).font(.system(size: 11, design: .monospaced)).foregroundColor(.secondary)
                    PathField(label: "Folder assets (otomatis, boleh diubah)", text: $m.gamePath)
                    Button("Cari game lagi") { m.findGame() }.font(.system(size: 13)).disabled(m.busy)
                }
                Card("Pasang tanpa convert (\(m.zips.count) zip)", icon: "tray.and.arrow.down") {
                    PathField(label: "Folder zip IOS_", text: $m.folderText)
                    HStack {
                        Button("Pilih semua") { m.selected = Set(m.zips) }
                        Spacer()
                        Button("Kosongkan") { m.selected = [] }
                        Spacer()
                        Button("Scan ulang") { m.loadZips() }.disabled(m.busy)
                    }.font(.system(size: 13))
                    if m.zips.isEmpty { Text("Belum ada zip.").font(.system(size: 13)).foregroundColor(.secondary) }
                    ForEach(m.zips, id: \.self) { z in
                        ZipRow(url: z, on: m.selected.contains(z)) {
                            if m.selected.contains(z) { m.selected.remove(z) } else { m.selected.insert(z) }
                        }
                    }
                }
                Text("Tiap file dipasang satu-satu ke folder Art/UI-nya. Folder tidak diganti atau dihapus.")
                    .font(.system(size: 12)).foregroundColor(.secondary).frame(maxWidth: .infinity, alignment: .leading)
                BigButton(title: "Cek Rencana (\(m.selected.count) zip)", icon: "list.bullet.rectangle", filled: false) { m.run(inject: false) }
                    .disabled(m.busy || m.selected.isEmpty)
                BigButton(title: "Pasang (\(m.selected.count) zip)", icon: "square.and.arrow.down.fill") { m.run(inject: true) }
                    .disabled(m.busy || m.selected.isEmpty)

                Card("Sudah terpasang (\(m.backups.count))", icon: "arrow.uturn.backward.circle") {
                    if m.backups.isEmpty { Text("Belum ada.").font(.system(size: 13)).foregroundColor(.secondary) }
                    ForEach(m.backups, id: \.self) { name in
                        HStack {
                            Text(name).font(.system(size: 13)).lineLimit(2)
                            Spacer()
                            Button("Unpatch") { m.unpatch([name]) }
                                .font(.system(size: 13, weight: .semibold)).foregroundColor(.red).disabled(m.busy)
                        }
                        .padding(.vertical, 4)
                    }
                    if m.backups.count > 1 {
                        BigButton(title: "Unpatch Semua", icon: "trash", tint: .red, filled: false) { m.unpatchAll() }.disabled(m.busy)
                    }
                }
                footer
            }
            .padding(16)
        }
        .background(Color(UIColor.systemGroupedBackground).edgesIgnoringSafeArea(.all))
    }

    // ---------- TAB 3: LOG ----------
    func lineColor(_ l: String) -> Color {
        let x = l.lowercased()
        if x.contains("error") || x.contains("gagal") || x.contains("salah") { return .red }
        if x.contains("terpasang") || x.contains("selesai") || x.contains("berhasil") { return .green }
        if x.contains("lewati") || x.contains("peringatan") { return .orange }
        return .primary
    }

    var logTab: some View {
        VStack(spacing: 0) {
            HStack {
                Text("\(m.log.count) baris").font(.system(size: 12)).foregroundColor(.secondary)
                Spacer()
                Button(action: { UIPasteboard.general.string = m.log.joined(separator: "\n") }) {
                    Label("Salin", systemImage: "doc.on.doc")
                }
                Button(action: { m.log = [] }) { Label("Bersihkan", systemImage: "trash") }.foregroundColor(.red)
            }
            .font(.system(size: 13))
            .padding(.horizontal, 16).padding(.vertical, 8)
            Divider()
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 2) {
                        ForEach(Array(m.log.suffix(300).enumerated()), id: \.offset) { i, l in
                            Text(l).font(.system(size: 11, design: .monospaced)).foregroundColor(lineColor(l))
                                .frame(maxWidth: .infinity, alignment: .leading).id(i)
                        }
                        Color.clear.frame(height: 1).id("bawah")
                    }
                    .padding(12)
                }
                .onChange(of: m.log.count) { _ in proxy.scrollTo("bawah", anchor: .bottom) }
            }
        }
        .background(Color(UIColor.systemGroupedBackground).edgesIgnoringSafeArea(.all))
    }
}
