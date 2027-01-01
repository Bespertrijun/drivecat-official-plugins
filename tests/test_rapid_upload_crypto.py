"""dc115-v1 纯函数：KDF / 清单加解密 / challenge 签名 / 链接解析对照 vectors.json，以及清单校验与旧分享码。"""

import base64
import gzip
import json
import unittest
from urllib.parse import quote

from rapid_upload_fakes import VECTORS  # noqa: F401 - 同时完成 sys.path / 模块注入

import rapid_codec
import rapid_crypto as rc
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def manifest(**over):
    data = {
        "v": 1, "title": "t", "created_at": 1733500000,
        "items": [{"id": "1", "path": "a/b.mkv", "size": 10, "sha1": "a" * 40, "preid": ""}],
        "empty_dirs": [],
    }
    data.update(over)
    return data


def item(**over):
    data = {"id": "1", "path": "a.mkv", "size": 1, "sha1": "b" * 40}
    data.update(over)
    return data


class VectorTests(unittest.TestCase):
    def test_vectors_are_v2(self):
        # 过期的 vectors 副本会让下面的循环悄悄少测规则
        self.assertGreaterEqual(VECTORS["version"], 2)
        self.assertTrue(VECTORS["manifest_validation"])

    def test_kdf_vectors(self):
        for v in VECTORS["kdf"]:
            keys = rc.derive_keys(rc.b64u_decode(v["raw_k_b64u"]), v["pwd"])
            self.assertEqual(keys["enc_key"].hex(), v["enc_key_hex"], repr(v["pwd"]))
            self.assertEqual(keys["mac_key"].hex(), v["mac_key_hex"], repr(v["pwd"]))
            self.assertEqual(keys["auth_token"], v["auth_token"], repr(v["pwd"]))

    def test_password_strips_only_ascii_whitespace(self):
        self.assertEqual(rc.normalize_password(" \t\n\v\f\r1234\r\n "), "1234")
        for kept in ("\u30001234", "1234\u3000", "\u00a01234\ufeff", "\u2003pw\u0085"):
            self.assertEqual(rc.normalize_password(kept), kept)
        self.assertEqual(rc.normalize_password(None), "")
        # 全角空格是提取码的一部分：派生出的密钥与去掉它时不同
        self.assertNotEqual(rc.derive_keys(bytes(16), "\u30001234")["auth_token"],
                            rc.derive_keys(bytes(16), "1234")["auth_token"])

    def test_manifest_validation_vectors(self):
        for v in VECTORS["manifest_validation"]:
            with self.subTest(v["name"]):
                if v["valid"]:
                    rc.validate_manifest(v["manifest"])
                else:
                    with self.assertRaises(rc.ManifestError):
                        rc.validate_manifest(v["manifest"])

    def test_manifest_vectors_decrypt(self):
        for v in VECTORS["manifest"]:
            keys = rc.derive_keys(rc.b64u_decode(v["raw_k_b64u"]), v["pwd"])
            plain = rc.decrypt_manifest(keys["enc_key"], v["encrypted_manifest"])
            self.assertEqual(plain, json.loads(v["plaintext_json"]))
            # 校验通过且与原文一致（preid 缺省归一为 ""）
            checked = rc.validate_manifest(plain)
            self.assertEqual([i["id"] for i in checked["items"]], ["1", "2", "3"])
            self.assertEqual(checked["items"][2]["preid"], "")

    def test_manifest_encrypt_same_nonce_roundtrip(self):
        for v in VECTORS["manifest"]:
            keys = rc.derive_keys(rc.b64u_decode(v["raw_k_b64u"]), v["pwd"])
            data = json.loads(v["plaintext_json"])
            enc = rc.encrypt_manifest(keys["enc_key"], data, bytes.fromhex(v["nonce_hex"]))
            payload = base64.b64decode(enc)
            self.assertEqual(payload[0], 1)
            self.assertEqual(payload[1:13].hex(), v["nonce_hex"])
            self.assertEqual(rc.decrypt_manifest(keys["enc_key"], enc), data)
            # 与参考实现同 nonce 时，解出的 gzip 内容一致
            ref = base64.b64decode(v["encrypted_manifest"])
            ref_plain = gzip.decompress(AESGCM(keys["enc_key"]).decrypt(ref[1:13], ref[13:], rc.AAD))
            self.assertEqual(json.loads(ref_plain), data)

    def test_challenge_mac_vectors(self):
        for v in VECTORS["challenge_mac"]:
            keys = rc.derive_keys(rc.b64u_decode(v["raw_k_b64u"]), v["pwd"])
            mac = rc.challenge_mac(keys["mac_key"], v["share_id"], v["item_id"], v["start"], v["end"], v["ts"])
            self.assertEqual(mac, v["mac"])
            self.assertTrue(rc.verify_challenge_mac(keys["mac_key"], v["share_id"], v["item_id"],
                                                    v["start"], v["end"], v["ts"], v["mac"]))
            self.assertFalse(rc.verify_challenge_mac(keys["mac_key"], v["share_id"], v["item_id"],
                                                     v["start"], v["end"] + 1, v["ts"], v["mac"]))
            self.assertFalse(rc.verify_challenge_mac(keys["mac_key"], v["share_id"], v["item_id"],
                                                     v["start"], v["end"], v["ts"], v["mac"].upper()))

    def test_link_vectors(self):
        for v in VECTORS["links"]:
            self.assertEqual(rc.parse_link(v["input"]), v["expected"], v["input"])

    def test_relay_param_stricter_edges(self):
        key = rc.b64u_encode(bytes(range(16)))

        def relay_of(raw):
            return rc.parse_link(f"dc115://aB3k9Xm2Qp7Z?r={quote(raw, safe='')}#{key}")

        for bad in ("https://x.com?", "https://x.com/?", "https://x.com#", "https://x.com:abc",
                    "https://x.com:99999", "https://x.com\n", "https://x.com\t.evil", "https://x .com",
                    "https://[::1", "https://@x.com", "https://u:p@x.com", "https://x.com//",
                    "https:///x.com", "//x.com", "x.com", "https://x.com:0", "https://例子.cn"):
            self.assertEqual(relay_of(bad), {"error": "invalid_relay"}, repr(bad))
        for good, expected in (("https://x.com:8443/", "https://x.com:8443"),
                               ("http://[::1]:8080", "http://[::1]:8080"),
                               ("HTTPS://Relay.Example", "https://Relay.Example")):
            self.assertEqual(relay_of(good)["relay"], expected, good)
        # 链接整体只去首尾 ASCII 空白；方括号不配对的网页链接不抛异常
        self.assertEqual(rc.parse_link(f"\t dc115://aB3k9Xm2Qp7Z#{key}\r\n")["share_id"], "aB3k9Xm2Qp7Z")
        self.assertEqual(rc.parse_link(f"https://[::1/s/aB3k9Xm2Qp7Z#k={key}"), {"error": "invalid_relay"})

    def test_built_links_parse_back(self):
        key = rc.b64u_encode(bytes(range(16)))
        web = rc.web_link("https://relay.example.com", "aB3k9Xm2Qp7Z", key)
        self.assertEqual(rc.parse_link(web)["relay"], "https://relay.example.com")
        code = rc.compact_code("http://192.168.1.2:8080", "aB3k9Xm2Qp7Z", key)
        self.assertEqual(rc.parse_link(code), {"kind": "dc115", "share_id": "aB3k9Xm2Qp7Z",
                                               "key_b64u": key, "relay": "http://192.168.1.2:8080"})


class DecryptGuardTests(unittest.TestCase):
    def setUp(self):
        self.keys = rc.derive_keys(bytes(16), "")
        self.enc = rc.encrypt_manifest(self.keys["enc_key"], manifest())

    def test_wrong_password_fails(self):
        other = rc.derive_keys(bytes(16), "x")
        with self.assertRaisesRegex(rc.ManifestError, "提取码"):
            rc.decrypt_manifest(other["enc_key"], self.enc)

    def test_bad_version_byte(self):
        payload = bytearray(base64.b64decode(self.enc))
        payload[0] = 2
        with self.assertRaisesRegex(rc.ManifestError, "版本"):
            rc.decrypt_manifest(self.keys["enc_key"], base64.b64encode(bytes(payload)).decode())

    def test_not_base64_and_too_short(self):
        with self.assertRaises(rc.ManifestError):
            rc.decrypt_manifest(self.keys["enc_key"], "!!!")
        with self.assertRaises(rc.ManifestError):
            rc.decrypt_manifest(self.keys["enc_key"], base64.b64encode(b"\x01" + bytes(20)).decode())

    def test_oversized_payload(self):
        big = base64.b64encode(b"\x01" + bytes(2 * 1024 * 1024)).decode()
        with self.assertRaisesRegex(rc.ManifestError, "2 MiB"):
            rc.decrypt_manifest(self.keys["enc_key"], big)

    def seal(self, gz: bytes) -> str:
        nonce = bytes(12)
        ct = AESGCM(self.keys["enc_key"]).encrypt(nonce, gz, rc.AAD)
        return base64.b64encode(b"\x01" + nonce + ct).decode()

    def test_gzip_bomb_rejected(self):
        self.assertEqual(rc.MAX_PLAIN_BYTES, 16 * 1024 * 1024)       # §3.2
        bomb = gzip.compress(b"{" + b" " * (rc.MAX_PLAIN_BYTES + 10) + b"}")
        with self.assertRaisesRegex(rc.ManifestError, "过大"):
            rc.decrypt_manifest(self.keys["enc_key"], self.seal(bomb))
        # 恰好 16 MiB 的 JSON 可以解开（上限是闭区间）
        exact = b'{"x":"' + b" " * (rc.MAX_PLAIN_BYTES - 8) + b'"}'
        self.assertEqual(len(exact), rc.MAX_PLAIN_BYTES)
        self.assertEqual(rc.decrypt_manifest(self.keys["enc_key"], self.seal(gzip.compress(exact))).keys(), {"x"})

    def test_payload_must_exceed_29_bytes(self):
        # §3.2：payload > 29 字节；恰好 29 字节（版本 + nonce + tag、0 字节密文）也要拒绝
        with self.assertRaisesRegex(rc.ManifestError, "过短"):
            rc.decrypt_manifest(self.keys["enc_key"], base64.b64encode(b"\x01" + bytes(28)).decode())
        with self.assertRaisesRegex(rc.ManifestError, "解密失败"):
            rc.decrypt_manifest(self.keys["enc_key"], base64.b64encode(b"\x01" + bytes(29)).decode())

    def test_gzip_trailing_data_rejected(self):
        gz = gzip.compress(json.dumps(manifest()).encode())
        for tail in (b"junk", gz):           # 尾部垃圾 / 第二个 gzip 成员：与参考实现一样整体拒绝
            with self.assertRaisesRegex(rc.ManifestError, "gzip"):
                rc.decrypt_manifest(self.keys["enc_key"], self.seal(gz + tail))

    def test_encrypt_refuses_plaintext_over_16_mib(self):
        # 每条路径都在 §3.1 上限内（4 段、≤ 1024 码点），但 5000 条 4 字节字符的路径 JSON 约 20 MB：
        # gzip 后远小于 2 MiB，若不检查，分享方会生成接收方必然拒绝的清单
        seg = "\U0001F600" * 254
        items = [item(id=str(i), path="/".join([f"{i:04d}" + "\U0001F600" * 250, seg, seg, seg]))
                 for i in range(5000)]
        data = manifest(items=items)
        rc.validate_manifest(data)
        with self.assertRaisesRegex(rc.ManifestError, "16 MiB"):
            rc.encrypt_manifest(self.keys["enc_key"], data)


class ManifestValidationTests(unittest.TestCase):
    def bad(self, data, pattern=None):
        with self.assertRaises(rc.ManifestError) as cm:
            rc.validate_manifest(data)
        if pattern:
            self.assertRegex(str(cm.exception), pattern)

    def test_valid_and_normalised(self):
        out = rc.validate_manifest(manifest(items=[item(note="ignored")], empty_dirs=["x/y"], extra=1))
        self.assertEqual(out["items"], [{"id": "1", "path": "a.mkv", "size": 1, "sha1": "b" * 40, "preid": ""}])
        self.assertEqual(out["empty_dirs"], ["x/y"])
        out = rc.validate_manifest({k: v for k, v in manifest(title="").items() if k != "empty_dirs"})
        self.assertEqual((out["title"], out["empty_dirs"]), ("", []))
        rc.validate_manifest(manifest(items=[item(size=rc.MAX_SAFE_INT)]))
        # 空目录是文件的上级目录：允许
        rc.validate_manifest(manifest(items=[item(path="a/b")], empty_dirs=["a"]))

    def test_path_traversal_and_shape(self):
        for path in ["../etc/passwd", "a/../b", "/abs", "trail/", "a//b", "./a", "a\\b", "a\x00b", "",
                     ".", "a/.."]:
            self.bad(manifest(items=[item(path=path)]), "path")
        self.bad(manifest(empty_dirs=["../x"]), "empty_dirs")
        self.bad(manifest(empty_dirs="x"))

    def test_fields(self):
        self.bad(manifest(v=2))
        self.bad(manifest(v=True))
        self.bad(manifest(title="x" * 201))
        self.bad(manifest(title=None))
        self.bad({k: v for k, v in manifest().items() if k != "title"}, "title")
        self.bad(manifest(created_at="1"))
        self.bad(manifest(items=[]))
        # 5001 个文件放开后可正常通过校验；超出 MAX_ITEMS（100_000）才拒绝
        rc.validate_manifest(manifest(items=[item(id=str(i), path=f"f{i}") for i in range(5001)]))
        self.bad(manifest(items=[item(id=str(i), path=f"f{i}") for i in range(rc.MAX_ITEMS + 1)]), "items")
        self.bad(manifest(items=[item(id="")]))
        self.bad(manifest(items=[item(id="x" * 33)]))
        self.bad(manifest(items=[item(id=1)]))
        self.bad(manifest(items=[item(size=-1)]))
        self.bad(manifest(items=[item(size=1.0)]))
        self.bad(manifest(items=[item(size=True)]))
        self.bad(manifest(items=[item(sha1="B" * 40)]), "小写")
        self.bad(manifest(items=[item(sha1="b" * 39)]))
        self.bad(manifest(items=[item(preid="C" * 40)]))
        self.bad(manifest(items=[item(preid=None)]), "preid")
        self.bad(manifest(items=[item(size=rc.MAX_SAFE_INT + 1)]), "size")
        self.bad(manifest(empty_dirs=["x/y", "x/y"]), "重复")
        self.bad(manifest(empty_dirs=None), "empty_dirs")
        self.bad(manifest(items=[item(), item(path="other")]), "id 重复")
        self.bad(manifest(items=[item(), item(id="2")]), "重复")

    def test_depth_and_length_limits(self):
        deep = "/".join(f"d{i}" for i in range(32))
        rc.validate_manifest(manifest(items=[item(path=deep)], empty_dirs=["x/" + "/".join(["y"] * 31)]))
        self.bad(manifest(items=[item(path=deep + "/f")]), "32 层")
        self.bad(manifest(items=[item(path="a/" + "x" * 256)]), "255")
        self.bad(manifest(items=[item(path="/".join(["x" * 200] * 6))]), "1024")
        self.bad(manifest(empty_dirs=["/".join(["e"] * 33)]), "empty_dirs.*32 层")
        rc.validate_manifest(manifest(empty_dirs=[f"e{i}" for i in range(rc.MAX_EMPTY_DIRS)]))
        self.bad(manifest(empty_dirs=[f"e{i}" for i in range(rc.MAX_EMPTY_DIRS + 1)]), "5000")
        # 错误信息带出路径，但超长路径会被截断
        with self.assertRaises(rc.ManifestError) as cm:
            rc.validate_manifest(manifest(items=[item(path="z" * 5000)]))
        self.assertIn("zzzz", str(cm.exception))
        self.assertLess(len(str(cm.exception)), 300)
        # 名称字符检查与长度上限分开：segment_error 只管字符，path_limit_error 管上限
        self.assertIsNone(rc.segment_error("x" * 300))
        self.assertIn("255", rc.path_limit_error("x" * 300))
        self.assertIsNone(rc.path_limit_error(deep))

    def test_conflicts(self):
        self.bad(manifest(items=[item(path="a"), item(id="2", path="a/b")]), "冲突")
        self.bad(manifest(items=[item(path="a")], empty_dirs=["a"]), "冲突")
        self.bad(manifest(items=[item(path="a")], empty_dirs=["a/b"]), "冲突")


class LegacyCodecTests(unittest.TestCase):
    def test_parse_and_items(self):
        sha = "A" * 40
        text = "\n".join([
            f"115://dir/x.mkv|100|{sha}|{'B' * 40}",
            f"y.txt|0|{sha}",
            f"115://dir/x.mkv|1|{sha}",
            "115://../evil|1|" + sha,
            "115://a\\b|1|" + sha,
            "bad line",
            f"115://dir|5|{sha}",
            "# comment",
        ])
        entries, errors = rapid_codec.parse_codes(text)
        items = rapid_codec.entries_to_items(entries)
        self.assertEqual(items[0], {"id": "1", "path": "dir/x.mkv", "size": 100, "sha1": "a" * 40,
                                    "preid": "b" * 40})
        self.assertEqual(items[1]["size"], 0)
        self.assertEqual([e["line"] for e in errors], [3, 4, 5, 6, 7])
        self.assertIn("目录同名", errors[-1]["message"])
        rc.validate_manifest({"v": 1, "title": "", "created_at": 0, "items": items})

    def test_import_applies_protocol_path_limits(self):
        sha = "A" * 40
        text = "\n".join([
            f"115://{'/'.join(['d'] * 32)}|1|{sha}",          # 32 段：可以
            f"115://{'/'.join(['e'] * 33)}|1|{sha}",          # 33 段
            f"115://{'n' * 256}|1|{sha}",                     # 单段 256 字符
            f"115://{'/'.join(['p' * 250] * 5)}|1|{sha}",     # 整串 1254 字符
        ])
        entries, errors = rapid_codec.parse_codes(text)
        self.assertEqual(len(entries), 1)
        self.assertEqual([(e["line"], e["message"]) for e in errors], [
            (2, "目录层级超过 32 层"), (3, "名称超过 255 个字符"), (4, "路径超过 1024 个字符"),
        ])

    def test_code_path_error(self):
        for bad in ("a|b.mkv", "dir/x|y", "a\nb", "a\rb", "a\u2028b", "a\x85b", "a\x0bb"):
            self.assertIsNotNone(rapid_codec.code_path_error(bad), repr(bad))
            with self.assertRaises(ValueError):
                rapid_codec.format_code(bad, 1, "a" * 40)
        for good in ("a/b c.mkv", "中文/文件 (1).mkv", "tab\there"):
            self.assertIsNone(rapid_codec.code_path_error(good), repr(good))
            line = rapid_codec.format_code(good, 1, "a" * 40)
            entries, errors = rapid_codec.parse_codes(line)
            self.assertEqual((errors, rapid_codec.entries_to_items(entries)[0]["path"]), ([], good))

    def test_detection_and_format(self):
        self.assertTrue(rapid_codec.looks_like_codes("115://a|1|" + "a" * 40))
        self.assertTrue(rapid_codec.looks_like_codes("a|1|" + "a" * 40))
        self.assertFalse(rapid_codec.looks_like_codes("https://r/s/x#k=y"))
        self.assertFalse(rapid_codec.looks_like_codes("dc115://x#y"))
        self.assertEqual(rapid_codec.format_code("a/b", 3, "ab" * 20), "115://a/b|3|" + "AB" * 20)


if __name__ == "__main__":
    unittest.main()
