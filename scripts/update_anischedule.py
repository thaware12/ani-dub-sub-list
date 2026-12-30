import json
import time
import urllib.request
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path


PROGRESS_PATH = Path("data/progress.json")

MANIFEST_URL = (
    "https://raw.githubusercontent.com/"
    "RockinChaos/AniSchedule/master/raw/last-updated.json"
)

# Allow rolling back up to 3 episodes when AniSchedule retracts
# delayed/withdrawn episodes, while still protecting finished shows
# from large rebroadcast resets (e.g., 24 -> 1).
MAX_ROLLBACK = 3

# Priority order: 1. DUB, 2. SUB, 3. HENTAI
FEEDS = {
    "dub": {
        "manifest_key": "dubbed",
        "url": (
            "https://raw.githubusercontent.com/"
            "RockinChaos/AniSchedule/master/raw/dub-episode-feed.json"
        ),
        "target": "dub",
        "max_stale_days": 7,
        "core": True,
    },
    "sub": {
        "manifest_key": "subbed",
        "url": (
            "https://raw.githubusercontent.com/"
            "RockinChaos/AniSchedule/master/raw/sub-episode-feed.json"
        ),
        "target": "sub",
        "max_stale_days": 7,
        "core": True,
    },
    "hentai": {
        "manifest_key": "hentai",
        "url": (
            "https://raw.githubusercontent.com/"
            "RockinChaos/AniSchedule/master/raw/hentai-episode-feed.json"
        ),
        "target": "sub",
        "max_stale_days": 30,
        "core": False,
    },
}


def fetch_json(url: str):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "ani-dub-sub-list/1.0",
            "Accept": "application/json",
        },
    )

    for attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.load(response)

        except Exception as exc:
            if attempt == 4:
                raise

            wait = min(2 ** attempt, 30)
            print(f"Request failed: {exc}")
            print(f"Retrying in {wait}s...")
            time.sleep(wait)

    raise RuntimeError(f"Failed to fetch {url}")


def parse_utc_timestamp(value):
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        # Convert Unix milliseconds to seconds if needed.
        if ts > 1e11:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    return None


def check_anischedule_freshness(now: datetime) -> list[str]:
    print("Checking AniSchedule feed freshness (priority: DUB -> SUB -> HENTAI)...")

    manifest = fetch_json(MANIFEST_URL)
    active_feeds = []

    for feed_name, config in FEEDS.items():
        label = feed_name.upper()
        manifest_key = config["manifest_key"]
        max_days = config["max_stale_days"]
        timestamp = (manifest.get(manifest_key) or {}).get("episodes")

        if not timestamp:
            print(
                f"::warning::AniSchedule {label} feed has no last-updated "
                "timestamp. Skipping this feed."
            )
            continue

        updated_at = parse_utc_timestamp(timestamp)
        if updated_at is None:
            print(
                f"::warning::AniSchedule {label} feed has invalid timestamp "
                f"{timestamp!r}. Skipping this feed."
            )
            continue

        age_days = (now - updated_at).total_seconds() / 86400
        print(
            f"{label} feed last updated {age_days:.2f} days ago "
            f"(limit: {max_days} days)."
        )

        if age_days > max_days:
            print(
                f"::warning::AniSchedule {label} feed is stale "
                f"({age_days:.2f} days old, limit: {max_days} days). "
                "Skipping this feed."
            )
            continue

        active_feeds.append(feed_name)

    active_core = [name for name in active_feeds if FEEDS[name]["core"]]
    if not active_core:
        raise RuntimeError(
            "Both core AniSchedule feeds (DUB and SUB) are stale or unavailable."
        )

    print(
        "Active feeds to process: "
        + ", ".join(name.upper() for name in active_feeds)
    )
    return active_feeds


def positive_int(value):
    if isinstance(value, bool):
        return None

    if isinstance(value, int):
        return value if value > 0 else None

    if isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
        return number if number > 0 else None

    return None


def episode_number(value):
    if isinstance(value, bool) or value is None:
        return None

    if isinstance(value, int):
        return value if value >= 0 else None

    if isinstance(value, float):
        if value.is_integer() and value >= 0:
            return int(value)
        return None

    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.isdigit():
            return int(raw)
        try:
            num = float(raw)
        except ValueError:
            return None
        if num.is_integer() and num >= 0:
            return int(num)

    return None


def is_episode_released(entry: dict, now: datetime) -> bool:
    episode_obj = entry.get("episode") or {}

    for container in (entry, episode_obj):
        if container.get("delayed") is True:
            return False
        if container.get("retracted") is True:
            return False
        if container.get("unaired") is True:
            return False

        delayed_until = parse_utc_timestamp(container.get("delayedUntil"))
        if delayed_until is not None and delayed_until > now:
            return False

    aired_at = (
        parse_utc_timestamp(episode_obj.get("airedAt"))
        or parse_utc_timestamp(entry.get("airedAt"))
        or parse_utc_timestamp(entry.get("episodeDate"))
    )
    if aired_at is not None and aired_at > now:
        return False

    return True


def build_mal_index(records):
    index = {}

    for anilist_id, record in records.items():
        mal_id = positive_int(record.get("mal_id"))

        if mal_id is not None:
            index[mal_id] = anilist_id

    return index


def resolve_anime(entry, records, mal_index):
    anilist_id = positive_int(entry.get("id"))
    mal_id = positive_int(entry.get("idMal"))

    # AniList ID is our primary identity.
    if anilist_id is not None:
        key = str(anilist_id)

        # Cross-check against MAL when both mappings already exist.
        if mal_id is not None and mal_id in mal_index:
            existing_key = mal_index[mal_id]

            if existing_key != key:
                print(
                    "ID conflict: "
                    f"AniList {anilist_id}, MAL {mal_id}, "
                    f"stored AniList {existing_key}. Skipping."
                )
                return None

        return key

    # If AniSchedule has no AniList ID, use MAL only if we already know
    # which AniList record that MAL ID belongs to.
    if mal_id is not None:
        return mal_index.get(mal_id)

    return None


def merge_progress(old_value: int, episodes: set[int]) -> int:
    if not episodes:
        return old_value

    latest = max(episodes)

    if latest >= old_value:
        return latest

    # Special correction for Episode 0.
    # If AniSchedule contains 0..latest and old_value is latest + 1,
    # the earlier snapshot likely counted Episode 0 as an extra episode.
    if 0 in episodes and old_value == latest + 1:
        complete_sequence = set(range(0, latest + 1))
        if complete_sequence.issubset(episodes):
            return latest

    # Roll back small drops when AniSchedule retracts delayed/withdrawn
    # episodes from the live feed, while ignoring Episode-0-only entries
    # and large finished-show rebroadcast drops (e.g., 12 -> 1).
    if latest > 0 and (old_value - latest) <= MAX_ROLLBACK:
        return latest

    return old_value


def main():
    now = datetime.now(timezone.utc)
    active_feeds = check_anischedule_freshness(now)

    if not PROGRESS_PATH.exists():
        raise RuntimeError(
            "data/progress.json does not exist. "
            "Run the AniKage snapshot importer first."
        )

    records = json.loads(PROGRESS_PATH.read_text(encoding="utf-8"))
    mal_index = build_mal_index(records)

    feed_episodes = {
        "dub": defaultdict(set),
        "sub": defaultdict(set),
    }

    feed_metadata = {}

    skipped = 0
    skipped_unreleased = 0
    core_fetched = 0

    for feed_name in active_feeds:
        config = FEEDS[feed_name]
        url = config["url"]
        target = config["target"]

        print(f"Fetching AniSchedule {feed_name.upper()} feed...")

        try:
            feed = fetch_json(url)
            if not isinstance(feed, list):
                raise ValueError(
                    f"Expected list payload, got {type(feed).__name__}"
                )
        except Exception as exc:
            print(
                f"::warning::Failed to fetch AniSchedule {feed_name.upper()} "
                f"feed: {exc}. Skipping."
            )
            continue

        if config["core"]:
            core_fetched += 1

        print(f"{feed_name.upper()} feed contains {len(feed)} episode entries.")

        for entry in feed:
            key = resolve_anime(entry, records, mal_index)

            if key is None:
                skipped += 1
                continue

            if not is_episode_released(entry, now):
                skipped_unreleased += 1
                continue

            episode = episode_number(
                (entry.get("episode") or {}).get("aired")
            )

            if episode is None:
                continue

            feed_episodes[target][key].add(episode)

            meta = feed_metadata.setdefault(
                key,
                {"mal_id": None, "format": None},
            )
            if meta["mal_id"] is None:
                meta["mal_id"] = positive_int(entry.get("idMal"))
            if not meta["format"]:
                meta["format"] = entry.get("format")

    if core_fetched == 0:
        raise RuntimeError(
            "Failed to fetch both core AniSchedule feeds (DUB and SUB)."
        )

    changed = 0
    new_records = 0
    dub_increases = 0
    dub_rollbacks = 0
    sub_increases = 0
    sub_rollbacks = 0

    all_keys = set(feed_episodes["dub"]) | set(feed_episodes["sub"])

    for key in all_keys:
        metadata = feed_metadata.get(key, {})

        if key not in records:
            meta_mal_id = metadata.get("mal_id")
            if meta_mal_id is not None and meta_mal_id in mal_index:
                meta_mal_id = None

            records[key] = {
                "mal_id": meta_mal_id,
                "format": metadata.get("format"),
                "sub": 0,
                "dub": 0,
            }

            new_records += 1

            if meta_mal_id is not None:
                mal_index[meta_mal_id] = key

        record = records[key]

        # Fill missing metadata without creating MAL ID collisions.
        if record.get("mal_id") is None:
            meta_mal_id = metadata.get("mal_id")
            if meta_mal_id is not None and meta_mal_id not in mal_index:
                record["mal_id"] = meta_mal_id
                mal_index[meta_mal_id] = key

        if not record.get("format") and metadata.get("format"):
            record["format"] = metadata.get("format")

        old_dub = int(record.get("dub") or 0)
        old_sub = int(record.get("sub") or 0)

        new_dub = merge_progress(
            old_dub,
            feed_episodes["dub"].get(key, set()),
        )

        new_sub = merge_progress(
            old_sub,
            feed_episodes["sub"].get(key, set()),
        )

        record_changed = False

        if new_dub != old_dub:
            record["dub"] = new_dub
            record_changed = True
            if new_dub > old_dub:
                dub_increases += 1
                print(f"AniList {key}: DUB {old_dub} -> {new_dub}")
            else:
                dub_rollbacks += 1
                print(
                    f"AniList {key}: DUB {old_dub} -> {new_dub} "
                    "(retracted/corrected)"
                )

        if new_sub != old_sub:
            record["sub"] = new_sub
            record_changed = True
            if new_sub > old_sub:
                sub_increases += 1
                print(f"AniList {key}: SUB {old_sub} -> {new_sub}")
            else:
                sub_rollbacks += 1
                print(
                    f"AniList {key}: SUB {old_sub} -> {new_sub} "
                    "(retracted/corrected)"
                )

        if record_changed:
            changed += 1

    if changed == 0 and new_records == 0:
        print()
        print("No DUB/SUB progress changes.")
        print(f"Skipped unresolved/conflicting entries: {skipped}")
        print(f"Skipped future/delayed entries: {skipped_unreleased}")
        return

    ordered = {
        key: records[key]
        for key in sorted(records, key=lambda value: int(value))
    }

    PROGRESS_PATH.write_text(
        json.dumps(
            ordered,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    print()
    print("AniSchedule update complete.")
    print(f"Anime changed: {changed}")
    print(f"New anime added: {new_records}")
    print(f"DUB increases: {dub_increases} | rollbacks: {dub_rollbacks}")
    print(f"SUB increases: {sub_increases} | rollbacks: {sub_rollbacks}")
    print(f"Total records: {len(ordered)}")
    print(f"Skipped unresolved/conflicting entries: {skipped}")
    print(f"Skipped future/delayed entries: {skipped_unreleased}")


if __name__ == "__main__":
    main()
