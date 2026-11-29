"""Link an existing live purchase preview with explicit user confirmations."""

import argparse
import json
from pathlib import Path

from commerce_research.study.quote_confirmation import confirm_purchase_quote


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', required=True, type=Path)
    parser.add_argument('--evidence', required=True, type=Path, help='Retained evidence path relative to the study')
    parser.add_argument('--confirmation', required=True, type=Path, help='User confirmation JSON under the data directory')
    args = parser.parse_args()
    try:
        result = confirm_purchase_quote(args.study, args.evidence, args.confirmation)
    except (KeyError, OSError, TypeError, ValueError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
