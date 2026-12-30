# jellyfin-ram-prefetch

Silence noisy spinning hard drives during Jellyfin playback by prefetching the currently playing movie or episode into **reclaimable Linux RAM page cache**.

- **Zero dependencies** — single Python 3.9+ stdlib script (~180 lines) + systemd unit.
- **No `tmpfs`, no file copying, no Jellyfin plugin** — reads sequentially once into the kernel page cache so the HDD stops seeking for the rest of playback.
- **RAM-safe by design** — kernel automatically evicts cached blocks whenever VMs, containers, or other workloads need memory. Enforces configurable file-size and free-RAM floors.
- **Low priority** — runs with `Nice=15` and `IOSchedulingClass=best-effort` / `IOSchedulingPriority=7` so it never competes with active playback or hypervisor workloads.

---

## Architecture

![Architecture Diagram](docs/architecture.png)

### How it works

```mermaid
flowchart LR
    JF["Jellyfin (/Sessions)"] -->|poll every 5s| D["jellyfin-ram-prefetch.py"]
    D -->|map /media -> host path| G{"Size <= MAX_FILE_GIB\nMemAvailable >= MIN_FREE_GIB?"}
    G -->|yes| HDD["HDD Sequential Read\n(4 MiB chunks, POSIX_FADV_SEQUENTIAL)"]
    G -->|no| SKIP["Log SKIP & stay idle"]
    HDD --> PC["Linux Kernel Page Cache\n(Reclaimable RAM)"]
    PC -->|silent reads| JF
```

1. Every `POLL_SEC` seconds, the daemon calls Jellyfin's `GET /Sessions` endpoint and checks for `NowPlayingItem`.
2. It maps Jellyfin's media path (e.g. `/media/Movies/...`) to the host filesystem path (e.g. `/mnt/media/Movies/...`) with strict path-traversal guards.
3. If the file has not been prefetched within the last `CACHE_TTL_HOURS` (default `6h`) and passes both `MAX_FILE_GIB` and `MIN_FREE_GIB` guardrails, it streams the file sequentially using `4 MiB` reads with `os.posix_fadvise(..., POSIX_FADV_SEQUENTIAL)`.
4. The Linux kernel caches those pages in RAM automatically. Jellyfin immediately starts serving playback from memory, letting the HDD heads sit idle.

---

## Why Linux Page Cache instead of `tmpfs`?

| Approach | Reclaimed automatically under memory pressure? | Needs Jellyfin config changes? | Needs extra disk/RAM copy & cleanup? |
| :--- | :---: | :---: | :---: |
| **Linux Page Cache** (this project) | **Yes** (instant kernel eviction) | **No** | **No** |
| `tmpfs` / RAM disk | No (pinned until deleted) | Yes (or symlink hacks) | Yes (manual cleanup + stale risk) |
| Moving media to NVMe SSD | N/A | Often | Extra NVMe capacity & write wear |

Because this project simply reads the file normally, **nothing breaks** if a file exceeds your RAM budget, the daemon restarts, or a VM suddenly requests 40 GiB of RAM — Linux simply drops clean page cache pages with zero risk of OOM or lost media.

---

## Screenshots & Real-World Benchmark

Tested on a **Proxmox VE 9.1.2** host (AMD Ryzen 7 7840HS, 86 GiB RAM, kernel `6.17.4-1-pve`) streaming from an external **14 TB Seagate IronWolf** in a USB enclosure:

- **Prefetched:** `3.97 GiB` movie in **`19.4s`** (**`209.4 MB/s`** sustained sequential read)
- **Total CPU used:** `4.054s`
- **Idle daemon footprint:** `11.2 MiB` RAM
- **`MemAvailable`:** stayed at **`64.0 GiB`** before and after — confirming the cached movie remains fully reclaimable

### Prefetch Log (`journalctl`)

![Sanitized journalctl benchmark log](docs/benchmark-log.png)

### Service Status & Memory (`systemctl status` + `free -h`)

![Sanitized systemctl status and free -h](docs/service-status.png)

> *Note: Screenshots above are rendered from sanitized live command outputs on the test host (media title and hostname redacted).*

---

## Installation

### 1. Create a Jellyfin API Key

In Jellyfin: **Dashboard → API Keys → `+`** (name it e.g. `ram-prefetch`).

### 2. Copy the Script and Unit File

```bash
sudo install -m 0755 jellyfin_ram_prefetch.py /usr/local/sbin/jellyfin-ram-prefetch.py
sudo install -m 0644 jellyfin-ram-prefetch.service /etc/systemd/system/jellyfin-ram-prefetch.service
```

### 3. Configure Environment Variables

```bash
sudo install -m 0600 .env.example /etc/jellyfin-ram-prefetch.env
sudo nano /etc/jellyfin-ram-prefetch.env
```

Keep permissions at `0600` since the file contains your Jellyfin API key.

### 4. Enable and Start

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now jellyfin-ram-prefetch.service
sudo systemctl status jellyfin-ram-prefetch.service
```

---

## Configuration Reference

All settings live in `/etc/jellyfin-ram-prefetch.env` (override path with `ENV_FILE`):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `JELLYFIN_URL` | `http://127.0.0.1:8096` | Base URL of your Jellyfin server (no trailing slash needed). |
| `JELLYFIN_TOKEN` | *(required)* | Jellyfin API key sent in `X-Emby-Token`. |
| `MEDIA_SRC_PREFIX` | `/media/` | Media path prefix as reported inside Jellyfin's `/Sessions` API. |
| `MEDIA_HOST_PREFIX` | `/mnt/media/` | Corresponding mount path on the host running this service. |
| `MEDIA_MOUNT_POINT` | *(blank)* | Optional mountpoint checked via `os.path.ismount()` before reading. |
| `MAX_FILE_GIB` | `24` | Skip files larger than this size (e.g. huge 4K remuxes). |
| `MIN_FREE_GIB` | `16` | Refuse/abort prefetch if `MemAvailable` would drop below this floor. |
| `POLL_SEC` | `5` | Seconds between Jellyfin `/Sessions` polls. |
| `CHUNK_MIB` | `4` | Sequential read chunk size in MiB. |
| `CACHE_TTL_HOURS` | `6` | Dedup window so the same file isn't re-read on pause/resume. |
| `NEXT_EP_ENABLED` | `1` | Prefetch the next TV episode automatically before the current one ends. |
| `NEXT_EP_THRESHOLD` | `0.75` | Playback progress fraction (`0.75` = 75%) that triggers next-episode prefetch. |

### Path mapping example (Proxmox LXC / Docker)

- Inside Jellyfin (bind-mounted): `/media/Movies/Example.mkv`
- On the host: `/mnt/hdd_media/media_library/Movies/Example.mkv`

```env
MEDIA_SRC_PREFIX=/media/
MEDIA_HOST_PREFIX=/mnt/hdd_media/media_library/
MEDIA_MOUNT_POINT=/mnt/hdd_media/media_library
```

*(If your storage mounts child directories individually — e.g. `/mnt/hdd_media/media_library` instead of `/mnt/hdd_media` — point `MEDIA_MOUNT_POINT` at the actual mounted directory.)*

---

## Verification & Logs

Watch live prefetch activity:

```bash
journalctl -u jellyfin-ram-prefetch.service -f
```

Inspect Linux page cache growth after starting playback:

```bash
grep -E 'MemAvailable|Cached' /proc/meminfo
```

Check service resource usage:

```bash
systemctl status jellyfin-ram-prefetch.service --no-pager
```

---

## Safety Guardrails

- **No root writes:** The script opens media files strictly read-only (`"rb"`).
- **Path traversal protection:** Resolves symlinks and validates `os.path.commonpath` stays inside `MEDIA_HOST_PREFIX`.
- **Mount guard:** Skips reads if `MEDIA_MOUNT_POINT` is unmounted (e.g., powered-off USB enclosure).
- **Live memory check:** Re-checks `/proc/meminfo` `MemAvailable` every `256 MiB` during a prefetch and aborts immediately if memory drops below `MIN_FREE_GIB`.
- **Failure tolerance:** If Jellyfin is stopped or rebooting, the loop stays quiet and retries every `POLL_SEC`.

---

## FAQ

**Does it work if I resume a movie I was already watching?**  
Yes. As soon as Jellyfin reports `NowPlayingItem` in `/Sessions`, the daemon prefetches the full file once (within 5 seconds) and caches it for the remainder of playback.

**What happens on a 60 GiB 4K remux?**  
If `MAX_FILE_GIB=24`, it logs `SKIP ... > MAX_FILE_GIB (24.0)` and leaves playback streaming straight from the HDD.

**Why did the very first read take ~10s before throughput ramped up?**  
If the USB HDD had spun down into standby, the initial read triggers platter spin-up (~5–10s). After that, sequential reads saturate the drive (~180–220 MB/s).

**Will the kernel flush my cached movie while I'm watching?**  
Only if another process needs the RAM (forcing `MemAvailable` down). Otherwise Linux keeps clean file pages resident in RAM for hours.

**Does it work on Docker / Unraid / TrueNAS / bare-metal Linux?**  
Yes — any Linux host with read access to the media files and HTTP access to Jellyfin's `/Sessions` API. Adjust `MEDIA_SRC_PREFIX` and `MEDIA_HOST_PREFIX` accordingly.

---

## License

MIT License — see [LICENSE](LICENSE).
