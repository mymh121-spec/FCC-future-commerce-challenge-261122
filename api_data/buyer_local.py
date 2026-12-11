"""고객 기기(Linux/Windows/macOS)에서 배송 프로필을 암호화해 저장하고 읽는 CLI."""

import argparse
import base64
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from getpass import getpass
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    import gi  # type: ignore[import-not-found]

    gi.require_version("Secret", "1")
    from gi.repository import GLib, Secret  # type: ignore[import-not-found]

    _GLIB_ERRORS: tuple[type[BaseException], ...] = (GLib.Error,)
except Exception:
    Secret = None  # type: ignore[assignment]
    _GLIB_ERRORS = ()

FIELDS = {"recipient": "수령인", "phone": "연락처", "address": "배송지"}
SECRET_ERRORS: tuple[type[BaseException], ...] = (OSError, ValueError, InvalidTag, *_GLIB_ERRORS)


class KeyStore(Protocol):
    """Cross-platform interface for storing and retrieving per-account AES-GCM keys."""

    def lookup(self, namespace: str, folder: Path) -> str | None: ...

    def store(self, namespace: str, folder: Path, key: str) -> bool: ...

    def clear(self, namespace: str, folder: Path) -> bool: ...


class LibsecretKeyStore:
    """Linux GNOME Keyring / libsecret backend."""

    def __init__(self):
        self._schema = Secret.Schema.new(
            "org.fcc.BuyerProfile",
            Secret.SchemaFlags.NONE,
            {"account": Secret.SchemaAttributeType.STRING},
        )

    def lookup(self, namespace: str, folder: Path) -> str | None:
        return Secret.password_lookup_sync(self._schema, {"account": namespace}, None)

    def store(self, namespace: str, folder: Path, key: str) -> bool:
        return bool(
            Secret.password_store_sync(
                self._schema,
                {"account": namespace},
                Secret.COLLECTION_DEFAULT,
                "FCC 배송 프로필",
                key,
                None,
            )
        )

    def clear(self, namespace: str, folder: Path) -> bool:
        return bool(Secret.password_clear_sync(self._schema, {"account": namespace}, None))


class WindowsDpapiKeyStore:
    """Windows OS user-bound DPAPI key store using native Crypt32."""

    def _key_path(self, folder: Path) -> Path:
        return folder / "buyer_key.dpapi"

    @staticmethod
    def _dpapi_call(func_name: str, data: bytes) -> bytes:
        import ctypes
        from ctypes import wintypes

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

        crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        buf = ctypes.create_string_buffer(data, len(data))
        in_blob = DATA_BLOB(len(data), buf)
        out_blob = DATA_BLOB()
        fn = getattr(crypt32, func_name)
        ok = fn(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob))
        if not ok:
            raise OSError(f"Windows DPAPI {func_name} 실패")
        try:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    def lookup(self, namespace: str, folder: Path) -> str | None:
        path = self._key_path(folder)
        if not path.exists():
            return None
        raw = self._dpapi_call("CryptUnprotectData", path.read_bytes())
        return raw.decode("ascii")

    def store(self, namespace: str, folder: Path, key: str) -> bool:
        encrypted = self._dpapi_call("CryptProtectData", key.encode("ascii"))
        self._key_path(folder).write_bytes(encrypted)
        return True

    def clear(self, namespace: str, folder: Path) -> bool:
        self._key_path(folder).unlink(missing_ok=True)
        return True


class KeyringPackageStore:
    """Optional cross-platform python `keyring` package backend."""

    def __init__(self, keyring_mod):
        self._kr = keyring_mod

    def lookup(self, namespace: str, folder: Path) -> str | None:
        return self._kr.get_password("org.fcc.BuyerProfile", namespace)

    def store(self, namespace: str, folder: Path, key: str) -> bool:
        self._kr.set_password("org.fcc.BuyerProfile", namespace, key)
        return True

    def clear(self, namespace: str, folder: Path) -> bool:
        try:
            self._kr.delete_password("org.fcc.BuyerProfile", namespace)
        except Exception:
            return False
        return True


def default_key_store() -> KeyStore:
    if Secret is not None:
        return LibsecretKeyStore()
    if os.name == "nt":
        return WindowsDpapiKeyStore()
    try:
        import keyring  # type: ignore[import-not-found]

        return KeyringPackageStore(keyring)
    except ImportError as exc:
        raise ValueError("지원되는 시스템 키링 백엔드(libsecret, DPAPI, keyring)를 찾을 수 없습니다.") from exc


def _data_root() -> Path:
    if env := os.environ.get("XDG_DATA_HOME"):
        return Path(env)
    if os.name == "nt" and (local := os.environ.get("LOCALAPPDATA")):
        return Path(local)
    return Path.home() / ".local/share"


@contextmanager
def locked_profile(account: str):
    if not account.strip():
        raise ValueError("로컬 계정 이름을 입력하세요.")
    namespace = hashlib.sha256(account.strip().encode()).hexdigest()
    folder = _data_root() / "fcc-buyer" / namespace
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)

    if fcntl is not None and hasattr(os, "O_DIRECTORY"):
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield folder / "buyer_profile.enc", {"account": namespace, "folder": folder}
        finally:
            os.close(fd)
    elif msvcrt is not None:
        lock_file = folder / ".profile.lock"
        with open(lock_file, "a+b") as handle:
            handle.seek(0)
            if lock_file.stat().st_size == 0:
                handle.write(b"\x00")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield folder / "buyer_profile.enc", {"account": namespace, "folder": folder}
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        yield folder / "buyer_profile.enc", {"account": namespace, "folder": folder}


def profile(action: str, account: str, values: dict[str, str] | None = None, *, key_store: KeyStore | None = None):
    if action not in ("save", "read", "delete"):
        raise ValueError("지원하지 않는 작업입니다.")
    if action == "save":
        if not isinstance(values, dict) or set(values) != set(FIELDS):
            raise ValueError("수령인, 연락처, 배송지가 필요합니다.")
        if not all(isinstance(v, str) and 0 < len(v.strip()) <= 512 for v in values.values()):
            raise ValueError("각 필드에 1~512자 사이의 값을 입력하세요.")
    store = key_store or default_key_store()
    with locked_profile(account) as (path, meta):
        namespace = meta["account"]
        folder = meta["folder"]
        key = store.lookup(namespace, folder)
        if action == "delete":
            path.unlink(missing_ok=True)
            if key and not store.clear(namespace, folder):
                raise ValueError("키링 삭제를 완료하지 못했습니다. 삭제를 다시 실행하세요.")
            return None
        if not key:
            if action != "save" or path.exists():
                raise ValueError("프로필 또는 이 계정의 암호화 키를 찾을 수 없습니다.")
            key = base64.b64encode(AESGCM.generate_key(bit_length=256)).decode()
            if not store.store(namespace, folder, key):
                raise ValueError("기기 키링에 저장하지 못했습니다.")
        cipher = AESGCM(base64.b64decode(key, validate=True))
        aad = ("fcc-profile-v1:" + namespace).encode()
        if action == "read":
            payload = path.read_bytes()
            return json.loads(cipher.decrypt(payload[:12], payload[12:], aad))
        nonce = os.urandom(12)
        payload = nonce + cipher.encrypt(nonce, json.dumps(values, ensure_ascii=False).encode(), aad)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
            tmp = Path(output.name)
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("save", "read", "delete"))
    parser.add_argument("--account", default="local-owner", help="현재 OS 사용자 안에서 구분할 로컬 프로필 이름")
    parser.add_argument("--field", choices=FIELDS, help="터미널에 표시할 프로필 필드")
    args = parser.parse_args()
    if (args.action == "read") != bool(args.field):
        parser.error("read 명령에는 표시할 --field 하나가 필요합니다.")
    try:
        values = {k: getpass(label + " 입력: ") for k, label in FIELDS.items()} if args.action == "save" else None
        result = profile(args.action, args.account, values)
        if args.field:
            print(result[args.field])
        else:
            print("저장했습니다." if args.action == "save" else "삭제했습니다.")
    except SECRET_ERRORS:
        parser.exit(1, "프로필을 처리할 수 없습니다. 계정, 파일 및 잠금 해제된 기기 키링을 확인하세요.\n")
