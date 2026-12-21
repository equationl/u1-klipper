"""Rebuild the 2.2.0.262 installer from the source in this branch."""

import argparse
import base64
import difflib
import hashlib
import io
from pathlib import Path
from pprint import pformat
import runpy
import shutil
import textwrap
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent
REPOSITORY = ROOT.parents[1]
EXTRAS = Path('klippy/extras')
BUILD = '2.2.0.262_20261207151246'
PACKAGE = 'U1-aux-and-top-cover-fan-2.2.0.262'
OUTPUTS = REPOSITORY / 'out' / 'u1-fan-control'
STOCK_SHA256 = {
    'fan_generic.py': 'ec97458d78b45288b7281e9487ef0ef8beea35a10238c4d0d846b1a0280d8763',
    'purifier.py': '91c9743e61296ffed733df7c0c91710de055e574ca60370273bdf60b12928024',
}
PATCH_NAMES = {
    'fan_generic.py': 'aux-fan-2.2.0.262.patch',
    'purifier.py': 'purifier-2.2.0.262.patch',
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def stock_modules():
    # The checked-in installer contains the verified original firmware modules
    # for rollback. Reuse them as the exact baseline for rebuilding the package.
    installer = runpy.run_path(str(ROOT / 'u1-fans-deploy.py'))
    if installer['SUPPORTED_BUILD'] != BUILD:
        raise ValueError('Unexpected firmware build')
    stock = installer['payloads']('stock', STOCK_SHA256)
    if {name: sha256(data) for name, data in stock.items()} != STOCK_SHA256:
        raise ValueError('Unexpected stock module contents')
    return stock


def build(output_dir=OUTPUTS):
    stock = stock_modules()
    patched = {name: (REPOSITORY / EXTRAS / name).read_bytes() for name in stock}
    bundle = output_dir / PACKAGE
    (bundle / EXTRAS).mkdir(parents=True, exist_ok=True)
    shutil.copyfile(ROOT / 'README.txt', bundle / 'README.txt')
    for name, patch_name in PATCH_NAMES.items():
        path = EXTRAS / name
        diff = difflib.unified_diff(
            stock[name].decode().splitlines(keepends=True),
            patched[name].decode().splitlines(keepends=True),
            fromfile=f'a/{path}', tofile=f'b/{path}',
        )
        (bundle / patch_name).write_text(''.join(diff), encoding='utf-8')

    hashes = {name: {'stock': STOCK_SHA256[name], 'patched': sha256(data)}
              for name, data in patched.items()}
    payload = io.BytesIO()
    with ZipFile(payload, 'w', compression=ZIP_DEFLATED) as archive:
        for variant, modules in (('stock', stock), ('patched', patched)):
            for name, data in modules.items():
                archive.writestr(f'{variant}/{name}', data)
    encoded = base64.b85encode(payload.getvalue()).decode('ascii')
    installer = (ROOT / 'deploy-template.py.in').read_text(encoding='utf-8')
    installer = installer.replace('__MODULE_SHA256__', pformat(hashes))
    installer = installer.replace('__BASE85_PAYLOAD__', textwrap.fill(encoded, 96))
    (bundle / 'u1-fans-deploy.py').write_text(installer, encoding='utf-8')

    files = ['README.txt', 'u1-fans-deploy.py', *PATCH_NAMES.values()]
    for name, data in patched.items():
        path = EXTRAS / name
        (bundle / path).write_bytes(data)
        files.append(path)

    destination = output_dir / f'{PACKAGE}-install.zip'
    with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(bundle / name, Path(PACKAGE) / name)
    return destination


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=OUTPUTS)
    print(build(parser.parse_args().output_dir))
