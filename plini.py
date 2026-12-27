#!/usr/bin/env python3
"""Fetch, normalize, and publish the live-event M3U feed to inilagi.m3u."""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

SOURCE_URL = os.environ.get("URLNYA", "").strip()
OUTPUT_FILE = Path("inilagi.m3u")
OUTPUT_REPO_PATH = "inilagi.m3u"
FETCH_USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/154.0.0.0 Mobile Safari/537.36"
)
GITHUB_API = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
MAX_SOURCE_BYTES = 50 * 1024 * 1024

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
    """Normalize common backslash-escaped URL forms found in M3U data."""
    return value.strip().replace(r"\:", ":").replace(r"\/", "/").replace("\\\\", "")


def decode_b64_json(encoded: str) -> dict:
    encoded = unquote(encoded.strip()).replace(" ", "+")
    encoded += "=" * (-len(encoded) % 4)
    raw = base64.urlsafe_b64decode(encoded.encode("ascii"))
    payload = json.loads(raw.decode("utf-8-sig"))
    return payload if isinstance(payload, dict) else {}


def decode_proxy_url(value: str) -> tuple[str, dict[str, str]]:
    """Decode proxy URL parameter p (Base64URL JSON with u and h fields)."""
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
        headers: dict[str, str] = {}
        if isinstance(raw_headers, dict):
            headers = {
                str(key): str(value)
                for key, value in raw_headers.items()
                if value is not None
            }
        return direct, headers
    except (ValueError, TypeError, UnicodeDecodeError, binascii.Error):
        return candidate, {}


def unquote_attribute(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def logo_target_url(value: str) -> str:
    """Resolve proxy-wrapped logo URL(s) to the target URL."""
    current = normalize_url_text(unquote_attribute(value))
    for _ in range(4):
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
    """Remove the entire tvg-logo attribute only when its target is Defira."""
    removed = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal removed
        if is_defira_logo(match.group("value")):
            removed += 1
            return ""
        return match.group(0)

    cleaned = TVG_LOGO_RE.sub(replace, extinf_line)
    if any(is_defira_logo(match.group("value")) for match in TVG_LOGO_RE.finditer(cleaned)):
        raise RuntimeError("Validasi logo gagal: tvg-logo Defira masih tersisa.")
    return cleaned, removed


def split_extinf(line: str) -> tuple[str, str]:
    """Split metadata and display title at the first comma outside quotes."""
    quote_char: str | None = None
    for index, char in enumerate(line):
        if quote_char:
            if char == quote_char:
                quote_char = None
        elif char in ('"', "'"):
            quote_char = char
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
    return (
        "donasi" in get_tvg_name(extinf_line).casefold()
        or "donasi" in title.casefold()
    )


def normalize_extinf(line: str) -> tuple[str, int]:
    line, removed = remove_defira_logo(line)

    def clean_tvg(match: re.Match[str]) -> str:
        return (
            match.group("prefix")
            + match.group("quote")
            + clean_channel_name(match.group("value"))
            + match.group("quote")
        )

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
    except (ValueError, UnicodeDecodeError, binascii.Error):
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
    """Read supported VLC/EXTHTTP header directives; return True if consumed."""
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
        supported = {
            "http-user-agent": "User-Agent",
            "http-referrer": "Referer",
            "http-origin": "Origin",
        }
        if key in supported:
            headers[supported[key]] = safe_header(decode_option(value))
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
        if re.match(r"^https?://", stripped, flags=re.IGNORECASE):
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
            extra_headers = {
                key: value
                for key, value in final_headers.items()
                if key.lower() not in ("user-agent", "referer", "referrer") and value
            }
            if extra_headers:
                output.append(
                    "#EXTHTTP:" + json.dumps(
                        extra_headers, ensure_ascii=False, separators=(",", ":")
                    )
                )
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
        if channel_has_donasi(entry[0]):
            skipped_donasi += 1
            continue
        extinf, removed = normalize_extinf(entry[0])
        removed_logos += removed
        converted, decoded_count = convert_entry([extinf] + entry[1:])
        output.extend(converted)
        kept += 1
        decoded += decoded_count

    result = "\n".join(output).rstrip() + "\n"
    for line in result.splitlines():
        if EXTINF_RE.match(line):
            for match in TVG_LOGO_RE.finditer(line):
                if is_defira_logo(match.group("value")):
                    raise RuntimeError("Validasi akhir gagal: tvg-logo Defira masih tersisa.")

    return result, {
        "source_entries": len(entries),
        "kept_entries": kept,
        "skipped_donasi": skipped_donasi,
        "decoded_urls": decoded,
        "removed_defira_logos": removed_logos,
    }


def fetch_source() -> str:
    if not SOURCE_URL:
        raise RuntimeError("GitHub Secret URLNYA belum dibuat atau nilainya kosong.")
    request = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": FETCH_USER_AGENT, "Accept": "*/*"},
    )
    try:
        with urllib.request.urlopen(request, timeout=45) as response:
            raw = response.read(MAX_SOURCE_BYTES + 1)
    except urllib.error.URLError as error:
        raise RuntimeError(f"Gagal mengambil sumber M3U: {error}") from error
    if len(raw) > MAX_SOURCE_BYTES:
        raise RuntimeError("Ukuran sumber M3U melebihi batas 50 MB.")
    source = raw.decode("utf-8-sig", errors="replace")
    if "#EXTM3U" not in source.lstrip()[:2000].upper():
        raise RuntimeError("Sumber tidak mengembalikan M3U. File hasil lama tidak diubah.")
    return source


def write_atomically(path: Path, content: str) -> None:
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(content)
            temporary_path = handle.name
        os.replace(temporary_path, path)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def github_api_request(url: str, method: str = "GET", payload: dict | None = None) -> dict:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        raise RuntimeError("GITHUB_TOKEN tidak tersedia dari GitHub Actions.")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "Content-Type": "application/json",
            "User-Agent": "inilagi-m3u-refresh",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:700]
        raise urllib.error.HTTPError(
            error.url, error.code, detail, error.headers, None
        ) from error


def publish_to_github(content: str) -> None:
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    branch = os.environ.get("GITHUB_REF_NAME", "main").strip() or "main"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise RuntimeError("GITHUB_REPOSITORY tidak valid atau tidak tersedia.")
    owner, repo = repository.split("/", 1)
    api_url = (
        f"{GITHUB_API}/repos/{owner}/{repo}/contents/"
        f"{quote(OUTPUT_REPO_PATH, safe='')}?ref={quote(branch, safe='')}"
    )
    content_bytes = content.encode("utf-8")
    encoded_content = base64.b64encode(content_bytes).decode("ascii")

    # Re-read the current SHA on every attempt. This avoids a stale-SHA race
    # when two refresh jobs happen to publish close together.
    for attempt in range(1, 5):
        try:
            current = github_api_request(api_url)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                current = None
            else:
                raise RuntimeError(
                    f"Gagal membaca file di GitHub (HTTP {error.code}): {error.reason}"
                ) from error

        current_sha = current.get("sha") if isinstance(current, dict) else None
        if isinstance(current, dict) and current.get("encoding") == "base64":
            current_encoded = re.sub(r"\s+", "", current.get("content", ""))
            try:
                if base64.b64decode(current_encoded) == content_bytes:
                    print("inilagi.m3u sudah sama; tidak perlu membuat commit baru.")
                    return
            except (ValueError, binascii.Error):
                pass

        payload = {
            "message": "Refresh inilagi.m3u",
            "content": encoded_content,
            "branch": branch,
        }
        if current_sha:
            payload["sha"] = current_sha

        try:
            result = github_api_request(api_url.split("?", 1)[0], "PUT", payload)
            commit_sha = result.get("commit", {}).get("sha", "tidak tersedia")
            print(f"inilagi.m3u berhasil diperbarui di GitHub. Commit: {commit_sha}")
            return
        except urllib.error.HTTPError as error:
            if error.code not in (409, 422) or attempt == 4:
                raise RuntimeError(
                    f"Gagal menyimpan inilagi.m3u ke GitHub (HTTP {error.code}): {error.reason}"
                ) from error
            print(f"Benturan perubahan GitHub (percobaan {attempt}); mencoba ulang...")
            time.sleep(attempt)

    raise RuntimeError("Gagal menyimpan inilagi.m3u setelah beberapa percobaan.")


def main() -> None:
    source = fetch_source()
    result, stats = convert_feed(source)
    if stats["source_entries"] == 0 or stats["kept_entries"] == 0:
        raise RuntimeError("Tidak ada channel valid. File hasil lama tidak diubah.")
    if stats["decoded_urls"] == 0:
        raise RuntimeError("Tidak ada URL proxy yang berhasil didekode. File hasil lama tidak diubah.")

    write_atomically(OUTPUT_FILE, result)
    publish_to_github(result)
    print(
        "Selesai: "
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
