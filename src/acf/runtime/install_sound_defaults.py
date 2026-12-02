"""Keep terminal and display bells silent in new and running sandboxes."""
import argparse
import configparser
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile


BEGIN = '# BEGIN ACF silent defaults'
END = '# END ACF silent defaults'


def _contents(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f'Sound configuration must be a regular file: {path}')
    return path.read_text() if path.exists() else ''


def _block(original, settings):
    block = BEGIN + '\n' + settings + '\n' + END
    if BEGIN in original or END in original:
        if (original.count(BEGIN) != 1 or original.count(END) != 1
                or original.index(END) < original.index(BEGIN)):
            raise ValueError('Incomplete ACF silent-defaults block; repair it and retry.')
        start, finish = original.index(BEGIN), original.index(END) + len(END)
        return original[:start] + block + original[finish:]
    return original + ('\n' if original and not original.endswith('\n') else '') + block + '\n'


def _terminal(original):
    # Validate the INI structure, then change only the two bell keys so comments
    # and unrelated preferences remain byte-for-byte intact.
    parsed = configparser.ConfigParser(interpolation=None)
    parsed.optionxform = str
    try:
        parsed.read_string(original)
    except configparser.Error:
        raise ValueError('Invalid XFCE terminal configuration; repair it and retry.') from None
    if not parsed.has_section('Configuration'):
        original += ('\n' if original and not original.endswith('\n') else '') + '[Configuration]\n'
    lines = original.splitlines(keepends=True)
    start = next(index for index, line in enumerate(lines)
                 if re.match(r'^\s*\[Configuration\]', line))
    stop = next((index for index in range(start + 1, len(lines))
                 if re.match(r'^\s*\[', lines[index])), len(lines))
    for key in ('MiscBell', 'MiscBellUrgent'):
        matching = next((index for index in range(start + 1, stop)
                         if re.match(r'^\s*' + key + r'\s*[=:]', lines[index])), None)
        replacement = f'{key}=FALSE\n'
        if matching is None:
            if stop and not lines[stop - 1].endswith('\n'):
                lines[stop - 1] += '\n'
            lines.insert(stop, replacement)
            stop += 1
        else:
            lines[matching] = replacement
    return ''.join(lines)


def _write(path, original, updated):
    if original == updated:
        return
    missing, parent = [], path.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    metadata = path.stat() if path.exists() else None
    descriptor, temporary = tempfile.mkstemp(prefix='.acf-sound-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as output:
            output.write(updated)
            output.flush()
            os.fchmod(output.fileno(), stat.S_IMODE(metadata.st_mode) if metadata else 0o644)
            if metadata and os.geteuid() == 0:
                os.fchown(output.fileno(), metadata.st_uid, metadata.st_gid)
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def apply_live():
    """Apply to existing sessions; builds and early boot have no servers yet."""
    commands = [
        ['/usr/bin/tmux', 'set-option', '-g', 'bell-action', 'none'],
        ['/usr/bin/tmux', 'set-option', '-g', 'visual-bell', 'off'],
        ['/usr/bin/xset', '-display', ':1', 'b', 'off'],
        ['/usr/bin/xset', '-display', ':2', 'b', 'off'],
    ]
    for command in commands:
        try:
            subprocess.run(command, check=False, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


def install(etc=Path('/etc'), *, live=True):
    etc = Path(etc)
    paths = [etc / 'inputrc', etc / 'tmux.conf', etc / 'xdg/xfce4/terminal/terminalrc']
    original = [_contents(path) for path in paths]
    updated = [_block(original[0], 'set bell-style none'),
               _block(original[1], 'set -g bell-action none\nset -g visual-bell off'),
               _terminal(original[2])]
    for path, before, after in zip(paths, original, updated):
        _write(path, before, after)
    if live:
        apply_live()
    return paths


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Install silent sandbox terminal defaults')
    parser.add_argument('--no-live', action='store_true', help='skip updates to running tmux and X servers')
    arguments = parser.parse_args()
    try:
        install(live=not arguments.no_live)
    except (OSError, ValueError) as exc:
        parser.exit(1, f'acf sound defaults: {exc}\n')
