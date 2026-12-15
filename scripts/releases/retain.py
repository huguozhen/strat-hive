#!/usr/bin/env python3
"""Keep recent published stable releases; default to a read-only plan."""
import argparse
from datetime import datetime
import json
import re
import subprocess


def plan(releases, keep, expected_latest, pinned=()):
    if keep < 1 or not re.fullmatch(r'v\d+\.\d+\.\d+', expected_latest):
        raise ValueError('Keep must be positive and latest must be a stable version tag.')
    stable = [r for r in releases if not r['draft'] and not r['prerelease']
              and r.get('published_at') and re.fullmatch(r'v\d+\.\d+\.\d+', r['tag_name'])]
    if len({r['id'] for r in stable}) != len(stable) or len({r['tag_name'] for r in stable}) != len(stable):
        raise ValueError('Duplicate release identities; refusing cleanup.')
    stable.sort(key=lambda r: (datetime.fromisoformat(r['published_at'].replace('Z', '+00:00')), r['id']), reverse=True)
    if not stable or stable[0]['tag_name'] != expected_latest:
        raise ValueError('Latest published stable release does not match the expected version.')
    # Pinned releases stay downloadable: v0.4.3 is the last build that upgrades pre-0007 ledgers.
    retained = stable[:keep] + [r for r in stable[keep:] if r['tag_name'] in pinned]
    return retained, [r for r in stable[keep:] if r['tag_name'] not in pinned]


def api(repository, suffix, *, method='GET', paginate=False):
    arguments = ['gh', 'api', '--method', method, f'repos/{repository}/{suffix}']
    if paginate:
        arguments += ['--paginate', '--slurp']
    result = subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=60)
    return json.loads(result.stdout) if result.stdout.strip() else None


def run(repository, keep, expected_latest, apply=False, pinned=()):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Repository must be owner/name.')
    pages = api(repository, 'releases?per_page=100', paginate=True)
    releases = [r for page in pages for r in page]
    retained, candidates = plan(releases, keep, expected_latest, pinned)
    deleted = []
    if apply:
        latest = api(repository, 'releases/latest')
        if latest['tag_name'] != expected_latest or latest['draft'] or latest['prerelease']:
            raise ValueError('Latest release changed; refusing cleanup.')
        for candidate in candidates:
            # Do not delete an edited/replaced release or race a newer publication.
            current = api(repository, f'releases/{candidate["id"]}')
            latest = api(repository, 'releases/latest')
            if (latest['tag_name'] != expected_latest or current['tag_name'] != candidate['tag_name']
                    or current['draft'] or current['prerelease'] or current['published_at'] != candidate['published_at']):
                raise ValueError('Release state changed; rerun cleanup against a fresh plan.')
            api(repository, f'releases/{candidate["id"]}', method='DELETE')
            deleted.append(candidate['tag_name'])
    return {'apply': apply, 'retained': [r['tag_name'] for r in retained],
            'candidates': [r['tag_name'] for r in candidates], 'deleted': deleted}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repository', required=True)
    parser.add_argument('--expected-latest', required=True)
    parser.add_argument('--keep', type=int, default=3)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--pin', action='append', default=[], help='Stable tag to keep regardless of age.')
    args = parser.parse_args()
    print(json.dumps(run(args.repository, args.keep, args.expected_latest, args.apply, tuple(args.pin))))


if __name__ == '__main__':
    main()
