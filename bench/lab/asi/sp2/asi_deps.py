#!/usr/bin/env python3
"""Check ASI's dynamic ELF dependencies against the guest filesystem without running them."""
from functools import lru_cache
import hashlib
import json
import mmap
import os
from pathlib import PurePosixPath
import posixpath
import re
import stat
import subprocess
import smartphone
from asi_cell import offline_cell

SEARCH = ('opt/iap2/lib', 'opt/smartphone_integration/lib', 'opt/opus/lib', 'opt/cinemo/lib',
          'usr/lib', 'gpl/lib', 'lib')


def slots(data):
    off = 0
    while off < len(data):
        if not data[off]:
            off += 1
            continue
        h = data[off:off+110]
        if h[:6] not in (b'070701', b'070702'):
            raise ValueError(f'Bad header at {off}')
        mode, size, n = (int(h[i:i+8], 16) for i in (14, 54, 94))
        path = data[off+110:off+109+n].decode().removeprefix('./')
        start = (off+110+n+3) & ~3
        off = (start+size+3) & ~3
        if start+size > len(data):
            raise ValueError(path)
        if path.startswith(('opt/iap2/lib/', 'opt/cinemo/lib/')):
            path = 'ivi/' + path
        if path.startswith('ivi/') and stat.S_ISREG(mode):
            yield path[4:], (data, start, size)
        elif path.startswith('ivi/') and stat.S_ISLNK(mode):
            link = data[start:start+size].decode()
            yield path[4:], posixpath.normpath(posixpath.join(posixpath.dirname(path[4:]), link)).lstrip('/')


def main():
    offline_cell()
    directory = smartphone.BUNDLE
    payload, _ = smartphone.bundle()
    with (smartphone.LOCAL / 'paired/radio.cpio').open('rb') as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as base:
        stock = dict(slots(base))
        guest = {**stock, **dict(slots(payload))}

        @lru_cache(maxsize=None)
        def read(path):
            location = guest[path]
            if isinstance(location, str):
                return read(location)
            data, off, size = location
            blob = data[off:off+size]
            if not blob.startswith(b'\x7fELF'):
                raise ValueError(path)
            fd = os.memfd_create('asi-elf')
            try:
                if os.write(fd, blob) != len(blob):
                    raise IOError(path)
                text = subprocess.check_output(['readelf', '-d', '-n', f'/proc/self/fd/{fd}'],
                                               text=True, pass_fds=(fd,), env=dict(os.environ, LC_ALL='C'))
            finally:
                os.close(fd)
            build = re.search(r'Build ID: ([0-9a-f]+)', text)
            return dict(size=size, sha256=hashlib.sha256(blob).hexdigest(),
                        build_id=build[1] if build else None,
                        needed=re.findall(r'\(NEEDED\).*?\[(.*?)\]', text))

        def find(name, fs):
            return next((d + '/' + name for d in SEARCH if d + '/' + name in fs), None)

        inventory = {}
        for original, digest in smartphone.PROGRAMS.items():
            path = original[4:]
            name = PurePosixPath(path).name
            details = read(path)
            if details['sha256'] != digest:
                raise ValueError(path)
            missing = sorted(x for x in details['needed'] if find(x, stock) is None)
            todo, resolved, unresolved = [path], {}, set()
            while todo:
                current = todo.pop()
                for lib in read(current)['needed']:
                    if lib in resolved:
                        continue
                    target = find(lib, guest)
                    if target is None:
                        unresolved.add(lib)
                    else:
                        resolved[lib] = target
                        todo.append(target)
            inventory[name] = dict(path=path, **details, direct_missing_before=missing,
                                   resolved=resolved, unresolved=sorted(unresolved))
            print(name, len(details['needed']), missing, len(resolved), sorted(unresolved))
        (directory / 'deps.json').write_text(json.dumps(inventory, indent=2, sort_keys=True))
        if any(row['unresolved'] for row in inventory.values()):
            raise SystemExit("Unresolved ELF dependencies. See deps.json")


if __name__ == '__main__':
    main()
