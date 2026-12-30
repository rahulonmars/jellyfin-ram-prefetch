#!/usr/bin/env python3
"""Prefetch currently playing Jellyfin media (and next TV episode) into Linux RAM page cache.

Uses reclaimable page cache (NOT tmpfs), so the kernel automatically evicts it if
VMs or containers need memory. Stops immediately if MemAvailable drops below MIN_FREE_GIB.

Zero third-party dependencies — Python 3.9+ standard library only.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request


def load_env(path: str) -> None:
    if not path or not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env(os.environ.get("ENV_FILE", "/etc/jellyfin-ram-prefetch.env"))

JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://127.0.0.1:8096").rstrip("/")
JELLYFIN_TOKEN = os.environ.get("JELLYFIN_TOKEN", "").strip()
MEDIA_SRC_PREFIX = os.environ.get("MEDIA_SRC_PREFIX", "/media/")
MEDIA_HOST_PREFIX = os.environ.get("MEDIA_HOST_PREFIX", "/mnt/media/")
MEDIA_MOUNT_POINT = os.environ.get("MEDIA_MOUNT_POINT", "").strip()
POLL_SEC = int(os.environ.get("POLL_SEC", "5"))
MAX_FILE_GIB = float(os.environ.get("MAX_FILE_GIB", "24"))
MIN_FREE_GIB = float(os.environ.get("MIN_FREE_GIB", "16"))
CHUNK_BYTES = max(1, int(os.environ.get("CHUNK_MIB", "4"))) * 1024 * 1024
CACHE_TTL_SEC = int(os.environ.get("CACHE_TTL_HOURS", "6")) * 3600
NEXT_EP_THRESHOLD = float(os.environ.get("NEXT_EP_THRESHOLD", "0.75"))
NEXT_EP_ENABLED = os.environ.get("NEXT_EP_ENABLED", "1").lower() not in ("0", "false", "no")


def mem_available_gib() -> float:
    with open("/proc/meminfo", encoding="utf-8") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                kb = int(line.split()[1])
                return kb / (1024 * 1024)
    return 0.0


def map_to_host(jf_path: str):
    if not jf_path or not jf_path.startswith(MEDIA_SRC_PREFIX):
        return None
    rel = jf_path[len(MEDIA_SRC_PREFIX):].lstrip("/")
    if not rel or ".." in rel.split("/"):
        return None
    host_root = os.path.realpath(MEDIA_HOST_PREFIX)
    host_path = os.path.realpath(os.path.join(host_root, rel))
    if os.path.commonpath([host_root, host_path]) != host_root:
        return None
    if not os.path.isfile(host_path):
        return None
    return host_path


def jf_get_json(path: str, timeout: float = 4.0):
    req = urllib.request.Request(
        f"{JELLYFIN_URL}{path}",
        headers={"X-Emby-Token": JELLYFIN_TOKEN},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def find_next_episode(np: dict):
    """Given a Jellyfin NowPlayingItem episode dict, return (label, path) of next episode."""
    series_id = np.get("SeriesId")
    season_idx = np.get("ParentIndexNumber")
    ep_idx = np.get("IndexNumber")
    if not series_id or season_idx is None or ep_idx is None:
        return None
    qs = urllib.parse.urlencode({
        "Fields": "Path",
        "IsMissing": "false",
    })
    data = jf_get_json(f"/Shows/{series_id}/Episodes?{qs}")
    items = data.get("Items") or []
    # Sort chronologically by (season, episode) and pick first strictly after current
    candidates = []
    for it in items:
        s_i = it.get("ParentIndexNumber")
        e_i = it.get("IndexNumber")
        p = it.get("Path")
        if s_i is None or e_i is None or not p:
            continue
        if (s_i, e_i) > (season_idx, ep_idx):
            candidates.append(((s_i, e_i), it))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    (ns, ne), nxt = candidates[0]
    series_name = np.get("SeriesName") or "Show"
    ep_name = nxt.get("Name") or ""
    label = f"{series_name} S{ns:02d}E{ne:02d}" + (f" - {ep_name}" if ep_name else "")
    return (label, nxt["Path"])


def fetch_active_files():
    sessions = jf_get_json("/Sessions")
    found = []
    for s in sessions:
        np = s.get("NowPlayingItem")
        if not np:
            continue
        p = np.get("Path")
        name = np.get("Name") or "Unknown"
        if p:
            found.append((name, p, "current"))
        if NEXT_EP_ENABLED and np.get("Type") == "Episode":
            ps = s.get("PlayState") or {}
            pos = ps.get("PositionTicks") or 0
            dur = np.get("RunTimeTicks") or 0
            if dur > 0 and (pos / dur) >= NEXT_EP_THRESHOLD:
                try:
                    nxt = find_next_episode(np)
                    if nxt:
                        found.append((nxt[0], nxt[1], "next_ep"))
                except Exception:
                    pass
    return found


def prefetch_file(host_path: str, display_name: str, tag: str = "current"):
    if MEDIA_MOUNT_POINT and not os.path.ismount(MEDIA_MOUNT_POINT):
        return False, "media mount unavailable"

    st = os.stat(host_path)
    size_gib = st.st_size / (1024 ** 3)
    if size_gib <= 0:
        return False, "empty file"
    if size_gib > MAX_FILE_GIB:
        print(
            f"SKIP [{tag}] {display_name}: {size_gib:.2f} GiB > MAX_FILE_GIB ({MAX_FILE_GIB})",
            flush=True,
        )
        return True, "too_large"

    avail_before = mem_available_gib()
    if avail_before - size_gib < MIN_FREE_GIB:
        print(
            f"SKIP [{tag}] {display_name}: {size_gib:.2f} GiB would drop MemAvailable "
            f"({avail_before:.1f} GiB) below {MIN_FREE_GIB} GiB floor",
            flush=True,
        )
        return False, "low_mem"

    print(
        f"PREFETCH start [{tag}]: {display_name} ({size_gib:.2f} GiB) | MemAvailable={avail_before:.1f} GiB",
        flush=True,
    )
    t0 = time.time()
    total = 0
    aborted = False
    check_interval = 256 * 1024 * 1024  # Re-check MemAvailable every 256 MiB
    next_check = check_interval

    with open(host_path, "rb", buffering=0) as f:
        try:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_SEQUENTIAL)
        except OSError:
            pass
        while True:
            chunk = f.read(CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total >= next_check:
                next_check += check_interval
                if mem_available_gib() < MIN_FREE_GIB:
                    aborted = True
                    break

    dt = max(0.01, time.time() - t0)
    mbps = (total / (1024 ** 2)) / dt
    if aborted:
        print(
            f"PREFETCH aborted (low RAM) [{tag}]: {display_name} after "
            f"{total / (1024 ** 3):.2f} GiB ({dt:.1f}s)",
            flush=True,
        )
        return False, "aborted_low_mem"

    print(
        f"PREFETCH done [{tag}]: {display_name} ({total / (1024 ** 3):.2f} GiB) in "
        f"{dt:.1f}s ({mbps:.1f} MB/s) | MemAvailable={mem_available_gib():.1f} GiB",
        flush=True,
    )
    return True, "ok"


def main() -> None:
    if not JELLYFIN_TOKEN:
        print("ERROR: JELLYFIN_TOKEN is not set", file=sys.stderr, flush=True)
        sys.exit(1)

    print(
        f"jellyfin-ram-prefetch started "
        f"(max={MAX_FILE_GIB} GiB, min_free={MIN_FREE_GIB} GiB, poll={POLL_SEC}s, "
        f"next_ep={'on' if NEXT_EP_ENABLED else 'off'}@{int(NEXT_EP_THRESHOLD * 100)}%)",
        flush=True,
    )
    recent = {}  # (host_path, size, mtime) -> timestamp

    while True:
        try:
            active = fetch_active_files()
            now = time.time()
            for k in [k for k, ts in recent.items() if now - ts > CACHE_TTL_SEC]:
                recent.pop(k, None)

            for name, jf_path, tag in active:
                hp = map_to_host(jf_path)
                if not hp:
                    continue
                st = os.stat(hp)
                key = (hp, st.st_size, int(st.st_mtime))
                if key in recent:
                    continue
                ok, reason = prefetch_file(hp, name, tag=tag)
                if ok or reason in ("too_large", "low_mem"):
                    recent[key] = time.time()
        except Exception:
            # Jellyfin stopped or unreachable — stay quiet & idle
            pass
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
