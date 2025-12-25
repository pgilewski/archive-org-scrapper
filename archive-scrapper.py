#!/usr/bin/env python3
import argparse
import json
import pathlib
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime
from urllib.error import HTTPError, URLError

UA = "Mozilla/5.0 (compatible; IA-PDF-Image-Downloader/7.0; +https://archive.org)"

PDF_EXTS = {".pdf"}
IMG_EXTS = {".jpg", ".jpeg", ".png"}
AUDIO_EXTS = {".mp3"}

VIDEO_PRIORITY = [".mp4", ".mkv", ".ogv", ".avi"]

DONE_PREFIX_RE = re.compile(r"^\[DONE\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\]\s+", re.I)


# ----------------------------
# Helpers
# ----------------------------
def now_local_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def bytes_human(n: int | None) -> str:
    if n is None:
        return "?"
    units = ["B", "KB", "MB", "GB", "TB"]
    f = float(n)
    for u in units:
        if f < 1024.0 or u == units[-1]:
            if u == "B":
                return f"{int(f)} {u}"
            return f"{f:.2f} {u}"
        f /= 1024.0
    return f"{n} B"


def http_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


def sanitize_filename(name: str) -> str:
    # Keep UTF-8, just remove separators/control chars
    name = name.replace("/", "_").replace("\\", "_")
    name = re.sub(r"[\x00-\x1f]", "", name).strip()
    return name or "file"


def safe_dirname_utf8(name: str, max_len: int = 120) -> str:
    """
    Keep UTF-8, but remove path separators/control chars.
    Avoid super long names.
    """
    name = name.replace("/", "_").replace("\\", "_")
    name = re.sub(r"[\x00-\x1f]", "", name).strip()
    name = re.sub(r"\s+", " ", name)
    if len(name) > max_len:
        name = name[:max_len].rstrip()
    return name or "untitled"


def safe_slug_ascii(text: str, max_len: int = 80) -> str:
    t = text.strip().lower()
    t = re.sub(r"\s+", "_", t)
    t = re.sub(r"[^a-z0-9_\-\.]+", "", t)
    return t[:max_len] if t else "query"


def should_skip_thumb(filename: str) -> bool:
    """
    Skip image thumbnails:
      - *__ia_thumb.jpg (IA-generated thumb)
      - *_thumb.(jpg/jpeg/png)
    """
    lower = filename.lower()
    p = pathlib.Path(lower)
    ext = p.suffix.lower()
    if ext not in IMG_EXTS:
        return False
    if p.name == "__ia_thumb.jpg":
        return True
    return p.stem.endswith("_thumb")


def expected_size_from_meta(file_entry: dict) -> int | None:
    s = file_entry.get("size")
    if s is None:
        return None
    try:
        return int(s)
    except Exception:
        return None


def file_ok_without_request(dest: pathlib.Path, expected_size: int | None) -> bool:
    """
    Robust local check without network:
    - file exists
    - if expected_size known -> matches
    - if size unknown -> accept any > 0
    """
    if not dest.exists():
        return False
    try:
        st = dest.stat()
    except Exception:
        return False
    if st.st_size <= 0:
        return False
    if expected_size is not None and st.st_size != expected_size:
        return False
    return True


def download(url: str, dest: pathlib.Path, expected_size: int | None, retries: int) -> tuple[bool, str, int | None]:
    """
    Returns: (ok, status, bytes_written)
    status in: exists/ok/skip(401)/skip(403)/skip(404)/failed(...)
    Never raises.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)

    if file_ok_without_request(dest, expected_size):
        try:
            return True, "exists", dest.stat().st_size
        except Exception:
            return True, "exists", expected_size

    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err = None

    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
                data = r.read()
                f.write(data)
            tmp.replace(dest)

            size_now = None
            try:
                size_now = dest.stat().st_size
            except Exception:
                pass

            if expected_size is not None and size_now is not None and size_now != expected_size:
                last_err = f"size_mismatch expected={expected_size} got={size_now}"
                return False, f"failed({last_err})", size_now

            return True, "ok", size_now

        except HTTPError as e:
            if e.code in (401, 403, 404):
                return False, f"skip({e.code})", None
            last_err = f"HTTP {e.code} {e.reason}"

        except (URLError, TimeoutError) as e:
            last_err = f"{type(e).__name__}: {e}"

        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"

        if attempt < retries:
            time.sleep(1.0 + attempt * 1.5)

    return False, f"failed({last_err})", None


# ----------------------------
# Source parsing
# ----------------------------
def parse_source_to_advancedsearch(source: str) -> tuple[str, str]:
    """
    Returns: (advancedsearch_q, label_for_dir)
    Supported:
      - collection identifier: "raggededgecollection"
      - collection URL: https://archive.org/details/<collection>
      - collection+query URL: https://archive.org/details/<collection>?tab=collection&query=rysunek
      - search URL: https://archive.org/search?query=subject%3A%22underground+comics%22
    """
    s = source.strip()
    if s.startswith("http://") or s.startswith("https://"):
        u = urllib.parse.urlparse(s)
        qs = urllib.parse.parse_qs(u.query)

        if u.path.startswith("/search"):
            raw_q = qs.get("query", [""])[0]
            if not raw_q:
                raise ValueError("Search URL missing ?query=...")
            return raw_q, safe_slug_ascii(raw_q)

        parts = u.path.strip("/").split("/")
        if len(parts) >= 2 and parts[0] == "details":
            ident = parts[1]
            q2 = qs.get("query", [""])[0].strip()

            if q2:
                combined = f"collection:{ident} AND ({q2})"
                label = f"{ident}_{safe_slug_ascii(q2)}"
                return combined, label

            return f"collection:{ident}", ident

        raise ValueError(f"Unsupported Archive URL: {s}")

    return f"collection:{s}", s


def advancedsearch_iter_identifiers(q: str, rows: int, max_pages: int):
    page = 1
    num_found = None
    while page <= max_pages:
        params = {
            "q": q,
            "fl[]": "identifier",
            "rows": str(rows),
            "page": str(page),
            "output": "json",
        }
        url = "https://archive.org/advancedsearch.php?" + urllib.parse.urlencode(params, doseq=True)
        data = http_json(url)

        resp = data.get("response", {})
        if num_found is None:
            num_found = resp.get("numFound", 0)

        docs = resp.get("docs", [])
        if not docs:
            break

        for d in docs:
            ident = d.get("identifier")
            if ident:
                yield ident, num_found

        if page * rows >= (resp.get("numFound", 0) or 0):
            break
        page += 1


# ----------------------------
# Selection rules
# ----------------------------
def choose_audio_entries(meta: dict) -> list[dict]:
    files = meta.get("files", []) or []
    out = []
    for f in files:
        name = f.get("name", "")
        if not name:
            continue
        if pathlib.Path(name).suffix.lower() in AUDIO_EXTS:
            out.append(f)
    return out


def choose_video_entries(meta: dict) -> list[dict]:
    """
    Video rule:
      - if any .mp4 exists => download ALL .mp4
      - else pick first extension present among .mkv/.ogv/.avi and download ALL of that extension
      - never download multiple formats for one item
    """
    files = meta.get("files", []) or []
    buckets: dict[str, list[dict]] = {ext: [] for ext in VIDEO_PRIORITY}
    for f in files:
        name = f.get("name", "")
        if not name:
            continue
        ext = pathlib.Path(name).suffix.lower()
        if ext in buckets:
            buckets[ext].append(f)

    if buckets[".mp4"]:
        return buckets[".mp4"]

    for ext in VIDEO_PRIORITY[1:]:
        if buckets[ext]:
            return buckets[ext]

    return []


def choose_pdf_entry(meta: dict) -> dict | None:
    """
    Prefer 'Text PDF' (often *_text.pdf). If multiple, choose smallest known size.
    Else choose smallest PDF among all PDFs.
    Returns the full file entry dict.
    """
    files = meta.get("files", []) or []
    text_pdfs = []
    all_pdfs = []

    for f in files:
        name = f.get("name", "")
        if not name:
            continue
        if pathlib.Path(name).suffix.lower() != ".pdf":
            continue
        fmt = f.get("format", "")
        all_pdfs.append(f)
        if fmt == "Text PDF":
            text_pdfs.append(f)

    def pick_smallest(entries: list[dict]) -> dict | None:
        if not entries:
            return None
        with_size = [(expected_size_from_meta(e), e) for e in entries]
        known = [(sz, e) for (sz, e) in with_size if sz is not None]
        if known:
            return min(known, key=lambda t: t[0])[1]
        return entries[0]

    return pick_smallest(text_pdfs) or pick_smallest(all_pdfs)


def choose_image_entries(meta: dict) -> list[dict]:
    files = meta.get("files", []) or []
    imgs = []
    for f in files:
        name = f.get("name", "")
        if not name:
            continue
        ext = pathlib.Path(name).suffix.lower()
        if ext not in IMG_EXTS:
            continue
        if should_skip_thumb(name):
            continue
        imgs.append(f)
    return imgs


# ----------------------------
# Resume index
# ----------------------------
def load_completed_index(index_path: pathlib.Path) -> set[str]:
    if not index_path.exists():
        return set()
    try:
        return set(x.strip() for x in index_path.read_text("utf-8").splitlines() if x.strip())
    except Exception:
        return set()


def append_completed(index_path: pathlib.Path, ident: str):
    try:
        with open(index_path, "a", encoding="utf-8") as f:
            f.write(ident + "\n")
    except Exception:
        pass


# ----------------------------
# Sources file handling
# ----------------------------
def read_sources_file(path: pathlib.Path) -> list[str]:
    lines = path.read_text("utf-8", errors="replace").splitlines()
    sources = []
    for line in lines:
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        if DONE_PREFIX_RE.match(raw):
            continue
        sources.append(raw)
    return sources


def mark_source_done_in_file(path: pathlib.Path, source: str):
    lines = path.read_text("utf-8", errors="replace").splitlines()
    out = []
    done_tag = f"[DONE {now_local_str()}] "
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out.append(line)
            continue
        if DONE_PREFIX_RE.match(stripped):
            out.append(line)
            continue
        if stripped == source:
            out.append(done_tag + stripped)
        else:
            out.append(line)
    path.write_text("\n".join(out) + "\n", "utf-8")


# ----------------------------
# Core per-source runner
# ----------------------------
def run_source(
    source: str,
    out_root: pathlib.Path,
    sleep_s: float,
    rows: int,
    max_pages: int,
    retries: int,
    omit_title_keywords: list[str],
):
    q, label = parse_source_to_advancedsearch(source)

    source_out = out_root / f"{label}_downloads"
    source_out.mkdir(parents=True, exist_ok=True)

    completed_index_path = source_out / "_completed_identifiers.txt"
    completed = load_completed_index(completed_index_path)

    stats_path = source_out / "stats.json"

    stats = {
        "source": source,
        "advancedsearch_q": q,
        "label": label,
        "started_local": now_local_str(),
        "items_total": None,
        "items_seen": 0,
        "items_skipped_completed": 0,
        "items_skipped_keyword": 0,
        "items_completed_now": 0,
        "items_no_files": 0,
        "pdf_downloaded": 0,
        "images_downloaded": 0,
        "mp3_downloaded": 0,
        "video_downloaded": 0,
        "files_existing_skipped": 0,
        "files_failed": 0,
        "bytes_downloaded": 0,
        "http_skips_401": 0,
        "http_skips_403": 0,
        "http_skips_404": 0,
        "finished_local": None,
        "eta_seconds": None,
    }

    start_time = time.time()
    current_eta_seconds = None

    def save_stats():
        try:
            stats["eta_seconds"] = current_eta_seconds
            stats_path.write_text(json.dumps(stats, ensure_ascii=False, indent=2) + "\n", "utf-8")
        except Exception:
            pass

    print("\n==============================")
    print(f"Source: {source}")
    print(f"Query:  {q}")
    print(f"Out:    {source_out}")
    print("==============================")

    last_total = None

    for idx, (ident, num_found) in enumerate(advancedsearch_iter_identifiers(q, rows=rows, max_pages=max_pages), start=1):
        if last_total is None:
            last_total = num_found
            stats["items_total"] = num_found
            save_stats()

        stats["items_seen"] += 1

        elapsed = time.time() - start_time
        items_seen = stats["items_seen"]
        if items_seen > 0 and stats["items_total"]:
            rate = elapsed / items_seen
            remaining = max(stats["items_total"] - items_seen, 0)
            current_eta_seconds = int(rate * remaining)
        else:
            current_eta_seconds = None

        remaining_str = "?" if not stats["items_total"] else str(max(stats["items_total"] - idx, 0))
        eta_str = "?" if current_eta_seconds is None else time.strftime("%H:%M:%S", time.gmtime(current_eta_seconds))

        print(f"\n[{idx}/{stats['items_total'] or '?'} | left {remaining_str} | ETA {eta_str}] Item: {ident}")

        if ident in completed:
            stats["items_skipped_completed"] += 1
            print("  - already completed (index)")
            if sleep_s:
                time.sleep(sleep_s)
            continue

        try:
            meta = http_json(f"https://archive.org/metadata/{urllib.parse.quote(ident)}")
        except Exception as e:
            stats["files_failed"] += 1
            print(f"  ! metadata error: {e}")
            save_stats()
            if sleep_s:
                time.sleep(sleep_s)
            continue

        title = (meta.get("metadata", {}) or {}).get("title") or ident

        title_l = title.lower()
        if any(k.lower() in title_l for k in omit_title_keywords):
            stats["items_skipped_keyword"] += 1
            print(f"  - skipped by keyword in title: {title}")
            completed.add(ident)
            append_completed(completed_index_path, ident)
            save_stats()
            if sleep_s:
                time.sleep(sleep_s)
            continue

        item_dirname = safe_dirname_utf8(title) + "__" + ident
        item_dir = source_out / item_dirname
        item_dir.mkdir(parents=True, exist_ok=True)

        # --------- NEW PRIORITY SELECTION ---------
        # 1) MP3 first (download all mp3, ignore everything else)
        audio_entries = choose_audio_entries(meta)
        if audio_entries:
            chosen_entries = audio_entries
            mode = "mp3"
            print(f"  - MP3 present; downloading {len(chosen_entries)} mp3 file(s) and skipping pdf/images/videos")
        else:
            # 2) video next (single format only)
            video_entries = choose_video_entries(meta)
            if video_entries:
                chosen_entries = video_entries
                mode = "video"
                exts = sorted({pathlib.Path(e.get("name","")).suffix.lower() for e in chosen_entries})
                print(f"  - video present {exts}; downloading {len(chosen_entries)} file(s)")
            else:
                # 3) PDF next
                pdf_entry = choose_pdf_entry(meta)
                if pdf_entry:
                    chosen_entries = [pdf_entry]
                    mode = "pdf"
                else:
                    # 4) images
                    imgs = choose_image_entries(meta)
                    if imgs:
                        chosen_entries = imgs
                        mode = "images"
                        print(f"  - no mp3/video/pdf; downloading {len(chosen_entries)} image(s)")
                    else:
                        chosen_entries = []
                        mode = None

        if not chosen_entries:
            stats["items_no_files"] += 1
            print("  - no usable files found (mp3/video/pdf/images)")
            completed.add(ident)
            append_completed(completed_index_path, ident)
            save_stats()
            if sleep_s:
                time.sleep(sleep_s)
            continue

        item_ok = True

        for entry in chosen_entries:
            name = entry.get("name", "")
            if not name:
                continue

            if mode == "images" and should_skip_thumb(name):
                continue

            dest = item_dir / sanitize_filename(name)
            exp_size = expected_size_from_meta(entry)
            url = f"https://archive.org/download/{urllib.parse.quote(ident)}/{urllib.parse.quote(name)}"

            ok, status, size_now = download(url, dest, expected_size=exp_size, retries=retries)

            shown_name = pathlib.Path(name).name
            shown_size = bytes_human(size_now if size_now is not None else exp_size)
            print(f"  {now_local_str()} | {shown_name} | {shown_size} | {status}")

            if status == "ok":
                stats["bytes_downloaded"] += (size_now or 0)
                if mode == "pdf":
                    stats["pdf_downloaded"] += 1
                elif mode == "images":
                    stats["images_downloaded"] += 1
                elif mode == "mp3":
                    stats["mp3_downloaded"] += 1
                elif mode == "video":
                    stats["video_downloaded"] += 1

            elif status == "exists":
                stats["files_existing_skipped"] += 1

            elif status.startswith("skip(401)"):
                stats["http_skips_401"] += 1
                item_ok = False
            elif status.startswith("skip(403)"):
                stats["http_skips_403"] += 1
                item_ok = False
            elif status.startswith("skip(404)"):
                stats["http_skips_404"] += 1
                item_ok = False
            else:
                stats["files_failed"] += 1
                item_ok = False

        if item_ok:
            completed.add(ident)
            append_completed(completed_index_path, ident)
            stats["items_completed_now"] += 1
            print("  ✓ item completed")
        else:
            print("  ! item not fully completed (some files failed / restricted)")

        save_stats()
        if sleep_s:
            time.sleep(sleep_s)

    stats["finished_local"] = now_local_str()
    save_stats()
    print(f"\nFinished source. Stats saved to: {stats_path}\n")


# ----------------------------
# Main
# ----------------------------
def main():
    ap = argparse.ArgumentParser(
        description=(
            "Archive.org scraper with priority: MP3 > Video(.mp4 else .mkv/.ogv/.avi) > PDF(Text PDF/smallest) > Images(no thumbs). "
            "Supports collection URLs, collection+query URLs, and /search?query=. "
            "Resume via _completed_identifiers.txt. Writes stats.json."
        )
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("-s", "--source", help="Collection id or archive.org URL (/details/... or /search?query=...)")
    g.add_argument("--sources-file", help="UTF-8 text file with one source URL per line (will be marked DONE)")
    ap.add_argument("-o", "--out-root", required=True, help="Root output directory (sources become subfolders)")
    ap.add_argument("--sleep", type=float, default=1.0, help="Sleep between items (seconds)")
    ap.add_argument("--rows", type=int, default=200, help="Rows per page for advancedsearch")
    ap.add_argument("--max-pages", type=int, default=10_000, help="Safety limit for paging")
    ap.add_argument("--retries", type=int, default=3, help="Retries per file download")
    ap.add_argument("--omit-title-keyword", action="append", default=[], help="Skip items whose title contains this keyword (repeatable)")
    args = ap.parse_args()

    out_root = pathlib.Path(args.out_root)
    out_root.mkdir(parents=True, exist_ok=True)

    if args.source:
        run_source(
            source=args.source,
            out_root=out_root,
            sleep_s=args.sleep,
            rows=args.rows,
            max_pages=args.max_pages,
            retries=args.retries,
            omit_title_keywords=args.omit_title_keyword,
        )
        return

    sources_path = pathlib.Path(args.sources_file)
    if not sources_path.exists():
        raise SystemExit(f"Sources file not found: {sources_path}")

    sources = read_sources_file(sources_path)
    if not sources:
        print("No pending sources in sources file (all DONE or empty).")
        return

    for src in sources:
        run_source(
            source=src,
            out_root=out_root,
            sleep_s=args.sleep,
            rows=args.rows,
            max_pages=args.max_pages,
            retries=args.retries,
            omit_title_keywords=args.omit_title_keyword,
        )
        mark_source_done_in_file(sources_path, src)


if __name__ == "__main__":
    main()
