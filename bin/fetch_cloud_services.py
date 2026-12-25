#!/usr/bin/env python3
"""Refresh optional cloud artifacts. Production and fixture paths are fixed and disjoint."""
import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
from cloud_services.collector import atomic_json, run, validate_config
from cloud_services.providers import SYNTHETIC_SCENARIOS
from fetch_application_experience import parse_env_file

BASE = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--synthetic', action='store_true', help='Generate isolated synthetic preview')
    parser.add_argument('--scenario', choices=SYNTHETIC_SCENARIOS, default=None, help='Synthetic scenario (default: degraded)')
    args = parser.parse_args()
    if args.scenario and not args.synthetic:
        parser.error('--scenario requires --synthetic')
    mode = 'synthetic' if args.synthetic else 'live'
    config_path = BASE / ('cloud-services.example.json' if args.synthetic else 'cloud-services.json')
    path = BASE / 'data' / ('cloud_services_' + mode + '.json')
    output = BASE / 'viz' / ('cloud_services_synthetic.json' if args.synthetic else 'cloud_services.json')
    path.parent.mkdir(exist_ok=True)
    now = datetime.now(timezone.utc)
    if args.synthetic:
        now = (now - timedelta(days=1)).replace(hour=16, minute=20, second=0, microsecond=0)
    try:
        with path.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if config_path.exists():
                config = validate_config(json.loads(config_path.read_text()))
            else:
                # Retain the example's display identities in the disabled production view.
                config = validate_config(json.loads((BASE / 'cloud-services.example.json').read_text()))
                config['enabled'] = False
            store = json.loads(path.read_text()) if path.exists() and not args.synthetic else {}
            if store and (store.get('mode') != mode or store.get('schema_version', 1) != 1):
                raise ValueError('Storage mode mismatch')
            store['mode'] = mode
            store['schema_version'] = 1
            env = {} if args.synthetic else parse_env_file(BASE / '.env.cloud_services')
            def secret(ref):
                return (os.environ.get(ref) or env.get(ref)) if ref else None
            artifact = run(config, store, secret, now, args.synthetic, args.scenario or 'degraded')
            atomic_json(path, store)
            atomic_json(output, artifact)
    except BlockingIOError:
        print('Cloud Services refresh already running.')
        return 0
    except Exception:
        atomic_json(output, {'schema_version': 1, 'synthetic': args.synthetic, 'status': 'unavailable',
                             'reason': 'Cloud Services configuration or local storage is invalid', 'accounts': [], 'providers': []})
        print('Cloud Services unavailable. Check local configuration and storage.')
        return 1
    print('Cloud Services artifact refreshed (' + mode + ').')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
