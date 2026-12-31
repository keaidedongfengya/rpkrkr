"""MiniZip's TJS classes and read-only ZIP mounts."""

import sys
from contextlib import ExitStack
from datetime import datetime
from os import urandom
from shutil import copyfileobj
from tempfile import TemporaryFile
from weakref import WeakSet
from zipfile import BadZipFile, LargeZipFile, ZipFile, ZipInfo, ZIP_DEFLATED, ZIP_STORED, ZIP64_LIMIT
from zlib import MAX_WBITS, compressobj, crc32, error as DeflateError

from . import PythonPlugin
from .legacy_parsers import require
from .tjs import NativeClass, NativeFunction, TjsArray, TjsObject, TjsRuntimeError, to_int, to_str


def _crc_table_entry(number):
    for _ in range(8):
        number = (number >> 1) ^ (0xEDB88320 if number & 1 else 0)
    return number


_ZIP_CRYPTO_CRC_TABLE = tuple(map(_crc_table_entry, range(256)))
_DEFLATE_FLAGS = {1: 6, 2: 4, 8: 2, 9: 2}
_CHUNK_SIZE = 1024 * 1024


def _chunks(stream):
    while block := stream.read(_CHUNK_SIZE):
        yield block


def _zip_crypto(password, blocks):
    low, middle, high = 0x12345678, 0x23456789, 0x34567890
    table = _ZIP_CRYPTO_CRC_TABLE
    for value in password:
        low = (low >> 8) ^ table[(low ^ value) & 255]
        middle = ((middle + (low & 255)) * 134775813 + 1) & 0xFFFFFFFF
        high = (high >> 8) ^ table[(high ^ (middle >> 24)) & 255]
    for block in blocks:
        encrypted = bytearray(len(block))
        for index, value in enumerate(block):
            temp = (high & 0xFFFF) | 2
            encrypted[index] = value ^ ((temp * (temp ^ 1) >> 8) & 255)
            low = (low >> 8) ^ table[(low ^ value) & 255]
            middle = ((middle + (low & 255)) * 134775813 + 1) & 0xFFFFFFFF
            high = (high >> 8) ^ table[(high ^ (middle >> 24)) & 255]
        yield encrypted


class _ZipPassword(bytes):
    def __bool__(self):
        # MiniZip encrypts an empty string too. zipfile treats false values as absent.
        return True


class _WritableZip(ZipFile):
    def add_entry(self, info, source, level, password, size=None):
        info.compress_type = ZIP_STORED if level == 0 else ZIP_DEFLATED
        seekable = source.seekable()
        with self._lock:
            offset, entry_count = self.start_dir, len(self.filelist)
            previous_entry = self.NameToInfo.get(info.filename)
            try:
                if password is None:
                    if size is None and seekable:
                        start = source.tell()
                        size = source.seek(0, 2) - start
                        source.seek(start)
                    info.file_size = size if size is not None else 0
                    info._compresslevel = level
                    with self.open(info, "w", force_zip64=size is None) as output:
                        copyfileobj(source, output, _CHUNK_SIZE)
                elif seekable:
                    self._add_encrypted(info, source, level, password)
                else:
                    with TemporaryFile() as spool:
                        copyfileobj(source, spool, _CHUNK_SIZE)
                        spool.seek(0)
                        self._add_encrypted(info, spool, level, password)
            except BaseException:
                # An append can overwrite the old central directory. Keep
                # successfully added entries and regenerate it at close.
                del self.filelist[entry_count:]
                if previous_entry is None:
                    self.NameToInfo.pop(info.filename, None)
                else:
                    self.NameToInfo[info.filename] = previous_entry
                self.start_dir = offset
                self._didModify = True
                self.fp.seek(offset)
                self.fp.truncate()
                raise

    def _add_encrypted(self, info, source, level, password):
        start = source.tell()
        checksum, size = 0, 0
        for block in _chunks(source):
            checksum = crc32(block, checksum)
            size += len(block)
        source.seek(start)

        info.CRC = checksum
        info.file_size = size
        info.compress_size = 0
        info.flag_bits = 1 | _DEFLATE_FLAGS.get(level, 0)
        info.external_attr = 0o600 << 16
        zip64 = size * 1.05 + 12 > ZIP64_LIMIT
        compressor = compressobj(level, wbits=-MAX_WBITS) if info.compress_type == ZIP_DEFLATED else None

        def payload():
            yield urandom(10) + (checksum >> 16).to_bytes(2, "little")
            copied, actual_crc = 0, 0
            for block in _chunks(source):
                copied += len(block)
                actual_crc = crc32(block, actual_crc)
                yield compressor.compress(block) if compressor is not None else block
            if copied != size or actual_crc != checksum:
                raise OSError("ZIP input changed while being read")
            if compressor is not None:
                yield compressor.flush()

        self.fp.seek(self.start_dir)
        info.header_offset = self.fp.tell()
        self._writecheck(info)
        self.fp.write(info.FileHeader(zip64))
        body_start = self.fp.tell()
        for block in _zip_crypto(password, payload()):
            self.fp.write(block)
        end = self.fp.tell()
        info.compress_size = end - body_start
        if not zip64 and info.compress_size > ZIP64_LIMIT:
            raise LargeZipFile("Encrypted entry requires ZIP64")
        self.fp.seek(info.header_offset)
        self.fp.write(info.FileHeader(zip64))
        self.fp.seek(end)
        self.start_dir = end
        self._didModify = True
        self.filelist.append(info)
        self.NameToInfo[info.filename] = info


def install(context):
    storage = context.storage
    sessions = WeakSet()
    mounted = {}

    def active(this):
        archive = this.get("_zip_archive")
        if archive is None:
            raise TjsRuntimeError("don't open zipfile")
        return archive

    def close(this, args):
        archive = this.get("_zip_archive")
        if archive is None:
            return
        this.delete("_zip_archive")
        transaction, destination = this.get("_zip_transaction"), this.get("_zip_destination")
        this.delete("_zip_transaction")
        this.delete("_zip_destination")
        try:
            try:
                archive.close()
            except BaseException:
                if transaction is not None:
                    transaction.__exit__(*sys.exc_info())
                raise
            if transaction is not None:
                transaction.close()
        except (OSError, ValueError) as error:
            if destination is None:
                raise
            raise TjsRuntimeError(destination + " can't open.") from error

    def ctor(this, args):
        sessions.add(this)
        context.tjs.on_invalidate(this, lambda target: close(target, []))

    def read_archive(name):
        if storage.host_storage_unavailable(name):
            raise TjsRuntimeError(name + " can't open.")
        path = storage.find_storage(name) or name
        stream = None
        try:
            stream = storage.storage_open(path)
            # Windows cannot replace a ZIP while an open file handle backs a
            # reader. Keep the mounted snapshot in a temporary file there.
            needs_snapshot = sys.platform == "win32" and storage.storage_local_path(path) is not None
            if needs_snapshot or not stream.seekable():
                with stream as source:
                    stream = TemporaryFile()
                    copyfileobj(source, stream, _CHUNK_SIZE)
                    stream.seek(0)
            archive = ZipFile(stream)
            # ZipExtFile readers keep a reference after the archive is closed.
            archive._filePassed = False
            stream = None
            return archive
        except (OSError, KeyError, BadZipFile, ValueError, RuntimeError) as error:
            raise TjsRuntimeError(name + " can't open.") from error
        finally:
            if stream is not None:
                stream.close()

    def encode_password(value):
        encoding = storage.text_encoding
        if encoding == "auto":
            encoding = "cp932"
        return _ZipPassword(value.partition("\0")[0].encode(encoding, errors="replace"))

    def open_zip(this, args):
        require(args, 1, "Zip.open")
        name = to_str(args[0])
        if storage.host_storage_unavailable(name):
            return
        mode = to_int(args[1]) if len(args) > 1 else 0
        close(this, [])
        existing = storage.find_storage(name)
        if mode == 0 and existing is not None:
            raise TjsRuntimeError(name + " exists.")
        transaction = ExitStack()
        append = mode == 2 and existing is not None
        try:
            output = transaction.enter_context(storage.storage_output(name))
            if append:
                with storage.storage_open(existing) as source:
                    copyfileobj(source, output, _CHUNK_SIZE)
                output.seek(0)
            archive = _WritableZip(output, "a" if append else "w")
        except BaseException as error:
            transaction.__exit__(*sys.exc_info())
            if isinstance(error, (OSError, KeyError, BadZipFile, ValueError)):
                raise TjsRuntimeError(name + " can't open.") from error
            raise
        this.set("_zip_archive", archive)
        this.set("_zip_transaction", transaction)
        this.set("_zip_destination", name)

    def add(this, args):
        require(args, 2, "Zip.add")
        archive = active(this)
        name, entry = map(to_str, args[:2])
        level = to_int(args[2]) if len(args) > 2 and args[2] is not None else -1
        if not -1 <= level <= 9:
            return False
        path = storage.find_storage(name)
        if path is None:
            raise TjsRuntimeError(name + " not exists.")
        date = datetime.now().timetuple()[:6]
        info = ZipInfo(entry.replace("\\", "/"), date)
        password = encode_password(args[3]) if len(args) > 3 and isinstance(args[3], str) else None
        mounted = storage.mounted_zip_entry(path)
        with storage.storage_open(path) as source:
            archive.add_entry(info, source, level, password, mounted[1].file_size if mounted is not None else None)
        return True

    def open_unzip(this, args):
        require(args, 1, "Unzip.open")
        close(this, [])
        this.set("_zip_archive", read_archive(to_str(args[0])))

    def list_entries(this, args):
        files = []
        date_class = context.tjs.get_global("Date")
        for info in active(this).infolist():
            year, month, day, hour, minute, second = info.date_time
            date = context.tjs.construct(date_class, [year, month - 1, day, hour, minute, second],
                                         resolve_name=False)
            item = TjsObject()
            item.props.update(filename=info.filename, uncompressed_size=info.file_size,
                              compressed_size=info.compress_size, crypted=int(bool(info.flag_bits & 1)),
                              deflated=int(info.compress_type == ZIP_DEFLATED), deflateLevel=(info.flag_bits & 6) // 2,
                              crc=info.CRC if info.CRC < 2**31 else info.CRC - 2**32,
                              date=date)
            files.append(item)
        return TjsArray(files)

    def extract(this, args):
        require(args, 2, "Unzip.extract")
        archive = active(this)
        source, target = map(to_str, args[:2])
        if storage.host_storage_unavailable(target):
            return False
        entry = next((info for info in archive.infolist() if info.filename.casefold() == source.casefold()), None)
        if entry is None or entry.is_dir():
            return False
        password = encode_password(args[2]) if len(args) > 2 and isinstance(args[2], str) else None
        passwords = [password]
        # Releases predating encrypted output used UTF-8 for passwords.
        if password is not None and (utf8 := _ZipPassword(args[2].partition("\0")[0].encode("utf-8"))) != password:
            passwords.append(utf8)
        for candidate in passwords:
            try:
                with archive.open(entry, pwd=candidate) as source, storage.storage_output(target) as output:
                    copyfileobj(source, output, _CHUNK_SIZE)
            except (BadZipFile, RuntimeError, NotImplementedError, DeflateError, EOFError):
                continue
            except (OSError, ValueError) as error:
                raise TjsRuntimeError(target + " can't open.") from error
            return True
        return False

    def mount(this, args):
        require(args, 2, "Storages.mountZip")
        domain = to_str(args[0]).casefold()
        if not domain or "/" in domain or "\\" in domain or context.zip_domain_mounted(domain):
            return False
        try:
            archive = read_archive(to_str(args[1]))
        except TjsRuntimeError:
            return False
        entries = {item.filename.replace("\\", "/").casefold(): item for item in archive.infolist() if not item.is_dir()}
        if not context.mount_zip(domain, archive, entries):
            archive.close()
            return False
        mounted[domain] = archive
        return True

    def unmount(this, args):
        require(args, 1, "Storages.unmountZip")
        domain = to_str(args[0]).casefold()
        archive = mounted.pop(domain, None)
        if archive is None:
            return False
        context.unmount_zip(domain, archive)
        archive.close()
        return True

    def clear_mounts():
        for domain in tuple(mounted):
            unmount(None, [domain])

    def uninstall():
        if any(session.get("_zip_archive") is not None for session in sessions):
            return False
        clear_mounts()
        return True

    for name, methods in (("Zip", {"open": open_zip, "add": add}),
                          ("Unzip", {"open": open_unzip, "list": list_entries, "extract": extract})):
        cls = NativeClass(name)
        cls.methods.update({key: NativeFunction(key, fn) for key, fn in {name: ctor, "close": close, **methods}.items()})
        context.export(name, cls)
    context.method("Storages.mountZip", mount)
    context.method("Storages.unmountZip", unmount)
    context.defer(clear_mounts)
    return uninstall


PLUGINS = (PythonPlugin("minizip.dll", install),)
