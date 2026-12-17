# Akses Plugin untuk Agen: API Registrasi Tool + Jembatan UI

Tanggal: 2026-12-17 · Target versi: Q-Copilot MCP 2.6.0

## 1. Maksud

Saat ini agen MCP hanya bisa memakai fungsi inti QGIS. Fungsi plugin lain (contoh pertama: KUGI)
tidak terjangkau, kecuali lewat `run_pyqgis` yang harus dijalankan manual oleh user. Membuat
adapter khusus untuk tiap plugin tidak akan terkejar karena jumlah plugin QGIS ribuan.

Spesifikasi ini menambahkan dua jalur akses dengan satu kendali yang dipegang user:

1. **API registrasi tool (jalur utama).** Plugin, atau adapter bawaan Q-Copilot, mendaftarkan
   fungsi sebagai tool. Agen memanggilnya dengan parameter terstruktur dan menerima hasil
   terstruktur.
2. **Jembatan UI (cadangan).** Agen boleh membuka menu atau dialog plugin, lalu user yang
   melanjutkan di dialog itu.
3. **Kendali tiga tingkat per plugin**, yaitu Mati / Buka UI saja / Tool + Buka UI, di dialog
   baru **Plugins** pada panel Q-Copilot MCP.

Polanya sengaja meniru Processing provider: penulis plugin yang paling paham fungsinya, jadi
merekalah yang menyediakan tool. Q-Copilot hanya mengatur keamanan: tingkat akses, mode
Permission, dialog persetujuan, dan log.

## 2. Tujuan, non-tujuan, anti-tujuan

**Tujuan**
- Penulis plugin bisa menyediakan tool untuk agen tanpa menjadikan Q-Copilot MCP dependensi wajib.
- KUGI langsung bisa dipakai agen lewat adapter bawaan yang memakai API yang sama.
- User menentukan plugin mana yang boleh diakses dan sampai tingkat apa.
- Berfungsi di semua klien MCP, tanpa bergantung pada notifikasi `tools/list_changed`.

**Non-tujuan (versi ini)**
- Mengisi atau menekan widget di dalam dialog plugin secara otomatis.
- Mendaftarkan tool plugin sebagai tool MCP asli yang dinamis (`listChanged: true`). Bisa
  menyusul tanpa mengubah API pendaftaran.
- Interaksi peta (klik, gambar, pilih dengan mouse).
- Akses ke plugin inti QGIS (Processing, DB Manager, MetaSearch, provider GRASS/SAGA/OTB).
  Processing sudah terjangkau lewat `run_processing`.
- Memasang, memperbarui, atau mengaktifkan plugin.

**Anti-tujuan, yaitu kegagalan meskipun secara teknis berjalan**
- Agen bisa melihat atau menyentuh plugin yang belum dinyalakan user.
- Tool plugin bisa melewati mode Ask/Careful/Autopilot.
- "Allow for this session" untuk satu tool plugin ikut menyetujui tool plugin lain.
- Penulis plugin harus `import` Q-Copilot, atau plugin mereka rusak saat Q-Copilot tidak terpasang.
- Kode plugin luar dijalankan lewat `exec`/`eval`, atau scanner plugins.qgis.org menolak rilis.

## 3. Batasan dari kode yang ada

- **Daftar tool MCP dibangun sekali** saat `McpBridge` dibuat (`McpBridge._build_tool_list`
  di `core/mcp_bridge.py`), dan server mengumumkan `listChanged: False` (`core/mcp_server.py`).
  Tool plugin yang muncul belakangan tidak boleh bergantung pada perubahan daftar itu.
- **Semua akses QGIS berjalan di main thread** lewat `McpBridge.run_on_main`. Satu tool
  berjalan pada satu waktu (`_call_lock`), dengan batas waktu 600 detik.
- **Persetujuan per sesi disimpan berdasarkan nama tool** (`needs_user_approval`,
  `_approved[session_id]`). Tool pengantar tunggal perlu kunci persetujuan per tool plugin.
- **Pengaturan disimpan di `SettingsStore`** sebagai JSON per kunci. Polanya sudah ada di
  `connected_folders_json` dan `connected_browser_sources_json`.
- **Urutan muat plugin tidak dijamin.** Plugin lain bisa dimuat sebelum atau sesudah Q-Copilot MCP.
- Harus berjalan di QGIS 3.28–4.x (Qt5 dan Qt6), dan lolos scanner plugins.qgis.org
  (Bandit, Flake8): tanpa `exec`/`eval`, tanpa dependensi pip baru.

## 4. Pendekatan yang dipertimbangkan

| | Pendekatan | Untung | Rugi |
|---|---|---|---|
| A | Tool plugin menjadi tool MCP asli, plus notifikasi `tools/list_changed` | Paling alami untuk agen | Dukungan klien beragam, dan transport harus bisa mengirim notifikasi dari server |
| **B** | **Empat tool tetap sebagai pengantar** (`list_plugin_tools`, `call_plugin_tool`, `list_plugin_actions`, `trigger_plugin_action`) | Berfungsi di semua klien, dan plugin boleh dimuat kapan saja | Agen perlu satu langkah ekstra, dan validasi argumen dilakukan server |
| C | Manifest deklaratif `qcopilot_tools.json` di folder plugin | Tanpa panggilan API | Tetap butuh kode Python, kesalahan baru ketahuan saat dipanggil, pola asing bagi penulis plugin |

**Dipilih: B.** User menyetujuinya di percakapan. Kontrak pendaftaran (bagian 5) dibuat
identik dengan yang dibutuhkan A, supaya peningkatan ke A nanti tidak menuntut perubahan di
plugin. Tiga tingkat akses per plugin juga keputusan user.

## 5. Kontrak untuk penulis plugin (API v1)

### 5.1 Cara mendaftar: hook tarik (utama)

Plugin cukup menambahkan satu method di kelas plugin-nya. Tidak ada import dari Q-Copilot.

```python
class MyPlugin:
    def qcopilot_mcp_tools(self, api):
        """Dipanggil oleh Q-Copilot MCP. Abaikan bila api.API_VERSION tidak didukung."""
        if not api.API_VERSION.startswith("1."):
            return
        api.register_tool(
            name="validate_layer",
            description="Validasi layer terhadap skema KUGI ...",
            parameters={"type": "object", "properties": {...}, "required": [...]},
            handler=self._mcp_validate_layer,   # dict -> dict, dijalankan di main thread
            danger="read",                      # read | write | destructive
        )
```

Q-Copilot memanggil `qcopilot_mcp_tools(api)` milik setiap plugin yang punya method itu.
Pemanggilannya *lazy*: pertama kali saat tool plugin dibutuhkan, lalu diulang setiap kali
himpunan `qgis.utils.plugins` berubah (plugin dimuat, dilepas, atau di-reload). Dengan cara
ini urutan muat plugin tidak lagi jadi masalah. `api` di sini sudah terikat ke plugin pemanggil,
jadi `plugin` tidak perlu diisi.

### 5.2 Cara mendaftar: dorong (opsional)

Untuk plugin yang ingin mendaftar sendiri saat `initGui`:

```python
mcp = qgis.utils.plugins.get("q_copilot_mcp")
if mcp is not None and hasattr(mcp, "api"):
    mcp.api.register_tool(plugin="my_plugin", name=..., ...)
# di unload():
    mcp.api.unregister_plugin("my_plugin")
```

### 5.3 Aturan `register_tool`

| Argumen | Aturan |
|---|---|
| `plugin` | Kunci plugin di `qgis.utils.plugins` (nama foldernya). Diisi otomatis pada hook tarik. Pada mode dorong, harus kunci plugin yang benar-benar dimuat. |
| `name` | `^[a-z][a-z0-9_]{1,47}$`. Nama lengkap yang dilihat agen adalah `<plugin>.<name>`, misalnya `kugi.validate_layer`. |
| `description` | Wajib, 1–1024 karakter. Dibersihkan dari karakter kontrol. |
| `parameters` | JSON Schema bertipe `object`. Disaring dengan `sanitize_schema(..., "openai")`, sehingga hanya kunci yang diizinkan di `tool_registry.py` yang tersisa. |
| `handler` | Callable `(dict) -> dict`. Selalu dipanggil di main thread. Hasil yang bukan `dict` dibungkus `{"result": ...}`. |
| `danger` | `read` \| `write` \| `destructive`. Default `read`. |
| `dynamic_danger` | Opsional. Callable `(dict) -> str` yang mengembalikan level danger berdasarkan argumen panggilan, misalnya `destructive` saat `overwrite=true`. Jika melempar exception atau mengembalikan nilai di luar tiga level, yang dipakai adalah `danger`. |

- Mendaftarkan nama yang sama lagi akan **mengganti** yang lama, misalnya saat plugin di-reload.
- Argumen tidak sah memicu `ValueError` dengan pesan jelas di sisi penulis plugin. Pendaftaran
  yang gagal tidak memengaruhi tool lain.
- `api.API_VERSION = "1.0"`. Perubahan yang tidak kompatibel menaikkan angka mayor.
- `api.unregister_plugin(plugin)` menghapus semua tool milik plugin itu.

### 5.4 Prioritas plugin vs adapter bawaan

Jika plugin menyediakan tool sendiri (lewat hook atau dorong), **adapter bawaan untuk plugin itu
tidak dipakai**. Penulis plugin selalu didahulukan.

## 6. Tingkat akses per plugin

### 6.1 Tiga tingkat

| Tingkat | Nilai simpan | Yang boleh dilakukan agen |
|---|---|---|
| Mati | `off` | Tidak ada. Plugin tidak muncul di hasil tool apa pun, kecuali sebagai jumlah "N plugin tersembunyi". |
| Buka UI saja | `ui` | `list_plugin_actions` dan `trigger_plugin_action` |
| Tool + Buka UI | `tools` | Seperti `ui`, ditambah `list_plugin_tools` dan `call_plugin_tool` |

- Disimpan di `SettingsStore` dengan kunci `plugin_access_json`, berisi `{"kugi": "tools", ...}`.
  Kunci yang tidak ada dianggap `off`.
- Plugin yang baru terpasang selalu mulai dari `off`.
- **Selalu dikecualikan** dan tidak tampil di dialog: `q_copilot_mcp`, `q_copilot`,
  `plugin_reloader`, dan semua plugin inti QGIS. Plugin inti dikenali dari foldernya yang
  berada di bawah `QgsApplication.pkgDataPath()/python/plugins`.
- Pemeriksaan tingkat dilakukan **setiap kali tool dipanggil**, bukan disimpan di cache. Perubahan
  di dialog langsung berlaku.

### 6.2 Dialog "Plugins"

Tombol baru di baris pintasan panel, di samping Folders dan Data Connections
(`ui/mcp_panel.py`), dengan ikon vektor `plugin` atau `puzzle`. Teks bantuannya:
"Plugins — choose which plugins agents may open or call".

```
┌ Q-Copilot MCP — Plugin Access ──────────────────────────────┐
│ Plugin                Agent access         Tools            │
│ ─────────────────────────────────────────────────────────── │
│ KUGI 1.1.1            [ Tools + Open UI ▾] 6 (built-in)     │
│ GeoCoding             [ Open UI only    ▾] —                │
│ SelectWithin          [ Off             ▾] —                │
│                                                             │
│ New plugins always start as "Off".               [Close]    │
└─────────────────────────────────────────────────────────────┘
```

- Kolom Tools berisi `N (plugin)` jika plugin mendaftar sendiri, `N (built-in)` jika lewat
  adapter bawaan, dan `—` jika tidak ada tool.
- Teks UI dalam bahasa Inggris, mengikuti dialog lain di plugin ini.
- Setiap perubahan tingkat dicatat di log aktivitas panel.

## 7. Empat tool MCP baru

Didaftarkan di `ToolRegistry` seperti tool lain (kategori `plugins`), sehingga ikut daftar statis.

### 7.1 `list_plugin_tools` (read)
- Input: `plugin` (opsional, untuk menyaring).
- Output: plugin bertingkat `tools`, beserta versi, sumber tool (`plugin`/`built-in`), dan daftar
  tool (`name` lengkap, `description`, `danger`, `parameters`). Ditambah `hidden_plugins: N`
  dan saran: "Ask the user to enable plugins in the Q-Copilot MCP panel (Plugins button)".

### 7.2 `call_plugin_tool` (danger dinamis)
- Input: `tool` (nama lengkap `plugin.name`) dan `arguments` (object).
- `dynamic_danger` mengembalikan danger milik tool tujuan (hasil `dynamic_danger` tool itu
  jika ada, selain itu `danger`-nya). Dengan begitu mode Ask menolak
  tool `write` plugin, dan mode Careful meminta persetujuan, persis seperti tool bawaan.
- **Kunci persetujuan per sesi adalah `call_plugin_tool:<plugin.name>`**, bukan
  `call_plugin_tool`. Untuk itu `ToolSpec` mendapat field opsional
  `approval_key: Callable[[dict], str] | None`, dan `_prepare_on_main` memakainya saat
  memanggil `needs_user_approval` dan menyimpan ke `_approved`.
- Dialog persetujuan menampilkan nama plugin, nama tool, dan argumennya. Teks ringkas yang
  dibuat `humanize_tool_call` perlu menangani nama tool ini.
- Urutan pemeriksaan: tool ada → plugin masih dimuat → tingkat `tools` → argumen sah menurut
  skema → mode/persetujuan → jalankan.
- *(Keputusan perancang)* Tiga pemeriksaan pertama mengembalikan **error yang sama**, yaitu
  `UNKNOWN_TOOL` dengan saran "Call list_plugin_tools; if the plugin is hidden, ask the user to
  enable it with the Plugins button". Tool milik plugin `off` tidak bisa dibedakan dari tool yang
  tidak ada, sesuai anti-tujuan. Aturan yang sama berlaku untuk `id` di `trigger_plugin_action`.
- **Validasi argumen** memakai validator kecil tanpa dependensi. Validator ini memeriksa
  `required`, `type` (object, array, string, number, integer, boolean), `enum`,
  `minimum`/`maximum`, dan `items` satu tingkat. Kegagalan menghasilkan `BAD_ARGUMENT`
  beserta jalur field-nya.
- Exception dari handler ditangkap dan menjadi `PLUGIN_TOOL_ERROR`, berisi tipe dan pesan
  exception (setelah `scrub_payload`). Q-Copilot tetap berjalan.

### 7.3 `list_plugin_actions` (read)
- Output: aksi menu milik plugin bertingkat `ui` atau `tools`. Tiap aksi berisi `id`, jalur menu
  (misalnya `Vector > KUGI > KUGI`), tooltip, dan status enabled.
- **Atribusi aksi ke plugin** dilakukan dengan menelusuri menu Plugins, Vector, Raster, Database,
  Web, dan Mesh di `iface`. Submenu yang judulnya (setelah membuang `&`, tanpa membedakan
  huruf besar-kecil) sama dengan `name` di metadata plugin dianggap milik plugin itu.
- Aksi yang tidak bisa diatribusikan, termasuk ikon toolbar yang berdiri sendiri, **tidak
  ditampilkan** (gagal tertutup).
- `id` stabil selama sesi QGIS, misalnya `kugi:Vector/KUGI/KUGI`.

### 7.4 `trigger_plugin_action` (read, `always_confirm=True`)
- Input: `id`.
- **Keputusan user:** tool ini tetap tersedia di mode Ask, karena membuka dialog belum mengubah
  apa pun dan perubahan hanya terjadi kalau user sendiri yang bertindak di dialog. Karena itu
  danger-nya `read`, sehingga lolos gerbang Ask di `_prepare_on_main`. `always_confirm=True`
  memastikan dialog persetujuan muncul di **setiap** mode, termasuk Autopilot, dan tanpa pilihan
  "Allow for this session". Anotasi MCP-nya otomatis `readOnlyHint: false` karena
  `always_confirm`. Butir 4 `MCP_INSTRUCTIONS` perlu menyebut bahwa membuka UI plugin selalu
  meminta persetujuan, juga di mode Ask.
- Dijalankan dengan `QTimer.singleShot(0, action.trigger)` supaya dialog modal tidak menahan
  bridge. Tool langsung kembali dengan `status: "opened"` dan instruksi: "The plugin UI is open
  for the user. Q-Copilot cannot see or fill it; ask the user to continue there, then verify the
  result with the other tools."
- Diperiksa lagi saat dijalankan: aksi masih ada, masih enabled, dan plugin bertingkat `ui`/`tools`.

## 8. Adapter bawaan dan adapter KUGI

### 8.1 Struktur
- Folder `adapters/`, satu modul per plugin. Tiap modul menyediakan `PLUGIN_ID = "kugi"`,
  `TESTED_VERSIONS = ("1.1.1",)`, dan `register(api, package_name)`.
- Modul plugin tujuan diimpor dengan `importlib.import_module(package_name + ".kugi_api")`.
  `package_name` diambil dari `type(qgis.utils.plugins[PLUGIN_ID]).__module__`. Tidak ada
  `exec`/`eval`, dan tidak ada salinan kode plugin lain.
- Jika versi plugin terpasang tidak ada di `TESTED_VERSIONS`, adapter tetap mendaftar, tetapi
  setiap hasilnya memuat `_adapter_warning`. Jika impor atau atribut yang dibutuhkan hilang,
  adapter tidak mendaftar, dan dialog Plugins menampilkan "built-in adapter incompatible".

### 8.2 Tool KUGI (berdasarkan KUGI 1.1.1)

| Tool | Danger | Memanggil di KUGI | Catatan |
|---|---|---|---|
| `kugi.search_catalog` | read | `kugi_api.index_features()`, cadangan `fetch_categories()` + `fetch_feature_types()` | Cari berdasarkan kata kunci atau kode, dibatasi `limit` |
| `kugi.get_schema` | read | `kugi_api.fetch_schema(code)` | Field, tipe, definisi, domain (dipotong bila panjang), token geometri, skala |
| `kugi.validate_layer` | read | `validator.validate(layer, schema, shapefile_target)` + `summarize()` | Issue dikelompokkan per tingkat. Contoh ID fitur maksimal 20 per issue |
| `kugi.standardize_layer` | write | `mapping.MappingState` → `auto_match()` → pemetaan dari argumen → `state.validate()` → `builder.build_memory_layer()` → layer ditambahkan ke project → `validator.validate()` | Argumen `mapping` (`{field_kugi: {mode, source, constant}}`), `extras`, dan `dry_run`. Pada `dry_run`, hanya usulan pemetaan dan masalah pemetaan yang dikembalikan, tanpa membangun layer |
| `kugi.export` | write, atau destructive bila `overwrite=true` | `builder.write_outputs(layer, folder, basename, formats, write_qml)` | `folder` wajib di Connected Folder berizin tulis (`resolve_in_connected_folders(..., require_write=True)`). Lihat aturan penimpaan di bawah |
| `kugi.create_template` | write | `builder.build_empty_layer(state, crs)` → layer memori di project | Ekspor ke berkas lewat `kugi.export` |

- **Aturan penimpaan `kugi.export` (keputusan user).** KUGI `write_outputs` menimpa file tanpa
  bertanya. Sebelum memanggilnya, adapter memeriksa berkas yang akan ditulis
  (`<basename>.shp` beserta pendampingnya `.shx`/`.dbf`/`.prj`/`.cpg`, `<basename>.gpkg`, dan
  `<basename>.qml`, sesuai `formats` dan `write_qml`).
  - Ada yang sudah ada dan `overwrite` tidak `true`: tolak dengan `FILE_EXISTS`, sebutkan daftar
    berkasnya, dengan saran "Ask the user, then call again with overwrite=true, or choose another
    basename".
  - `overwrite=true`: `dynamic_danger` mengembalikan `destructive`, jadi mode Careful selalu
    menampilkan dialog persetujuan dengan ikon peringatan. Default `overwrite` adalah `false`.
- `layer` di semua tool diresolusi dengan `resolve_qgis_layer` (nama atau ID).
- Alur yang diharapkan: `search_catalog` → `get_schema` → `standardize_layer(dry_run=true)` →
  user mengoreksi pemetaan di chat → `standardize_layer` → user memeriksa di Attribute Table →
  `export`.
- **Jaringan.** `fetch_schema` memakai `QgsBlockingNetworkRequest` di main thread, jadi panggilan
  pertama per kode bisa membuat QGIS diam beberapa detik. Panggilan berikutnya memakai cache
  KUGI (7 hari). Diterima untuk versi ini dan dicatat di deskripsi tool. Memindahkannya ke
  `PREFETCH_TOOLS` adalah perbaikan lanjutan.

## 9. Perubahan lain

- `MCP_INSTRUCTIONS` mendapat butir 10: plugin pihak ketiga diakses lewat `list_plugin_tools` →
  `call_plugin_tool`. Jika tidak ada tool, `list_plugin_actions` → `trigger_plugin_action` untuk
  membuka UI-nya bagi user. Jika plugin tersembunyi, minta user menyalakannya di tombol Plugins.
- `plugin.py` membuat objek `api` dan memasangnya sebagai atribut instance plugin (`self.api`).
  Di `unload()`, semua pendaftaran dibersihkan.
- README: bagian baru "For plugin authors" berisi contoh hook 5.1, aturan 5.3, dan penjelasan
  tiga tingkat akses.
- `metadata.txt`: versi 2.6.0 dan changelog. Ingat aturan tanpa tanda `%` telanjang.

## 10. Diserahkan ke pembangun

- Tata letak modul. Usulan: `core/plugin_access.py` (penyimpanan tingkat dan daftar plugin yang
  memenuhi syarat), `core/plugin_api.py` (API v1, registri tool plugin, validator argumen),
  `tools/plugin_bridge_tools.py` (empat tool MCP), `adapters/kugi.py`, dan
  `ui/plugins_dialog.py`.
- Bentuk persis JSON keluaran tiap tool, selama mengikuti gaya `tool_error` dan hasil tool yang
  sudah ada.
- Pengujian. Bagian murni Python (aturan nama, validator argumen, penyimpanan tingkat akses,
  kunci persetujuan) diuji tanpa QGIS. Bagian QGIS diverifikasi manual di QGIS 3.44 dengan KUGI
  1.1.1, sesuai catatan setup pengembangan (plugin dimuat lewat `QGIS_PLUGINPATH`).
- Batas ukuran hasil tool plugin memakai mekanisme yang sudah ada (`MAX_TEXT_CHARS`).
