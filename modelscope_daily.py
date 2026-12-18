#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ModelScope（魔搭）国内版 / 国际版每日签到

签到方式：
  GET /api/v1/users/login/info，调用本身触发当日魔粒签到，重复调用幂等。

环境变量：
  MODELSCOPE_CN_TOKENS    国内版多账号，换行或 & 分隔：备注|ms-token
  MODELSCOPE_INTL_TOKENS  国际版多账号，换行或 & 分隔：备注|ms-token
  MODELSCOPE_CN_TOKEN     国内版单账号
  MODELSCOPE_INTL_TOKEN   国际版单账号
  MODELSCOPE_PROXY        代理
  MODELSCOPE_VERIFY_DELAY 国内站账单回读前的等待秒数（默认 2）
  MODELSCOPE_NO_NOTIFY=1  关闭推送

命令：
  python modelscope_daily.py
  python modelscope_daily.py --query
  python modelscope_daily.py --only 1
  python modelscope_daily.py --no-tasks   # 只签到，不跑魔粒任务中心
  python modelscope_daily.py --no-notify

依赖：requests
"""

import os
import re
import sys
import time

import requests
import urllib3

urllib3.disable_warnings()

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

REGIONS = {
    "cn": {
        "label": "国内版",
        "site": "https://modelscope.cn",
        "tokens_env": "MODELSCOPE_CN_TOKENS",
        "token_env": "MODELSCOPE_CN_TOKEN",
    },
    "intl": {
        "label": "国际版",
        "site": "https://www.modelscope.ai",
        "tokens_env": "MODELSCOPE_INTL_TOKENS",
        "token_env": "MODELSCOPE_INTL_TOKEN",
    },
}
LOGIN_INFO_PATH = "/api/v1/users/login/info"
BALANCE_PATH = "/openapi/v1/magicubes/balance"
TRANSACTIONS_PATH = "/openapi/v1/magicubes/transactions"
RATE_LIMIT_PATH = "/api/v1/inference/rate-limit"
EARN_RULES_PATH = "/openapi/v1/magicubes/earn/rules"
USER_INFO_PATH = "/api/v1/users/info"
DOLPHIN_MODELS_PATH = "/api/v1/dolphin/models"
HIGHLIGHTS_PATH = "/api/v1/users/homepage/highlights"
DAILY_RULES = ("daily_active", "aliyun_bindlogin")
# 魔粒任务中心里可由脚本自动完成的规则（其余见 SKIP_REASONS）
TASK_KEYS = (
    "interaction_like",
    "interaction_comment",
    "infocomplement_profile_experience",
    "infocomplement_profile_banner",
)
SKIP_REASONS = {
    "aliyun_bindlogin": "需要绑定阿里云账号，未自动完成",
    "infocomplement_email_verification": "需要邮箱验证码，未自动完成",
    "opensource_aigcworks_publish": "需要实际生成 AIGC 作品，未自动完成",
    "opensource_model_publish_aigc": "需要实际训练/发布 AIGC 模型，未自动完成",
}
PROFILE_BIO_TEXT = "关注开源模型与 AI 应用，持续学习与实践。"
COMMENT_TEXT = "感谢分享，模型效果不错，继续关注后续更新。"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class ModelScopeError(Exception):
    pass


class ModelScopeAuthError(ModelScopeError):
    """HTTP 401：令牌失效或站点不匹配。"""


class ModelScopeRiskControlError(ModelScopeError):
    """HTTP 403：魔搭风控拦截，不等同于登录失效。"""


def log(message):
    print(str(message), flush=True)


def first_text(record, keys):
    for key in keys:
        value = record.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def parse_accounts(env_name, single_env):
    accounts = []
    raw = os.getenv(env_name, "").strip()
    if raw:
        for line in re.split(r"[\r\n&]+", raw):
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                name, token = line.split("|", 1)
            else:
                name, token = "", line
            token = token.strip()
            if token:
                accounts.append(
                    {"name": name.strip() or ("账号%d" % (len(accounts) + 1)), "token": token}
                )
    if not accounts:
        token = os.getenv(single_env, "").strip()
        if token:
            accounts.append({"name": "账号1", "token": token})
    return accounts


def envelope_data(payload):
    if not isinstance(payload, dict):
        return {}
    value = payload.get("Data")
    if not isinstance(value, dict):
        value = payload.get("data")
    return value if isinstance(value, dict) else {}


def envelope_message(payload):
    if not isinstance(payload, dict):
        return ""
    return str(
        payload.get("Message")
        or payload.get("message")
        or payload.get("msg")
        or ""
    ).strip()


def envelope_ok(payload):
    if not isinstance(payload, dict):
        return False
    if "Success" in payload and isinstance(payload.get("Success"), bool):
        return payload["Success"]
    if "success" in payload and isinstance(payload.get("success"), bool):
        return payload["success"]
    code = payload.get("Code", payload.get("code"))
    if code is None:
        # 没有 ModelScope 信封（例如代理错误页、空响应）不能当成成功。
        return False
    try:
        return int(code) == 200
    except Exception:
        return False


def parse_token_and_csrf(raw):
    """从裸 token / Cookie 串里取出 m_session_id 与 csrf_token。"""
    value = str(raw or "").strip()
    if value.lower().startswith("cookie:"):
        value = value.split(":", 1)[1].strip()
    token = value
    csrf = ""
    if "m_session_id=" in value:
        parts = [part.strip() for part in value.split(";") if part.strip()]
        token = ""
        for part in parts:
            if part.lower().startswith("m_session_id="):
                token = part.split("=", 1)[1].strip().strip('"')
            elif part.lower().startswith("csrf_token="):
                csrf = part.split("=", 1)[1].strip().strip('"')
        if csrf:
            try:
                from urllib.parse import unquote
                csrf = unquote(csrf)
            except Exception:
                pass
    return token, csrf


def rule_remain(rule):
    scene = str((rule or {}).get("scene") or "").strip()
    total_cap = rule.get("total_cap")
    try:
        total_cap = int(total_cap) if total_cap is not None else 0
    except Exception:
        total_cap = 0
    if scene == "short_term" or total_cap == 0:
        try:
            return max(0, int(rule.get("today_remain") or 0))
        except Exception:
            return 0
    try:
        return max(0, total_cap - int(rule.get("total_earned") or 0))
    except Exception:
        return 0


def rule_completed(rule):
    scene = str((rule or {}).get("scene") or "").strip()
    total_cap = rule.get("total_cap")
    try:
        total_cap = int(total_cap) if total_cap is not None else 0
    except Exception:
        total_cap = 0
    if scene == "short_term":
        try:
            return int(rule.get("today_remain") or 0) == 0
        except Exception:
            return True
    try:
        return total_cap != 0 and total_cap == int(rule.get("total_earned") or 0)
    except Exception:
        return False


def rule_earned(rule):
    for key in ("earned_amount", "total_earned"):
        value = (rule or {}).get(key)
        if value is not None:
            try:
                return float(value)
            except Exception:
                continue
    return 0.0


def comment_jsonml(message):
    return [
        "root",
        {},
        [
            "p",
            {},
            ["span", {"data-type": "text"}, ["span", {"data-type": "leaf"}, message]],
        ],
    ]


def today_cn():
    """ModelScope 账单使用北京时间自然日，不依赖宿主机时区。"""
    return time.strftime("%Y-%m-%d", time.gmtime(time.time() + 8 * 3600))


def daily_records_for_day(records, day):
    result = []
    for record in records if isinstance(records, list) else []:
        if not isinstance(record, dict):
            continue
        if str(record.get("type") or "").upper() != "EARN":
            continue
        if str(record.get("gmt_created") or "")[:10] != day:
            continue
        if str(record.get("rule_key") or "").lower() not in DAILY_RULES:
            continue
        result.append(record)
    return result


class ModelScopeClient:
    def __init__(self, region, account):
        self.region = region
        self.config = REGIONS[region]
        self.name = account["name"]
        self.token, self.csrf = parse_token_and_csrf(account["token"])
        self.session = requests.Session()
        self.session.verify = False
        proxy = os.getenv("MODELSCOPE_PROXY", "").strip()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def headers(self):
        headers = {
            "Cookie": "m_session_id=" + self.token,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if self.csrf:
            headers["X-CSRF-TOKEN"] = self.csrf
        return headers

    def get(self, path, what):
        try:
            response = self.session.get(
                self.config["site"] + path,
                headers=self.headers(),
                timeout=30,
            )
        except Exception as exc:
            raise ModelScopeError("%s失败：%s" % (what, exc))
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if response.status_code == 401:
            raise ModelScopeAuthError(
                "%s：令牌失效或不属于%s站点（HTTP 401）"
                % (what, self.config["label"])
            )
        if response.status_code == 403:
            raise ModelScopeRiskControlError(
                "%s：被魔搭风控拒绝（HTTP 403），并非登录失效"
                % what
            )
        if response.status_code < 200 or response.status_code >= 300:
            raise ModelScopeError("%s失败 HTTP %s" % (what, response.status_code))
        return payload

    def login_info(self):
        return self.get(LOGIN_INFO_PATH, "每日签到")

    def balance(self):
        payload = self.get(BALANCE_PATH, "魔粒余额查询")
        if not envelope_ok(payload):
            raise ModelScopeError(
                "魔粒余额查询失败：%s" % (envelope_message(payload) or "上游返回失败")
            )
        data = payload.get("Data")
        if not isinstance(data, dict):
            data = payload.get("data")
        if not isinstance(data, dict):
            raise ModelScopeError("魔粒余额查询失败：响应缺少 data")
        available = data.get("available_balance")
        if available is None:
            raise ModelScopeError("魔粒余额查询失败：响应缺少 available_balance")
        return {
            "available": available,
            "total": data.get("total_balance"),
            "frozen": data.get("frozen_amount", 0),
        }

    def used_today(self):
        try:
            payload = self.get(RATE_LIMIT_PATH, "今日用量查询")
            if not envelope_ok(payload):
                return None
            value = envelope_data(payload).get("currentUsagePerDay")
            return value
        except Exception:
            return None

    def transactions(self):
        payload = self.get(
            TRANSACTIONS_PATH + "?page=1&page_size=50", "魔粒账单查询")
        if not envelope_ok(payload):
            raise ModelScopeError(
                "魔粒账单查询失败：%s"
                % (envelope_message(payload) or "上游返回失败"))
        data = envelope_data(payload)
        records = data.get("records")
        if records is None:
            return []
        if not isinstance(records, list):
            raise ModelScopeError("魔粒账单格式异常：records 不是列表")
        return records

    def daily_earn(self):
        return daily_records_for_day(self.transactions(), today_cn())

    def request_json(self, method, path, body=None):
        headers = self.headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        try:
            response = self.session.request(
                method,
                self.config["site"] + path,
                headers=headers,
                json=body if body is not None else None,
                timeout=30,
            )
        except Exception as exc:
            raise ModelScopeError("%s %s 请求失败：%s" % (method, path, exc))
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if response.status_code == 401:
            raise ModelScopeAuthError("令牌失效（HTTP 401）")
        if response.status_code == 403:
            raise ModelScopeRiskControlError("被魔搭风控拒绝（HTTP 403）")
        if response.status_code < 200 or response.status_code >= 300:
            raise ModelScopeError("HTTP %s" % response.status_code)
        return payload

    def earn_rules(self):
        payload = self.get(EARN_RULES_PATH, "魔粒任务列表查询")
        if not envelope_ok(payload):
            raise ModelScopeError(
                "魔粒任务列表查询失败：%s"
                % (envelope_message(payload) or "上游返回失败")
            )
        data = payload.get("data")
        if data is None:
            data = payload.get("Data")
        if isinstance(data, dict):
            data = data.get("rules")
        return data if isinstance(data, list) else []

    def user_info(self):
        payload = self.get(USER_INFO_PATH, "用户信息查询")
        if not envelope_ok(payload):
            return {}
        return envelope_data(payload)

    def public_models(self, page=1):
        payload = self.request_json(
            "PUT",
            DOLPHIN_MODELS_PATH,
            {
                "PageSize": 100,
                "PageNumber": page,
                "SortBy": "Default",
                "Target": "",
                "SingleCriterion": [],
                "Criterion": [],
            },
        )
        if not envelope_ok(payload):
            return []
        data = envelope_data(payload)
        models = (
            ((data.get("Model") or {}).get("Models"))
            if isinstance(data.get("Model"), dict)
            else None
        )
        if models is None:
            models = data.get("Models") or data.get("models") or []
        return models if isinstance(models, list) else []

    def star_model(self, path, name):
        from urllib.parse import quote

        payload = self.request_json(
            "PUT",
            "/api/v1/models/%s/%s/stars"
            % (quote(str(path), safe=""), quote(str(name), safe="")),
            {},
        )
        return envelope_ok(payload)

    def post_comment(self, path, name, text):
        from urllib.parse import quote
        import json

        payload = self.request_json(
            "POST",
            "/api/v1/models/%s/%s/comments"
            % (quote(str(path), safe=""), quote(str(name), safe="")),
            {
                "Content": json.dumps(comment_jsonml(text), ensure_ascii=False),
                "Images": [],
                "Tags": [],
                "RootID": None,
                "Parent": None,
            },
        )
        return envelope_ok(payload)

    def update_profile_bio(self):
        info = self.user_info()
        if not info:
            return {"status": "failed", "detail": "读取用户信息失败"}
        existing = str(info.get("description") or info.get("Description") or "").strip()
        if existing:
            return {"status": "already", "detail": "已有个人简介"}
        bio = os.getenv("MODELSCOPE_BIO_TEXT", "").strip() or PROFILE_BIO_TEXT
        body = {"description": bio}
        nick = first_text(info, ("user_nickname", "UserNickName", "nickname"))
        avatar = first_text(info, ("Avatar", "avatar"))
        email = first_text(info, ("email", "Email"))
        if nick:
            body["UserNickName"] = nick
        if avatar:
            body["avatar"] = avatar
        if email:
            body["email"] = email
        if isinstance(info.get("identity"), list):
            body["identity"] = info["identity"]
        payload = self.request_json("POST", USER_INFO_PATH, body)
        if not envelope_ok(payload):
            return {
                "status": "failed",
                "detail": envelope_message(payload) or "提交失败",
            }
        after = self.user_info()
        if str(after.get("description") or after.get("Description") or "").strip():
            return {"status": "done", "detail": "个人简介已保存"}
        return {"status": "unconfirmed", "detail": "提交成功但回读未看到简介"}

    def configure_profile_highlights(self, user_info, models):
        username = first_text(
            user_info or {}, ("user_name", "Name", "name", "UserName")
        )
        if not username:
            return {"status": "failed", "detail": "缺少用户名，无法读取主页精选"}
        payload = self.get(
            HIGHLIGHTS_PATH + "/" + username, "主页精选查询"
        )
        if envelope_ok(payload):
            data = payload.get("data", payload.get("Data"))
            items = data if isinstance(data, list) else (
                data.get("highlights") if isinstance(data, dict) else None
            )
            if isinstance(items, list) and items:
                return {"status": "already", "detail": "主页已有精选内容"}
        candidate = next(
            (
                m
                for m in models
                if isinstance(m, dict)
                and str(m.get("Path") or "").strip()
                and str(m.get("Name") or "").strip()
            ),
            None,
        )
        if candidate is None:
            return {"status": "skipped", "detail": "没有可用于精选的公开模型"}
        target = "%s/%s" % (
            str(candidate.get("Path")).strip(),
            str(candidate.get("Name")).strip(),
        )
        payload = self.request_json(
            "POST",
            HIGHLIGHTS_PATH,
            {"highlights": [{"HighlightType": 6, "TargetID": target}]},
        )
        if not envelope_ok(payload):
            return {
                "status": "failed",
                "detail": envelope_message(payload) or "保存失败",
            }
        return {"status": "done", "detail": "已添加主页精选 %s" % target}

    def run_task_center(self):
        """按 earn/rules 的剩余额度完成点赞、评论、简介、主页精选。"""
        actions = []
        try:
            rules = self.earn_rules()
        except ModelScopeAuthError:
            raise
        except Exception as exc:
            return {"actions": actions, "credit": 0,
                    "summary": "任务中心查询失败：%s" % str(exc)[:80]}
        before_earned = sum(rule_earned(rule) for rule in rules if isinstance(rule, dict))
        by_key = {
            str(rule.get("rule_key") or ""): rule
            for rule in rules
            if isinstance(rule, dict)
        }
        info = self.user_info() or {}
        username = first_text(info, ("user_name", "Name", "name", "UserName"))
        try:
            delay = max(0.0, float(os.getenv("MODELSCOPE_TASK_DELAY", "2")))
        except ValueError:
            delay = 2.0
        models = []

        def ensure_models():
            nonlocal models
            if not models:
                try:
                    models = self.public_models(1)
                except Exception:
                    models = []
            return models

        for key in TASK_KEYS:
            rule = by_key.get(key)
            if not isinstance(rule, dict):
                continue
            if rule_completed(rule) or rule_remain(rule) <= 0:
                actions.append({"key": key, "status": "already", "detail": "今日已完成"})
                continue
            if key == "interaction_like":
                try:
                    cap = int(rule.get("daily_cap") or 10)
                except Exception:
                    cap = 10
                want = min(rule_remain(rule), cap, 10)
                pool = [
                    m for m in ensure_models()
                    if isinstance(m, dict)
                    and not m.get("AlreadyStar")
                    and str(m.get("Path") or "").strip()
                    and str(m.get("Name") or "").strip()
                    and str(m.get("Path")) != username
                    and str(m.get("CreatedBy")) != username
                ]
                ok_count = 0
                last_error = ""
                for index, model in enumerate(pool[:want]):
                    try:
                        if self.star_model(model.get("Path"), model.get("Name")):
                            ok_count += 1
                        else:
                            last_error = "上游返回失败"
                    except Exception as exc:
                        last_error = str(exc)[:80]
                    if index + 1 < want and delay:
                        time.sleep(delay)
                actions.append({
                    "key": key,
                    "status": "done" if ok_count >= want else ("partial" if ok_count else "failed"),
                    "detail": ("点赞 %d/%d" % (ok_count, want)) if ok_count else (last_error or "没有可点赞的新模型"),
                })
                continue
            if key == "interaction_comment":
                want = min(rule_remain(rule), 2)
                text = os.getenv("MODELSCOPE_COMMENT_TEXT", "").strip() or COMMENT_TEXT
                pool = [
                    m for m in ensure_models()
                    if isinstance(m, dict)
                    and str(m.get("Path") or "").strip()
                    and str(m.get("Name") or "").strip()
                    and str(m.get("Path")) != username
                    and str(m.get("CreatedBy")) != username
                ]
                ok_count = 0
                last_error = ""
                for index, model in enumerate(pool[:want]):
                    try:
                        if self.post_comment(model.get("Path"), model.get("Name"), text):
                            ok_count += 1
                        else:
                            last_error = "上游返回失败"
                    except Exception as exc:
                        last_error = str(exc)[:80]
                    if index + 1 < want and delay:
                        time.sleep(delay)
                actions.append({
                    "key": key,
                    "status": "done" if ok_count >= want else ("partial" if ok_count else "failed"),
                    "detail": ("评论 %d/%d" % (ok_count, want)) if ok_count else (last_error or "没有可评论的模型"),
                })
                continue
            if key == "infocomplement_profile_experience":
                try:
                    actions.append({"key": key, **self.update_profile_bio()})
                except Exception as exc:
                    actions.append({"key": key, "status": "failed", "detail": str(exc)[:80]})
                continue
            if key == "infocomplement_profile_banner":
                try:
                    actions.append({
                        "key": key,
                        **self.configure_profile_highlights(info, ensure_models()),
                    })
                except Exception as exc:
                    actions.append({"key": key, "status": "failed", "detail": str(exc)[:80]})
                continue

        for rule in rules:
            if not isinstance(rule, dict):
                continue
            key = str(rule.get("rule_key") or "")
            if not key or key in TASK_KEYS:
                continue
            if key in SKIP_REASONS:
                actions.append({"key": key, "status": "skipped", "detail": SKIP_REASONS[key]})
            elif "influence" in key or "invitation" in key:
                actions.append({"key": key, "status": "skipped", "detail": "被动/邀请类任务，未自动完成"})

        after_earned = before_earned
        try:
            after_rules = self.earn_rules()
            after_earned = sum(rule_earned(rule) for rule in after_rules if isinstance(rule, dict))
        except Exception:
            pass
        credit = max(0, after_earned - before_earned)
        done = [a for a in actions if a.get("status") == "done"]
        already = [a for a in actions if a.get("status") == "already"]
        parts = []
        if done:
            parts.append("、".join("%s:%s" % (a["key"], a["detail"]) for a in done))
        if already:
            parts.append("已完成 %d 项" % len(already))
        if not parts:
            parts.append("暂无可自动完成的任务")
        summary = "任务中心：%s%s" % (
            "；".join(parts),
            ("（+%d 魔粒）" % int(credit)) if credit else "",
        )
        return {"actions": actions, "credit": credit, "summary": summary}

    def run(self, query_only=False):
        before = []
        before_error = ""
        if self.region == "cn":
            try:
                before = self.daily_earn()
            except Exception as exc:
                before_error = str(exc)[:120]

        payload = self.login_info()
        if not envelope_ok(payload):
            raise ModelScopeError(
                "每日签到失败：%s" % (envelope_message(payload) or "上游返回失败")
            )
        identity = envelope_data(payload)
        display = first_text(
            identity, ("NickName", "Name", "nickname", "name", "HavanaId")
        )
        parts = []
        confirmed = True
        if self.region == "cn":
            daily = list(before)
            after_error = ""
            if not daily:
                try:
                    daily = self.daily_earn()
                    if not daily:
                        try:
                            delay = max(
                                0, int(os.getenv("MODELSCOPE_VERIFY_DELAY", "2")))
                        except ValueError:
                            delay = 2
                        if delay:
                            time.sleep(delay)
                        daily = self.daily_earn()
                except Exception as exc:
                    after_error = str(exc)[:120]
            credit = sum(
                float(record.get("total_amount") or 0)
                for record in daily
                if isinstance(record, dict)
            )
            if daily:
                titles = [
                    str(record.get("title") or record.get("rule_key") or "").strip()
                    for record in daily if isinstance(record, dict)
                ]
                titles = [title for title in titles if title]
                label = "今日已领取" if before else "签到到账"
                parts.append("%s %s 魔粒%s" % (
                    label, int(credit) if credit == int(credit) else credit,
                    "（%s）" % " + ".join(titles) if titles else ""))
            else:
                confirmed = False
                why = after_error or before_error
                parts.append(
                    "登录已触达，但今日未查到到账记录%s"
                    % ("（账单查询失败：%s）" % why if why else
                       "（账号可能不在活动范围）"))
        elif query_only:
            parts.append("登录态有效")
        else:
            parts.append("每日签到已触发（国际站无账单回读）")
        if (
            self.region == "cn"
            and not query_only
            and os.getenv("MODELSCOPE_TASKS", "1").strip() != "0"
            and hasattr(self, "session")
            and confirmed
        ):
            try:
                task = self.run_task_center()
                parts.append(task.get("summary") or "任务中心：无结果")
            except ModelScopeAuthError:
                parts.append("任务中心：登录态失效")
            except Exception as exc:
                parts.append("任务中心异常：%s" % str(exc)[:80])
        if display:
            parts.append(display)
        try:
            wallet = self.balance()
            parts.append("可用魔粒 %s" % wallet["available"])
            if wallet["total"] is not None:
                parts.append("总计 %s" % wallet["total"])
        except Exception as exc:
            parts.append("余额查询失败：%s" % str(exc)[:80])
        used = self.used_today()
        if used is not None:
            parts.append("今日已用 %s 次" % used)
        return confirmed, "；".join(parts)


def post_json(url, payload):
    try:
        response = requests.post(url, json=payload, timeout=15, verify=False)
        response.raise_for_status()
        return True
    except Exception as exc:
        log("推送失败：%s" % exc)
        return False


def notify(text, title="ModelScope 每日签到"):
    if os.getenv("MODELSCOPE_NO_NOTIFY", "").strip() == "1":
        return
    content = text[:1800]
    token = os.getenv("PLUSPLUS_TOKEN", "").strip()
    if token:
        post_json(
            "https://www.pushplus.plus/send",
            {"token": token, "title": title, "content": content, "template": "txt"},
        )
    bark = os.getenv("BARK_URL", "").strip()
    if bark:
        post_json(
            bark.rstrip("/") + "/" + requests.utils.quote(title, safe=""),
            {"body": content},
        )
    wecom = os.getenv("WECOM_WEBHOOK", "").strip() or os.getenv("QYWX_TOKEN", "").strip()
    if wecom:
        if "key=" not in wecom and "/send?" not in wecom:
            wecom = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=" + wecom
        post_json(wecom, {"msgtype": "text", "text": {"content": title + "\n" + content}})
    ding = os.getenv("DINGTALK_WEBHOOK", "").strip()
    if ding:
        post_json(ding, {"msgtype": "text", "text": {"content": title + "\n" + content}})


def main():
    only = ""
    query_only = False
    no_notify = os.getenv("MODELSCOPE_NO_NOTIFY", "").strip() == "1"
    args = sys.argv[1:]
    for index, arg in enumerate(args):
        if arg == "--only" and index + 1 < len(args):
            only = args[index + 1]
        elif arg == "--query":
            query_only = True
        elif arg == "--no-tasks":
            os.environ["MODELSCOPE_TASKS"] = "0"
        elif arg == "--no-notify":
            no_notify = True

    jobs = []
    for region in ("cn", "intl"):
        config = REGIONS[region]
        for account in parse_accounts(config["tokens_env"], config["token_env"]):
            jobs.append((region, account))
    if not jobs:
        log("未配置 MODELSCOPE_CN_TOKENS 或 MODELSCOPE_INTL_TOKENS。")
        return 1

    lines = []
    succeeded = 0
    selected = 0
    for index, (region, account) in enumerate(jobs, 1):
        if only and str(index) != str(only):
            continue
        selected += 1
        client = ModelScopeClient(region, account)
        label = "%s/%s" % (client.config["label"], client.name)
        try:
            confirmed, message = client.run(query_only=query_only)
            if confirmed:
                succeeded += 1
                line = "成功 %s：%s" % (label, message)
            else:
                line = "未确认 %s：%s" % (label, message)
        except Exception as exc:
            line = "失败 %s：%s" % (label, str(exc)[:240])
        lines.append(line)
        log(line)
        if index < len(jobs):
            time.sleep(1.0)
    if selected == 0:
        log("没有匹配的账号")
        return 1
    summary = "\n".join(lines)
    log("\n===== ModelScope 签到汇总 =====\n" + summary)
    if not no_notify:
        notify(summary)
    return 0 if succeeded else 1


if __name__ == "__main__":
    sys.exit(main())
