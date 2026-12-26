"""Rebuild the 2.2.0.262 fan installers from the source in this branch."""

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
FULL_PACKAGE = 'U1-fan-control-2.2.0.262'
PSU_INSTALLER = 'u1-psu-fan-2.2.0.262-deploy.py'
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


def module_patch(stock, patched, path):
    return ''.join(difflib.unified_diff(
        stock.decode().splitlines(keepends=True),
        patched.decode().splitlines(keepends=True),
        fromfile=f'a/{path}', tofile=f'b/{path}',
    ))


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


def stage_top_and_aux(bundle):
    stock = stock_modules()
    patched = {name: (REPOSITORY / EXTRAS / name).read_bytes() for name in stock}
    (bundle / EXTRAS).mkdir(parents=True, exist_ok=True)
    for name, patch_name in PATCH_NAMES.items():
        diff = module_patch(stock[name], patched[name], EXTRAS / name)
        (bundle / patch_name).write_text(diff, encoding='utf-8')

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

    files = ['u1-fans-deploy.py', *PATCH_NAMES.values()]
    for name, data in patched.items():
        path = EXTRAS / name
        (bundle / path).write_bytes(data)
        files.append(path)

    return files


def zip_package(bundle, files):
    destination = bundle.with_name(f'{bundle.name}-install.zip')
    with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(bundle / name, Path(bundle.name) / name)
    return destination


def build(output_dir=OUTPUTS):
    bundle = output_dir / PACKAGE
    files = stage_top_and_aux(bundle)
    shutil.copyfile(ROOT / 'README.txt', bundle / 'README.txt')
    return zip_package(bundle, ['README.txt', *files])


def stage_psu(bundle):
    heater_path = EXTRAS / 'heater_fan.py'
    plugin_path = EXTRAS / 'u1_psu_fan.py'
    heater = (REPOSITORY / heater_path).read_bytes()
    plugin = (REPOSITORY / plugin_path).read_bytes()
    compile(plugin, str(plugin_path), 'exec')

    template = (ROOT / 'psu-deploy-template.py.in').read_text(encoding='utf-8')
    installer = bundle / PSU_INSTALLER
    installer.write_text(template.replace('__PLUGIN_SOURCE__', pformat(plugin)),
                         encoding='utf-8')
    deploy = runpy.run_path(str(installer))
    if deploy['SUPPORTED_BUILD'] != BUILD or deploy['PLUGIN_SOURCE'] != plugin:
        raise ValueError('Unexpected PSU installer payload')
    stock, patched = deploy['heater_versions'](heater)
    if patched != heater or stock == patched:
        raise ValueError('Unexpected PSU heater fan source')

    patch_name = 'heater-fan-2.2.0.262.patch'
    (bundle / patch_name).write_text(module_patch(stock, patched, heater_path),
                                   encoding='utf-8')
    (bundle / heater_path).write_bytes(heater)
    (bundle / plugin_path).write_bytes(plugin)
    return [PSU_INSTALLER, patch_name, heater_path, plugin_path]


def build_full(output_dir=OUTPUTS):
    bundle = output_dir / FULL_PACKAGE
    files = stage_top_and_aux(bundle) + stage_psu(bundle)
    shutil.copyfile(ROOT / 'full-README.txt', bundle / 'README.txt')
    shutil.copyfile(REPOSITORY / 'COPYING', bundle / 'COPYING')
    return zip_package(bundle, ['README.txt', 'COPYING', *files])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=OUTPUTS)
    output_dir = parser.parse_args().output_dir
    print(build(output_dir))
    print(build_full(output_dir))
