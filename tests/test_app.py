"""Integration tests with isolated storage and a real local SSH/SFTP server."""
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from xml.etree import ElementTree as ET
import zipfile
from kindle_drop.app import App, handler_for, ThreadingHTTPServer, paramiko, fingerprint, remote_sha256, validate_kindle, validate_public_url, epub_metadata


def sample_epub():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as z:
        def write(name, content, **kwargs):
            # Stable ZIP timestamps make byte/checksum comparisons deterministic.
            z.writestr(zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0)), content, **kwargs)
        write('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)
        write('META-INF/container.xml', '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        write('content.opf', '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">urn:uuid:test</dc:identifier><dc:title>Wireless test</dc:title><dc:creator>Kindle Drop</dc:creator><dc:language>en</dc:language><meta property="dcterms:modified">2026-10-03T12:00:00Z</meta></metadata><manifest><item id="text" href="book.xhtml" media-type="application/xhtml+xml"/><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/></manifest><spine><itemref idref="text"/></spine></package>')
        write('book.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Wireless test</title></head><body><h1>Your inbox is ready</h1><p>If you can read this in KOReader, the test EPUB opened successfully.</p><p>Add articles and books from your PC, then download via OPDS or send through SSH.</p></body></html>')
        write('nav.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Contents</title></head><body><nav epub:type="toc"><ol><li><a href="book.xhtml">Wireless test</a></li></ol></nav></body></html>')
    return buffer.getvalue()


class Auth(paramiko.ServerInterface):
    def __init__(self, public, root=None, commands=None):
        self.public, self.root, self.commands = public, root, commands

    def check_channel_exec_request(self, channel, command):
        """Emulate the Kindle's busybox `sha256sum <path>...` for the fixture's file tree."""
        words = shlex.split(command.decode())
        if self.root is None or len(words) < 2 or words[0] != 'sha256sum':
            return False
        self.commands.append(words)

        def reply():
            status = 0
            for name in words[1:]:
                path = Path(self.root) / name.lstrip('/')
                if path.is_file():
                    channel.sendall(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n'.encode())
                else:  # busybox reports the file on stderr, keeps going and exits 1
                    channel.sendall_stderr(f'sha256sum: {name}: No such file or directory\n'.encode())
                    status = 1
            channel.send_exit_status(status)
            channel.close()
        threading.Thread(target=reply, daemon=True).start()
        return True

    def check_auth_publickey(self, username, key):
        return paramiko.AUTH_SUCCESSFUL if username == 'root' and key == self.public else paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return 'publickey'

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED if kind == 'session' else paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class Files(paramiko.SFTPServerInterface):
    def __init__(self, server, *args, root, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.root = Path(root)

    def path(self, remote):
        return self.root / remote.lstrip('/')

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(self.path(path).stat())
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    lstat = stat

    def list_folder(self, path):
        try:
            result = []
            for child in self.path(path).iterdir():
                attributes = paramiko.SFTPAttributes.from_stat(child.stat())
                attributes.filename = child.name
                result.append(attributes)
            return result
        except OSError as error:
            return paramiko.SFTPServer.convert_errno(error.errno)

    def open(self, path, flags, attr):
        try:
            fd = os.open(self.path(path), flags | getattr(os, 'O_BINARY', 0), 0o600)
            file = os.fdopen(fd, 'r+b' if flags & os.O_RDWR else 'wb' if flags & os.O_WRONLY else 'rb')
            handle = paramiko.SFTPHandle(flags)
            handle.readfile = file
            handle.writefile = file
            handle.stat = lambda: paramiko.SFTPAttributes.from_stat(os.fstat(file.fileno()))
            return handle
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def mkdir(self, path, attr):
        try:
            self.path(path).mkdir()
            return paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def rename(self, old, new):
        try:
            self.path(old).rename(self.path(new))
            return paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def posix_rename(self, old, new):
        try:
            os.replace(self.path(old), self.path(new))
            return paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def rmdir(self, path):
        try:
            self.path(path).rmdir()
            return paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)

    def remove(self, path):
        try:
            self.path(path).unlink()
            return paramiko.SFTP_OK
        except OSError as e:
            return paramiko.SFTPServer.convert_errno(e.errno)


class SSHFixture:
    def __init__(self, root, public):
        self.sock = socket.socket()
        self.sock.bind(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(5)
        self.host_key = paramiko.ECDSAKey.generate()
        self.transports, self.commands = [], []
        self.running = True
        def worker():
            while self.running:
                try:
                    client, _ = self.sock.accept()
                except OSError:
                    break
                transport = paramiko.Transport(client)
                transport.add_server_key(self.host_key)
                transport.set_subsystem_handler('sftp', paramiko.SFTPServer, Files, root=root)
                self.transports.append(transport)
                try:
                    transport.start_server(server=Auth(public, root, self.commands))
                except (EOFError, OSError):
                    transport.close()
        self.thread = threading.Thread(target=worker, daemon=True)
        self.thread.start()

    def close(self):
        self.running = False
        self.sock.close()
        for t in self.transports:
            t.close()


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = App(Path(self.tmp.name) / 'app')

    def tearDown(self):
        self.tmp.cleanup()

    def test_send_readiness_identifies_missing_profile_configuration(self):
        info = self.app.info()
        self.assertFalse(info['send_ready'])
        self.assertIn('verified Kindle setup', info['send_blocked_reason'])
        (self.app.data / 'setup.json').write_text('{}')
        self.assertIn('private key', self.app.info()['send_blocked_reason'])
        (self.app.data / 'kindle_key').write_text('TEST ONLY: placeholder')
        self.assertIn('Pair this profile', self.app.info()['send_blocked_reason'])
        self.app.config['kindle'] = {'host': '192.168.1.25', 'fingerprint': 'SHA256:' + 'A' * 43}
        self.assertTrue(self.app.info()['send_ready'])
        self.assertIsNone(self.app.info()['send_blocked_reason'])

    def test_epub_duplicate_and_restart(self):
        data = sample_epub()
        b = self.app.add_epub(data)
        self.assertEqual(self.app.add_epub(data)['id'], b['id'])
        self.assertEqual(b['status'], 'Ready')
        self.assertEqual(App(self.app.data).books[0]['id'], b['id'])
        with self.assertRaises(ValueError):
            self.app.add_epub(b'not epub')

    def test_remove_persists_and_blocks_during_transfer(self):
        book = self.app.add_epub(sample_epub())
        path = self.app.data / 'books' / book['filename']
        self.app.active_sends.add(book['id'])
        with self.assertRaisesRegex(ValueError, 'being sent'):
            self.app.remove_book(book['id'])
        self.assertTrue(path.exists())
        self.app.active_sends.clear()
        self.app.remove_book(book['id'])
        self.assertFalse(path.exists())
        self.assertEqual(App(self.app.data).books, [])
        with self.assertRaisesRegex(ValueError, 'not found'):
            self.app.remove_book(book['id'])
        self.assertNotEqual(self.app.add_epub(sample_epub())['id'], book['id'])

    def test_failed_send_releases_removal_guard(self):
        book = self.app.add_epub(sample_epub())
        with patch.object(self.app, 'connect', side_effect=ValueError('Offline')):
            with self.assertRaisesRegex(ValueError, 'Offline'):
                self.app.send(book['id'])
        self.app.remove_book(book['id'])
        self.assertEqual(self.app.books, [])

    def test_article_calibre_and_plain_text(self):
        paragraphs = ''.join(f'<p>This is paragraph {i}. Wireless reading lets you prepare an article on your computer and read it later on your reader. We keep the main text and remove website navigation.</p>' for i in range(7))
        html = f'<html lang="en"><head><title>A sample article</title></head><body><nav>Menu</nav><article><h1>A sample article</h1>{paragraphs}</article></body></html>'
        b = self.app.article('https://example.com/article', html.encode())
        data = (self.app.data / 'books' / b['filename']).read_bytes()
        self.assertIn('sample article', epub_metadata(data)[0])
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            chapters = ''.join(z.read(n).decode() for n in z.namelist() if n.endswith(('.xhtml', '.html')))
            self.assertIn('paragraph 6', chapters)
            self.assertIn('https://example.com/article', chapters)

    def test_network_and_paths_are_restricted(self):
        for host in ['8.8.8.8', '127.0.0.1', '169.254.1.1', '0.0.0.0', 'example.com']:
            with self.assertRaises(ValueError):
                validate_kindle({'host': host})
        with self.assertRaises(ValueError):
            validate_kindle({'host': '192.168.1.25', 'inbox': '/mnt/us/../../etc'})
        for url in ['file:///etc/passwd', 'http://127.0.0.1/', 'http://192.168.1.1/', 'https://user:password@example.com/']:
            with self.assertRaises(ValueError):
                validate_public_url(url)

    def test_http_opds_download_and_auth(self):
        b = self.app.add_epub(sample_epub())
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler_for(self.app))
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{port}'
        try:
            with self.assertRaises(HTTPError) as e:
                urlopen(base + '/api/books')
            self.assertEqual(e.exception.code, 401)
            req = Request(base + '/api/books', headers={'X-Kindle-Token': self.app.config['token']})
            self.assertEqual(json.load(urlopen(req))[0]['id'], b['id'])
            feed = ET.fromstring(urlopen(base + '/opds/' + self.app.config['catalog_token']).read())
            href = feed.find('.//{*}entry/{*}link').attrib['href']
            with urlopen(base + href) as response:
                self.assertEqual(response.headers.get_content_type(), 'application/epub+zip')
                self.assertIn("filename*=UTF-8''", response.headers['Content-Disposition'])
                self.assertEqual(response.read(), sample_epub())
            self.assertEqual(self.app.books[0]['status'], 'Ready')
            with self.assertRaises(HTTPError) as e:
                urlopen(Request(base + '/api/bootstrap', headers={'Host': 'evil.example'}))
            self.assertEqual(e.exception.code, 403)
            with self.assertRaises(HTTPError) as e:
                urlopen(Request(base + '/api/upload', data=sample_epub(), headers={'Content-Type': 'application/epub+zip'}))
            self.assertEqual(e.exception.code, 403)
            remove_url = base + '/api/books/' + b['id'] + '/remove'
            with self.assertRaises(HTTPError) as e:
                urlopen(Request(remove_url, data=b'{}'))
            self.assertEqual(e.exception.code, 403)
            self.assertEqual(len(self.app.books), 1)
            response = json.load(urlopen(Request(remove_url, data=b'{}', headers={'X-Kindle-Token': self.app.config['token']})))
            self.assertIn('Kindle is kept', response['message'])
            with self.assertRaises(HTTPError) as e:
                urlopen(base + href)
            self.assertEqual(e.exception.code, 404)
        finally:
            server.shutdown()
            server.server_close()

    def test_real_ssh_transfer_checksum_retry_and_wrong_host_key(self):
        b = self.app.add_epub(sample_epub())
        key = paramiko.ECDSAKey.generate()
        key.write_private_key_file(str(self.app.data / 'kindle_key'))
        fake_root = Path(self.tmp.name) / 'remote'
        fake_root.mkdir()
        fixture = SSHFixture(fake_root, key)
        # Production validator never accepts localhost. Substitute only for this fixture.
        cfg = {'host': '127.0.0.1', 'port': fixture.port, 'inbox': '/mnt/us/koreader/libros/Inbox',
               'authorized_keys': '/mnt/us/koreader/settings/SSH/authorized_keys', 'fingerprint': fingerprint(fixture.host_key)}
        self.app.config['kindle'] = cfg
        try:
            with patch('kindle_drop.app.validate_kindle', lambda x: x), patch.object(self.app, 'check_runtime'):
                result = self.app.send(b['id'])
                self.assertEqual(result['remote_path'], cfg['inbox'] + '/Artículos/' + b['filename'])
                self.assertEqual(self.app.books[0]['remote_path'], result['remote_path'])
                self.assertEqual(self.app.books[0]['shelf'], 'article')
                remote = fake_root / cfg['inbox'].lstrip('/') / 'Artículos' / b['filename']
                self.assertEqual(remote.read_bytes(), sample_epub())
                self.app.send(b['id'])
                self.assertEqual(len(list(remote.parent.iterdir())), 1)
                self.assertEqual(self.app.books[0]['status'], 'Sent')
                book = self.app.send(b['id'], book=True)
                self.assertEqual(book['remote_path'], cfg['inbox'] + '/' + b['filename'])
                self.assertEqual((fake_root / cfg['inbox'].lstrip('/') / b['filename']).read_bytes(), sample_epub())
                self.assertEqual(self.app.books[0]['shelf'], 'book')
                self.app.remove_book(b['id'])
                self.assertEqual(remote.read_bytes(), sample_epub())
                self.assertEqual(self.app.books, [])
                cfg['fingerprint'] = 'SHA256:' + 'A' * 43
                with self.assertRaises(ValueError):
                    self.app.test_key()
        finally:
            fixture.close()

    def test_send_reuses_warm_connection_and_hashes_on_the_kindle(self):
        b = self.app.add_epub(sample_epub())
        key = paramiko.ECDSAKey.generate()
        key.write_private_key_file(str(self.app.data / 'kindle_key'))
        (self.app.data / 'setup.json').write_text('{}')
        fake_root = Path(self.tmp.name) / 'remote'
        fake_root.mkdir()
        fixture = SSHFixture(fake_root, key)
        self.app.config['kindle'] = {'host': '127.0.0.1', 'port': fixture.port, 'inbox': '/mnt/us/documents',
                                     'authorized_keys': '/mnt/us/koreader/settings/SSH/authorized_keys',
                                     'fingerprint': fingerprint(fixture.host_key)}
        try:
            with patch('kindle_drop.app.validate_kindle', lambda x: x), patch.object(self.app, 'check_runtime'),                     patch.object(self.app, 'connect', wraps=self.app.connect) as connect:
                self.app.warm_up()
                self.app.warm_up()  # already warming: no second connection
                self.app.send(b['id'])
                self.assertEqual(connect.call_count, 1)
            self.assertEqual(len(fixture.commands), 1)  # verified by sha256sum, not by downloading
            self.assertEqual((fake_root / 'mnt/us/documents/Artículos' / b['filename']).read_bytes(), sample_epub())
        finally:
            fixture.close()

    def paired_fixture(self, saved_host, saved_fingerprint=None):
        """A fake Kindle on 127.0.0.1, paired at saved_host (where nothing listens)."""
        key = paramiko.ECDSAKey.generate()
        key.write_private_key_file(str(self.app.data / 'kindle_key'))
        (self.app.data / 'setup.json').write_text('{}')
        root = Path(self.tmp.name) / 'remote'
        root.mkdir()
        fixture = SSHFixture(root, key)
        self.app.config['kindle'] = {'host': saved_host, 'port': fixture.port, 'inbox': '/mnt/us/documents',
                                     'authorized_keys': '/mnt/us/koreader/settings/SSH/authorized_keys',
                                     'fingerprint': saved_fingerprint or fingerprint(fixture.host_key)}
        self.addCleanup(fixture.close)
        return fixture, root

    def test_send_finds_a_kindle_whose_address_changed(self):
        b = self.app.add_epub(sample_epub())
        _, root = self.paired_fixture('127.0.0.2')  # the router gave the Kindle another address
        with patch('kindle_drop.app.validate_kindle', lambda x: dict(x)), patch.object(self.app, 'check_runtime'), \
                patch('kindle_drop.locate.candidates', lambda skip=(): [h for h in ('127.0.0.2', '127.0.0.1') if h not in skip]):
            result = self.app.send(b['id'])
        self.assertIn("address changed from 127.0.0.2 to 127.0.0.1", result['message'])
        self.assertEqual((root / 'mnt/us/documents/Artículos' / b['filename']).read_bytes(), sample_epub())
        saved = json.loads((self.app.data / 'config.json').read_text(encoding='utf-8'))['kindle']
        self.assertEqual(saved['host'], '127.0.0.1')
        self.assertNotIn('moved_from', saved)

    def test_a_device_with_another_host_key_is_never_taken_for_the_kindle(self):
        self.paired_fixture('127.0.0.2', 'SHA256:' + 'A' * 43)  # 127.0.0.1 answers SSH with another key
        with patch('kindle_drop.app.validate_kindle', lambda x: dict(x)), patch.object(self.app, 'check_runtime'), \
                patch('kindle_drop.locate.candidates', lambda skip=(): ['127.0.0.1']):
            with self.assertRaises(OSError):  # the original error: nothing answers at the saved address
                self.app.connect()
        self.assertEqual(self.app.config['kindle']['host'], '127.0.0.2')

    def test_failed_kindle_checks_do_not_start_a_search(self):
        self.paired_fixture('127.0.0.1')
        with patch('kindle_drop.app.validate_kindle', lambda x: dict(x)), \
                patch.object(self.app, 'check_runtime', side_effect=FileNotFoundError('KOReader missing')), \
                patch('kindle_drop.locate.locate') as locate:
            with self.assertRaises(FileNotFoundError):
                self.app.connect()
        locate.assert_not_called()

    def test_remote_hash_falls_back_to_reading_the_file(self):
        class Client:
            def exec_command(self, *args, **kwargs):
                raise paramiko.SSHException('exec not permitted')

        class Stream(io.BytesIO):
            def prefetch(self):
                pass

        class SFTP:
            def open(self, path, mode):
                return Stream(b'book')
        self.assertEqual(remote_sha256(Client(), SFTP(), '/mnt/us/a.epub'), hashlib.sha256(b'book').hexdigest())


if __name__ == '__main__':
    unittest.main(verbosity=2)
