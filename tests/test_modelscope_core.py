import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch


SOURCE_PATH = Path(__file__).resolve().parents[1] / "modelscope_daily.py"
SPEC = importlib.util.spec_from_file_location("modelscope_daily", SOURCE_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self.payload = payload

    def json(self):
        return self.payload


class StubClient(MODULE.ModelScopeClient):
    def __init__(self, region, daily_sequence=None, login_payload=None):
        self.region = region
        self.config = MODULE.REGIONS[region]
        self.name = "测试账号"
        self.daily_sequence = list(daily_sequence or [])
        self.login_payload = login_payload or {
            "success": True,
            "data": {"NickName": "单走一个6"},
        }

    def login_info(self):
        return self.login_payload

    def daily_earn(self):
        return self.daily_sequence.pop(0) if self.daily_sequence else []

    def balance(self):
        return {"available": 250, "total": 250, "frozen": 0}

    def used_today(self):
        return None


class ModelScopeCoreTests(unittest.TestCase):
    def setUp(self):
        self.old_delay = os.environ.get("MODELSCOPE_VERIFY_DELAY")
        os.environ["MODELSCOPE_VERIFY_DELAY"] = "0"

    def tearDown(self):
        if self.old_delay is None:
            os.environ.pop("MODELSCOPE_VERIFY_DELAY", None)
        else:
            os.environ["MODELSCOPE_VERIFY_DELAY"] = self.old_delay

    def test_daily_records_filter_rule_type_and_server_day(self):
        records = [
            {"type": "EARN", "gmt_created": "2026-10-23 10:00:00",
             "rule_key": "daily_active", "total_amount": 200},
            {"type": "EARN", "gmt_created": "2026-10-23 10:01:00",
             "rule_key": "aliyun_bindlogin", "total_amount": 50},
            {"type": "EARN", "gmt_created": "2026-10-22 10:00:00",
             "rule_key": "daily_active", "total_amount": 200},
            {"type": "SPEND_CONFIRM", "gmt_created": "2026-10-23 10:02:00",
             "rule_key": "daily_active", "total_amount": 20},
            {"type": "EARN", "gmt_created": "2026-10-23 10:03:00",
             "rule_key": "other", "total_amount": 999},
        ]
        selected = MODULE.daily_records_for_day(records, "2026-10-23")
        self.assertEqual(2, len(selected))
        self.assertEqual(250, sum(row["total_amount"] for row in selected))

    def test_cn_run_confirms_from_transaction_ledger(self):
        client = StubClient("cn", daily_sequence=[
            [],
            [{"type": "EARN", "gmt_created": MODULE.today_cn(),
              "rule_key": "daily_active", "total_amount": 200,
              "title": "注册并登录"}],
        ])
        confirmed, message = client.run()
        self.assertTrue(confirmed)
        self.assertIn("签到到账 200 魔粒", message)
        self.assertIn("注册并登录", message)

    def test_cn_run_does_not_claim_success_without_ledger_record(self):
        client = StubClient("cn", daily_sequence=[[], [], []])
        confirmed, message = client.run()
        self.assertFalse(confirmed)
        self.assertIn("未查到到账记录", message)

    def test_intl_run_keeps_login_only_confirmation(self):
        client = StubClient("intl", login_payload={
            "success": True,
            "data": {"NickName": "国际账号"},
        })
        confirmed, message = client.run()
        self.assertTrue(confirmed)
        self.assertIn("国际站无账单回读", message)

    def test_http_401_is_auth_failure(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client.session, "get", return_value=FakeResponse(401, {})):
            with self.assertRaises(MODULE.ModelScopeAuthError) as caught:
                client.get("/api/v1/users/login/info", "每日签到")
        self.assertIn("HTTP 401", str(caught.exception))
        self.assertIn("令牌失效", str(caught.exception))

    def test_http_403_is_risk_control_not_login_death(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client.session, "get", return_value=FakeResponse(403, {})):
            with self.assertRaises(MODULE.ModelScopeRiskControlError) as caught:
                client.get("/api/v1/users/login/info", "每日签到")
        message = str(caught.exception)
        self.assertIn("HTTP 403", message)
        self.assertIn("风控", message)
        self.assertNotIn("令牌失效", message)

    def test_balance_missing_data_is_an_error_not_zero(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client, "get", return_value={"success": True}):
            with self.assertRaises(MODULE.ModelScopeError) as caught:
                client.balance()
        self.assertIn("缺少 data", str(caught.exception))

    def test_balance_non_envelope_is_an_error(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client, "get", return_value={"unexpected": "proxy page"}):
            with self.assertRaises(MODULE.ModelScopeError) as caught:
                client.balance()
        self.assertIn("上游返回失败", str(caught.exception))

    def test_balance_non_dict_json_is_an_error(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client, "get", return_value=[]):
            with self.assertRaises(MODULE.ModelScopeError) as caught:
                client.balance()
        self.assertIn("上游返回失败", str(caught.exception))

    def test_balance_zero_is_still_a_valid_balance(self):
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client, "get", return_value={
            "success": True,
            "data": {"available_balance": 0, "total_balance": 0, "frozen_amount": 0},
        }):
            wallet = client.balance()
        self.assertEqual(0, wallet["available"])
        self.assertEqual(0, wallet["total"])

    def test_transactions_readback_is_preserved(self):
        records = [
            {"type": "EARN", "gmt_created": "2026-10-27 09:00:00",
             "rule_key": "daily_active", "total_amount": 200},
        ]
        client = MODULE.ModelScopeClient("cn", {"name": "测试账号", "token": "ms-test"})
        with patch.object(client, "get", return_value={
            "success": True,
            "data": {"records": records},
        }):
            self.assertEqual(records, client.transactions())


class TaskCenterClient(MODULE.ModelScopeClient):
    def __init__(self):
        self.region = "cn"
        self.config = MODULE.REGIONS["cn"]
        self.name = "测试账号"
        self.token = "ms-test"
        self.csrf = "csrf-1"
        self.session = object()
        self.rules_calls = 0
        self.starred = []
        self.commented = []
        self.bio_calls = 0
        self.highlight_calls = 0

    def earn_rules(self):
        self.rules_calls += 1
        done = self.rules_calls > 1
        return [
            {
                "rule_key": "interaction_like",
                "scene": "short_term",
                "today_remain": 0 if done else 2,
                "daily_cap": 10,
                "earned_amount": 4 if done else 0,
            },
            {
                "rule_key": "interaction_comment",
                "scene": "short_term",
                "today_remain": 0 if done else 1,
                "daily_cap": 2,
                "earned_amount": 5 if done else 0,
            },
            {
                "rule_key": "infocomplement_profile_experience",
                "scene": "long_term",
                "total_cap": 1,
                "total_earned": 1 if done else 0,
                "earned_amount": 50 if done else 0,
            },
            {
                "rule_key": "infocomplement_profile_banner",
                "scene": "long_term",
                "total_cap": 1,
                "total_earned": 1 if done else 0,
                "earned_amount": 50 if done else 0,
            },
            {
                "rule_key": "infocomplement_email_verification",
                "scene": "long_term",
                "total_cap": 1,
                "total_earned": 0,
                "earned_amount": 0,
            },
        ]

    def user_info(self):
        return {"user_name": "tester", "description": ""}

    def public_models(self, page=1):
        return [
            {"Path": "other", "Name": "m1", "AlreadyStar": False},
            {"Path": "other", "Name": "m2", "AlreadyStar": False},
        ]

    def star_model(self, path, name):
        self.starred.append((path, name))
        return True

    def post_comment(self, path, name, text):
        self.commented.append((path, name, text))
        return True

    def update_profile_bio(self):
        self.bio_calls += 1
        return {"status": "done", "detail": "个人简介已保存"}

    def configure_profile_highlights(self, user_info, models):
        self.highlight_calls += 1
        return {"status": "done", "detail": "已添加主页精选 other/m1"}


class ModelScopeTaskCenterTests(unittest.TestCase):
    def setUp(self):
        self.old_delay = os.environ.get("MODELSCOPE_TASK_DELAY")
        os.environ["MODELSCOPE_TASK_DELAY"] = "0"

    def tearDown(self):
        if self.old_delay is None:
            os.environ.pop("MODELSCOPE_TASK_DELAY", None)
        else:
            os.environ["MODELSCOPE_TASK_DELAY"] = self.old_delay

    def test_parse_token_and_csrf_from_cookie(self):
        token, csrf = MODULE.parse_token_and_csrf(
            "m_session_id=abc; csrf_token=tok%2B1; other=1"
        )
        self.assertEqual("abc", token)
        self.assertEqual("tok+1", csrf)
        token2, csrf2 = MODULE.parse_token_and_csrf("ms-raw")
        self.assertEqual("ms-raw", token2)
        self.assertEqual("", csrf2)

    def test_rule_remain_and_completed(self):
        short = {"scene": "short_term", "today_remain": 3}
        self.assertEqual(3, MODULE.rule_remain(short))
        self.assertFalse(MODULE.rule_completed(short))
        long_rule = {"scene": "long_term", "total_cap": 1, "total_earned": 1}
        self.assertEqual(0, MODULE.rule_remain(long_rule))
        self.assertTrue(MODULE.rule_completed(long_rule))

    def test_task_center_runs_like_comment_profile_and_highlights(self):
        client = TaskCenterClient()
        result = client.run_task_center()
        self.assertEqual(2, len(client.starred))
        self.assertEqual(1, len(client.commented))
        self.assertEqual(1, client.bio_calls)
        self.assertEqual(1, client.highlight_calls)
        self.assertEqual(109, result["credit"])
        self.assertIn("点赞 2/2", result["summary"])
        self.assertIn("评论 1/1", result["summary"])
        self.assertIn("+109 魔粒", result["summary"])
        skipped = [a for a in result["actions"] if a["key"] == "infocomplement_email_verification"]
        self.assertEqual("skipped", skipped[0]["status"])

    def test_run_appends_task_center_summary(self):
        client = StubClient("cn", daily_sequence=[
            [],
            [{"type": "EARN", "gmt_created": MODULE.today_cn(),
              "rule_key": "daily_active", "total_amount": 200,
              "title": "注册并登录"}],
        ])
        client.session = object()

        def fake_task_center():
            return {"actions": [], "credit": 0, "summary": "任务中心：点赞 2/2（+4 魔粒）"}

        client.run_task_center = fake_task_center
        confirmed, message = client.run()
        self.assertTrue(confirmed)
        self.assertIn("签到到账 200 魔粒", message)
        self.assertIn("任务中心：点赞 2/2", message)


if __name__ == "__main__":
    unittest.main()
