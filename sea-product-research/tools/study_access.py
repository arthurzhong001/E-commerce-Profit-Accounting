"""Read the local access status or explicitly confirm a platform has recovered."""

import argparse
import json

from commerce_research.study.access_store import AccessStore
from commerce_research.study.data_paths import data_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    listing = commands.add_parser('list')
    listing.add_argument('--market', choices=('TH', 'MY', 'PH', 'ID'))
    recovery = commands.add_parser('confirm-recovered')
    recovery.add_argument('--platform', required=True, choices=('shopee', 'tiktok', '1688'))
    recovery.add_argument('--market', required=True, choices=('TH', 'MY', 'PH', 'ID'))
    args = parser.parse_args()
    store = AccessStore(data_path('access/platform-access.sqlite3'))
    if args.action == 'list':
        result = {'blocked': store.list(args.market)}
    else:
        result = {'cleared': store.clear(args.platform, args.market), 'platform': args.platform, 'market': args.market}
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
