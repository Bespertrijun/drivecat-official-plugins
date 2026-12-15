"""群来源接收引擎：坏保种者判定（GROUPS_PROTOCOL.md §9.6，M3），与油猴脚本 test/runner-group.test.js 的场景一一对应。

规则：本轮提交给 115 的 sign_val 来自群 challenge（带 provider_ref），而 115 下一轮直接返回失败
（宿主提示「115 秒传失败(status=…」，含缺 status 字段）→ 举报、加入 avoid、从头重新握手，同一文件最多换 3 个。
再次 status 7 按正常下一轮处理；status 1 → unavailable；响应无法解析 / 格式异常 / 参数不完整、登录失效、
网络错误都不举报。
"""

import types
import unittest
from unittest import mock

from rapid_upload_fakes import DriveAuthError, RapidResult

import rapid_receive
from rapid_relay import RelayError

GID = "Gr0up1Abc2De"
PID = "P0st1Xyz2Abc"
SIZE = 10 * 1024 * 1024
SHA1 = "ab" * 20
RANGE = (1048576, 1179647)
RANGE2 = (2097152, 2228223)
FULL = (0, SIZE - 1)
RIGHT = "cd" * 20          # 诚实保种者对任意部分区间的应答（假 115 视为正确）
WRONG = "ef" * 20
ITEM = {"id": "12", "path": "S01/E01.mkv", "size": SIZE, "sha1": SHA1, "preid": ""}

# 宿主 drive_115_upload.rapid_upload 的失败提示（与宿主代码逐字一致）
FAIL_MESSAGES = {
    "fail": "115 秒传失败(status=0): 二次校验失败",
    "status9": "115 秒传失败(status=9): 未知错误",
    "no_status": "115 秒传失败(status=None): 未知错误",
    "unparseable": "115 秒传响应无法解析: Expecting value",
    "format": "115 秒传响应格式异常",
    "params": "115 二次校验参数不完整: sign_check=''",
}


class Fake115:
    """按脚本应答的 rapid_upload：无 sign_key → 出第一道题；答对 → 还有题就出下一道，否则成功；
    答错 → 按 on_wrong 回应（失败提示 / 再出一次题 / status 1 / 登录失效）。"""

    def __init__(self, *, ranges=(RANGE,), on_wrong="fail", accept=None):
        self.ranges = list(ranges)
        self.on_wrong = on_wrong
        self.accept = accept          # None：按区间判对错；set()：任何答案都算错
        self.calls = []
        self._pending = {}
        self._n = 0

    def _correct(self, rng):
        return SHA1 if rng == FULL else RIGHT

    def _challenge(self, index):
        self._n += 1
        key = f"k{self._n}"
        self._pending[key] = index
        start, end = self.ranges[index]
        return RapidResult("challenge", sign_key=key, sign_check=f"{start}-{end}", range_start=start, range_end=end)

    async def __call__(self, name, size, sha1, parent_id="0", *, sign_key="", sign_value=""):
        self.calls.append((sign_key, sign_value))
        if not sign_key:
            return self._challenge(0)
        index = self._pending.pop(sign_key)
        rng = self.ranges[index]
        ok = sign_value.lower() == self._correct(rng) if self.accept is None else sign_value.lower() in self.accept
        if ok:
            if index + 1 < len(self.ranges):
                return self._challenge(index + 1)
            return RapidResult("success", file=types.SimpleNamespace(id="new-file"))
        if self.on_wrong == "rechallenge":
            return self._challenge(index)
        if self.on_wrong == "unavailable":
            return RapidResult("unavailable", message="115 服务器上没有该文件，需要真实上传")
        if self.on_wrong == "auth":
            raise DriveAuthError("115 登录已失效")
        return RapidResult("failed", message=FAIL_MESSAGES[self.on_wrong])


class FakeGroups:
    """GroupService 的 challenge / challenge_feedback 替身。seeders 依次为 (provider_ref, 应答)；
    errors 按调用顺序先抛出（None 表示这一次不抛）。"""

    def __init__(self, seeders, errors=()):
        self.seeders = list(seeders)
        self.errors = list(errors)
        self.requests = []
        self.feedback = []

    async def challenge(self, gid, pid, item_id, start, end, avoid=None):
        avoid = list(avoid or [])
        self.requests.append({"gid": gid, "pid": pid, "item_id": item_id, "range": (start, end), "avoid": avoid})
        if self.errors:
            err = self.errors.pop(0)
            if err is not None:
                raise err
        for ref, answer in self.seeders:
            if ref not in avoid:
                return answer, ref
        raise RelayError(503, "seed_offline", "")

    async def challenge_feedback(self, gid, pid, provider_ref):
        self.feedback.append((gid, pid, provider_ref))

    identity_ok = True        # 2.6 ⑪：任务身份是否仍与本机当前群身份一致（测试中可随时翻转）

    def matches_identity(self, source):
        self.identity_checks = getattr(self, "identity_checks", []) + [dict(source)]
        return self.identity_ok


def make_engine(fake115, groups):
    svc = types.SimpleNamespace(get_settings=lambda: {}, groups=groups)
    task = {"id": "t", "target": {"parent_id": "0"},
            "source": {"kind": "group", "group_id": GID, "post_id": PID, "revision": 1}}
    return rapid_receive._Engine(svc, task, {"items": [], "empty_dirs": []}, fake115, None, None, None)


async def upload(engine):
    return await engine.upload(dict(ITEM), "0", "E01.mkv")


def identity_flips_on_call(fake115, groups, n):
    """包装假 115：第 n 次秒传调用返回后把本机群身份改掉，模拟任务运行中覆盖导入新身份。"""
    async def call(*args, **kwargs):
        out = await fake115(*args, **kwargs)
        if len(fake115.calls) == n:
            groups.identity_ok = False
        return out
    return call


class IdentityChangeTests(unittest.IsolatedAsyncioTestCase):
    """2.6 ⑪ (a)：运行中身份变化 → 旧任务在 challenge / challenge_feedback 之前整体终止，绝不用新身份凭证发请求。"""

    async def test_identity_change_mid_task_aborts_before_challenge(self):
        fake, groups = Fake115(), FakeGroups([("refA", RIGHT)])
        engine = make_engine(identity_flips_on_call(fake, groups, 1), groups)
        with self.assertRaises(rapid_receive.UserError) as cm:
            await upload(engine)                      # 不是单文件 failed，而是整个任务终止
        self.assertIn("群身份已变化", str(cm.exception))
        self.assertEqual(groups.requests, [])         # 从未以新身份调用 challenge
        self.assertEqual(groups.feedback, [])
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(groups.identity_checks[0]["group_id"], GID)

    async def test_identity_change_before_feedback_never_reports(self):
        fake, groups = Fake115(), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
        # 第 2 次秒传调用（提交 refA 的错误应答，115 判校验失败）后身份变化
        engine = make_engine(identity_flips_on_call(fake, groups, 2), groups)
        with self.assertRaises(rapid_receive.UserError):
            await upload(engine)
        self.assertEqual(groups.feedback, [])         # 绝不以新身份凭证举报
        self.assertEqual(len(groups.requests), 1)     # 也不再向下一个保种者发 challenge

    async def test_missing_matches_identity_fails_closed(self):
        fake, groups = Fake115(), FakeGroups([("refA", RIGHT)])
        groups.matches_identity = None
        with self.assertRaises(rapid_receive.UserError):
            await upload(make_engine(fake, groups))
        self.assertEqual(groups.requests, [])

    async def test_unchanged_identity_checked_before_every_challenge(self):
        fake, groups = Fake115(ranges=(RANGE, RANGE2)), FakeGroups([("refA", RIGHT)])
        status, _, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "success")
        self.assertEqual(len(groups.identity_checks), len(groups.requests))
        self.assertEqual(len(groups.requests), 2)


class BadSeederTests(unittest.IsolatedAsyncioTestCase):
    async def test_bad_seeder_is_reported_and_next_one_succeeds(self):
        fake, groups = Fake115(), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
        status, _, file_id = await upload(make_engine(fake, groups))
        self.assertEqual((status, file_id), ("success", "new-file"))
        self.assertEqual(groups.feedback, [(GID, PID, "refA")])
        self.assertEqual([r["avoid"] for r in groups.requests], [[], ["refA"]])
        self.assertEqual(groups.requests[0]["item_id"], "12")
        # 举报后从头重新握手：第二次握手的第一轮不带 sign_key
        self.assertEqual([c[0] for c in fake.calls], ["", "k1", "", "k2"])

    async def test_three_bad_seeders_fail_the_file_and_fourth_is_never_asked(self):
        fake = Fake115()
        groups = FakeGroups([("r1", WRONG), ("r2", WRONG), ("r3", WRONG), ("r4", RIGHT)])
        status, message, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "failed")
        self.assertIn("已换 3 个保种者", message)
        self.assertEqual([f[2] for f in groups.feedback], ["r1", "r2", "r3"])
        self.assertEqual(len(groups.requests), 3)
        self.assertEqual(groups.requests[-1]["avoid"], ["r1", "r2"])

    async def test_legit_multi_round_challenge_is_not_reported(self):
        fake, groups = Fake115(ranges=(RANGE, RANGE2)), FakeGroups([("refA", RIGHT)])
        status, _, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "success")
        self.assertEqual(groups.feedback, [])
        self.assertEqual([r["range"] for r in groups.requests], [RANGE, RANGE2])

    async def test_rechallenge_after_wrong_answer_is_not_reported(self):
        fake, groups = Fake115(on_wrong="rechallenge"), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
        status, message, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "failed")
        self.assertIn("超过 3 轮握手", message)
        self.assertEqual(groups.feedback, [])
        self.assertEqual(len(fake.calls), rapid_receive.MAX_ROUNDS)

    async def test_status1_after_group_answer_is_unavailable_not_reported(self):
        fake, groups = Fake115(on_wrong="unavailable"), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
        status, _, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "unavailable")
        self.assertEqual(groups.feedback, [])
        self.assertEqual(len(groups.requests), 1)

    async def test_confirmed_check_value_rejection_is_reported(self):
        # 2.11：status=0 且带明确的校验失败文案 → 换节点并举报
        fake, groups = Fake115(on_wrong="fail"), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
        status, _, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "success")
        self.assertEqual([f[2] for f in groups.feedback], ["refA"])
        self.assertEqual([r["avoid"] for r in groups.requests], [[], ["refA"]])

    async def test_unknown_115_failures_switch_seeder_without_reporting(self):
        # 2.11：status=9 / 缺 status 等未知失败：允许换下一个保种者重试，但绝不调用 challenge_feedback
        for mode in ("status9", "no_status"):
            with self.subTest(mode=mode):
                fake, groups = Fake115(on_wrong=mode), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
                status, _, _ = await upload(make_engine(fake, groups))
                self.assertEqual(status, "success")
                self.assertEqual(groups.feedback, [])
                self.assertEqual([r["avoid"] for r in groups.requests], [[], ["refA"]])

    async def test_unknown_failures_still_capped_at_max_bad_seeders(self):
        fake = Fake115(on_wrong="status9")
        groups = FakeGroups([("r1", WRONG), ("r2", WRONG), ("r3", WRONG), ("r4", RIGHT)])
        status, message, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "failed")
        self.assertIn("已换 3 个保种者", message)
        self.assertEqual(groups.feedback, [])
        self.assertEqual(len(groups.requests), 3)

    async def test_unreadable_or_incomplete_responses_are_not_reported(self):
        for mode in ("unparseable", "format", "params"):
            with self.subTest(mode=mode):
                fake, groups = Fake115(on_wrong=mode), FakeGroups([("refA", WRONG), ("refB", RIGHT)])
                status, message, _ = await upload(make_engine(fake, groups))
                self.assertEqual((status, message), ("failed", FAIL_MESSAGES[mode]))
                self.assertEqual(groups.feedback, [])
                self.assertEqual(len(groups.requests), 1)

    async def test_auth_expired_is_not_reported(self):
        fake, groups = Fake115(on_wrong="auth"), FakeGroups([("refA", WRONG)])
        with self.assertRaises(rapid_receive._AuthExpired):
            await upload(make_engine(fake, groups))
        self.assertEqual(groups.feedback, [])

    async def test_locally_answered_range_never_asks_or_blames_seeders(self):
        ok = Fake115(ranges=(FULL,))
        groups = FakeGroups([("refA", WRONG)])
        self.assertEqual((await upload(make_engine(ok, groups)))[0], "success")
        bad = Fake115(ranges=(FULL,), accept=set())
        status, message, _ = await upload(make_engine(bad, groups))
        self.assertEqual((status, message), ("failed", FAIL_MESSAGES["fail"]))
        self.assertEqual((groups.requests, groups.feedback), ([], []))

    def test_seeder_verdict_rules(self):
        """2.11：True = 确认的校验值拒绝（换节点 + 举报）；False = 其他 115 失败（只换节点）；
        None = 宿主本地参数 / 解析类失败（不换节点、不举报）。"""
        verdict = rapid_receive._Engine._seeder_verdict

        def res(code=None):
            return types.SimpleNamespace(code=code)

        # 明确确认：status=0 + 校验失败文案，或 status=0 + code 701
        self.assertIs(verdict(res(), FAIL_MESSAGES["fail"]), True)
        self.assertIs(verdict(res(701), "115 秒传失败(status=0): 未知错误"), True)
        self.assertIs(verdict(res("701"), "115 秒传失败(status=0): 未知错误"), True)
        # 未知 115 失败：只换节点，不举报
        self.assertIs(verdict(res(), FAIL_MESSAGES["status9"]), False)
        self.assertIs(verdict(res(), FAIL_MESSAGES["no_status"]), False)
        self.assertIs(verdict(res(), "115 秒传失败(status=0): 未知错误"), False)
        self.assertIs(verdict(res(990), "115 秒传失败(status=9): sha1 校验失败"), False)
        # 频控 / 容量 / 目录类失败即使带 701 或校验字样也不归咎于保种者
        for text in ("操作过于频繁，请稍后再试", "空间不足", "rate limit exceeded", "目录不存在",
                     "二次校验失败：请求过于频繁"):
            with self.subTest(text=text):
                self.assertIs(verdict(res(701), f"115 秒传失败(status=0): {text}"), False)
        # 宿主本地的参数 / 解析类失败
        for mode in ("unparseable", "format", "params"):
            self.assertIsNone(verdict(res(), FAIL_MESSAGES[mode]), mode)
        self.assertIsNone(verdict(res(), ""))

    def test_bare_keyword_substrings_are_not_check_value_rejections(self):
        """2.11：只出现裸 sign / check / sha1 子串的失败不能被认定为校验值拒绝（避免误举报诚实保种者）；
        明确的校验失败写法变体仍须被识别。"""
        verdict = rapid_receive._Engine._seeder_verdict
        res = types.SimpleNamespace(code=None)
        for text in ("check service unavailable", "signature server busy", "sha1 lookup timeout",
                     "please check network", "sign in required"):
            with self.subTest(text=text):
                self.assertIs(verdict(res, f"115 秒传失败(status=0): {text}"), False)
        for text in ("sign check failed", "sign_invalid", "SIGN-ERROR", "check mismatch",
                     "sha1 wrong", "校验不通过", "二次校验未通过，校验错误"):
            with self.subTest(text=text):
                self.assertIs(verdict(res, f"115 秒传失败(status=0): {text}"), True)


class GroupRelayErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_avoid_survives_a_network_restart(self):
        fake = Fake115()
        groups = FakeGroups([("refA", WRONG), ("refB", RIGHT)],
                            errors=[None, RelayError(503, "provider_busy", "")])
        with mock.patch.object(rapid_receive, "RESTART_DELAYS", (0, 0)):
            status, _, _ = await upload(make_engine(fake, groups))
        self.assertEqual(status, "success")
        self.assertEqual([f[2] for f in groups.feedback], ["refA"])
        self.assertEqual([r["avoid"] for r in groups.requests], [[], ["refA"], ["refA"]])

    async def test_seed_offline_marks_share_offline(self):
        groups = FakeGroups([])
        status, _, _ = await upload(make_engine(Fake115(), groups))
        self.assertEqual(status, "share_offline")
        self.assertEqual(groups.feedback, [])

    async def test_quota_and_membership_errors_fail_without_retry(self):
        for code, http in (("rate_limited", 429), ("invalid_member_secret", 403), ("member_kicked", 403)):
            with self.subTest(code=code):
                groups = FakeGroups([("refA", RIGHT)], errors=[RelayError(http, code, "")])
                with mock.patch.object(rapid_receive, "RESTART_DELAYS", (0, 0)):
                    status, _, _ = await upload(make_engine(Fake115(), groups))
                self.assertEqual(status, "failed")
                self.assertEqual(len(groups.requests), 1)

    async def test_busy_seeders_retry_then_give_up(self):
        busy = [RelayError(504, "challenge_timeout", "")] * 3
        groups = FakeGroups([("refA", RIGHT)], errors=busy)
        with mock.patch.object(rapid_receive, "RESTART_DELAYS", (0, 0)):
            status, message, _ = await upload(make_engine(Fake115(), groups))
        self.assertEqual(status, "failed")
        self.assertIn("重试 2 次后仍失败", message)
        self.assertEqual((len(groups.requests), groups.feedback), (3, []))

    async def test_missing_group_service_fails_clearly(self):
        status, message, _ = await upload(make_engine(Fake115(), None))
        self.assertEqual(status, "failed")
        self.assertIn("群组功能未启用", message)


if __name__ == "__main__":
    unittest.main()
