import os
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

import buyer_local


class BuyerLocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, XDG_DATA_HOME=self.temp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_save_read_and_delete_roundtrip_with_default_os_keystore(self):
        sample = {"recipient": "홍길동", "phone": "010-1234-5678", "address": "서울시 용산구 한강대로 405"}
        buyer_local.profile("save", "test-user", sample)
        loaded = buyer_local.profile("read", "test-user")
        self.assertEqual(loaded, sample)

        buyer_local.profile("delete", "test-user")
        with self.assertRaises(ValueError):
            buyer_local.profile("read", "test-user")

    def test_tampered_ciphertext_raises_invalid_tag_and_rejects_bad_fields(self):
        class MemoryStore:
            def __init__(self):
                self.data = {}

            def lookup(self, ns, folder):
                return self.data.get(ns)

            def store(self, ns, folder, key):
                self.data[ns] = key
                return True

            def clear(self, ns, folder):
                self.data.pop(ns, None)
                return True

        store = MemoryStore()
        with self.assertRaises(ValueError):
            buyer_local.profile("save", "acc", {"recipient": "홍길동"}, key_store=store)

        sample = {"recipient": "김철수", "phone": "010-0000-0000", "address": "부산시 해운대구"}
        buyer_local.profile("save", "acc", sample, key_store=store)
        with buyer_local.locked_profile("acc") as (enc_path, _):
            raw = bytearray(enc_path.read_bytes())
            raw[-1] ^= 0xFF
            enc_path.write_bytes(bytes(raw))
        with self.assertRaises(InvalidTag):
            buyer_local.profile("read", "acc", key_store=store)


if __name__ == "__main__":
    unittest.main()
