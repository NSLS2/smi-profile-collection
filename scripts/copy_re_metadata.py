"""Copy the RunEngine metadata between the Redis keys of nslsii before and since 0.14.

Before 0.14 the keys have no prefix; since then it is ``smi-md-``. Upgrading keeps the old records.
Going back removes the new ones once they are copied, because Finch takes them, when they exist, as the
ones in use. Run with the worker environment closed and no IPython session open:

    pixi run -e terminal python scripts/copy_re_metadata.py             # show what would be copied
    pixi run -e terminal python scripts/copy_re_metadata.py --write     # when upgrading to 0.14
    pixi run -e terminal python scripts/copy_re_metadata.py --back --write   # when rolling back

Going back matters for scan_id: without it, the old version would use scan numbers a second time.
"""

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

OLD, NEW = "", "smi-md-"


def copy(source, target, keys, write):
    """Returns what differs, as {key: (before, after)}. A higher scan_id is never lowered."""
    changes = {}
    for key in sorted(keys):
        if key not in source:
            continue
        before, after = target.get(key), source[key]
        if key == "scan_id" and before is not None:
            after = max(before, after)
        if before != after:
            changes[key] = (before, after)
            if write:
                target[key] = after
    return changes


def remove(source, target, keys):
    """Delete the source records, each only if the target has it."""
    for key in keys:
        if key in source and key in target:
            del source[key]


def main():
    from redis import Redis
    from redis_json_dict import RedisJSONDict

    from smi_beamline.plans.metadata_cleanup import RE_MD_WHITELIST

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--write", action="store_true", help="copy; without it, only show")
    parser.add_argument("--back", action="store_true", help="from the new keys to the old ones")
    args = parser.parse_args()
    client = Redis("xf12id2-smi-redis1.nsls2.bnl.gov", port=6380, db=0, ssl=True,
                   password=Path("/etc/bluesky/redis.secret").read_text().strip())
    source, target = (RedisJSONDict(client, p) for p in ((NEW, OLD) if args.back else (OLD, NEW)))
    changes = copy(source, target, RE_MD_WHITELIST, args.write)
    if args.back and args.write:
        remove(source, target, RE_MD_WHITELIST)
    for key, (before, after) in changes.items():
        print(f"{key}: {before!r:.90} -> {after!r:.90}")
    print(f"{len(changes)} {'copied' if args.write else 'to copy; add --write to do it'}")


if __name__ == "__main__":
    main()
