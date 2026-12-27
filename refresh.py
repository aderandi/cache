#!/usr/bin/env python3
"""Fetch, normalize, and write the M3U feed to iniloh.m3u.

Required GitHub Actions secret/environment variable: SOURCE_URL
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
from urllib.parse import parse_qs, unquote, urlsplit

SOURCE_URL = os.environ.get("SOURCE_URL", "").strip()
OUTPUT_FILE = Path("iniloh.m3u")
FETCH_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36"
)

EXTINF_RE = re.compile(r"^\s*#EXTINF:", re.IGNORECASE)
TVG_NAME_RE = re.compile(
    r"(?P<prefix>\btvg-name\s*=\s*)(?P<quote>['\"])(?P<value>.*?)(?P=quote)",
    re.IGNORECASE,
)
TVG_LOGO_RE = re.compile(
    r"(?P<space>\s+)tvg-logo\s*=\s*(?P<value>\"[^\"]*\"|'[^']*'|[^\s,]+)",
    re.IGNORECASE,
)


def normalize_url_text(value: str) -> str:
    """Normalize common backslash-escaped URL forms used in M3U attributes."""
    return value.strip().replace(r"\:", ":").replace(r"\/", "/").replace("\\\\", "")


def decode_b64_json(encoded: str) -> dict:
    encoded = unquote(encoded.strip()).replace(" ", "+")
    encoded += "=" * (-len(encoded) % 4)
    raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
    payload = json.loads(raw.decode("utf-8-sig"))
    return payload if isinstance(payload, dict) else {}


def decode_proxy_url(value: str) -> tuple[str, dict[str, str]]:
    """Decode a proxy URL's p=Base64(JSON) parameter into u and h."""
    original = value.strip()
    candidate = normalize_url_text(original)
    try:
        query = parse_qs(urlsplit(candidate).query, keep_blank_values=True)
        encoded = query.get("p", [None])[0]
        if not encoded:
            return candidate, {}
        payload = decode_b64_json(encoded)
        direct = payload.get("u")
        raw_headers = payload.get("h") or {}
        if not isinstance(direct, str):
            return candidate, {}
        direct = normalize_url_text(direct)
        if urlsplit(direct).scheme.lower() not in ("http", "https"):
            return candidate, {}
        headers = {}
        if isinstance(raw_headers, dict):
            headers = {str(k): str(v) for k, v in raw_headers.items() if v is not None}
        return direct, headers
    except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return candidate, {}


def unquote_attribute(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def logo_target_url(value: str) -> str:
    """Resolve wrapped logo URL(s) to the actual target, up to three layers."""
    current = normalize_url_text(unquote_attribute(value))
    for _ in range(3):
        direct, _headers = decode_proxy_url(current)
        if direct == current:
            break
        current = direct
    return unquote(current).casefold()


def is_defira_logo(value: str) -> bool:
    target = logo_target_url(value)
    try:
        host = (urlsplit(target).hostname or "").lower()
    except ValueError:
        host = ""
    return host == "defira.my.id" or host.endswith(".defira.my.id")


def remove_defira_logo(extinf_line: str) -> tuple[str, int]:
    """Remove the complete tvg-logo attribute if its resolved host is Defira."""
    removed = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal removed
        raw_value = match.group("value")
        if is_defira_logo(raw_value):
            removed += 1
            return ""
        return match.group(0)

    cleaned = TVG_LOGO_RE.sub(replace, extinf_line)
    # Fail closed: no EXTINF row is allowed to retain a Defira tvg-logo.
    if any(is_defira_logo(m.group("value")) for m in TVG_LOGO_RE.finditer(cleaned)):
        raise RuntimeError("Masih ada tvg-logo defira.my.id setelah proses penghapusan.")
    return cleaned, removed


def split_extinf(line: str) -> tuple[str, str]:
    """Split metadata and display title at the first comma outside quotes."""
    quote = None
    for index, char in enumerate(line):
        if quote:
            if char == quote:
                quote = None
        elif char in ('"', "'"):
            quote = char
        elif char == ",":
            return line[:index], line[index + 1 :]
    return line, ""


def clean_channel_name(value: str) -> str:
    value = re.sub(r"Tivora\s+TV", "", value, flags=re.IGNORECASE)
    value = value.replace("-", "")
    return re.sub(r"\s{2,}", " ", value).strip()


def get_tvg_name(line: str) -> str:
    match = TVG_NAME_RE.search(line)
    return match.group("value") if match else ""


def channel_has_donasi(extinf_line: str) -> bool:
    _metadata, title = split_extinf(extinf_line)
    tvg_name = get_tvg_name(extinf_line)
    return "donasi" in tvg_name.casefold() or "donasi" in title.casefold()


def normalize_extinf(line: str) -> tuple[str, int]:
    line, removed = remove_defira_logo(line)

    def clean_tvg(match: re.Match[str]) -> str:
        return match.group("prefix") + match.group("quote") + clean_channel_name(match.group("value")) + match.group("quote")

    line = TVG_NAME_RE.sub(clean_tvg, line)
    metadata, title = split_extinf(line)
    if title:
        line = metadata + "," + clean_channel_name(title)
    return line, removed


def decode_option(value: str) -> str:
    value = value.strip()
    if not value.lower().startswith("enc:"):
        return value
    encoded = value[4:]
    encoded += "=" * (-len(encoded) % 4)
    try:
        return base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return value


def canonical_header(name: str) -> str:
    key = name.strip().lower()
    return {
        "user-agent": "User-Agent",
        "referer": "Referer",
        "referrer": "Referer",
        "origin": "Origin",
    }.get(key, name.strip())


def safe_header(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").strip()


def parse_header_directive(line: str, headers: dict[str, str]) -> bool:
    """Read supported VLC/EXTHTTP header directives. Return True if consumed."""
    stripped = line.strip()
    upper = stripped.upper()
    if upper.startswith("#EXTHTTP:"):
        try:
            payload = json.loads(stripped.split(":", 1)[1])
            if isinstance(payload, dict):
                for key, value in payload.items():
                    headers[canonical_header(str(key))] = safe_header(str(value))
                return True
        except (ValueError, TypeError):
            return False
        return False

    if upper.startswith("#EXTVLCOPT:"):
        option = stripped.split(":", 1)[1]
        if "=" not in option:
            return False
        key, value = option.split("=", 1)
        key = key.strip().lower()
        if key in ("http-user-agent", "http-referrer", "http-origin"):
            name = {
                "http-user-agent": "User-Agent",
                "http-referrer": "Referer",
                "http-origin": "Origin",
            }[key]
            headers[name] = safe_header(decode_option(value))
            return True
        if key == "http-header" and ":" in value:
            header_name, header_value = value.split(":", 1)
            headers[canonical_header(header_name)] = safe_header(decode_option(header_value))
            return True
    return False


def convert_entry(entry: list[str]) -> tuple[list[str], int]:
    headers: dict[str, str] = {}
    body_lines: list[str] = []
    for line in entry[1:]:
        if not parse_header_directive(line, headers):
            body_lines.append(line)

    output = [entry[0]]
    decoded_urls = 0
    for line in body_lines:
        stripped = line.strip()
        if stripped.startswith(("http://", "https://")):
            direct, embedded_headers = decode_proxy_url(stripped)
            if direct != stripped:
                decoded_urls += 1
            final_headers = dict(headers)
            for key, value in embedded_headers.items():
                final_headers[canonical_header(key)] = safe_header(value)

            if final_headers.get("User-Agent"):
                output.append("#EXTVLCOPT:http-user-agent=" + final_headers["User-Agent"])
            if final_headers.get("Referer"):
                output.append("#EXTVLCOPT:http-referrer=" + final_headers["Referer"])
            extra = {
                key: value
                for key, value in final_headers.items()
                if key.lower() not in ("user-agent", "referer", "referrer") and value
            }
            if extra:
                output.append("#EXTHTTP:" + json.dumps(extra, ensure_ascii=False, separators=(",", ":")))
            output.append(direct)
        else:
            output.append(line)
    return output, decoded_urls


def split_entries(source: str) -> tuple[list[str], list[list[str]]]:
    preamble: list[str] = []
    entries: list[list[str]] = []
    current: list[str] | None = None
    for raw in source.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not raw.strip():
            continue
        if EXTINF_RE.match(raw):
            if current is not None:
                entries.append(current)
            current = [raw.strip()]
        elif current is None:
            preamble.append(raw.strip())
        else:
            current.append(raw.strip())
    if current is not None:
        entries.append(current)
    return preamble, entries


def convert_feed(source: str) -> tuple[str, dict[str, int]]:
    preamble, entries = split_entries(source)
    output = [line for line in preamble if line.upper() == "#EXTM3U"]
    if not output:
        output.insert(0, "#EXTM3U")

    kept = skipped_donasi = decoded = removed_logos = 0
    for entry in entries:
        extinf = entry[0]
        if channel_has_donasi(extinf):
            skipped_donasi += 1
            continue
        extinf, removed = normalize_extinf(extinf)
        removed_logos += removed
        converted, count = convert_entry([extinf] + entry[1:])
        output.extend(converted)
        kept += 1
        decoded += count

    result = "\n".join(output).rstrip() + "\n"
    # Final verification over the generated file.
    for line in result.splitlines():
        if EXTINF_RE.match(line):
            for match in TVG_LOGO_RE.finditer(line):
                if is_defira_logo(match.group("value")):
                    raise RuntimeError("Validasi akhir gagal: tvg-logo defira.my.id masih tersisa.")
    return result, {
        "source_entries": len(entries),
        "kept_entries": kept,
        "skipped_donasi": skipped_donasi,
        "decoded_urls": decoded,
        "removed_defira_logos": removed_logos,
    }


def fetch_source() -> str:
    if not SOURCE_URL:
        raise RuntimeError("GitHub Secret SOURCE_URL belum dibuat atau masih kosong.")
    request = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": FETCH_USER_AGENT, "Accept": "*/*"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read().decode("utf-8-sig", errors="replace")


def write_atomically(path: Path, content: str) -> None:
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            handle.write(content)
            temporary_path = handle.name
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def main() -> None:
    source = fetch_source()
    if "#EXTM3U" not in source[:2000].upper():
        raise RuntimeError("Sumber tidak mengembalikan M3U. File lama tidak diubah.")

    result, stats = convert_feed(source)
    if stats["source_entries"] == 0 or stats["kept_entries"] == 0:
        raise RuntimeError("Tidak ada channel valid. File lama tidak diubah.")
    if stats["decoded_urls"] == 0:
        raise RuntimeError("Tidak ada URL proxy yang berhasil didekode. File lama tidak diubah.")

    write_atomically(OUTPUT_FILE, result)
    print(
        "Berhasil: "
        f"{stats['kept_entries']} channel disimpan; "
        f"{stats['skipped_donasi']} channel DONASI dihapus; "
        f"{stats['decoded_urls']} URL streaming didekode; "
        f"{stats['removed_defira_logos']} atribut logo Defira dihapus."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
