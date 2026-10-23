#!/usr/bin/env python3
"""Add only the approved Shadow auto_confirm detail badge to an existing generator.

Run from the existing dashboard project root:
    python3 apply_auto_confirm_detail.py --apply

Only shadow_app/dashboard/generator.py is changed. A .auto-confirm-detail.bak
backup is created beside it. Other dashboard features are preserved.
Without --apply this command only checks whether the patch can be applied.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import tempfile


CHANGES = (
    ('            "ssaShadow": first_value(shadow_data, *SSA_REAL_KEYS),',
     '            "ssaShadow": first_value(shadow_data, *SSA_REAL_KEYS),\n'
     '            "shadowAutoConfirm": shadow_data.get("auto_confirm")\n'
     '            if isinstance(shadow_data.get("auto_confirm"), bool) else None,'),
    ('    .detail-meta .request-error,.request-error{',
     '    .shadow-auto-confirm{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}.shadow-auto-confirm .status:not(.warn){color:var(--muted)}\n'
     '    .detail-meta .request-error,.request-error{'),
    ('function openDetail(id){',
     'function shadowAutoConfirmDetail(r){const value=r.shadowAutoConfirm;const label=typeof value===\'boolean\'?`auto_confirm=${value}`:\'auto_confirm 확인 불가\';return `<section class="shadow-auto-confirm"><small>Shadow 자동 확정 여부 (auto_confirm)</small><span class="status ${value===false?\'warn\':\'\'}">${label}</span></section>`}\n'
     'function openDetail(id){'),
    ('${requestErrorDetail(r,\'shadow\',\'ocr\')}</div>',
     '${requestErrorDetail(r,\'shadow\',\'ocr\')}${shadowAutoConfirmDetail(r)}</div>'),
)


def patch(source: str) -> str:
    applied = [new in source for _old, new in CHANGES]
    if all(applied):
        return source
    if any(applied):
        raise ValueError('Partial patch detected; the file was not changed.')
    for old, _new in CHANGES:
        if source.count(old) != 1:
            raise ValueError('The generator differs from the supported baseline; '
                             f'the file was not changed. Missing/duplicate anchor: {old[:70]}')
    for old, new in CHANGES:
        source = source.replace(old, new, 1)
    compile(source, '<patched dashboard generator>', 'exec')
    return source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('generator', nargs='?', type=Path,
                        default=Path('shadow_app/dashboard/generator.py'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    target = args.generator.resolve(strict=True)
    original = target.read_text(encoding='utf-8')
    updated = patch(original)
    if updated == original:
        print(f'Already applied: {target}')
        return
    if not args.apply:
        print(f'Ready: only the auto_confirm detail badge will be added to {target}')
        return
    backup = target.with_name(target.name + '.auto-confirm-detail.bak')
    if backup.exists():
        raise FileExistsError(f'Backup already exists; the file was not changed: {backup}')
    shutil.copy2(target, backup)
    staged_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8',
                                         dir=target.parent, delete=False) as staged:
            staged.write(updated)
            staged_path = Path(staged.name)
        shutil.copystat(target, staged_path)
        os.replace(staged_path, target)
    finally:
        if staged_path is not None:
            staged_path.unlink(missing_ok=True)
    print(f'Patched: {target}\nBackup: {backup}')


if __name__ == '__main__':
    main()
