"""Configure responsive noVNC sessions and ACF's browser-profile toolbar."""
from html import escape
import json
import os
from pathlib import Path
import re
import shutil
import sys


def install_title(webroot, title):
    page = webroot / 'vnc.html'
    html = page.read_text()
    tag = f'<title>{escape(title)}</title>'
    html, count = re.subn(r'<title\b[^>]*>.*?</title>', lambda _: tag, html,
                         count=1, flags=re.IGNORECASE | re.DOTALL)
    if not count:
        html = html.replace('</head>', tag + '\n</head>', 1)
    if 'src="acf-title.js"' not in html:
        html = html.replace('</head>', '<script src="acf-title.js"></script>\n</head>', 1)
    page.write_text(html)
    shutil.copyfile(Path(__file__).with_name('novnc') / 'title.js', webroot / 'acf-title.js')


def install(webroot, desktop_webroot=None):
    webroot = Path(webroot)
    project = os.environ.get('ACF_PROJECT') or 'ACF'
    browser_title, desktop_title = f'{project} | Browser', f'{project} | Desktop'
    page = webroot / 'vnc.html'
    html = page.read_text()
    if 'acf-profiles.js' not in html:
        if '</head>' not in html or '</body>' not in html:
            raise ValueError('Unexpected noVNC vnc.html structure; toolbar was not installed')
        html = html.replace('</head>', '<link rel="stylesheet" href="acf-profiles.css">\n</head>', 1)
        html = html.replace('</body>', '<script type="module" src="acf-profiles.js"></script>\n</body>', 1)
        page.write_text(html)
    assets = Path(__file__).with_name('novnc')
    for suffix in ('js', 'css'):
        shutil.copyfile(assets / f'profiles.{suffix}', webroot / f'acf-profiles.{suffix}')
    install_title(webroot, browser_title)
    # Use noVNC's native viewport observer and RFB desktop-size requests on
    # initial connection, window resize, fullscreen, and reconnect. Mandatory
    # settings also override old saved scaling modes and direct vnc.html URLs.
    settings_path = webroot / 'mandatory.json'
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    # An older image can still use Xvfb/x11vnc until it is rebuilt. Fit that
    # fixed framebuffer locally; only TigerVNC can resize the remote display.
    legacy_display = (not shutil.which('Xtigervnc')
                      and shutil.which('Xvfb') and shutil.which('x11vnc'))
    settings['resize'] = 'scale' if legacy_display else 'remote'
    # noVNC renders remote X/terminal bells as browser audio. Keep both web
    # desktops silent even when a client has an older saved bell preference.
    settings['bell'] = 'off'
    settings_path.write_text(json.dumps(settings) + '\n')
    # Direct host:port access opens the same one-connection browser page.
    index = webroot / 'index.html'
    if index.is_symlink():
        index.unlink()
    index.write_text('<!doctype html><html><head><meta charset="utf-8">'
                     '<meta http-equiv="refresh" content="0;url=vnc.html?autoconnect=1&amp;resize=remote">'
                     f'<title>{escape(browser_title)}</title></head><body><a href="vnc.html">Open browser</a></body></html>\n')
    if desktop_webroot is not None:
        desktop = Path(desktop_webroot)
        source_path, destination_path = webroot.resolve(), desktop.resolve()
        if destination_path == source_path or source_path in destination_path.parents:
            raise ValueError('Desktop noVNC files require a separate web root')
        if desktop.is_symlink():
            raise ValueError('Desktop noVNC web root must not be a symlink')
        shutil.copytree(webroot, desktop, dirs_exist_ok=True)
        # Reuse distribution noVNC assets without the browser profile controls.
        desktop_page = (desktop / 'vnc.html').read_text()
        desktop_page = desktop_page.replace('<link rel="stylesheet" href="acf-profiles.css">\n', '')
        desktop_page = desktop_page.replace('<script type="module" src="acf-profiles.js"></script>\n', '')
        (desktop / 'vnc.html').write_text(desktop_page)
        install_title(desktop, desktop_title)
        # copytree dereferences the distribution's legacy page alias. Point it
        # back at the customized Desktop page instead of the copied Browser page.
        alias = webroot / 'vnc_auto.html'
        if alias.is_symlink() and alias.resolve() == page.resolve():
            (desktop / alias.name).unlink()
            (desktop / alias.name).symlink_to('vnc.html')
        for suffix in ('js', 'css'):
            (desktop / f'acf-profiles.{suffix}').unlink(missing_ok=True)
        (desktop / 'index.html').write_text('<!doctype html><html><head><meta charset="utf-8">'
                         '<meta http-equiv="refresh" content="0;url=vnc.html?autoconnect=1&amp;resize=remote">'
                         f'<title>{escape(desktop_title)}</title></head><body><a href="vnc.html">Open desktop</a></body></html>\n')


if __name__ == '__main__':
    install(sys.argv[1] if len(sys.argv) > 1 else '/usr/share/novnc',
            sys.argv[2] if len(sys.argv) > 2 else '/usr/share/acf-desktop' if len(sys.argv) == 1 else None)
