#!/usr/bin/env python3
"""Fetch and normalize a proxy M3U playlist into direct stream URLs.

Required environment variable:
    PLAYLIST_SOURCE_URL - the source M3U endpoint.

The script decodes proxy URL query parameter `p` containing URL-safe Base64
JSON: {"u": "https://origin/stream.m3u8", "h": {"User-Agent": "..."}}.
Entries whose tvg-name or displayed channel title contains "donasi" are
removed (case-insensitive). In kept channel names, the phrase "Tivora TV"
is removed case-insensitively and every ASCII hyphen-minus is removed.
The output is written atomically to iniloh.m3u.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

SOURCE_URL = os.environ.get("PLAYLIST_SOURCE_URL", "").strip()
OUTPUT_FILE = Path("iniloh.m3u")
FETCH_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36"
)
DONASI_WORD = "donasi"
URL_PATTERN = re.compile(r'https?://[^\s,"\']+', re.IGNORECASE)
TVG_NAME_PATTERN = re.compile(r'\btvg-name\s*=\s*"([^"]*)"', re.IGNORECASE)
TVG_NAME_REPLACE_PATTERN = re.compile(r'(\btvg-name\s*=\s*")(.*?)(")', re.IGNORECASE)
TIVORA_TV_PATTERN = re.compile(r'Tivora\s+TV', re.IGNORECASE)
TVG_LOGO_ATTRIBUTE_PATTERN = re.compile(
    r'(?P<space>\s*)\btvg-logo\s*=\s*(?P<quote>["\'])(?P<value>.*?)(?P=quote)',
    re.IGNORECASE,
)


def decode_base64_text(value: str) -> str:
    """Decode a URL-safe Base64 value, tolerating omitted padding."""
    value = value.strip().replace("-", "+").replace("_", "/")
    value += "=" * (-len(value) % 4)
    return base64.b64decode(value).decode("utf-8")


def decode_encoded_option(value: str) -> str:
    """Decode VLC option values written as enc:<base64>; otherwise keep them."""
    value = value.strip()
    if not value.lower().startswith("enc:"):
        return value
    try:
        return decode_base64_text(value[4:])
    except (ValueError, UnicodeDecodeError):
        return value


def decode_proxy_url(url: str) -> tuple[str, dict[str, str]]:
    """Return the origin URL and embedded headers, or the original URL."""
    try:
        encoded = parse_qs(urlsplit(url.strip()).query).get("p", [None])[0]
        if not encoded:
            return url, {}
        payload = json.loads(decode_base64_text(encoded))
        direct_url = payload.get("u")
        raw_headers = payload.get("h") or {}
        if not isinstance(direct_url, str):
            return url, {}
        if urlsplit(direct_url).scheme.lower() not in ("http", "https"):
            return url, {}
        if not isinstance(raw_headers, dict):
            raw_headers = {}
        headers = {
            str(name): str(value)
            for name, value in raw_headers.items()
            if isinstance(value, (str, int, float))
        }
        return direct_url, headers
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return url, {}


def channel_name_has_donasi(extinf_line: str) -> bool:
    """Check only the channel's tvg-name and display title, not logo URLs."""
    tvg_match = TVG_NAME_PATTERN.search(extinf_line)
    tvg_name = tvg_match.group(1) if tvg_match else ""
    display_name = extinf_line.split(",", 1)[1] if "," in extinf_line else ""
    return DONASI_WORD in tvg_name.casefold() or DONASI_WORD in display_name.casefold()


def clean_channel_name(value: str) -> str:
    """Remove the source branding phrase and hyphen-minus from a channel name."""
    value = TIVORA_TV_PATTERN.sub("", value)
    value = value.replace("-", "")
    value = re.sub(r"\s{2,}", " ", value)
    return value.strip()


def is_defira_logo_url(value: str) -> bool:
    """Recognize defira.my.id even when the M3U attribute is escaped or encoded."""
    normalized = value.strip().replace(r"\:", ":").replace(r"\/", "/")
    candidates = (normalized, unquote(normalized))
    for candidate in candidates:
        try:
            hostname = (urlsplit(candidate).hostname or "").lower()
        except ValueError:
            hostname = ""
        if hostname == "defira.my.id" or hostname.endswith(".defira.my.id"):
            return True
        # Fallback for malformed-but-recognizable URLs in M3U attributes.
        if re.search(r"(?:^|[^a-z0-9.-])defira\.my\.id(?:[^a-z0-9.-]|$)", candidate, re.IGNORECASE):
            return True
    return False


def has_defira_tvg_logo(extinf_line: str) -> bool:
    """Return True if a tvg-logo attribute still points to defira.my.id."""
    return any(
        is_defira_logo_url(match.group("value"))
        for match in TVG_LOGO_ATTRIBUTE_PATTERN.finditer(extinf_line)
    )


def remove_defira_tvg_logo(extinf_line: str) -> tuple[str, int]:
    """Remove the entire tvg-logo attribute when its value uses defira.my.id."""
    removed = 0

    def remove_if_defira(match: re.Match[str]) -> str:
        nonlocal removed
        if is_defira_logo_url(match.group("value")):
            removed += 1
            return ""
        return match.group(0)

    cleaned = TVG_LOGO_ATTRIBUTE_PATTERN.sub(remove_if_defira, extinf_line)
    # Never allow a feed entry with a recognized defira logo to pass silently.
    if has_defira_tvg_logo(cleaned):
        raise ValueError("Atribut tvg-logo dari defira.my.id gagal dihapus.")
    return cleaned, removed


def normalize_extinf_channel_names(extinf_line: str) -> tuple[str, int]:
    """Remove selected logo metadata and clean channel names."""
    cleaned, removed_logos = remove_defira_tvg_logo(extinf_line)
    cleaned = TVG_NAME_REPLACE_PATTERN.sub(
        lambda match: match.group(1) + clean_channel_name(match.group(2)) + match.group(3),
        cleaned,
        count=1,
    )
    if "," in cleaned:
        metadata, display_name = cleaned.split(",", 1)
        cleaned = metadata + "," + clean_channel_name(display_name)
    return cleaned, removed_logos


def split_entries(source_text: str) -> tuple[list[str], list[list[str]]]:
    """Split playlist into preamble and EXTINF entries."""
    preamble: list[str] = []
    entries: list[list[str]] = []
    current: list[str] | None = None

    for raw_line in source_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not raw_line.strip():
            continue
        if raw_line.lstrip().upper().startswith("#EXTINF:"):
            if current is not None:
                entries.append(current)
            current = [raw_line]
        elif current is None:
            preamble.append(raw_line)
        else:
            current.append(raw_line)

    if current is not None:
        entries.append(current)
    return preamble, entries


def clean_header_value(value: str) -> str:
    """Prevent a header value from injecting extra M3U lines."""
    return value.replace("\r", "").replace("\n", "").strip()


def normalize_header_name(name: str) -> str:
    lowered = name.strip().lower()
    return {
        "user-agent": "User-Agent",
        "referer": "Referer",
        "referrer": "Referer",
        "origin": "Origin",
    }.get(lowered, name.strip())


def parse_entry_headers(entry: list[str]) -> tuple[dict[str, str], list[str]]:
    """Read legacy VLC options / EXTHTTP metadata and remove encoded forms."""
    headers: dict[str, str] = {}
    kept: list[str] = []

    for raw_line in entry:
        line = raw_line.strip()
        upper = line.upper()
        if upper.startswith("#EXTVLCOPT:"):
            option = line.split(":", 1)[1]
            if "=" in option:
                key, value = option.split("=", 1)
                key_lower = key.strip().lower()
                if key_lower in ("http-user-agent", "http-referrer", "http-origin"):
                    header_name = {
                        "http-user-agent": "User-Agent",
                        "http-referrer": "Referer",
                        "http-origin": "Origin",
                    }[key_lower]
                    headers[header_name] = clean_header_value(decode_encoded_option(value))
                    continue
            kept.append(raw_line)
            continue

        if upper.startswith("#EXTHTTP:"):
            raw_json = line.split(":", 1)[1]
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    for key, value in parsed.items():
                        headers[normalize_header_name(str(key))] = clean_header_value(str(value))
                    continue
            except (ValueError, TypeError):
                pass
            kept.append(raw_line)
            continue

        kept.append(raw_line)

    return headers, kept


def convert_entry(entry: list[str]) -> tuple[list[str], int]:
    """Decode URLs and place request headers directly before each stream URL."""
    option_headers, kept_lines = parse_entry_headers(entry)
    output: list[str] = []
    decoded_count = 0

    for raw_line in kept_lines:
        stripped = raw_line.strip()

        # Also decode proxy-wrapped tvg-logo (and other URL metadata) so the
        # output no longer points at the source proxy for those assets.
        if stripped.startswith("#"):
            def replace_metadata_url(match: re.Match[str]) -> str:
                direct_url, _ = decode_proxy_url(match.group(0))
                return direct_url

            output.append(URL_PATTERN.sub(replace_metadata_url, raw_line))
            continue

        if stripped.lower().startswith(("http://", "https://")):
            direct_url, embedded_headers = decode_proxy_url(stripped)
            if direct_url != stripped:
                decoded_count += 1

            final_headers = dict(option_headers)
            for name, value in embedded_headers.items():
                final_headers[normalize_header_name(name)] = clean_header_value(value)

            user_agent = final_headers.get("User-Agent")
            referer = final_headers.get("Referer")
            extra_headers = {
                key: value
                for key, value in final_headers.items()
                if key.lower() not in ("user-agent", "referer", "referrer") and value
            }

            if user_agent:
                output.append(f"#EXTVLCOPT:http-user-agent={user_agent}")
            if referer:
                output.append(f"#EXTVLCOPT:http-referrer={referer}")
            if extra_headers:
                output.append(
                    "#EXTHTTP:" + json.dumps(extra_headers, ensure_ascii=False, separators=(",", ":"))
                )
            output.append(direct_url)
            continue

        output.append(raw_line)

    return output, decoded_count


def convert_playlist(source_text: str) -> tuple[str, dict[str, int]]:
    preamble, entries = split_entries(source_text)
    kept_entries: list[list[str]] = []
    skipped_donasi = 0
    decoded_stream_urls = 0
    removed_defira_logos = 0

    for entry in entries:
        extinf_line = entry[0].strip()
        if channel_name_has_donasi(extinf_line):
            skipped_donasi += 1
            continue
        # Clean channel labels in both tvg-name and the visible name after
        # the EXTINF comma. Do not alter URLs, logo URLs, or group-title.
        normalized_extinf, removed = normalize_extinf_channel_names(extinf_line)
        removed_defira_logos += removed
        entry = [normalized_extinf] + entry[1:]
        normalized, decoded = convert_entry(entry)

        # IMPORTANT: convert_entry decodes proxy URLs embedded inside EXTINF
        # attributes (including tvg-logo). Run the Defira logo filter AGAIN
        # after URL decoding, otherwise a proxy URL that resolves to
        # defira.my.id slips through the first pass.
        if normalized and normalized[0].lstrip().upper().startswith("#EXTINF:"):
            normalized[0], removed_after_decode = normalize_extinf_channel_names(
                normalized[0].strip()
            )
            removed_defira_logos += removed_after_decode
            if has_defira_tvg_logo(normalized[0]):
                raise ValueError(
                    "tvg-logo Defira masih tersisa setelah URL proxy didekode."
                )

        kept_entries.append(normalized)
        decoded_stream_urls += decoded

    output_lines = list(preamble)
    for entry in kept_entries:
        output_lines.extend(entry)

    result = "\n".join(output_lines).strip() + "\n"
    # Final safety net: never publish any tvg-logo attribute that still
    # contains the Defira domain after proxy metadata has been decoded.
    for output_line in result.splitlines():
        if output_line.lstrip().upper().startswith("#EXTINF:") and has_defira_tvg_logo(output_line):
            raise ValueError("Validasi akhir gagal: tvg-logo defira.my.id masih ada.")
    stats = {
        "source_entries": len(entries),
        "kept_entries": len(kept_entries),
        "skipped_donasi": skipped_donasi,
        "decoded_stream_urls": decoded_stream_urls,
        "removed_defira_logos": removed_defira_logos,
    }
    return result, stats


def fetch_source() -> str:
    if not SOURCE_URL:
        raise RuntimeError("GitHub Secret PLAYLIST_SOURCE_URL belum diatur.")

    request = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": FETCH_USER_AGENT, "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8-sig", errors="replace")


def write_atomically(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False
        ) as temporary:
            temporary.write(content)
            temp_name = temporary.name
        os.replace(temp_name, path)
    finally:
        if temp_name and os.path.exists(temp_name):
            os.unlink(temp_name)


def main() -> None:
    source = fetch_source()
    if "#EXTM3U" not in source[:2000].upper():
        raise RuntimeError("Sumber tidak mengembalikan playlist M3U; file lama tidak diubah.")

    converted, stats = convert_playlist(source)
    if stats["source_entries"] == 0:
        raise RuntimeError("Tidak ditemukan entri #EXTINF; file lama tidak diubah.")
    if stats["kept_entries"] == 0:
        raise RuntimeError("Semua channel terfilter atau sumber kosong; file lama tidak diubah.")
    if stats["decoded_stream_urls"] == 0:
        raise RuntimeError("Tidak ada URL proxy yang berhasil didekode; file lama tidak diubah.")
    if not converted.startswith("#EXTM3U"):
        raise RuntimeError("Hasil konversi tidak valid; file lama tidak diubah.")

    write_atomically(OUTPUT_FILE, converted)
    print(
        "Berhasil memperbarui playlist: "
        f"{stats['kept_entries']} channel disimpan, "
        f"{stats['skipped_donasi']} channel Donasi dilewati, "
        f"{stats['decoded_stream_urls']} URL streaming didekode, "
        f"{stats['removed_defira_logos']} atribut tvg-logo dari defira.my.id dihapus. "
        "Nama channel dibersihkan dari teks 'Tivora TV' dan karakter '-'."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
