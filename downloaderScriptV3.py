#!/usr/bin/env python3
"""
YouTube Playlist Syncer for Mixxx / DJ practice libraries. Version 3.2.

Final workflow:
1. Fetch a YouTube playlist with yt-dlp.
2. Diff against local collection_state.json.
3. Download only new / not-yet-downloaded videos.
4. Convert audio for Mixxx.
5. Parse Artist / Title from the YouTube title.
6. Rename files using a clean DJ-friendly naming convention.
7. Write tags directly using mutagen:
   - artist
   - title
   - album = playlist name
   - track number = playlist index
   - comment = YouTube URL
8. Optional enrichment layer:
   - beets: best-effort enrichment, not source of truth
   - picard: opens MusicBrainz Picard manually

Use only for content you have the right to download.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from concurrent.futures import ThreadPoolExecutor, as_completed

APP_STATE_FILE = "collection_state.json"
LOCK_FILE = "collection.lock"
DEFAULT_ROOT = "YouTubeCollectionV3"
DEFAULT_AUDIO_FORMAT = "mp3"
DEFAULT_AUDIO_QUALITY = "320K"
YOUTUBE_PLAYLIST_URL = "https://www.youtube.com/playlist?list={playlist_id}"
UNKNOWN_ARTIST = "Unknown Artist"

try:
    from rich.console import Console
    from rich.panel import Panel
    from rich.progress import (
        BarColumn,
        Progress,
        SpinnerColumn,
        TaskProgressColumn,
        TextColumn,
        TimeElapsedColumn,
    )
    from rich.table import Table
    from rich.text import Text
    from rich.align import Align
    from rich import box

    HAS_RICH = True
    console = Console()
except Exception:
    HAS_RICH = False
    console = None

try:
    from mutagen import File as MutagenFile
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import ID3, COMM, ID3NoHeaderError

    HAS_MUTAGEN = True
except Exception:
    HAS_MUTAGEN = False


@dataclass(frozen=True)
class PlaylistItem:
    video_id: str
    title: str
    uploader: str
    webpage_url: str
    playlist_index: int


@dataclass(frozen=True)
class ParsedTrack:
    artist: str
    title: str
    extra: str = ""


@dataclass
class StepStatus:
    name: str
    status: str = "todo"  # todo | processing | done | skipped | failed
    message: str = ""


class PlaylistSyncError(RuntimeError):
    pass


# =============================================================================
# Terminal UI helpers - dark DJ / techno vibe
# =============================================================================


def ui_print(message: str = "") -> None:
    if HAS_RICH:
        console.print(message)
    else:
        print(message)


def ui_rule(title: str = "") -> None:
    if HAS_RICH:
        console.rule(f"[bold magenta]{title}[/]" if title else "")
    else:
        print("\n" + "=" * 88)
        if title:
            print(title)
        print("=" * 88)


def status_icon(status: str) -> str:
    return {
        "todo": "○",
        "processing": "◉",
        "done": "✓",
        "skipped": "↷",
        "failed": "✗",
    }.get(status, "○")


def status_style(status: str) -> str:
    return {
        "todo": "dim white",
        "processing": "bold cyan",
        "done": "bold green",
        "skipped": "yellow",
        "failed": "bold red",
    }.get(status, "white")


def render_header() -> None:
    if HAS_RICH:
        logo = Text()
        logo.append("MIXXX ", style="bold cyan")
        logo.append("// ", style="dim")
        logo.append("YOUTUBE PLAYLIST SYNC", style="bold magenta")
        logo.append("  ♫", style="bold green")
        subtitle = Text("idempotent downloads • clean DJ filenames • local metadata tags", style="dim")
        content = Align.center(Text.assemble(logo, "\n", subtitle))
        console.print(Panel(content, border_style="bright_magenta", box=box.DOUBLE))
    else:
        print("\nMIXXX // YOUTUBE PLAYLIST SYNC")
        print("idempotent downloads - clean DJ filenames - local metadata tags")


def render_playlist_summary(
    title: str,
    key: str,
    source: str,
    folder: Path,
    total_songs: int,
    known_songs: int,
    new_songs: int,
    audio_format: str,
    metadata_mode: str,
    enrich_tool: str,
) -> None:
    if HAS_RICH:
        table = Table.grid(padding=(0, 2))
        table.add_column(style="bold cyan")
        table.add_column(style="white")
        table.add_row("Playlist", f"[bold]{title}[/]")
        table.add_row("Playlist ID", key)
        table.add_row("Source", source)
        table.add_row("Output folder", str(folder))
        table.add_row("Total tracks", str(total_songs))
        table.add_row("Already known", str(known_songs))
        table.add_row("New to download", f"[bold green]{new_songs}[/]")
        table.add_row("Audio", audio_format)
        table.add_row("Metadata source", metadata_mode)
        table.add_row("Optional enrichment", enrich_tool)
        console.print(Panel(table, title="[bold magenta]SESSION OVERVIEW[/]", border_style="cyan", box=box.ROUNDED))
    else:
        ui_rule("SESSION OVERVIEW")
        print(f"Playlist:            {title}")
        print(f"Playlist ID:         {key}")
        print(f"Source:              {source}")
        print(f"Output folder:       {folder}")
        print(f"Total tracks:        {total_songs}")
        print(f"Already known:       {known_songs}")
        print(f"New to download:     {new_songs}")
        print(f"Audio:               {audio_format}")
        print(f"Metadata source:     {metadata_mode}")
        print(f"Optional enrichment: {enrich_tool}")


def render_track_card(
    item: PlaylistItem,
    parsed: ParsedTrack,
    steps: List[StepStatus],
    overall: str,
    output_file: Optional[Path] = None,
) -> None:
    if HAS_RICH:
        meta = Table.grid(padding=(0, 1))
        meta.add_column(style="bold cyan")
        meta.add_column(style="white")
        meta.add_row("YouTube title", item.title)
        meta.add_row("Parsed artist", parsed.artist)
        meta.add_row("Parsed title", parsed.title)
        if parsed.extra:
            meta.add_row("Extra", parsed.extra)
        meta.add_row("Video ID", item.video_id)
        meta.add_row("YouTube", item.webpage_url)
        if output_file:
            meta.add_row("Final file", str(output_file.name))
        meta.add_row("Overall", f"[{status_style(overall)}]{status_icon(overall)} {overall}[/]")
        meta.add_row("", "")
        for step in steps:
            msg = f" — {step.message}" if step.message else ""
            meta.add_row(
                f"[{status_style(step.status)}]{status_icon(step.status)} {step.name}[/]",
                f"[{status_style(step.status)}]{step.status}[/]{msg}",
            )
        border = "green" if overall == "done" else "red" if overall == "failed" else "bright_magenta"
        title = f"[bold cyan]TRACK {item.playlist_index:>3}[/] [dim]//[/] [bold magenta]{parsed.artist}[/]"
        console.print(Panel(meta, title=title, border_style=border, box=box.ROUNDED))
    else:
        ui_rule(f"TRACK {item.playlist_index}")
        print(f"YouTube title: {item.title}")
        print(f"Parsed artist: {parsed.artist}")
        print(f"Parsed title:  {parsed.title}")
        print(f"Video ID:      {item.video_id}")
        print(f"YouTube:       {item.webpage_url}")
        if output_file:
            print(f"Final file:    {output_file.name}")
        print(f"Overall:       {overall}")
        for step in steps:
            print(f"  [{step.status}] {step.name}: {step.message}")


def make_progress():
    if not HAS_RICH:
        return None
    return Progress(
        SpinnerColumn(style="magenta"),
        TextColumn("[bold cyan]{task.description}"),
        BarColumn(complete_style="magenta", finished_style="green"),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        console=console,
    )


# =============================================================================
# Generic helpers
# =============================================================================


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def command_exists(command: str) -> bool:
    return shutil.which(command) is not None


def ensure_base_tools(enrich_tool: str = "none") -> None:
    missing = []
    for tool in ("yt-dlp", "ffmpeg"):
        if not command_exists(tool):
            missing.append(tool)

    if missing:
        raise PlaylistSyncError(
            "Missing required tool(s): "
            + ", ".join(missing)
            + "\nInstall them, then retry. On Windows you can usually run:\n"
            + "  winget install --id yt-dlp.yt-dlp -e\n"
            + "  winget install Gyan.FFmpeg"
        )

    if enrich_tool == "beets" and not command_exists("beet"):
        raise PlaylistSyncError(
            "Optional enrichment tool 'beets' was requested, but the 'beet' command was not found.\n"
            "Install it with:\n"
            "  pip install beets\n\n"
            "If installed but not found, add your Python Scripts folder to PATH."
        )

    if enrich_tool == "picard" and not (command_exists("picard") or command_exists("picard.exe")):
        raise PlaylistSyncError(
            "Optional enrichment tool 'picard' was requested, but Picard was not found in PATH.\n"
            "You can still open the playlist folder manually in MusicBrainz Picard."
        )


def ensure_mutagen_available() -> None:
    if not HAS_MUTAGEN:
        raise PlaylistSyncError(
            "The Python package 'mutagen' is required for local tag writing.\n"
            "Install it with:\n"
            "  pip install mutagen"
        )


def normalize_playlist_input(value: str) -> str:
    value = value.strip()
    if value.startswith("http://") or value.startswith("https://"):
        return value
    return YOUTUBE_PLAYLIST_URL.format(playlist_id=value)


def sanitize_filename_part(value: str, fallback: str = "Unknown") -> str:
    value = value.strip()
    value = re.sub(r"[\\/:*?\"<>|]", " - ", value)
    value = re.sub(r"\s+", " ", value)
    value = value.strip(" .-_")
    return value[:120] if value else fallback


def slugify_folder_name(value: str, fallback: str = "playlist") -> str:
    return sanitize_filename_part(value, fallback=fallback)


def remove_youtube_noise(title: str) -> str:
    value = title.strip()
    noise_patterns = [
        r"\s*\[(official\s+)?(music\s+)?video\]\s*",
        r"\s*\((official\s+)?(music\s+)?video\)\s*",
        r"\s*\[(official\s+)?audio\]\s*",
        r"\s*\((official\s+)?audio\)\s*",
        r"\s*\[lyrics?\]\s*",
        r"\s*\(lyrics?\)\s*",
        r"\s*\[visualizer\]\s*",
        r"\s*\(visualizer\)\s*",
        r"\s*\[full\s+track\]\s*",
        r"\s*\(full\s+track\)\s*",
        r"\s*\[premiere\]\s*",
        r"\s*\(premiere\)\s*",
        r"\s*\bHD\b\s*",
        r"\s*\b4K\b\s*",
    ]
    for pattern in noise_patterns:
        value = re.sub(pattern, " ", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+", " ", value)
    return value.strip(" .-_")


def parse_track_from_youtube_title(title: str, uploader: str = "") -> ParsedTrack:
    """
    Deterministic parser for YouTube music titles.

    Examples:
    - "Arapu - Over [Liniar005]" -> Arapu / Over / Liniar005
    - "Nicolas Jaar - El Bandido" -> Nicolas Jaar / El Bandido
    - "NU - Yerbal" -> NU / Yerbal
    - "Blue Memory" -> uploader or Unknown Artist / Blue Memory
    """
    cleaned = remove_youtube_noise(title)

    extra = ""
    bracket_match = re.search(r"\[([^\]]+)\]\s*$", cleaned)
    if bracket_match:
        extra = bracket_match.group(1).strip()
        cleaned = cleaned[: bracket_match.start()].strip(" .-_")

    cleaned = re.sub(r"\s+[–—−]\s+", " - ", cleaned)

    if " - " in cleaned:
        artist, track_title = cleaned.split(" - ", 1)
        artist = sanitize_filename_part(artist, UNKNOWN_ARTIST)
        track_title = sanitize_filename_part(track_title, "Unknown Title")
        return ParsedTrack(artist=artist, title=track_title, extra=extra)

    dash_match = re.match(r"^(.{2,80}?)[–—−-](.{2,160})$", cleaned)
    if dash_match:
        artist = sanitize_filename_part(dash_match.group(1), UNKNOWN_ARTIST)
        track_title = sanitize_filename_part(dash_match.group(2), "Unknown Title")
        return ParsedTrack(artist=artist, title=track_title, extra=extra)

    fallback_artist = sanitize_filename_part(uploader, UNKNOWN_ARTIST)
    if fallback_artist.lower() in {"na", "n/a", "unknown", "unknown artist", "youtube"}:
        fallback_artist = UNKNOWN_ARTIST

    return ParsedTrack(
        artist=fallback_artist,
        title=sanitize_filename_part(cleaned, "Unknown Title"),
        extra=extra,
    )


def load_state(root: Path) -> Dict[str, Any]:
    state_path = root / APP_STATE_FILE
    if not state_path.exists():
        return {"version": 3, "playlists": {}}
    with state_path.open("r", encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("version", 3)
    state.setdefault("playlists", {})
    return state


def save_state(root: Path, state: Dict[str, Any]) -> None:
    root.mkdir(parents=True, exist_ok=True)
    state_path = root / APP_STATE_FILE
    tmp_path = state_path.with_suffix(".tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp_path.replace(state_path)


@contextmanager
def collection_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / LOCK_FILE
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()}\n")
            f.write(f"started_at={now_iso()}\n")
        yield
    except FileExistsError:
        raise PlaylistSyncError(
            f"Another sync appears to be running for this collection.\n"
            f"Lock file: {lock_path}\n\n"
            "If you are sure no sync is running, delete the lock file and retry."
        )
    finally:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass


def run_json_command(args: List[str]) -> Dict[str, Any]:
    completed = subprocess.run(
        args,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        raise PlaylistSyncError(
            "Command failed:\n"
            + " ".join(args)
            + "\n\nSTDERR:\n"
            + completed.stderr.strip()
        )
    return json.loads(completed.stdout)


# =============================================================================
# Playlist metadata and diffing
# =============================================================================


def fetch_playlist_metadata(playlist_url_or_id: str) -> Dict[str, Any]:
    url = normalize_playlist_input(playlist_url_or_id)
    return run_json_command([
        "yt-dlp",
        "--dump-single-json",
        "--flat-playlist",
        "--ignore-errors",
        url,
    ])


def parse_playlist_items(metadata: Dict[str, Any]) -> List[PlaylistItem]:
    """
    Convert yt-dlp playlist entries into local PlaylistItem objects.

    Important:
    We intentionally use our own local playlist index instead of relying on
    yt-dlp / YouTube playlist_index metadata. Some flat playlist responses do
    not include playlist_index, which previously produced '?' in the UI and
    '000 - ...' filenames.
    """
    items: List[PlaylistItem] = []
    local_index = 1

    for entry in metadata.get("entries") or []:
        if not entry:
            continue

        video_id = entry.get("id")
        title = entry.get("title") or "Unknown Title"
        if not video_id:
            continue

        webpage_url = f"https://www.youtube.com/watch?v={video_id}"

        items.append(
            PlaylistItem(
                video_id=video_id,
                title=title,
                uploader=entry.get("uploader") or entry.get("channel") or "",
                webpage_url=webpage_url,
                playlist_index=local_index,
            )
        )
        local_index += 1

    return items


def playlist_key(metadata: Dict[str, Any], playlist_url_or_id: str) -> str:
    playlist_id = metadata.get("id")
    if playlist_id:
        return str(playlist_id)
    return normalize_playlist_input(playlist_url_or_id)


def playlist_title(metadata: Dict[str, Any], key: str) -> str:
    return metadata.get("title") or f"YouTube Playlist {key}"


def get_new_items(state: Dict[str, Any], key: str, items: List[PlaylistItem]) -> List[PlaylistItem]:
    playlist = state.get("playlists", {}).get(key)
    if not playlist:
        return items

    known_songs = playlist.get("songs", {})
    return [item for item in items if item.video_id not in known_songs or not known_songs[item.video_id].get("downloaded")]


def count_known_items(state: Dict[str, Any], key: str, items: List[PlaylistItem]) -> int:
    playlist = state.get("playlists", {}).get(key)
    if not playlist:
        return 0
    known_songs = playlist.get("songs", {})
    return sum(1 for item in items if item.video_id in known_songs and known_songs[item.video_id].get("downloaded"))


# =============================================================================
# Download, rename, tag, optional enrichment
# =============================================================================


def temporary_output_template(playlist_folder: Path) -> str:
    return str(playlist_folder / "_incoming_%(id)s.%(ext)s")


def expected_final_path(playlist_folder: Path, item: PlaylistItem, parsed: ParsedTrack, audio_format: str) -> Path:
    index = item.playlist_index
    artist = sanitize_filename_part(parsed.artist, UNKNOWN_ARTIST)
    title = sanitize_filename_part(parsed.title, "Unknown Title")
    filename = f"{index:03d} - {artist} - {title}.{audio_format}"
    return playlist_folder / filename


def find_downloaded_file(playlist_folder: Path, video_id: str, audio_format: str) -> Optional[Path]:
    candidates = list(playlist_folder.glob(f"_incoming_{video_id}*.{audio_format}"))
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_mtime)

    candidates = list(playlist_folder.glob(f"_incoming_{video_id}.*"))
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    return None


def make_unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.stem
    suffix = path.suffix
    parent = path.parent
    counter = 2
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
        counter += 1


def run_download_for_item(
    item: PlaylistItem,
    playlist_folder: Path,
    audio_format: str,
    audio_quality: str,
) -> Path:
    playlist_folder.mkdir(parents=True, exist_ok=True)
    archive_file = playlist_folder / ".yt-dlp-download-archive.txt"

    cmd = [
        "yt-dlp",
        item.webpage_url,
        "--extract-audio",
        "--audio-format", audio_format,
        "--audio-quality", audio_quality,
        "--format", "bestaudio/best",
        "--embed-thumbnail",
        "--add-metadata",
        "--download-archive", str(archive_file),
        "--ignore-errors",
        "--no-overwrites",
        "--windows-filenames",
        "--quiet",
        "--no-progress",
        "--output", temporary_output_template(playlist_folder),
    ]

    completed = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if completed.returncode != 0:
        details = completed.stderr.strip() or completed.stdout.strip()
        raise PlaylistSyncError(
            f"yt-dlp failed for {item.video_id} with exit code {completed.returncode}"
            + (f"\n{details}" if details else "")
        )

    downloaded = find_downloaded_file(playlist_folder, item.video_id, audio_format)
    if not downloaded:
        raise PlaylistSyncError(f"Could not find downloaded file for video ID {item.video_id}")
    return downloaded


def rename_downloaded_file(downloaded_file: Path, final_path: Path) -> Path:
    final_path.parent.mkdir(parents=True, exist_ok=True)
    final_path = make_unique_path(final_path)
    downloaded_file.replace(final_path)
    return final_path


def write_local_tags(
    file_path: Path,
    parsed: ParsedTrack,
    playlist_name: str,
    item: PlaylistItem,
) -> None:
    ensure_mutagen_available()
    suffix = file_path.suffix.lower()

    if suffix == ".mp3":
        try:
            audio = EasyID3(str(file_path))
        except ID3NoHeaderError:
            audio_file = ID3()
            audio_file.save(str(file_path))
            audio = EasyID3(str(file_path))

        audio["artist"] = parsed.artist
        audio["title"] = parsed.title
        audio["album"] = playlist_name
        if item.playlist_index:
            audio["tracknumber"] = str(item.playlist_index)
        if parsed.extra:
            audio["grouping"] = parsed.extra
        audio.save()

        id3 = ID3(str(file_path))
        id3.delall("COMM")
        id3.add(COMM(encoding=3, lang="eng", desc="YouTube", text=item.webpage_url))
        id3.save(str(file_path))
        return

    audio = MutagenFile(str(file_path), easy=True)
    if audio is None:
        raise PlaylistSyncError(f"mutagen could not open file for tagging: {file_path}")
    audio["artist"] = [parsed.artist]
    audio["title"] = [parsed.title]
    audio["album"] = [playlist_name]
    if item.playlist_index:
        audio["tracknumber"] = [str(item.playlist_index)]
    if parsed.extra:
        audio["grouping"] = [parsed.extra]
    audio.save()


def process_track_job(
    item: PlaylistItem,
    playlist_folder: Path,
    playlist_name: str,
    audio_format: str,
    audio_quality: str,
) -> Tuple[PlaylistItem, ParsedTrack, Path, List[StepStatus]]:
    """
    Full per-track pipeline used by speed mode workers.
    This function does not write collection_state.json. It only downloads,
    renames, and tags the track file. The main thread updates state afterward.
    """
    parsed = parse_track_from_youtube_title(item.title, item.uploader)
    steps = [
        StepStatus("Lock exact YouTube video", "done", item.video_id),
        StepStatus("Download best available audio", "processing"),
        StepStatus("Convert for Mixxx", "todo", f"target={audio_format}"),
        StepStatus("Rename DJ-friendly file", "todo"),
        StepStatus("Write local metadata tags", "todo"),
        StepStatus("Register in collection state", "todo"),
    ]

    incoming = run_download_for_item(item, playlist_folder, audio_format, audio_quality)
    steps[1].status = "done"
    steps[2].status = "done"

    final_path = expected_final_path(playlist_folder, item, parsed, audio_format)
    final_path = rename_downloaded_file(incoming, final_path)
    steps[3].status = "done"
    steps[3].message = final_path.name

    write_local_tags(final_path, parsed, playlist_name, item)
    steps[4].status = "done"
    steps[4].message = f"{parsed.artist} - {parsed.title}"

    steps[5].status = "done"
    return item, parsed, final_path, steps


def run_enrichment_tool(enrich_tool: str, playlist_folder: Path) -> None:
    if enrich_tool == "none":
        return

    if enrich_tool == "beets":
        cmd = ["beet", "import", "-q", "-C", "-s", str(playlist_folder)]
        completed = subprocess.run(cmd, check=False)
        if completed.returncode != 0:
            ui_print(
                f"[yellow]beets returned exit code {completed.returncode}; keeping local YouTube-title tags.[/]"
                if HAS_RICH
                else f"beets returned exit code {completed.returncode}; keeping local YouTube-title tags."
            )
        return

    if enrich_tool == "picard":
        executable = shutil.which("picard") or shutil.which("picard.exe")
        if not executable:
            raise PlaylistSyncError("Picard executable was not found in PATH.")
        subprocess.Popen([executable, str(playlist_folder)])
        ui_print("Opened MusicBrainz Picard. Review, match, save tags, then return to Mixxx.")
        return

    raise PlaylistSyncError(f"Unknown enrichment tool: {enrich_tool}")


def update_playlist_state(
    state: Dict[str, Any],
    key: str,
    title: str,
    folder_name: str,
    playlist_url_or_id: str,
    all_items: List[PlaylistItem],
    downloaded_records: List[Tuple[PlaylistItem, ParsedTrack, Path]],
    metadata_mode: str,
    enrich_tool: str,
) -> None:
    known = state.setdefault("playlists", {}).setdefault(key, {})
    existing_songs = known.setdefault("songs", {})

    for item in all_items:
        parsed = parse_track_from_youtube_title(item.title, item.uploader)
        existing_songs.setdefault(
            item.video_id,
            {
                "title": item.title,
                "first_seen_at": now_iso(),
                "downloaded": False,
            },
        )
        existing_songs[item.video_id]["youtube_title"] = item.title
        existing_songs[item.video_id]["parsed_artist"] = parsed.artist
        existing_songs[item.video_id]["parsed_title"] = parsed.title
        existing_songs[item.video_id]["parsed_extra"] = parsed.extra
        existing_songs[item.video_id]["playlist_index"] = item.playlist_index
        existing_songs[item.video_id]["url"] = item.webpage_url

    for item, parsed, file_path in downloaded_records:
        existing_songs.setdefault(item.video_id, {})
        existing_songs[item.video_id].update(
            {
                "youtube_title": item.title,
                "parsed_artist": parsed.artist,
                "parsed_title": parsed.title,
                "parsed_extra": parsed.extra,
                "url": item.webpage_url,
                "playlist_index": item.playlist_index,
                "file": str(file_path),
                "downloaded": True,
                "downloaded_at": now_iso(),
            }
        )

    known.update(
        {
            "title": title,
            "folder": folder_name,
            "source": normalize_playlist_input(playlist_url_or_id),
            "last_synced_at": now_iso(),
            "song_count_seen": len(all_items),
            "metadata_mode": metadata_mode,
            "enrich_tool": enrich_tool,
        }
    )


# =============================================================================
# Public commands
# =============================================================================


def previewPlaylist(playlist_url_or_id: str) -> None:
    ensure_base_tools()
    render_header()
    metadata = fetch_playlist_metadata(playlist_url_or_id)
    key = playlist_key(metadata, playlist_url_or_id)
    title = playlist_title(metadata, key)
    items = parse_playlist_items(metadata)

    ui_rule("PLAYLIST PREVIEW")
    ui_print(f"Playlist: {title}")
    ui_print(f"Playlist ID: {key}")
    ui_print(f"Entries seen by yt-dlp: {len(items)}")

    if HAS_RICH:
        table = Table(title="Tracks yt-dlp sees", box=box.ROUNDED, border_style="bright_magenta")
        table.add_column("#", justify="right", style="cyan")
        table.add_column("Video ID", style="dim")
        table.add_column("Parsed Artist", style="magenta")
        table.add_column("Parsed Title", style="green")
        table.add_column("YouTube Title")
        for item in items:
            parsed = parse_track_from_youtube_title(item.title, item.uploader)
            table.add_row(str(item.playlist_index), item.video_id, parsed.artist, parsed.title, item.title)
        console.print(table)
    else:
        for item in items:
            parsed = parse_track_from_youtube_title(item.title, item.uploader)
            print(f"{item.playlist_index} | {item.video_id} | {parsed.artist} | {parsed.title} | {item.title}")


def fetchPlaylist(
    playlist_url_or_id: str,
    root_folder: str = DEFAULT_ROOT,
    audio_format: str = DEFAULT_AUDIO_FORMAT,
    audio_quality: str = DEFAULT_AUDIO_QUALITY,
    enrich_tool: str = "none",
    mode: str = "normal",
    workers: int = 3,
) -> None:
    ensure_base_tools(enrich_tool)
    ensure_mutagen_available()

    root = Path(root_folder).expanduser().resolve()

    with collection_lock(root):
        render_header()
        state = load_state(root)
        metadata = fetch_playlist_metadata(playlist_url_or_id)
        key = playlist_key(metadata, playlist_url_or_id)
        title = playlist_title(metadata, key)
        source = normalize_playlist_input(playlist_url_or_id)
        items = parse_playlist_items(metadata)

        if not items:
            ui_print(f"No downloadable playlist entries found for: {playlist_url_or_id}")
            return

        existing = state.get("playlists", {}).get(key)
        folder_name = existing.get("folder") if existing else slugify_folder_name(title, fallback=key)
        playlist_folder = root / folder_name

        known_count = count_known_items(state, key, items)
        new_items = get_new_items(state, key, items)
        metadata_mode = "youtube-title parser + mutagen tags"

        render_playlist_summary(
            title=title,
            key=key,
            source=source,
            folder=playlist_folder,
            total_songs=len(items),
            known_songs=known_count,
            new_songs=len(new_items),
            audio_format=f"{audio_format} / {audio_quality}",
            metadata_mode=metadata_mode,
            enrich_tool=enrich_tool,
        )
        if mode == "speed":
            ui_print(f"[bold magenta]Speed mode:[/] parallel track jobs with {workers} workers" if HAS_RICH else f"Speed mode: parallel track jobs with {workers} workers")
        else:
            ui_print("[dim]Mode: normal sequential sync[/]" if HAS_RICH else "Mode: normal sequential sync")

        downloaded_records: List[Tuple[PlaylistItem, ParsedTrack, Path]] = []

        if not new_items:
            ui_print("[green]No new tracks. Collection is already in sync.[/]" if HAS_RICH else "No new tracks. Collection is already in sync.")

        elif mode == "speed":
            workers = max(1, min(workers, len(new_items)))
            ui_rule("SPEED MODE QUEUE")

            if HAS_RICH:
                queue_table = Table(title="Parallel download queue", box=box.ROUNDED, border_style="bright_magenta")
                queue_table.add_column("#", justify="right", style="cyan")
                queue_table.add_column("Artist", style="magenta")
                queue_table.add_column("Title", style="green")
                queue_table.add_column("Video ID", style="dim")
                for item in new_items:
                    parsed = parse_track_from_youtube_title(item.title, item.uploader)
                    queue_table.add_row(str(item.playlist_index), parsed.artist, parsed.title, item.video_id)
                console.print(queue_table)
            else:
                for item in new_items:
                    parsed = parse_track_from_youtube_title(item.title, item.uploader)
                    print(f"{item.playlist_index:03d} | {parsed.artist} - {parsed.title} | {item.video_id}")

            failures: List[Tuple[PlaylistItem, ParsedTrack, str]] = []

            if HAS_RICH:
                progress = make_progress()
                with progress:
                    task_id = progress.add_task("Parallel crate sync", total=len(new_items))
                    with ThreadPoolExecutor(max_workers=workers) as executor:
                        future_map = {
                            executor.submit(
                                process_track_job,
                                item,
                                playlist_folder,
                                title,
                                audio_format,
                                audio_quality,
                            ): item
                            for item in new_items
                        }

                        for future in as_completed(future_map):
                            item = future_map[future]
                            parsed = parse_track_from_youtube_title(item.title, item.uploader)
                            try:
                                item, parsed, final_path, steps = future.result()
                                downloaded_records.append((item, parsed, final_path))
                                render_track_card(item, parsed, steps, overall="done", output_file=final_path)
                            except Exception as exc:
                                failed_steps = [
                                    StepStatus("Lock exact YouTube video", "done", item.video_id),
                                    StepStatus("Download / convert / tag", "failed", str(exc)),
                                ]
                                failures.append((item, parsed, str(exc)))
                                render_track_card(item, parsed, failed_steps, overall="failed")
                            progress.advance(task_id)
            else:
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    future_map = {
                        executor.submit(
                            process_track_job,
                            item,
                            playlist_folder,
                            title,
                            audio_format,
                            audio_quality,
                        ): item
                        for item in new_items
                    }

                    completed_count = 0
                    for future in as_completed(future_map):
                        item = future_map[future]
                        parsed = parse_track_from_youtube_title(item.title, item.uploader)
                        completed_count += 1
                        try:
                            item, parsed, final_path, steps = future.result()
                            downloaded_records.append((item, parsed, final_path))
                            print(f"[{completed_count}/{len(new_items)}] OK {final_path.name}")
                        except Exception as exc:
                            failures.append((item, parsed, str(exc)))
                            print(f"[{completed_count}/{len(new_items)}] FAILED {parsed.artist} - {parsed.title}: {exc}")

            # Keep playlist order in state and final summary regardless of completion order.
            downloaded_records.sort(key=lambda record: record[0].playlist_index)

            if failures:
                ui_rule("SPEED MODE WARNINGS")
                ui_print(f"{len(failures)} track(s) failed. Successful tracks were still saved." if not HAS_RICH else f"[yellow]{len(failures)} track(s) failed. Successful tracks were still saved.[/]")

        elif HAS_RICH:
            progress = make_progress()
            with progress:
                task_id = progress.add_task("Syncing crates", total=len(new_items))
                for item in new_items:
                    parsed = parse_track_from_youtube_title(item.title, item.uploader)
                    steps = [
                        StepStatus("Lock exact YouTube video", "done", item.video_id),
                        StepStatus("Download best available audio", "processing"),
                        StepStatus("Convert for Mixxx", "todo", f"target={audio_format}"),
                        StepStatus("Rename DJ-friendly file", "todo"),
                        StepStatus("Write local metadata tags", "todo"),
                        StepStatus("Register in collection state", "todo"),
                    ]
                    render_track_card(item, parsed, steps, overall="processing")
                    try:
                        incoming = run_download_for_item(item, playlist_folder, audio_format, audio_quality)
                        steps[1].status = "done"
                        steps[2].status = "done"

                        final_path = expected_final_path(playlist_folder, item, parsed, audio_format)
                        final_path = rename_downloaded_file(incoming, final_path)
                        steps[3].status = "done"
                        steps[3].message = final_path.name

                        write_local_tags(final_path, parsed, title, item)
                        steps[4].status = "done"
                        steps[4].message = f"{parsed.artist} - {parsed.title}"

                        steps[5].status = "done"
                        downloaded_records.append((item, parsed, final_path))
                        render_track_card(item, parsed, steps, overall="done", output_file=final_path)
                    except Exception as exc:
                        for step in steps:
                            if step.status == "processing":
                                step.status = "failed"
                                step.message = str(exc)
                                break
                        render_track_card(item, parsed, steps, overall="failed")
                    progress.advance(task_id)
        else:
            total = len(new_items)
            for idx, item in enumerate(new_items, start=1):
                parsed = parse_track_from_youtube_title(item.title, item.uploader)
                print(f"\n[{idx}/{total}] {parsed.artist} - {parsed.title}")
                steps = [
                    StepStatus("Lock exact YouTube video", "done", item.video_id),
                    StepStatus("Download best available audio", "processing"),
                    StepStatus("Convert for Mixxx", "todo", f"target={audio_format}"),
                    StepStatus("Rename DJ-friendly file", "todo"),
                    StepStatus("Write local metadata tags", "todo"),
                    StepStatus("Register in collection state", "todo"),
                ]
                try:
                    incoming = run_download_for_item(item, playlist_folder, audio_format, audio_quality)
                    steps[1].status = "done"
                    steps[2].status = "done"
                    final_path = expected_final_path(playlist_folder, item, parsed, audio_format)
                    final_path = rename_downloaded_file(incoming, final_path)
                    steps[3].status = "done"
                    write_local_tags(final_path, parsed, title, item)
                    steps[4].status = "done"
                    steps[5].status = "done"
                    downloaded_records.append((item, parsed, final_path))
                    render_track_card(item, parsed, steps, overall="done", output_file=final_path)
                except Exception as exc:
                    for step in steps:
                        if step.status == "processing":
                            step.status = "failed"
                            step.message = str(exc)
                            break
                    render_track_card(item, parsed, steps, overall="failed")

        if enrich_tool != "none" and downloaded_records:
            ui_rule("OPTIONAL ENRICHMENT")
            ui_print(f"Running best-effort enrichment with: {enrich_tool}")
            run_enrichment_tool(enrich_tool, playlist_folder)

        update_playlist_state(
            state=state,
            key=key,
            title=title,
            folder_name=folder_name,
            playlist_url_or_id=playlist_url_or_id,
            all_items=items,
            downloaded_records=downloaded_records,
            metadata_mode=metadata_mode,
            enrich_tool=enrich_tool,
        )
        save_state(root, state)

        ui_rule("SYNC COMPLETE")
        ui_print(f"Downloaded this run: {len(downloaded_records)}")
        ui_print(f"Collection state: {root / APP_STATE_FILE}")
        ui_print(f"Playlist folder: {playlist_folder}")


def syncCollection(
    root_folder: str = DEFAULT_ROOT,
    audio_format: str = DEFAULT_AUDIO_FORMAT,
    audio_quality: str = DEFAULT_AUDIO_QUALITY,
    enrich_tool: str = "none",
    mode: str = "normal",
    workers: int = 3,
) -> None:
    ensure_base_tools(enrich_tool)
    ensure_mutagen_available()

    root = Path(root_folder).expanduser().resolve()
    state = load_state(root)
    playlists = state.get("playlists", {})

    if not playlists:
        ui_print("No known playlists yet. Run fetchPlaylist first.")
        return

    for _key, playlist in list(playlists.items()):
        source = playlist.get("source")
        title = playlist.get("title", _key)
        if not source:
            ui_print(f"Skipping playlist without source: {title}")
            continue

        ui_rule(f"SYNCING KNOWN PLAYLIST: {title}")
        fetchPlaylist(
            playlist_url_or_id=source,
            root_folder=str(root),
            audio_format=audio_format,
            audio_quality=audio_quality,
            enrich_tool=enrich_tool,
            mode=mode,
            workers=workers,
        )


def cleanMetadata(
    root_folder: str = DEFAULT_ROOT,
    enrich_tool: str = "none",
) -> None:
    """
    Re-apply local YouTube-title parsing/tags to all known downloaded files.
    No downloading. Useful for old playlists downloaded before this version.
    """
    ensure_mutagen_available()
    ensure_base_tools(enrich_tool)
    root = Path(root_folder).expanduser().resolve()
    state = load_state(root)
    playlists = state.get("playlists", {})

    if not playlists:
        ui_print("No known playlists found in collection state.")
        return

    render_header()
    updated = 0

    with collection_lock(root):
        for key, playlist in playlists.items():
            title = playlist.get("title", key)
            folder = root / playlist.get("folder", "")
            songs = playlist.get("songs", {})
            if not folder.exists():
                ui_print(f"Skipping missing folder: {folder}")
                continue

            ui_rule(f"CLEANING METADATA: {title}")
            for video_id, song in songs.items():
                file_value = song.get("file")
                if not file_value:
                    continue
                file_path = Path(file_value)
                if not file_path.exists():
                    continue
                item = PlaylistItem(
                    video_id=video_id,
                    title=song.get("youtube_title") or song.get("title") or file_path.stem,
                    uploader="",
                    webpage_url=song.get("url") or f"https://www.youtube.com/watch?v={video_id}",
                    playlist_index=song.get("playlist_index"),
                )
                parsed = parse_track_from_youtube_title(item.title, item.uploader)
                final_path = expected_final_path(file_path.parent, item, parsed, file_path.suffix.lstrip("."))
                if file_path.name != final_path.name:
                    final_path = rename_downloaded_file(file_path, final_path)
                else:
                    final_path = file_path
                write_local_tags(final_path, parsed, title, item)
                song.update({
                    "parsed_artist": parsed.artist,
                    "parsed_title": parsed.title,
                    "parsed_extra": parsed.extra,
                    "file": str(final_path),
                    "retagged_at": now_iso(),
                })
                updated += 1
                if HAS_RICH:
                    console.print(f"[green]✓[/] {final_path.name}")
                else:
                    print(f"OK {final_path.name}")

            if enrich_tool != "none":
                run_enrichment_tool(enrich_tool, folder)

        save_state(root, state)

    ui_rule("METADATA CLEANUP COMPLETE")
    ui_print(f"Files updated: {updated}")


# =============================================================================
# CLI
# =============================================================================


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Idempotently sync YouTube playlist audio into clean Mixxx folders."
    )
    parser.add_argument(
        "--root",
        default=DEFAULT_ROOT,
        help=f"Collection root folder. Default: {DEFAULT_ROOT!r}",
    )
    parser.add_argument(
        "--format",
        default=DEFAULT_AUDIO_FORMAT,
        choices=["mp3", "opus", "m4a", "flac", "wav"],
        help="Output audio format. For Mixxx, mp3 is the safest default.",
    )
    parser.add_argument(
        "--quality",
        default=DEFAULT_AUDIO_QUALITY,
        help="yt-dlp audio quality. For mp3 use 320K or 0. Default: 320K",
    )
    parser.add_argument(
        "--enrich-tool",
        default="none",
        choices=["none", "beets", "picard"],
        help="Optional best-effort enrichment after local YouTube-title tags are written.",
    )
    parser.add_argument(
        "--metadata-tool",
        dest="enrich_tool",
        choices=["none", "beets", "picard"],
        help="Alias for --enrich-tool. Optional only; YouTube-title tags are always written locally.",
    )
    parser.add_argument(
        "--mode",
        default="normal",
        choices=["normal", "speed"],
        help="normal = sequential track sync, speed = parallel track sync.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=3,
        help="Number of parallel track jobs in speed mode. Recommended: 3 or 4.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    preview_parser = subparsers.add_parser("previewPlaylist", help="Preview playlist entries without downloading.")
    preview_parser.add_argument("playlist", help="YouTube playlist URL or playlist ID")

    fetch_parser = subparsers.add_parser("fetchPlaylist", help="Sync one playlist by URL or playlist ID.")
    fetch_parser.add_argument("playlist", help="YouTube playlist URL or playlist ID")

    subparsers.add_parser("syncCollection", help="Sync all known playlists.")
    subparsers.add_parser("cleanMetadata", help="Retag/rename already-downloaded files using YouTube titles.")

    args = parser.parse_args()

    try:
        if args.command == "previewPlaylist":
            previewPlaylist(args.playlist)
        elif args.command == "fetchPlaylist":
            fetchPlaylist(
                playlist_url_or_id=args.playlist,
                root_folder=args.root,
                audio_format=args.format,
                audio_quality=args.quality,
                enrich_tool=args.enrich_tool,
                mode=args.mode,
                workers=args.workers,
            )
        elif args.command == "syncCollection":
            syncCollection(
                root_folder=args.root,
                audio_format=args.format,
                audio_quality=args.quality,
                enrich_tool=args.enrich_tool,
                mode=args.mode,
                workers=args.workers,
            )
        elif args.command == "cleanMetadata":
            cleanMetadata(
                root_folder=args.root,
                enrich_tool=args.enrich_tool,
            )
    except PlaylistSyncError as exc:
        ui_print(f"[bold red]ERROR:[/] {exc}" if HAS_RICH else f"ERROR: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
