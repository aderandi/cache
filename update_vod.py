#!/usr/bin/env python3
import base64
import json
import os
import re
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

SOURCE_URL = os.environ.get("VOD_SOURCE_URL", "").strip()
OUTPUT_FILE = Path("VOD_DIRECT.m3u")
DEFAULT_USER_AGENT = "OTT Navigator/1.7.3.3"

def decode_proxy_url(value):
    try:
        parts = urlsplit(value.strip())
        encoded = parse_qs(parts.query).get("p", [None])[0]
        if not encoded:
            return value, {}
        encoded = encoded.replace("-", "+").replace("_", "/")
        encoded += "=" * (-len(encoded) % 4)
        payload = json.loads(base64.b64decode(encoded).decode("utf-8"))
        direct_url = payload.get("u")
        if not isinstance(direct_url, str) or not direct_url.startswith(("http://", "https://")):
            return value, {}
        headers = payload.get("h") or {}
        return direct_url, headers if isinstance(headers, dict) else {}
    except Exception:
        return value, {}

def convert_playlist(source_text):
    output = []
    converted_video_urls = 0
    film_count = 0
    skip_entry = False

    for raw_line in source_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw_line.strip()

        # Lewati header/pemisah VOD yang tidak diperlukan
        if "plama/========vod======" in line or line.startswith("#===="):
            continue

        # Lewati seluruh entri Donasi ++
        if line.startswith("#EXTINF:"):
            skip_entry = "donasi ++" in line.lower()
            if skip_entry:
                continue

            def replace_url(match):
                direct, _ = decode_proxy_url(match.group(0))
                return direct

            line = re.sub(r'https?://[^\s,"]+', replace_url, raw_line)
            output.append(line)
            film_count += 1
            continue

        if skip_entry:
            continue

        if line.startswith("#EXTVLCOPT:http-user-agent=") or line.startswith("#EXTVLCOPT:http-referrer="):
            continue

        if line.startswith(("http://", "https://")):
            direct_url, headers = decode_proxy_url(line)
            if direct_url != line:
                converted_video_urls += 1

            ua = headers.get("User-Agent") or headers.get("user-agent") or DEFAULT_USER_AGENT
            ref = headers.get("Referer") or headers.get("referer")

            output.append(f"#EXTVLCOPT:http-user-agent={ua}")
            if ref:
                output.append(f"#EXTVLCOPT:http-referrer={ref}")
            output.append(direct_url)
            continue

        output.append(raw_line)

    result = "\n".join(output).rstrip() + "\n"
    return result, film_count, converted_video_urls

def main():
    if not SOURCE_URL:
        raise RuntimeError("GitHub Secret VOD_SOURCE_URL belum diatur.")

    request = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": DEFAULT_USER_AGENT, "Accept": "*/*"}
    )
    with urllib.request.urlopen(request, timeout=90) as response:
        source = response.read().decode("utf-8-sig", errors="replace")

    if "#EXTM3U" not in source[:1000]:
        raise RuntimeError("Sumber tidak mengembalikan playlist M3U. File lama tidak diubah.")

    converted, films, decoded = convert_playlist(source)
    if films == 0 or decoded == 0:
        raise RuntimeError(
            f"Validasi gagal: ditemukan {films} entri EXTINF dan {decoded} URL video terdecode. "
            "File lama tidak diubah."
        )

    OUTPUT_FILE.write_text(converted, encoding="utf-8")
    print(f"Berhasil: {films} entri film; {decoded} URL video terdecode.")
    print(f"File dibuat: {OUTPUT_FILE}")

if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
