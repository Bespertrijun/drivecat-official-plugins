"""dc115-group-v1 纯函数：对照 group_vectors.json 校验分层 KDF、AAD 封包、群链接、群 challenge MAC、
保种区间编码、交接载荷、绑定码与各类明文结构校验（与 Go Relay / 浏览器 / 油猴脚本字节级一致）。

tests/rapid_upload_group_vectors.json 是 drivecat-115-relay/testdata/group_vectors.json 的副本。
"""

import json
import unittest
from pathlib import Path

from rapid_upload_fakes import VECTORS  # noqa: F401 - 同时完成 sys.path / 模块注入

import rapid_group_crypto as gc

GROUP_VECTORS = json.loads(Path(__file__).with_name("rapid_upload_group_vectors.json").read_text(encoding="utf-8"))


def _code(fn):
    """调用 fn，返回抛出的 GroupCryptoError.code；没抛错返回 None。"""
    try:
        fn()
    except gc.GroupCryptoError as exc:
        return exc.code
    return None


class VectorSanityTests(unittest.TestCase):
    def test_every_section_present(self):
        # 过期 / 截断的向量副本会让下面的循环悄悄少测规则
        self.assertEqual(GROUP_VECTORS["version"], 1)
        for section in ("kdf", "sealed", "sealed_rejects", "challenge_mac", "links", "item_ids", "ranges_encode",
                        "ranges_decode", "handoff", "handoff_decode", "bind_codes", "secret_hash",
                        "profile_validation", "member_validation", "card_validation", "group_manifest_validation"):
            self.assertTrue(GROUP_VECTORS[section], section)
        self.assertEqual({v["kind"] for v in GROUP_VECTORS["sealed"]}, set(gc.SEAL_LIMITS))


class KdfTests(unittest.TestCase):
    def test_two_layer_kdf(self):
        for v in GROUP_VECTORS["kdf"]:
            keys = gc.derive_group_keys_b64u(v["group_key_b64u"])
            self.assertEqual(keys.meta.hex(), v["group_meta_key_hex"])
            self.assertEqual(keys.post.hex(), v["group_post_key_hex"])
            self.assertEqual(keys.mac.hex(), v["group_mac_key_hex"])
            self.assertEqual(keys.cmd.hex(), v["group_cmd_key_hex"])
            for p in v["posts"]:
                enc, mac = keys.post_keys(p["group_id"], p["post_id"])
                self.assertEqual(enc.hex(), p["post_enc_key_hex"], p)
                self.assertEqual(mac.hex(), p["post_mac_key_hex"], p)

    def test_group_key_must_be_strict_16_bytes(self):
        good = GROUP_VECTORS["kdf"][0]["group_key_b64u"]
        for bad in (good + "=", good[:-1], good[:-1] + "x", "!" + good[1:], "", None):
            self.assertFalse(gc.is_group_key_b64u(bad), bad)
        self.assertTrue(gc.is_group_key_b64u(good))
        with self.assertRaises(ValueError):
            gc.derive_group_keys(b"\x00" * 15)

    def test_repr_never_shows_keys(self):
        keys = gc.derive_group_keys_b64u(GROUP_VECTORS["kdf"][0]["group_key_b64u"])
        text = repr(keys) + str(keys)
        for key in (keys.meta, keys.post, keys.mac, keys.cmd):
            self.assertNotIn(key.hex(), text)


class SealTests(unittest.TestCase):
    def test_open_vectors_and_wrong_context_fails(self):
        for v in GROUP_VECTORS["sealed"]:
            key = bytes.fromhex(v["key_hex"])
            plain = json.loads(v["plaintext_json"])
            self.assertEqual(gc.open_sealed(v["kind"], key, v["aad"], v["sealed"]), plain, v["name"])
            for aad in v["wrong_aads"]:
                self.assertEqual(_code(lambda: gc.open_sealed(v["kind"], key, aad, v["sealed"])), "decrypt_failed",
                                 (v["name"], aad))
            for wrong in v["wrong_keys_hex"]:
                self.assertEqual(_code(lambda: gc.open_sealed(v["kind"], bytes.fromhex(wrong), v["aad"], v["sealed"])),
                                 "decrypt_failed", v["name"])
            # 本实现封出的包也必须能按同样规则解开（gzip 字节允许与参考实现不同）
            resealed = gc.seal(v["kind"], key, v["aad"], plain, bytes.fromhex(v["nonce_hex"]))
            self.assertEqual(gc.open_sealed(v["kind"], key, v["aad"], resealed), plain)

    def test_rejects(self):
        for v in GROUP_VECTORS["sealed_rejects"]:
            self.assertIsNotNone(
                _code(lambda: gc.open_sealed(v["kind"], bytes.fromhex(v["key_hex"]), v["aad"], v["sealed"])), v["name"])

    def test_limits_are_per_kind(self):
        key = bytes(32)
        aad = gc.aad_bind("Gr0up1Abc2De", "Memb3rMid567")
        # 超出 bind 解压上限（32 KiB）的明文：发送方必须明确报错，不能封出接收方会拒绝的包
        self.assertEqual(_code(lambda: gc.seal("bind", key, aad, {"v": 1, "pad": "a" * 40000})), "too_large")
        sealed = gc.seal("card", key, aad, {"v": 1, "pad": "a" * 40000})      # card 的上限更宽
        self.assertEqual(_code(lambda: gc.open_sealed("bind", key, aad, sealed)), "bad_plaintext")
        with self.assertRaises(ValueError):
            gc.seal("nope", key, aad, {})
        self.assertEqual(_code(lambda: gc.open_sealed("card", key, aad, 12)), "bad_base64")
        self.assertEqual(_code(lambda: gc.open_sealed("bind", key, aad, "A" * 20000)), "too_large")

    def test_aad_builders_match_protocol(self):
        self.assertEqual(gc.aad_profile("G", 3), "dc115-g-profile-v1|G|3")
        self.assertEqual(gc.aad_member("G", "M"), "dc115-g-member-v1|G|M")
        self.assertEqual(gc.aad_card("G", "P", "A", 2), "dc115-g-card-v1|G|P|A|2")
        self.assertEqual(gc.aad_manifest("G", "P", "A", 2), "dc115-g-manifest-v1|G|P|A|2")
        self.assertEqual(gc.aad_cmd("G", "T", "c"), "dc115-g-cmd-v1|G|T|c")
        self.assertEqual(gc.aad_reply("G", "T", "c"), "dc115-g-cmd-reply-v1|G|T|c")
        self.assertEqual(gc.aad_bind("G", "M"), "dc115-g-bind-v1|G|M")
        for bad in (-1, True, 1.0, "1"):
            with self.assertRaises(ValueError):
                gc.aad_card("G", "P", "A", bad)


class ChallengeTests(unittest.TestCase):
    def test_vectors(self):
        for v in GROUP_VECTORS["challenge_mac"]:
            _, mac_key = gc.derive_group_keys_b64u(v["group_key_b64u"]).post_keys(v["group_id"], v["post_id"])
            self.assertEqual(mac_key.hex(), v["post_mac_key_hex"])
            args = (v["group_id"], v["post_id"], v["item_id"], v["start"], v["end"], v["ts"])
            self.assertEqual(gc.group_challenge_mac(mac_key, *args), v["mac"])
            self.assertTrue(gc.verify_group_challenge_mac(mac_key, *args, v["mac"]))
            self.assertFalse(gc.verify_group_challenge_mac(mac_key, *args, v["mac"].upper()))
            self.assertFalse(gc.verify_group_challenge_mac(mac_key, *args, "0" * 64))
            self.assertFalse(gc.verify_group_challenge_mac(mac_key, *args, None))
            other = (v["group_id"], v["post_id"], v["item_id"], v["start"], v["end"], v["ts"] + 1)
            self.assertFalse(gc.verify_group_challenge_mac(mac_key, *other, v["mac"]))


class LinkTests(unittest.TestCase):
    def test_vectors(self):
        for v in GROUP_VECTORS["links"]:
            self.assertEqual(gc.parse_group_link(v["input"]), v["expected"], v["input"])

    def test_builders_round_trip(self):
        key = GROUP_VECTORS["kdf"][0]["group_key_b64u"]
        link = gc.group_invite_link("https://relay.example.com/", "Gr0up1Abc2De", "Inv1teCode2345Ab", key)
        self.assertEqual(gc.parse_group_link(link), {
            "kind": "group_invite", "group_id": "Gr0up1Abc2De", "relay": "https://relay.example.com",
            "post_id": None, "invite_code": "Inv1teCode2345Ab", "key_b64u": key})
        code = gc.group_compact_code("http://192.168.1.5:8080", "Gr0up1Abc2De", "Inv1teCode2345Ab", key,
                                     post_id="P0st1Xyz2Abc")
        parsed = gc.parse_group_link(code)
        self.assertEqual((parsed["relay"], parsed["post_id"]), ("http://192.168.1.5:8080", "P0st1Xyz2Abc"))
        self.assertIsNone(gc.parse_group_link(gc.group_compact_code(None, "Gr0up1Abc2De", "Inv1teCode2345Ab", key))["relay"])
        public = gc.group_public_link("https://relay.example.com", "Gr0up1Abc2De", "P0st1Xyz2Abc")
        self.assertNotIn("#", public)
        self.assertEqual(gc.parse_group_link(public)["kind"], "group_public")
        self.assertEqual(gc.parse_group_link(None), {"error": "unrecognized"})
        self.assertEqual(set(gc.LINK_ERRORS),
                         {v["expected"]["error"] for v in GROUP_VECTORS["links"] if "error" in v["expected"]})


class RangeTests(unittest.TestCase):
    def test_item_ids(self):
        for v in GROUP_VECTORS["item_ids"]:
            self.assertEqual(gc.is_item_id(v["id"]), v["valid"], v)

    def test_encode(self):
        for v in GROUP_VECTORS["ranges_encode"]:
            self.assertEqual(gc.encode_ranges(v["ids"]), v["expected"])
            self.assertEqual(gc.encode_ranges([str(i) for i in v["ids"]]), v["expected"])
        self.assertEqual(_code(lambda: gc.encode_ranges([])), "bad_ranges")
        self.assertEqual(_code(lambda: gc.encode_ranges(["01"])), "bad_ranges")
        self.assertEqual(_code(lambda: gc.encode_ranges([0])), "bad_ranges")
        self.assertEqual(_code(lambda: gc.encode_ranges(range(1, 20002, 2))), "bad_ranges")   # 10001 段

    def test_decode(self):
        for v in GROUP_VECTORS["ranges_decode"]:
            exp = v["expected"]
            if "error" in exp:
                self.assertEqual(_code(lambda: gc.decode_ranges(v["input"])), exp["error"], v["input"][:60])
            elif exp.get("all"):
                self.assertTrue(gc.decode_ranges(v["input"]).all)
            else:
                spans = gc.decode_ranges(v["input"]).spans
                self.assertEqual([list(s) for s in spans], exp["segments"], v["input"][:60])

    def test_contains(self):
        ranges = gc.decode_ranges("1-3,5,7-8")
        for item_id, want in ((1, True), ("3", True), ("4", False), (5, True), ("6", False), ("8", True), ("9", False),
                              ("01", False), (None, False)):
            self.assertEqual(ranges.contains(item_id), want, item_id)
        self.assertTrue(gc.decode_ranges("all").contains("2147483647"))


class HandoffTests(unittest.TestCase):
    def test_encode_vector(self):
        for v in GROUP_VECTORS["handoff"]:
            encoded = gc.encode_handoff(v["relay"], v["group_id"], v["post_id"], v["handoff_token"],
                                        bytes.fromhex(v["post_enc_key_hex"]), bytes.fromhex(v["post_mac_key_hex"]))
            self.assertEqual(encoded, v["encoded"])

    def test_decode_vectors(self):
        for v in GROUP_VECTORS["handoff_decode"]:
            exp = v["expected"]
            if "error" in exp:
                self.assertEqual(_code(lambda: gc.decode_handoff(v["input"])), "invalid_handoff", v["name"])
                continue
            got = gc.decode_handoff(v["input"])
            self.assertEqual({
                "relay": got["relay"], "group_id": got["group_id"], "post_id": got["post_id"],
                "handoff_token": got["handoff_token"], "post_enc_key_hex": got["post_enc_key"].hex(),
                "post_mac_key_hex": got["post_mac_key"].hex()}, exp, v["name"])

    def test_encode_refuses_bad_input(self):
        v = GROUP_VECTORS["handoff"][0]
        enc, mac = bytes.fromhex(v["post_enc_key_hex"]), bytes.fromhex(v["post_mac_key_hex"])
        for args in ((v["relay"] + "/", v["group_id"], v["post_id"], v["handoff_token"], enc, mac),
                     (v["relay"], "short", v["post_id"], v["handoff_token"], enc, mac),
                     (v["relay"], v["group_id"], v["post_id"], "a b", enc, mac),
                     (v["relay"], v["group_id"], v["post_id"], v["handoff_token"], enc[:31], mac)):
            with self.assertRaises(ValueError):
                gc.encode_handoff(*args)


class BindCodeTests(unittest.TestCase):
    def test_vectors(self):
        for v in GROUP_VECTORS["bind_codes"]:
            exp = v["expected"]
            if "error" in exp:
                self.assertEqual(_code(lambda: gc.normalize_bind_code(v["input"])), exp["error"], repr(v["input"]))
            else:
                self.assertEqual(gc.normalize_bind_code(v["input"]), exp["code"])

    def test_generate_and_compare(self):
        code = gc.new_bind_code()
        self.assertEqual(gc.normalize_bind_code(code), code)
        self.assertTrue(gc.bind_code_equal(code, " " + code.lower() + "\n"))
        self.assertFalse(gc.bind_code_equal(code, "K7MQ2XT\u017f"))
        self.assertFalse(gc.bind_code_equal("K7MQ2XTA", "K7MQ2XTB"))

    def test_secret_hash(self):
        for v in GROUP_VECTORS["secret_hash"]:
            self.assertEqual(gc.secret_hash(v["secret"]), v["sha256_hex"])


class ValidationTests(unittest.TestCase):
    def check(self, section, fn):
        for v in GROUP_VECTORS[section]:
            code = _code(lambda: fn(v["value"]))
            self.assertEqual(code is None, v["valid"], (section, v["name"], code))

    def test_profile(self):
        self.check("profile_validation", gc.validate_profile)

    def test_member(self):
        self.check("member_validation", gc.validate_member_profile)

    def test_card(self):
        self.check("card_validation", gc.validate_card)

    def test_group_manifest(self):
        self.check("group_manifest_validation", gc.validate_group_manifest)

    def test_card_must_match_manifest(self):
        card = next(v["value"] for v in GROUP_VECTORS["card_validation"] if v["name"] == "valid")
        manifest = next(v["value"] for v in GROUP_VECTORS["group_manifest_validation"] if v["name"] == "valid")
        card, manifest = gc.validate_card(card), gc.validate_group_manifest(manifest)
        gc.check_card_matches_manifest(card, manifest)
        self.assertEqual(_code(lambda: gc.check_card_matches_manifest(dict(card, file_count=2), manifest)),
                         "card_mismatch")
        self.assertEqual(_code(lambda: gc.check_card_matches_manifest(dict(card, total_size=1), manifest)),
                         "card_mismatch")


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.keys = gc.derive_group_keys_b64u(GROUP_VECTORS["kdf"][0]["group_key_b64u"])
        self.gid, self.target, self.cmd_id = "Gr0up1Abc2De", "Memb3rMid567", gc.new_cmd_id()

    def test_cmd_round_trip_and_binding(self):
        cmd = gc.build_save_cmd(self.cmd_id, "P0st1Xyz2Abc", 42, 1733500123)
        sealed = gc.seal("cmd", self.keys.cmd, gc.aad_cmd(self.gid, self.target, self.cmd_id), cmd)
        opened = gc.open_sealed("cmd", self.keys.cmd, gc.aad_cmd(self.gid, self.target, self.cmd_id), sealed)
        self.assertEqual(gc.validate_cmd(opened, self.cmd_id)["post_id"], "P0st1Xyz2Abc")
        self.assertEqual(_code(lambda: gc.validate_cmd(opened, "0" * 16)), "invalid_cmd")
        # 指令不能被反射成回执，也不能转给别的成员
        self.assertEqual(_code(lambda: gc.open_sealed("reply", self.keys.cmd,
                                                      gc.aad_reply(self.gid, self.target, self.cmd_id), sealed)),
                         "decrypt_failed")
        self.assertEqual(_code(lambda: gc.open_sealed("cmd", self.keys.cmd,
                                                      gc.aad_cmd(self.gid, "Own3rMid1234", self.cmd_id), sealed)),
                         "decrypt_failed")
        self.assertTrue(gc.cmd_ts_ok(1000, 1120))
        self.assertFalse(gc.cmd_ts_ok(1000, 1121))
        unknown = gc.validate_cmd({"v": 1, "cmd": "rm_rf", "cmd_id": self.cmd_id, "ts": 1}, self.cmd_id)
        self.assertEqual(unknown["cmd"], "rm_rf")                # 执行方按 unsupported 回执处理

    def test_reply_and_bind(self):
        reply = gc.build_reply(self.cmd_id, True, "queued", "已加入秒存队列：" + "x" * 400)
        self.assertEqual(len(reply["message"]), 200)
        self.assertEqual(gc.validate_reply(reply, self.cmd_id)["code"], "queued")
        with self.assertRaises(ValueError):
            gc.build_reply(self.cmd_id, True, "done")
        self.assertEqual(_code(lambda: gc.validate_reply(dict(reply, code="done"), self.cmd_id)), "invalid_reply")
        bind = gc.build_bind(" k7mq2xta ", 1733500000)
        self.assertEqual(gc.validate_bind(bind)["code"], "K7MQ2XTA")
        self.assertFalse(gc.bind_code_expired(bind, 1733500599))
        self.assertTrue(gc.bind_code_expired(bind, 1733500600))
        self.assertEqual(_code(lambda: gc.validate_bind(dict(bind, code="K7MQ2XT0"))), "invalid_bind")


class IdentTests(unittest.TestCase):
    def test_generators(self):
        for _ in range(50):
            self.assertTrue(gc.is_ident(gc.new_ident()))
            self.assertTrue(gc.is_cmd_id(gc.new_cmd_id()))
        self.assertEqual(len(gc.new_group_key()), 16)
        self.assertFalse(gc.is_ident("abc"))
        self.assertFalse(gc.is_ident("Gr0up1Abc2D\u00e9"))
        self.assertFalse(gc.is_cmd_id("0123456789ABCDEF"))
        self.assertTrue(gc.is_invite_code("Inv1teCode2345Ab"))
        self.assertEqual(gc.b64u_strict_decode("AAAA"), b"\x00\x00\x00")


if __name__ == "__main__":
    unittest.main()
