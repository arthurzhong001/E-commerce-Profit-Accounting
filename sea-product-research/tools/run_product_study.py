"""Reusable Thai product research: browser relay, checkpoints, ranking and report."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from commerce_research.recovery import CaptureFailure, FileLease
from commerce_research.study.data_paths import data_path
from commerce_research.study.engine import Study
from commerce_research.study.opportunity import write_json
from commerce_research.study.report import render
from commerce_research.study.rules import digest


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--config', type=Path, help='Study config; on resume defaults to the retained copy')
    p.add_argument('--out', type=Path, default=Path('studies'), help='Parent directory under the sibling data directory')
    p.add_argument('--resume',type=Path)
    p.add_argument('--serve',action='store_true')
    p.add_argument('--port',type=int,default=0)
    p.add_argument('--report-only',action='store_true',help='Render a saved study without changing the browser queue')
    args=p.parse_args()
    if not 0<=args.port<=65535:p.error('Invalid local port')
    try:
        run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid4().hex[:8]
        root = data_path(args.resume or args.out / run_id)
    except ValueError as error:
        p.error(str(error))
    if not args.config:
        if not args.resume:
            p.error('--config is required for a new study')
        args.config = root / 'config.json'
    if args.report_only:
        if not args.resume or args.serve:
            p.error('--report-only requires --resume and cannot be used with --serve')
        config=json.loads(args.config.read_text(encoding='utf-8'))
        state=json.loads((root/'state.json').read_text(encoding='utf-8'))
        if state['config_sha256']!=digest(config):
            p.error('The supplied configuration differs from this study')
        acceptance=json.loads((root/'acceptance.json').read_text(encoding='utf-8'))
        saved=SimpleNamespace(root=root.resolve(),state=state,config=config,acceptance=lambda:acceptance)
        print(json.dumps({'report':str(render(saved))},ensure_ascii=True))
        return 0
    try:
        with FileLease(root / 'study.lock'):
            access = data_path('access/platform-access.sqlite3')
            study = Study(args.config, root, resume=bool(args.resume), access_store=access)
            if not (root / 'config.json').exists():
                write_json(root / 'config.json', study.config)
            print(json.dumps({'directory': str(study.root), 'report': str(render(study)),
                              **study.acceptance()}, ensure_ascii=True), flush=True)
            if args.serve:
                from commerce_research.study.relay import serve
                serve(study, args.port, access_store=access)
            acceptance = study.acceptance()
    except (CaptureFailure, OSError, ValueError) as error:
        p.error(str(error))
    return 0 if acceptance['three_platform_complete'] or acceptance.get('targeted_complete') else 6


if __name__=='__main__':raise SystemExit(main())
