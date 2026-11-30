"""Kindle Drop: local inbox, article conversion, OPDS and pinned SSH/SFTP."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import ipaddress
import http.client
import json
import mimetypes
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit, urljoin, unquote, quote
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler, HTTPHandler, HTTPSHandler
from urllib.error import HTTPError, URLError
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape
import zipfile

ROOT = Path(__file__).resolve().parent

MAX_FILE = 40 * 1024 * 1024
MAX_HTML = 8 * 1024 * 1024
MAX_UNZIP = 200 * 1024 * 1024
ATOM = 'http://www.w3.org/2005/Atom'
DC = 'http://purl.org/dc/elements/1.1/'
CREATE_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
WARM_SECONDS = 90  # a pre-opened Kindle connection older than this is discarded
ARTICLES = 'Artículos'  # readings go here inside the destination; books (send -l) go to the destination itself


def ssh():
    """paramiko takes about a second to import; load it only when talking to the Kindle."""
    import paramiko
    return paramiko


def __getattr__(name):
    if name == 'paramiko':  # `from kindle_drop.app import paramiko` keeps working
        return ssh()
    raise AttributeError(name)


def find_calibre(name):
    """Discover Calibre on PATH, with the standard Windows/macOS locations."""
    override = os.environ.get('EBOOK_CONVERT' if name == 'ebook-convert' else 'CALIBRE')
    if override:
        return Path(override)
    found = shutil.which(name)
    if found:
        return Path(found)
    candidates = [
        Path(os.environ.get('PROGRAMFILES', r'C:\Program Files')) / 'Calibre2' / (name + '.exe'),
        Path('/Applications/calibre.app/Contents/MacOS') / name,
    ]
    return next((p for p in candidates if p.is_file()), Path('__calibre_not_found__'))


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def atomic_json(path, data):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def safe_text(text):
    return re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', '', str(text))


def filename(title):
    title = re.sub(r'[^\w .-]', '', safe_text(title), flags=re.UNICODE).strip(' .')
    return (title[:80] or 'Reading')


def epub_metadata(data):
    if len(data) > MAX_FILE:
        raise ValueError('The EPUB exceeds the 40 MB limit.')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            if len(infos) > 10000 or sum(i.file_size for i in infos) > MAX_UNZIP:
                raise ValueError('The uncompressed EPUB is too large.')
            if len({i.filename for i in infos}) != len(infos):
                raise ValueError('The EPUB contains duplicate ZIP entries.')
            if z.read('mimetype').strip() != b'application/epub+zip':
                raise ValueError('The file is not a valid EPUB.')
            if z.getinfo('META-INF/container.xml').file_size > 1024 * 1024:
                raise ValueError('EPUB metadata is too large.')
            container = ET.fromstring(z.read('META-INF/container.xml'))
            rootfile = container.find('.//{*}rootfile')
            if rootfile is None:
                raise ValueError('The EPUB package document is missing.')
            name = rootfile.attrib['full-path']
            if z.getinfo(name).file_size > 2 * 1024 * 1024:
                raise ValueError('EPUB metadata is too large.')
            package = ET.fromstring(z.read(name))
            if package.tag != '{http://www.idpf.org/2007/opf}package':
                raise ValueError('The package document is not OPF.')
            title = package.findtext(f'.//{{{DC}}}title') or 'Reading'
            author = package.findtext(f'.//{{{DC}}}creator') or 'Unknown author'
            return safe_text(title), safe_text(author)
    except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
        raise ValueError('The file does not have a valid EPUB structure.') from e


def validate_public_url(url):
    p = urlsplit(url)
    if p.scheme not in ('http', 'https') or not p.hostname or p.username or p.password:
        raise ValueError('Use a public HTTP or HTTPS URL without credentials.')
    if p.port not in (None, 80, 443):
        raise ValueError('URLs must use the standard HTTP or HTTPS port.')
    addresses = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == 'https' else 80), type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('URL import only supports public Internet addresses.')
    return p


def public_connection(address, timeout=25, source_address=None, **kwargs):
    # Resolve once and connect to a checked numeric IP, preventing DNS rebinding.
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
        raise ValueError('The destination address is not public.')
    last_error = None
    for family, type_, proto, _, sockaddr in addresses:
        sock = socket.socket(family, type_, proto)
        try:
            sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
            return sock
        except OSError as e:
            sock.close()
            last_error = e
    raise last_error or OSError('Could not connect.')


class PublicHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = public_connection


class PublicHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = public_connection


class PublicHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(PublicHTTPConnection, req)


class PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(PublicHTTPSConnection, req, context=self._context)


class PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_public(url, max_bytes=MAX_FILE, timeout=25):
    validate_public_url(url)
    opener = build_opener(ProxyHandler({}), PublicRedirect(), PublicHTTPHandler(), PublicHTTPSHandler())
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0 KindleDrop/0.1', 'Accept-Encoding': 'identity'})
    try:
        with opener.open(request, timeout=timeout) as response:
            # Check each redirect through PublicRedirect, then bound the download.
            body = response.read(max_bytes + 1)
            if len(body) > max_bytes:
                raise ValueError(f'The download exceeds {max_bytes // (1024 * 1024)} MB.')
            return body, response.headers.get_content_type(), response.geturl()
    except HTTPError as e:
        raise ValueError(f'The website rejected the download (HTTP {e.code}). It may require a browser or login.') from e
    except URLError as e:
        raise ValueError('Could not download the URL. Check your connection; some websites reject automated downloads.') from e


def local_ips():
    """This PC's private LAN addresses: the interface it would use to reach each private range.

    Connecting a UDP socket only selects a route and sends nothing. Resolving the hostname
    instead can stall for tens of seconds (macOS waits on multicast DNS), and this runs on
    every request.
    """
    result = set()
    for target in ('10.255.255.255', '172.31.255.255', '192.168.255.255'):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 9))
                address = ipaddress.ip_address(probe.getsockname()[0])
        except OSError:
            continue  # no route to that range
        if address.is_private and not address.is_loopback and not address.is_link_local and not address.is_unspecified:
            result.add(str(address))
    return sorted(result)


def validate_kindle(config):
    try:
        address = ipaddress.ip_address(config.get('host', ''))
    except ValueError as e:
        raise ValueError('Enter the Kindle private IPv4 address, for example 192.168.1.25.') from e
    if address.version != 4 or not any(address in ipaddress.ip_network(n) for n in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise ValueError('Only private LAN IPv4 addresses are supported.')
    port = int(config.get('port', 2222))
    if not 1 <= port <= 65535:
        raise ValueError('Invalid SSH port.')
    inbox = config.get('inbox', '/mnt/us/documents/KindleDrop').rstrip('/')
    authorized = config.get('authorized_keys', '/mnt/us/koreader/settings/SSH/authorized_keys')
    for path in (inbox, authorized):
        if not path.startswith('/mnt/us/') or '..' in PurePosixPath(path).parts or re.search(r'[\x00-\x1f]', path):
            raise ValueError('Kindle paths must stay inside /mnt/us/.')
    if not authorized.endswith('/authorized_keys'):
        raise ValueError('The public key path must end in /authorized_keys.')
    return {'host': str(address), 'port': port, 'inbox': inbox, 'authorized_keys': authorized,
            'fingerprint': str(config.get('fingerprint', ''))}


def fingerprint(key):
    return 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')


class HostKeyChanged(ValueError):
    """The device at the paired address is not the paired Kindle (or its key changed)."""


def pinned_key(expected):
    """Host key policy accepting only the fingerprint verified during pairing."""
    class PinnedKey(ssh().MissingHostKeyPolicy):
        def missing_host_key(self, client, hostname, key):
            if not expected or not secrets.compare_digest(fingerprint(key), expected):
                raise HostKeyChanged('The SSH host fingerprint changed. Verify the device before reconnecting.')
    return PinnedKey()


def remote_sha256(client, sftp, path):
    """Hash on the Kindle (busybox sha256sum) so a book is not downloaded again to verify it.

    Falls back to reading the file back over SFTP when the command is unavailable.
    """
    try:
        _, stdout, _ = client.exec_command("sha256sum '" + path.replace("'", "'\\''") + "'", timeout=60)
        answer = stdout.read(200).decode('ascii', 'replace').split()
        if stdout.channel.recv_exit_status() == 0 and answer and re.fullmatch(r'[0-9a-f]{64}', answer[0]):
            return answer[0]
    except Exception:
        pass
    with sftp.open(path, 'rb') as file:
        file.prefetch()
        return hashlib.sha256(file.read(MAX_FILE + 1)).hexdigest()


def mkdirs(sftp, path):
    parts = PurePosixPath(path).parts
    current = ''
    for part in parts[1:]:
        current += '/' + part
        try:
            sftp.stat(current)
        except FileNotFoundError:
            sftp.mkdir(current)


def default_data_dir():
    """KINDLE_DROP_DATA, then ./.kindle-drop if present, then a per-user directory usable from anywhere."""
    if os.environ.get('KINDLE_DROP_DATA'):
        return Path(os.environ['KINDLE_DROP_DATA'])
    local = Path('.kindle-drop')
    if local.is_dir():
        return local
    if os.name == 'nt':
        # Not under AppData: packaged (MSIX) apps silently redirect AppData writes to a private copy.
        return Path.home() / '.kindle-drop'
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share') / 'kindle-drop'


class App:
    def __init__(self, data_dir=None, port=8765, lan=False):
        self.data = Path(data_dir or default_data_dir())
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / 'books').mkdir(exist_ok=True)
        self.port, self.lan = port, lan
        self.lock = threading.RLock()
        self.active_sends = set()
        self.warm = None  # (started monotonic time, Future of a connected and checked client)
        config_file = self.data / 'config.json'
        self.config = json.loads(config_file.read_text(encoding='utf-8')) if config_file.exists() else {
            'token': secrets.token_urlsafe(24), 'catalog_token': secrets.token_urlsafe(18), 'kindle': {}}
        atomic_json(config_file, self.config)
        ledger = self.data / 'books.json'
        self.books = json.loads(ledger.read_text(encoding='utf-8')) if ledger.exists() else []
        self.calibre = find_calibre('calibre')  # optional: opens a queued EPUB in the Calibre library

    def info(self):
        hosts = local_ips()
        if not (self.data / 'setup.json').is_file():
            send_blocked_reason = 'Complete the verified Kindle setup before sending.'
        elif not (self.data / 'kindle_key').is_file():
            send_blocked_reason = 'The SSH private key is missing from this profile.'
        elif not self.config['kindle'].get('host') or not self.config['kindle'].get('fingerprint'):
            send_blocked_reason = 'Pair this profile with your Kindle before sending.'
        else:
            send_blocked_reason = None
        return {'lan': self.lan, 'ips': hosts, 'port': self.port,
                'catalog_path': f'/opds/{self.config["catalog_token"]}',
                'download_path': f'/download/{self.config["catalog_token"]}',
                'opds': [f'http://{h}:{self.port}/opds/{self.config["catalog_token"]}' for h in hosts],
                'mobile': [f'http://{h}:{self.port}/#{self.config["token"]}' for h in hosts],
                'kindle': self.config['kindle'], 'calibre': self.calibre.is_file(),
                'key_exists': (self.data / 'kindle_key').is_file(),
                'setup_complete': (self.data / 'setup.json').is_file(),
                'send_ready': send_blocked_reason is None, 'send_blocked_reason': send_blocked_reason}

    def save_books(self):
        atomic_json(self.data / 'books.json', self.books)

    def get_book(self, id):
        with self.lock:
            book = next((dict(b) for b in self.books if b['id'] == id), None)
        if book is None:
            raise ValueError('Reading not found.')
        return book

    def remove_book(self, id):
        """Remove the local queue entry and EPUB; never delete a Kindle copy."""
        with self.lock:
            if id in self.active_sends:
                raise ValueError('This reading is being sent. Wait for the transfer to finish before removing it.')
            book = self.get_book(id)
            previous = self.books[:]
            self.books = [b for b in self.books if b['id'] != id]
            try:
                self.save_books()
                (self.data / 'books' / book['filename']).unlink(missing_ok=True)
            except Exception:
                self.books = previous
                self.save_books()
                raise
        return {'message': 'Removed from your reading queue. Any copy on the Kindle is kept.'}

    def add_epub(self, data, source='EPUB file'):
        title, author = epub_metadata(data)
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            for b in self.books:
                if b['sha256'] == digest:
                    return dict(b)
            id = secrets.token_hex(8)
            name = f'{filename(title)}-{id[:6]}.epub'
            path = self.data / 'books' / name
            path.write_bytes(data)
            book = {'id': id, 'title': title, 'author': author, 'filename': name,
                    'source': source, 'created': now(), 'size': len(data), 'sha256': digest,
                    'status': 'Ready', 'sent_at': None}
            self.books.insert(0, book)
            self.save_books()
            return dict(book)

    def annotate_book(self, id, **fields):
        with self.lock:
            saved = next(b for b in self.books if b['id'] == id)
            saved.update(fields)
            self.save_books()
            return dict(saved)

    def article(self, url, data, book=False):
        """Package a web article as EPUB directly: no Calibre, all in memory."""
        if len(data) > MAX_HTML:
            raise ValueError('The page exceeds the 8 MB HTML limit.')
        from .articles import build_article
        article = build_article(data, url, fetch_public, article=not book)
        book = self.add_epub(article.epub(), url)
        return self.annotate_book(book['id'], images=article.images, warnings=article.warnings)

    def add_pdf(self, data, source='PDF file', name=None):
        """Reflow a text PDF into an EPUB; identical PDFs map to the same queue entry."""
        if len(data) > MAX_FILE:
            raise ValueError('The PDF exceeds the 40 MB limit.')
        if not data.startswith(b'%PDF-'):
            raise ValueError('The file is not a PDF.')
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            existing = next((dict(b) for b in self.books if b.get('source_sha256') == digest), None)
        if existing:
            return existing
        from .pdf import build_pdf
        pdf = build_pdf(data, safe_text(name or ''))
        book = self.add_epub(pdf.epub(f'urn:sha256:{digest}'), source)
        return self.annotate_book(book['id'], source_sha256=digest, images=pdf.images, warnings=pdf.warnings)

    def add_file(self, data, name=None):
        """Queue an uploaded EPUB or PDF, recognized by its leading bytes."""
        if data.startswith(b'%PDF-'):
            return self.add_pdf(data, name=name)
        return self.add_epub(data)

    def add_url(self, url, book=False):
        url = url.strip()
        data, content_type, final_url = fetch_public(url)
        if content_type == 'application/epub+zip' or data[:4] == b'PK':
            return self.add_epub(data, final_url)
        if content_type == 'application/pdf' or data.startswith(b'%PDF-'):
            name = unquote(PurePosixPath(urlsplit(final_url).path).stem)
            return self.add_pdf(data, final_url, name)
        if content_type not in ('text/html', 'application/xhtml+xml'):
            raise ValueError('The URL must point to an EPUB, a PDF or an HTML article.')
        return self.article(final_url, data, book)

    def key(self):
        path = self.data / 'kindle_key'
        if not path.is_file():
            raise ValueError('No SSH key exists. Complete make check, make verify and make key first.')
        key = ssh().ECDSAKey.from_private_key_file(str(path))
        return key, f'{key.get_name()} {key.get_base64()} kindle-drop\n'

    def probe(self, cfg):
        cfg = validate_kindle(cfg)
        with socket.create_connection((cfg['host'], cfg['port']), timeout=8) as sock:
            transport = ssh().Transport(sock)
            try:
                transport.start_client(timeout=8)
                return {'fingerprint': fingerprint(transport.get_remote_server_key())}
            finally:
                transport.close()

    def save_kindle(self, cfg):
        if not (self.data / 'setup.json').is_file():
            raise ValueError('Complete the verified USB key setup first.')
        cfg = validate_kindle(cfg)
        if not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', cfg['fingerprint']):
            raise ValueError('First inspect and verify the Kindle SSH host fingerprint.')
        with self.lock:
            self.config['kindle'] = cfg
            atomic_json(self.data / 'config.json', self.config)
        return cfg

    def connect(self):
        """A connected, checked client and its pairing. When the saved address does not answer,
        or another device holds it, the Kindle is searched for on this PC's networks by its
        host key, and the pairing moves to the address where it is found."""
        with self.lock:
            cfg = validate_kindle(dict(self.config['kindle']))
        if not cfg['fingerprint']:
            raise ValueError('First configure and verify the Kindle SSH host fingerprint.')
        try:
            client = self._open(cfg)
        except (OSError, HostKeyChanged) as error:  # nothing answers there, or another device does
            from .locate import locate
            host = locate(cfg['fingerprint'], cfg['port'], skip=[cfg['host']])
            if host is None:
                raise error
            client = self._open(dict(cfg, host=host))
            with self.lock:
                if self.config['kindle'].get('host') == cfg['host']:  # not re-paired meanwhile
                    self.config['kindle'] = dict(self.config['kindle'], host=host)
                    atomic_json(self.data / 'config.json', self.config)
            cfg = dict(cfg, host=host, moved_from=cfg['host'])
        try:
            # The send reuses this SFTP session: opening another costs up to ~0.1 s on a Kindle.
            client.checked_sftp = client.open_sftp()
            client.checked_sftp.get_channel().settimeout(15)
            self.check_runtime(client, client.checked_sftp)
            return client, cfg
        except Exception:
            client.close()
            raise

    def _open(self, cfg):
        """An SSH client logged in to the paired Kindle at cfg's address."""
        client = ssh().SSHClient()
        client.set_missing_host_key_policy(pinned_key(cfg['fingerprint']))
        args = {'hostname': cfg['host'], 'port': cfg['port'], 'username': 'root', 'timeout': 8,
                'banner_timeout': 8, 'auth_timeout': 8, 'allow_agent': False, 'look_for_keys': False}
        args['pkey'] = self.key()[0]
        try:
            client.connect(**args)
            client.get_transport().set_keepalive(15)
            return client
        except Exception:
            client.close()
            raise

    def warm_up(self):
        """Start connecting and running the live Kindle checks in the background.

        Called when a reading starts being prepared, so the SSH handshake and checks
        overlap with conversion; send() then picks up the ready connection.
        """
        with self.lock:
            if self.info()['send_blocked_reason'] or (self.warm and not self.warm[1].done()):
                return
            from concurrent.futures import Future
            future = Future()
            self.warm = (time.monotonic(), future)

        def connect():
            try:
                future.set_result(self.connect())
            except Exception as error:
                future.set_exception(error)
        threading.Thread(target=connect, daemon=True).start()

    def take_connection(self):
        """A pre-warmed connection if one is fresh and alive, else a new one."""
        with self.lock:
            warm, self.warm = self.warm, None
        if warm:
            started, future = warm
            try:
                client, cfg = future.result(timeout=30)
                transport = client.get_transport()
                if time.monotonic() - started < WARM_SECONDS and transport and transport.is_active():
                    return client, cfg
                client.close()
            except Exception:
                pass  # connect again below and report that error, with its full context
        return self.connect()

    def check_runtime(self, client, sftp=None):
        from .prerequisites import check_remote
        check_remote(client, self.data, sftp=sftp)

    def test_key(self):
        client, _ = self.connect()
        try:
            return {'message': 'Public key authentication and live Kindle checks passed.'}
        finally:
            client.close()

    def install_refresh(self):
        from .refresh import install
        client, _ = self.connect()
        try:
            with client.open_sftp() as sftp:
                sftp.get_channel().settimeout(30)
                return install(sftp)
        finally:
            client.close()

    def organize(self):
        """Move web articles delivered before the articles folder existed into it, via the companion,
        which carries their progress, highlights and History along. Books stay where they are."""
        from .refresh import notify, queue_moves
        client, cfg = self.connect()
        articles = cfg['inbox'] + '/' + ARTICLES
        with self.lock:
            # Web articles are the readings Kindle Drop packaged itself from a page (they record images).
            candidates = [dict(b) for b in self.books if b.get('status') == 'Sent' and b.get('shelf') is None
                          and str(b.get('source', '')).startswith(('http://', 'https://'))
                          and 'images' in b and 'source_sha256' not in b
                          and b.get('remote_path') == cfg['inbox'] + '/' + b['filename']]
        try:
            with client.open_sftp() as sftp:
                sftp.get_channel().settimeout(30)
                # Only articles still where they were delivered, and never onto a file already there.
                moves = [b for b in candidates if self._exists(sftp, b['remote_path'])
                         and not self._exists(sftp, articles + '/' + b['filename'])]
                if not moves:
                    return {'moved': [], 'message': 'No earlier articles to move: every article is already in ' + articles + '.'}
                mkdirs(sftp, articles)
                queue_moves(sftp, [(b['remote_path'], articles + '/' + b['filename']) for b in moves])
                notify(sftp, articles, articles)
        finally:
            client.close()
        with self.lock:
            for b in self.books:
                if any(m['id'] == b['id'] for m in moves):
                    b.update(remote_path=articles + '/' + b['filename'], shelf='article')
            self.save_books()
        titles = ', '.join(b['title'] for b in moves)
        return {'moved': [b['id'] for b in moves],
                'message': f'{len(moves)} articles will move to {articles} the next time the KOReader file browser is open, '
                           f'within about a minute: {titles}.'}

    @staticmethod
    def _exists(sftp, path):
        try:
            sftp.stat(path)
            return True
        except FileNotFoundError:
            return False

    def send(self, id, book=False):
        """Deliver to the articles folder, or with book=True to the destination folder itself."""
        with self.lock:
            self.get_book(id)
            if id in self.active_sends:
                raise ValueError('This reading is already being sent.')
            self.active_sends.add(id)
        try:
            return self._send(id, book)
        finally:
            with self.lock:
                self.active_sends.discard(id)

    def _send(self, id, as_book=False):
        book = self.get_book(id)
        client, cfg = self.take_connection()
        articles = cfg['inbox'] + '/' + ARTICLES
        folder = cfg['inbox'] if as_book else articles
        remote = folder + '/' + book['filename']
        partial = remote + '.part-' + secrets.token_hex(4)
        refresh_requested, refresh_warning = False, None
        try:
            sftp = getattr(client, 'checked_sftp', None)
            if sftp is None or sftp.get_channel().closed:
                sftp = client.open_sftp()
            with sftp:
                sftp.get_channel().settimeout(30)
                mkdirs(sftp, folder)
                try:
                    sftp.stat(remote)
                    if remote_sha256(client, sftp, remote) != book['sha256']:
                        raise ValueError('A different file with the same name already exists on the Kindle.')
                except FileNotFoundError:
                    try:
                        sftp.put(str(self.data / 'books' / book['filename']), partial)
                        if remote_sha256(client, sftp, partial) != book['sha256']:
                            raise ValueError('The transferred EPUB failed checksum verification.')
                        sftp.rename(partial, remote)
                    finally:
                        try:
                            sftp.remove(partial)
                        except OSError:
                            pass
                from .refresh import notify
                try:
                    refresh_requested = notify(sftp, folder, articles)
                except Exception:
                    refresh_warning = 'The EPUB was delivered, but automatic refresh could not be requested. Re-enter Home to reload it.'
            with self.lock:
                b = next(b for b in self.books if b['id'] == id)
                b.update(status='Sent', sent_at=now(), remote_path=remote, shelf='book' if as_book else 'article')
                self.save_books()
            guidance = 'Auto refresh requested. With the companion loaded and enabled, the visible destination folder refreshes within about five seconds.' if refresh_requested else 'In KOReader, leave and re-enter the destination folder, or restart KOReader to reload the list.'
            moved = f"The Kindle's address changed from {cfg['moved_from']} to {cfg['host']}; the pairing now uses it. " if cfg.get('moved_from') else ''
            return {'remote_path': remote, 'refresh_requested': refresh_requested, 'refresh_warning': refresh_warning, 'message': f'{moved}EPUB verified on the Kindle: {remote}. {refresh_warning or guidance} Search by title if needed.'}
        finally:
            client.close()

    def feed(self):
        ET.register_namespace('', ATOM)
        ET.register_namespace('dc', 'http://purl.org/dc/terms/')
        root = ET.Element(f'{{{ATOM}}}feed')
        for tag, text in [('id', 'urn:kindle-drop:inbox'), ('title', 'Kindle Drop inbox'), ('updated', now())]:
            ET.SubElement(root, f'{{{ATOM}}}{tag}').text = text
        ET.SubElement(root, f'{{{ATOM}}}link', {'rel': 'self', 'href': f'/opds/{self.config["catalog_token"]}',
                                             'type': 'application/atom+xml;profile=opds-catalog;kind=acquisition'})
        with self.lock:
            books = [dict(b) for b in self.books]
        for b in books:
            entry = ET.SubElement(root, f'{{{ATOM}}}entry')
            for tag, text in [('id', 'urn:kindle-drop:' + b['id']), ('title', b['title']), ('updated', b['created']),
                              ('summary', 'EPUB ready to download in KOReader.')]:
                ET.SubElement(entry, f'{{{ATOM}}}{tag}').text = text
            author = ET.SubElement(entry, f'{{{ATOM}}}author')
            ET.SubElement(author, f'{{{ATOM}}}name').text = b['author']
            ET.SubElement(entry, f'{{{ATOM}}}link', {'rel': 'http://opds-spec.org/acquisition',
                'href': f'/download/{self.config["catalog_token"]}/{b["id"]}', 'type': 'application/epub+zip'})
        return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def handler_for(app):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            # URLs carry OPDS capabilities: never log them.
            pass

        def response(self, status, body, content_type='application/json; charset=utf-8', headers=None):
            if isinstance(body, (dict, list)):
                body = json.dumps(body, ensure_ascii=False).encode('utf-8')
            elif isinstance(body, str):
                body = body.encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def host_ok(self):
            host = self.headers.get('Host', '').split(':')[0].lower()
            return host in ['localhost', '127.0.0.1'] + local_ips()

        def authorized(self):
            token = self.headers.get('X-Kindle-Token', '')
            return bool(token) and secrets.compare_digest(token, app.config['token'])

        def read_body(self, max_bytes=MAX_FILE):
            self.connection.settimeout(35)
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 < length <= max_bytes:
                raise ValueError('The request is empty or too large.')
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError('The file upload was interrupted.')
            return body

        def do_GET(self):
            if not self.host_ok():
                return self.response(403, {'error': 'Host not allowed.'})
            path = urlsplit(self.path).path
            if path == '/api/bootstrap':
                if self.client_address[0] != '127.0.0.1':
                    return self.response(403, {'error': 'Open the phone link shown on the PC.'})
                return self.response(200, {'token': app.config['token']})
            if path in ('/', '/index.html', '/style.css', '/ui.js'):
                target = ROOT / 'static' / ('index.html' if path == '/' else path.lstrip('/'))
                return self.response(200, target.read_bytes(), mimetypes.guess_type(target)[0] or 'text/plain')
            if path == f'/opds/{app.config["catalog_token"]}':
                return self.response(200, app.feed(), 'application/atom+xml;profile=opds-catalog;kind=acquisition')
            match = re.fullmatch(r'/download/([^/]+)/([a-f0-9]{16})', path)
            if match and secrets.compare_digest(match[1], app.config['catalog_token']):
                try:
                    b = app.get_book(match[2])
                    body = (app.data / 'books' / b['filename']).read_bytes()
                    ascii_name = b['filename'].encode('ascii', 'ignore').decode() or 'book.epub'
                    disposition = f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(b["filename"])}'
                    return self.response(200, body, 'application/epub+zip', {'Content-Disposition': disposition})
                except ValueError:
                    return self.response(404, {'error': 'Reading not found.'})
            if path.startswith('/api/'):
                if not self.authorized():
                    return self.response(401, {'error': 'Unauthorized. Open the app from the PC.'})
                if path == '/api/info':
                    return self.response(200, app.info())
                if path == '/api/books':
                    with app.lock:
                        return self.response(200, [dict(b) for b in app.books])
            return self.response(404, {'error': 'Route not found.'})

        def do_POST(self):
            if not self.host_ok() or not self.authorized():
                return self.response(403, {'error': 'Unauthorized.'})
            path = urlsplit(self.path).path
            # Restrict device setup to the PC. Phone can prepare and send readings.
            if path.startswith('/api/kindle/') and self.client_address[0] != '127.0.0.1':
                return self.response(403, {'error': 'Configure the Kindle from the PC.'})
            try:
                if path in ('/api/upload', '/api/url'):
                    app.warm_up()  # handshake and live checks overlap with conversion
                if path == '/api/upload':
                    name = parse_qs(urlsplit(self.path).query).get('name', [None])[0]  # files are packaged the same either way
                    result = app.add_file(self.read_body(), name)
                else:
                    data = json.loads(self.read_body(16384))
                    if path == '/api/url':
                        result = app.add_url(str(data.get('url', '')), data.get('book') is True)
                    elif path == '/api/kindle/install-refresh':
                        result = app.install_refresh()
                    elif path == '/api/kindle/test':
                        result = app.test_key()
                    elif re.fullmatch(r'/api/books/[a-f0-9]{16}/remove', path):
                        result = app.remove_book(path.split('/')[3])
                    elif re.fullmatch(r'/api/books/[a-f0-9]{16}/send', path):
                        result = app.send(path.split('/')[3], data.get('book') is True)
                    elif re.fullmatch(r'/api/books/[a-f0-9]{16}/calibre', path):
                        if self.client_address[0] != '127.0.0.1':
                            raise ValueError('Open Calibre from the PC.')
                        b = app.get_book(path.split('/')[3])
                        if not app.calibre.is_file():
                            raise ValueError('Calibre was not found.')
                        subprocess.Popen([str(app.calibre), str(app.data / 'books' / b['filename'])])
                        result = {'message': 'EPUB opened in Calibre to add it to your library.'}
                    else:
                        return self.response(404, {'error': 'Route not found.'})
                return self.response(200, result)
            except (socket.timeout, TimeoutError):
                return self.response(400, {'error': 'Connection timed out. Check Wi-Fi, IP, port and that the Kindle is awake.'})
            except Exception as e:
                if 'paramiko' in sys.modules and isinstance(e, sys.modules['paramiko'].AuthenticationException):
                    return self.response(400, {'error': 'KOReader rejected authentication. Check the installed public key and SSH settings.'})
                return self.response(400, {'error': str(e)[:600]})
    return Handler
