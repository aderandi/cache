# Automatic VOD M3U updater

Repository ini mengambil playlist M3U dari sumber, mendekode URL proxy `p` menjadi URL media langsung, lalu memperbarui `VOD_DIRECT.m3u` secara otomatis melalui GitHub Actions.

## Pasang

1. Upload `update_vod.py` ke root repository.
2. Upload folder `.github/workflows/` beserta `update-vod.yml`.
3. Buka **Settings → Secrets and variables → Actions → New repository secret**.
4. Isi:
   - Name: `VOD_SOURCE_URL`
   - Secret: URL sumber playlist lengkap (termasuk key).
5. Buka **Actions → Update VOD M3U → Run workflow** untuk tes pertama.

Jika berhasil, file `VOD_DIRECT.m3u` akan muncul di root repository.

## Jadwal

Workflow berjalan setiap 6 jam pada menit ke-17 (UTC), dan dapat dijalankan manual dari tab Actions. Jadwal GitHub Actions mengikuti UTC secara default.

## URL M3U dari GitHub

Untuk repository `OWNER/REPO` dengan branch `main`:

`https://raw.githubusercontent.com/OWNER/REPO/main/VOD_DIRECT.m3u`

Ganti `OWNER/REPO` dengan nama repository Anda.

## Keamanan

- Simpan URL sumber dan key hanya di GitHub Secret `VOD_SOURCE_URL`.
- Sebaiknya repository private jika isi playlist tidak dimaksudkan untuk publik.
- File M3U hasil tetap dapat diakses publik jika memakai URL raw pada repository public.
- Script menolak mengganti file jika sumber bukan M3U atau tidak ada URL video yang berhasil didekode.
- Keberhasilan ekstraksi tidak berarti setiap stream masih aktif atau tersedia untuk didistribusikan; pastikan Anda memiliki hak akses/penggunaan atas kontennya.
