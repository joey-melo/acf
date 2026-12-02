#!/bin/sh
# Install the checkout's host command without sudo or Python packages.
set -eu
if ! command -v python3 >/dev/null 2>&1; then
    echo 'ACF requires Python 3.11 or newer. Install python3 and retry.' >&2
    exit 1
fi
exec python3 - "$0" "$@" <<'PY'
import argparse
import os
from pathlib import Path
import shlex
import sys

if sys.version_info < (3, 11):
    sys.exit('ACF requires Python 3.11 or newer. Install it and retry.')

parser = argparse.ArgumentParser(description='Make this ACF checkout available as acf from any directory.',
                                 prog=Path(sys.argv[1]).name)
parser.add_argument('--bin-dir', default=str(Path.home() / '.local/bin'),
                    help='command directory (default: ~/.local/bin)')
parser.add_argument('--no-modify-path', action='store_true',
                    help='install the command without editing shell startup files')
args = parser.parse_args(sys.argv[2:])
root = Path(sys.argv[1]).resolve().parent
source = root / 'acf'
destination = Path(args.bin_dir).expanduser().resolve()
target = destination / 'acf'
begin, end = '# >>> ACF PATH >>>', '# <<< ACF PATH <<<'


def shell_files():
    home = Path.home()
    shell = Path(os.environ.get('SHELL', '')).name
    if shell == 'zsh':
        directory = Path(os.environ.get('ZDOTDIR') or home).expanduser()
        return [directory / '.zshrc', directory / '.zprofile']
    if shell == 'bash':
        profiles = [home / name for name in ('.bash_profile', '.bash_login', '.profile')]
        profile = next((path for path in profiles if path.exists()), profiles[-1])
        return [home / '.bashrc', profile]
    if shell in ('sh', 'dash', 'ksh'):
        return [home / '.profile']
    return []


def updated_config(path, block):
    try:
        original = path.read_bytes().decode('utf-8', errors='surrogateescape')
    except FileNotFoundError:
        original = ''
    if begin in original or end in original:
        if original.count(begin) != 1 or original.count(end) != 1 or original.index(end) < original.index(begin):
            raise ValueError(f'Incomplete ACF PATH block in {path}; repair it and retry.')
        start, finish = original.index(begin), original.index(end) + len(end)
        updated = original[:start] + block + original[finish:]
    else:
        separator = '\n' if original and not original.endswith('\n') else ''
        updated = original + separator + block + '\n'
    return original, updated


try:
    if not source.is_file() or not (root / 'src/acf/cli.py').is_file():
        raise ValueError('Keep install.sh in the ACF checkout beside acf and src/.')
    if any(character in str(destination) for character in (os.pathsep, '\n', '\r')):
        raise ValueError('The command directory cannot contain colons or newlines.')
    if (target.exists() or target.is_symlink()) and not (target.is_symlink() and target.resolve() == source):
        raise ValueError(f'Refusing to overwrite {target}. Choose another --bin-dir or move the existing command.')
    quoted = shlex.quote(str(destination))
    export = f'export PATH={quoted}:"${{PATH-}}"'
    block = f'''{begin}
case ":${{PATH-}}:" in
    *:{quoted}:*) ;;
    *) {export} ;;
esac
{end}'''
    configs = [] if args.no_modify_path else shell_files()
    # Read and validate all startup files before changing the installation.
    edits = [(path, *updated_config(path, block)) for path in configs]
    destination.mkdir(parents=True, exist_ok=True)
    source.chmod(source.stat().st_mode | 0o111)
    if not target.is_symlink():
        target.symlink_to(source)
    for path, original, updated in edits:
        if original != updated:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(updated.encode('utf-8', errors='surrogateescape'))
    print(f'Installed {target} -> {source}')
    if configs:
        print('PATH configured in ' + ', '.join(str(path) for path in configs) + '.')
        print('Open a new terminal, then run acf.')
    elif not args.no_modify_path:
        print('Shell not recognized; add the command directory to your shell\'s PATH.')
    print('For the current terminal (bash/zsh/sh):')
    print('  ' + export)
    print('Keep this checkout in place. If you move it, remove the installed symlink and rerun the installer.')
except (OSError, ValueError, RuntimeError) as exc:
    parser.exit(1, f'install.sh: {exc}\n')
PY
