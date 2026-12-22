"""Build static PIC filtered ICU4C libraries for portable Linux x64 builds."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
from urllib.request import urlretrieve
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
ICU_VERSION = '79.1'
ICU_TAG = f'release-{ICU_VERSION}'
ICU_BASE_URL = f'https://github.com/unicode-org/icu/releases/download/{ICU_TAG}'
SRC_ARCHIVE = f'icu4c-{ICU_VERSION}-sources.tgz'
DATA_ARCHIVE = f'icu4c-{ICU_VERSION}-data.zip'


def run(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> None:
    print('+', ' '.join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def download(url: str, dst: Path) -> None:
    if dst.is_file():
        return
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + '.part')
    print(f'Downloading {url}', flush=True)
    urlretrieve(url, tmp)
    tmp.replace(dst)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--prefix', type=Path, required=True)
    parser.add_argument('--work', type=Path, default=ROOT / 'build/icu-linux')
    parser.add_argument('--jobs', type=int, default=max(2, os.cpu_count() or 2))
    args = parser.parse_args()

    prefix = args.prefix.resolve()
    required = [prefix / 'lib' / n for n in ('libicui18n.a', 'libicuuc.a', 'libicudata.a')]
    if all(p.is_file() for p in required) and (prefix / 'include/unicode/uvernum.h').is_file():
        print(f'Reusing cached static ICU in {prefix}', flush=True)
        return

    work = args.work.resolve()
    dl_dir = work / 'downloads'
    src_tgz = dl_dir / SRC_ARCHIVE
    data_zip = dl_dir / DATA_ARCHIVE
    download(f'{ICU_BASE_URL}/{SRC_ARCHIVE}', src_tgz)
    download(f'{ICU_BASE_URL}/{DATA_ARCHIVE}', data_zip)

    src_root = work / 'src'
    if src_root.exists():
        shutil.rmtree(src_root)
    src_root.mkdir(parents=True, exist_ok=True)

    with tarfile.open(src_tgz, 'r:gz') as tar:
        tar.extractall(src_root)

    icu_source = src_root / 'icu/source'
    if not (icu_source / 'configure').is_file():
        raise RuntimeError(f'Missing ICU configure script in {icu_source}')

    # Replace any prebuilt .dat archive with filtered data sources from data.zip.
    data_in = icu_source / 'data/in'
    if data_in.exists():
        shutil.rmtree(data_in)
    with ZipFile(data_zip) as zf:
        zf.extractall(icu_source)
    if (data_in.exists() and list(data_in.glob('*.dat'))) or not (icu_source / 'data/locales/root.txt').is_file():
        raise RuntimeError('Expected raw ICU data sources without a prebuilt .dat')

    build_dir = work / 'obj'
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env['ICU_DATA_FILTER_FILE'] = str((ROOT / 'icu/filters.json').resolve())
    env['CC'] = shutil.which('clang-21') or 'clang'
    env['CXX'] = shutil.which('clang++-21') or 'clang++'
    flags = '-Os -fPIC -ffunction-sections -fdata-sections'
    env['CFLAGS'] = flags
    env['CXXFLAGS'] = flags

    run([
        str(icu_source / 'configure'),
        f'--prefix={prefix}',
        '--enable-static',
        '--disable-shared',
        '--with-data-packaging=static',
        '--disable-samples',
        '--disable-tests',
        '--disable-extras',
        '--disable-icuio',
        '--disable-layoutex',
    ], cwd=build_dir, env=env)
    run(['make', f'-j{args.jobs}'], cwd=build_dir, env=env)
    run(['make', 'install'], cwd=build_dir, env=env)

    lic_src = src_root / 'icu/LICENSE'
    if lic_src.is_file():
        lic_dir = prefix / 'share/icu'
        lic_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(lic_src, lic_dir / 'LICENSE')

    for lib in required:
        if not lib.is_file():
            raise RuntimeError(f'Missing built static ICU archive: {lib}')
    print(f'Installed static filtered ICU {ICU_VERSION} to {prefix}', flush=True)


if __name__ == '__main__':
    main()
