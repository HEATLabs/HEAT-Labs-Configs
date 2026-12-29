import asyncio
import hashlib
import json
import sys
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import aiohttp

BASE_DIR = Path(__file__).parent
TRACKER_FILE = BASE_DIR.parent / "game_tracker.json"
PROTOCOL_VERSION = "7.9"
EU = "https://wgus-eu.wargaming.net"
BUILDS = {
    "HEAT.WW.PRODUCTION": (EU, "World of Tanks: HEAT"),
}


def parse_build_date(version):
    try:
        return datetime.strptime(version[:14], "%Y%m%d%H%M%S").strftime("%Y.%m.%d %H:%M:%S")
    except ValueError:
        return version


async def fetch_xml(session, url):
    for attempt in range(3):
        try:
            async with session.get(url) as response:
                response.raise_for_status()
                text = await response.text()
            root = ET.fromstring(text)
            if root.tag == "error":
                raise ValueError("server returned an error document")
            return text, root
        except (aiohttp.ClientError, asyncio.TimeoutError, ET.ParseError, ValueError):
            if attempt == 2:
                raise
            await asyncio.sleep(5)


def format_size(value):
    size = int(value)
    if size < 1024:
        return f"{size} B"
    for unit in ("KB", "MB", "GB"):
        size /= 1024
        if size < 1024 or unit == "GB":
            return f"{size:.2f} {unit}"


def best_seed(patches):
    seeds = patches.findall("web_seeds/url")
    if not seeds:
        return ""
    return max(seeds, key=lambda u: int(u.get("threads", 0))).text.strip()


def describe(patches, name, build_date, version_name, build_type):
    seed = best_seed(patches)
    result = []
    for chain in patches.findall("patches_chain"):
        for patch in chain.findall("patch"):
            files = []
            for item in patch.findall(".//file"):
                path = item.findtext("name") or ""
                size = item.findtext("size")
                unpacked = item.findtext("unpacked_size")
                files.append({
                    "name": path.split("/")[-1],
                    "url": f"{seed}{path}" if seed else "",
                    "size": format_size(size) if size else "",
                    "unpacked_size": format_size(unpacked) if unpacked and int(unpacked) else "",
                })
            if files:
                result.append({
                    "type": chain.get("type", "unknown").capitalize(),
                    "part": patch.findtext("part", "unknown"),
                    "version_to": patch.findtext("version_to", "unknown"),
                    "files": files,
                })
    return {
        "title": name,
        "build_date": build_date,
        "version": version_name,
        "type": build_type,
        "delay_preload": (patches.findtext("delay_preload") or "").strip().lower() == "true",
        "patches": result,
    }


def classify_build(previous, current):
    if not previous:
        return "Release"
    prev = previous.get("version_name", "") or ""
    curr = current.get("version_name", "") or ""
    if prev == curr:
        return previous.get("type", "Patch")
    prev_parts = prev.split(".")
    curr_parts = curr.split(".")
    for i in range(4):
        p = prev_parts[i] if i < len(prev_parts) else "0"
        c = curr_parts[i] if i < len(curr_parts) else "0"
        if p != c:
            if i < 2:
                return "Update"
            if i == 2:
                return "Patch"
            return "Hot-Fix"
    return "Patch"


def save(tracker):
    TRACKER_FILE.write_text(json.dumps(tracker, indent=4), encoding="utf-8")


def patches_url(cdn, metadata):
    client_type = metadata.find(".//client_types/client_type[@id='hd']")
    if client_type is None:
        default = metadata.find(".//client_types").get("default")
        client_type = metadata.find(f".//client_types/client_type[@id='{default}']")

    url = (
        f"{cdn}/api/v1/patches_chain/?protocol_version=1.11"
        f"&client_type={client_type.findtext('final_app_type') or client_type.get('id')}"
        f"&lang={metadata.findtext('.//default_language')}"
        f"&metadata_version={metadata.findtext('.//version')}"
        f"&metadata_protocol_version={PROTOCOL_VERSION}"
        f"&chain_id={metadata.findtext('.//chain_id')}"
        f"&game_installation=true"
        f"&game_id={metadata.findtext('.//app_id')}"
    )
    publisher = metadata.get("wgc_publisher_id")
    if publisher:
        url += f"&gc_publisher={publisher.split(',')[0]}"
    for part in client_type.findall("client_parts/client_part"):
        url += f"&{part.get('id')}_current_version=0"
    return url


async def check_build(session, game_id, cdn, name, tracker):
    _, metadata = await fetch_xml(
        session,
        f"{cdn}/api/v1/metadata/?guid={game_id}&chain_id=unknown&protocol_version={PROTOCOL_VERSION}",
    )
    content, patches = await fetch_xml(session, patches_url(cdn, metadata))

    current = {
        "build_date": parse_build_date(metadata.findtext(".//version", "")),
        "content_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "version_name": (patches.findtext("version_name") or "").strip(),
    }

    key = name
    history = tracker["hashes"].get(key, [])
    if current in history or any(
        h.get("content_hash") == current["content_hash"]
        and h.get("version_name") == current["version_name"]
        and h.get("build_date") == current["build_date"]
        for h in history
    ):
        print(f"No changes: {key}")
        return

    previous = history[-1] if history else None
    build_type = classify_build(previous, current)

    print(f"Change detected: {key} {current['version_name']} ({build_type})")

    details = describe(patches, key, current["build_date"], current["version_name"], build_type)
    tracker["latest"][key] = details

    entry = {
        "build_date": current["build_date"],
        "content_hash": current["content_hash"],
        "version_name": current["version_name"],
        "type": build_type,
    }
    tracker["hashes"][key] = history + [entry]
    save(tracker)


async def main():
    tracker = json.loads(TRACKER_FILE.read_text(encoding="utf-8")) if TRACKER_FILE.exists() else {}
    tracker = {"latest": {}, "hashes": {}, **tracker}
    failed = []
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
        for game_id, (cdn, name) in BUILDS.items():
            try:
                await check_build(session, game_id, cdn, name, tracker)
            except Exception as e:
                print(f"Failed: {game_id}: {e!r}")
                failed.append(game_id)
    if failed:
        sys.exit(f"Could not check: {', '.join(failed)}")


if __name__ == "__main__":
    asyncio.run(main())