import json
import os
import re
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def _session() -> requests.Session:
    """带自动重试的 requests Session"""
    s = requests.Session()
    retry = Retry(total=2, backoff_factor=1, status_forcelist=(500, 502, 503, 504))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


def _restore_wechat_window() -> bool:
    """把微信主窗口从最小化/隐藏状态拉出来（wxauto4 找不到最小化的窗口）
    返回是否成功找到并 Restore 了微信窗口"""
    try:
        import win32gui
        import win32con
    except ImportError:
        return False
    matches = []
    def cb(hwnd, _):
        title = win32gui.GetWindowText(hwnd)
        cls = win32gui.GetClassName(hwnd)
        # 微信 4.0: class=Qt51514QWindowIcon + title=微信/Weixin
        # 微信 3.9: class=WeChatMainWndForPC + title=微信
        is_wx4 = 'Qt51514' in cls and ('微信' in title or title in ('Weixin', 'WeChat'))
        is_wx39 = 'WeChatMainWndForPC' in cls
        if is_wx4 or is_wx39:
            matches.append((hwnd, title, cls))
    try:
        win32gui.EnumWindows(cb, None)
    except Exception:
        return False
    if not matches:
        return False
    # 优先选最小化的那个（iconic=True），其次选 visible=True 的
    matches.sort(key=lambda m: (not win32gui.IsIconic(m[0]), not win32gui.IsWindowVisible(m[0])))
    hwnd, title, cls = matches[0]
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            time.sleep(0.5)
        elif not win32gui.IsWindowVisible(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
            time.sleep(0.5)
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.3)
        print(f"  已 Restore 微信窗口: class='{cls}' title='{title}'")
        return True
    except Exception as e:
        print(f"  [警告] Restore 微信窗口失败: {e}")
        return False

# 自动选微信自动化模块：先试 wxauto4（微信4.x），失败回退 wxauto（微信3.9.x）
# 打包时只含其中一个模块，所以两个 exe 各自只会命中对应的 import
try:
    from wxauto4 import WeChat
    _WX_VER = "4.0"
except ImportError:
    from wxauto import WeChat
    _WX_VER = "3.9"


# ---------- emoji 兼容 ----------
def _strip_emoji(name: str) -> str:
    """去掉非 BMP 字符（emoji），保留中文/ASCII/标点。
    微信搜索框接收完整 emoji 时会把 emoji 转成私用区，导致 wxauto 搜索路径整体失效。
    去掉 emoji 再搜就能正常命中，然后用 Regex 模糊匹配找回完整名字。"""
    return "".join(c for c in name if ord(c) <= 0xFFFF)


def _chat_with_smart(wx: WeChat, name: str, timeout: int = 5):
    """wxauto ChatWith 的 emoji 安全版：
    标准 wxauto ChatWith 会先检查 GetSessionList（命中则直接返回，emoji 正常），
    未命中才走搜索框路径（此时完整 emoji 会炸）。
    这里在搜索框路径自动降级：用去掉 emoji 的名字搜 → 用 Regex 匹配完整名字。"""
    # 让 wxauto 先走自己的流程
    result = wx.ChatWith(name, timeout=timeout)
    if result:
        return result
    # wxauto 走搜索框路径返回 False 了？如果 name 含 emoji，我们自己搜
    if any(ord(c) > 0xFFFF for c in name):
        stripped = _strip_emoji(name)
        if stripped and stripped != name:
            return _search_via_stripped(wx, stripped, name, timeout)
    return False


def _search_via_stripped(wx: WeChat, stripped: str, original: str, timeout: int):
    """用去掉 emoji 的名字做搜索词，然后在搜索结果里模糊匹配找回完整名字"""
    # 先把微信窗口切到前台 + 一个已知存在的会话（避免前一次搜索状态污染）
    try:
        wx.ChatWith("文件传输助手")
    except Exception:
        pass
    wx.UiaAPI.SendKeys("{Ctrl}f", waitTime=1)
    wx.B_Search.SendKeys(stripped, waitTime=2)
    try:
        search_root = wx.SessionBox.GetChildren()[1].GetChildren()[1].GetFirstChildControl()
        # wxauto 内部用的判断：有没有 "联系人" 或 "群聊" 分组标签
        if search_root.PaneControl(searchDepth=1).TextControl(RegexName="联系人|群聊").Exists(0.1):
            target = search_root.Control(RegexName=f".*{re.escape(stripped)}.*")
            if target.Exists(timeout):
                chatname = target.Name
                target.Click(simulateMove=False)
                return chatname
    except Exception:
        pass
    finally:
        wx.UiaAPI.SendKeys("{Esc}", waitTime=0.5)
    return False

# ====================== 配置区 ======================
# 默认联系人列表，逗号分隔，可支持多个（如 "文件传输助手,张三,工作群"）
CONTACTS = ["文件传输助手"]
SEND_INTERVAL = 5
LOOP_INTERVAL = 5   # 分钟，持续模式每隔多久拉一次群消息
SENT_RECORD_FILE = "已发送记录.txt"
TOKEN_FILE = "token.json"
# ===================================================

# ---------- 域名 ----------
SPBP_HOST = "https://spbp.maishou88.com"
MSAPI_HOST = "https://msapi.maishou88.com"

# ---------- 固定请求头 ----------
COMMON_HEADERS_BASE = {
    "clientAdd": "lsII1AXmYoapUbyWxXgx6w==",
    "os": "1",
    "version": "4.1.2",
    "systemVersion": "16",
    "model": "PJD110",
    "brand": "OnePlus",
    "pati": "776f030099419e0aa8d284321744af90",
    "User-Agent": "okhttp/4.9.0",
    "Accept-Encoding": "gzip",
}

BASE_URL = "https://msapi.maishou88.com"
APP_URL = "https://appapi.maishou88.com"


def base_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def token_path() -> str:
    return os.path.join(base_dir(), TOKEN_FILE)


def sent_record_path() -> str:
    return os.path.join(base_dir(), SENT_RECORD_FILE)


# ---------- 持久化 ----------
def load_token() -> dict:
    """读取 token.json，返回 {"token": "...", "openid": "..."}，读不到返回 {}"""
    p = token_path()
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            t = json.load(f)
        if t.get("token") and t.get("openid"):
            return t
    except Exception:
        pass
    return {}


def save_token(token: str, openid: str) -> None:
    with open(token_path(), "w", encoding="utf-8") as f:
        json.dump({"token": token, "openid": openid, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")}, f, ensure_ascii=False, indent=2)


def clear_token() -> None:
    p = token_path()
    if os.path.exists(p):
        try: os.remove(p)
        except Exception: pass


def load_sent_ids() -> set:
    p = sent_record_path()
    if not os.path.exists(p):
        return set()
    try:
        with open(p, encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except Exception:
        return set()


def append_sent_id(goods_id: str) -> None:
    with open(sent_record_path(), "a", encoding="utf-8") as f:
        f.write(goods_id + "\n")


# ---------- 登录流程 ----------
def send_sms(mobile: str) -> bool:
    """发送验证码，成功返回 True"""
    headers = {
        **COMMON_HEADERS_BASE,
        "Host": "msapi.maishou88.com",
        "requestTraceId": str(uuid.uuid4()),
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": "",
        "openid": "",
    }
    try:
        r = _session().post(f"{BASE_URL}/api/v1/send/loginSms",
            data={"area": "86", "mobile": mobile}, headers=headers, timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误：{e}")
        return False
    except Exception as e:
        print(f"  请求异常：{e}")
        return False
    if d.get("code") == 200:
        print("  验证码已发送，请查收短信")
        return True
    print(f"  验证码发送失败：{d.get('message')}")
    return False


def sms_login(mobile: str, code: str) -> dict:
    """验证码登录，返回 {"token": "...", "openid": "..."} 或 {}"""
    headers = {
        **COMMON_HEADERS_BASE,
        "Host": "msapi.maishou88.com",
        "requestTraceId": str(uuid.uuid4()),
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": "",
        "openid": "",
    }
    try:
        r = _session().post(f"{BASE_URL}/api/v1/auth/smsLogin",
            data={"area": "86", "code": code, "mobile": mobile,
                  "wxUid": "", "tbUid": "", "mtUid": ""},
            headers=headers, timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误：{e}")
        return {}
    except Exception as e:
        print(f"  请求异常：{e}")
        return {}
    if d.get("code") != 200:
        print(f"  登录失败：{d.get('message')}")
        return {}
    data = d.get("data") or {}
    token = data.get("accessToken", "")
    openid = data.get("openId", "")
    if token and openid:
        return {"token": token, "openid": openid}
    print("  登录返回里没找到 token/openid")
    return {}


def do_login_interactive() -> dict:
    """完整的交互式登录：手机号 -> 验证码 -> 登录 -> 持久化"""
    print("\n--- 需要登录 maishou88 ---")
    while True:
        mobile = input("请输入手机号: ").strip()
        if not mobile or not mobile.isdigit():
            print("  手机号无效，请重新输入")
            continue
        if send_sms(mobile):
            break
    while True:
        code = input("请输入短信验证码: ").strip()
        if not code or not code.isdigit():
            print("  验证码无效，请重新输入")
            continue
        result = sms_login(mobile, code)
        if result:
            save_token(result["token"], result["openid"])
            print("  登录成功，token 已保存")
            return result
        # 登录失败：让用户可以重发验证码或换号
        choice = input("  输入 1=重新输验证码  2=换手机号  0=退出: ").strip()
        if choice == "0":
            return {}
        elif choice == "2":
            mobile = input("请输入手机号: ").strip()
            send_sms(mobile)


def get_auth() -> dict:
    """拿到可用的 token/openid，没有就走登录流程"""
    t = load_token()
    if t:
        return t
    return do_login_interactive()


# ---------- 带鉴权的通用请求头 ----------
def build_headers(host: str, auth: dict) -> dict:
    return {
        **COMMON_HEADERS_BASE,
        "Host": host,
        "requestTraceId": str(uuid.uuid4()),
        "Content-Type": "application/x-www-form-urlencoded",
        "Authorization": auth["token"],
        "openid": auth["openid"],
    }


# ---------- spbp 专用请求头 ----------
def build_spbp_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Linux; Android 16; PJD110 Build/BP2A.250605.015; wv) AppleWebKit/537.36",
        "X-Requested-With": "com.d2956987215.mow",
        "Origin": "https://spbp1.taobaoketool.com",
        "Referer": "https://spbp1.taobaoketool.com/",
    }


def build_msapi_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Linux; Android 16; PJD110 Build/BP2A.250605.015; wv) AppleWebKit/537.36",
        "Origin": "https://h5.maishou88.com",
        "Referer": "https://h5.maishou88.com/",
    }


def _spbp_body(auth: dict, **extra) -> dict:
    """spbp/msapi 接口统一的 body 基底：需要同时带 token + openid + openId"""
    base = {
        "appId": 1,
        "openid": auth["openid"],
        "openId": auth["openid"],
        "token": auth["token"],
    }
    base.update(extra)
    return base


def _check_relogin(d: dict) -> bool:
    """判断接口返回是否需要重新登录"""
    msg = (d.get("message") or "").lower()
    code = d.get("code")
    return code in (401, 403) or ("token" in msg) or ("登录" in msg)


# ---------- 群聊源头接口 ----------
def fetch_cr_list(auth: dict) -> tuple:
    """拉群聊源头列表，返回 (items, need_relogin)
    每项: {"crId": int, "crName": str, "crPic": str, ...}"""
    body = _spbp_body(auth, spbb="1")
    try:
        r = _session().post(f"{SPBP_HOST}/api/v1/source/chatRoom/crGroup",
                          json=body, headers=build_spbp_headers(), timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误（拉群列表）：{e}")
        return [], False
    except Exception as e:
        print(f"  请求异常（拉群列表）：{e}")
        return [], False
    if _check_relogin(d):
        return [], True
    if d.get("code") != 200:
        raise RuntimeError(f"crGroup 接口异常: code={d.get('code')}, msg={d.get('message')}")
    return (d.get("data") or []), False


def fetch_preview(auth: dict, cr_id: int, last_id: int = 0) -> tuple:
    """拉群聊消息预览，返回 (rows, need_relogin)
    rows 里每条带 msgType: 1=文本 3=图片, content 对图片是 URL, 对文本是完整文案"""
    body = _spbp_body(auth, sourceChatRoomId=str(cr_id), lastId=last_id)
    try:
        r = _session().post(f"{SPBP_HOST}/api/v1/source/chatRoom/preview",
                          json=body, headers=build_spbp_headers(), timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误（拉群消息）：{e}")
        return [], False
    except Exception as e:
        print(f"  请求异常（拉群消息）：{e}")
        return [], False
    if _check_relogin(d):
        return [], True
    if d.get("code") != 200:
        raise RuntimeError(f"preview 接口异常: code={d.get('code')}, msg={d.get('message')}")
    data = d.get("data") or []
    rows = []
    for group in data:
        for row in group.get("rows", []):
            mt = row.get("msgType")
            content = row.get("content", "")
            if not content:
                continue
            if mt in (1, 3):  # 只保留 文本 和 图片
                rows.append({
                    "id": row["id"],
                    "msgType": mt,
                    "content": content,
                    "msgTime": row.get("msgTime", ""),
                })
    return rows, False


def download_image(url: str, save_dir: str | None = None) -> str | None:
    """从 URL 下载图片到本地临时文件，返回文件绝对路径或 None"""
    if not url.startswith("http"):
        return None
    try:
        r = _session().get(url, timeout=30, stream=True)
        if r.status_code != 200:
            return None
        # 后缀从 URL 里猜
        ext = os.path.splitext(url.split("?")[0])[1] or ".jpg"
        tmp_dir = save_dir or tempfile.gettempdir()
        os.makedirs(tmp_dir, exist_ok=True)
        fname = f"wx_send_{uuid.uuid4().hex}{ext}"
        fpath = os.path.join(tmp_dir, fname)
        with open(fpath, "wb") as f:
            for chunk in r.iter_content(8192):
                f.write(chunk)
        return os.path.abspath(fpath)
    except Exception as e:
        print(f"  [警告] 图片下载失败: {url[:60]} - {e}")
        return None


def fetch_chain_content(auth: dict, chain_content: str, cr_id: int, cr_name: str) -> str:
    """把群里拉到的文本通过 getChainList 重新转链，返回转链后的完整文案
    返回 "" 表示 token 过期，返回原 chain_content 表示转链失败或无需转链
    
    关键：getChainList 返回 data.content 已经是全部链接都转好的完整文案，
    直接取这个字段就行，不用从 goodsList 里抠。"""
    body = _spbp_body(auth,
                      chainContent=chain_content,
                      crId=str(cr_id),
                      crName=cr_name,
                      appVersion="4.1.2")
    try:
        r = _session().post(f"{MSAPI_HOST}/api/v1/goods/getChainList",
                          json=body, headers=build_msapi_headers(), timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误（转链）：{e}")
        return chain_content
    except Exception as e:
        print(f"  请求异常（转链）：{e}")
        return chain_content
    if _check_relogin(d):
        return ""  # 返回空让上层判定 token 过期
    if d.get("code") != 200:
        return chain_content
    # ★ 直接取 data.content —— 这就是全部链接都转好的完整文案
    data = d.get("data") or {}
    new_content = data.get("content")
    if new_content and isinstance(new_content, str) and new_content.strip():
        return new_content
    return chain_content


def prompt_select_cr(cr_list: list) -> dict | None:
    """让用户从群聊列表里选一个，返回 {crId, crName} 或 None"""
    if not cr_list:
        print("  没有可用的群聊源头")
        return None
    print("\n可用的群聊源头：")
    for i, cr in enumerate(cr_list, 1):
        name = cr.get("crName", "?")
        labels = ",".join(cr.get("label") or [])
        tag = f"  [{labels}]" if labels else ""
        print(f"  {i:2d}. {name}{tag}")
    print(f"   输入数字选择（回车=用第一个）", end="", flush=True)
    choice = input(": ").strip()
    if not choice:
        idx = 0
    elif choice.isdigit() and 1 <= int(choice) <= len(cr_list):
        idx = int(choice) - 1
    else:
        print("  输入无效，跳过本次运行")
        return None
    cr = cr_list[idx]
    print(f"  ✓ 选中: {cr['crName']} (crId={cr['crId']})")
    return cr


# ---------- 旧业务接口（保留但不再用）----------
def fetch_goods_list(auth: dict, page: int = 1, size: int = 15) -> tuple:
    """拉商品列表，返回 (items, need_relogin)"""
    headers = build_headers("msapi.maishou88.com", auth)
    r = requests.post(
        f"{BASE_URL}/api/v1/newcomerPage/newcomerGoodsList",
        data={"page": page, "size": size, "cateId": 0},
        headers=headers, timeout=20)
    try:
        d = r.json()
    except Exception:
        return [], False
    if d.get("code") in (401, 403) or "token" in (d.get("message") or "").lower():
        return [], True  # token 过期
    if d.get("code") != 200:
        raise RuntimeError(f"列表接口异常: code={d.get('code')}, msg={d.get('message')}")
    return (d.get("data") or []), False


def fetch_share_info(auth: dict, item: dict) -> tuple:
    """拿详情文案，返回 (info_str, need_relogin)"""
    headers = build_headers("appapi.maishou88.com", auth)
    body = {
        "shareTextType": "", "linkType": "", "contentTypeStr": "",
        "sourceType": item.get("sourceType", ""),
        "goodsId": item["goodsId"],
        "activityId": item.get("activityId", ""),
        "supplierCode": item.get("supplierCode", ""),
        "title": item.get("title", ""),
        "picUrl": item.get("picUrl", ""),
        "originalPrice": item.get("originalPrice", ""),
        "actualPrice": item.get("actualPrice", ""),
        "couponPrice": item.get("couponPrice", 0),
        "monthSales": item.get("monthSales", ""),
        "shopType": item.get("shopType", ""),
        "commission": item.get("commission", ""),
        "commissionRate": item.get("commissionRate", ""),
    }
    r = requests.post(
        f"{APP_URL}/api/v1/goods/detail/share/info",
        data=body, headers=headers, timeout=20)
    try:
        d = r.json()
    except Exception:
        return "", False
    if d.get("code") in (401, 403) or "token" in (d.get("message") or "").lower():
        return "", True
    if d.get("code") != 200:
        raise RuntimeError(f"详情接口异常: code={d.get('code')}")
    return (d.get("data") or {}).get("info", ""), False


# ---------- 运行配置 ----------
def load_runtime_config() -> None:
    global CONTACTS, SEND_INTERVAL, LOOP_INTERVAL
    cfg = os.path.join(base_dir(), "运行配置.txt")
    if not os.path.exists(cfg):
        return
    kv = {}
    for enc in ("utf-8-sig", "gbk"):
        try:
            with open(cfg, encoding=enc) as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1)
                        kv[k.strip()] = v.strip()
            break
        except UnicodeDecodeError:
            continue
    if "联系人" in kv:
        raw = kv["联系人"]
        raw = raw.replace("，", ",").replace("；", ",").replace(";", ",")
        CONTACTS = [c.strip() for c in raw.split(",") if c.strip()]
    if "发送间隔" in kv:
        try: SEND_INTERVAL = int(kv["发送间隔"])
        except ValueError: pass
    if "循环间隔" in kv:
        try: LOOP_INTERVAL = int(kv["循环间隔"])
        except ValueError: pass


# ---------- 群聊源头选择持久化 ----------
def _cr_config_path() -> str:
    return os.path.join(base_dir(), "cr_selected.json")

def _save_selected_cr(cr: dict) -> None:
    try:
        with open(_cr_config_path(), "w", encoding="utf-8") as f:
            json.dump({"crId": cr["crId"], "crName": cr["crName"]}, f, ensure_ascii=False)
    except Exception: pass

def _load_selected_cr() -> dict | None:
    p = _cr_config_path()
    if not os.path.exists(p): return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception: return None


# ---------- 主流程 ----------
def run_polling_cycle(auth: dict, cr: dict) -> int:
    """给定源头群，跑一次完整的 拉消息→转链→发送 周期
    返回: >=0 发送成功数, -1 token 失效"""

    # 1. 拉群聊消息预览
    print(f"\n  从【{cr['crName']}】拉群消息...")
    preview_rows, need_relogin = fetch_preview(auth, cr_id=cr["crId"])
    if need_relogin: print("  token 失效"); return -1
    print(f"  共拉到 {len(preview_rows)} 条消息")

    # 去重
    sent = load_sent_ids()
    new_rows = [r for r in preview_rows if str(r["id"]) not in sent]
    print(f"  已发送 {len(sent)} 条，待发送 {len(new_rows)} 条")
    if not new_rows:
        print("  无新消息"); return 0

    # 2. 转链
    print("  文本消息转链（getChainList）...")
    chain_count = 0
    for r in new_rows:
        if r["msgType"] != 1: continue
        original = r["content"]
        new_content = fetch_chain_content(auth, original, cr["crId"], cr["crName"])
        if new_content == "": return -1
        if new_content and new_content != original:
            r["content"] = new_content
            chain_count += 1
    total_text = sum(1 for r in new_rows if r["msgType"] == 1)
    print(f"  转链完成：{chain_count}/{total_text} 条被替换链接")

    # 3. 连接微信
    print("  连接微信窗口...")
    _restore_wechat_window()
    time.sleep(0.3)
    try:
        wx = WeChat(debug=True)
    except Exception as e:
        print(f"  ✗ 连接微信失败: {e}")
        return 0

    # 4. 逐条发送
    tmp_dir = os.path.join(base_dir(), "_img_tmp")
    total = len(new_rows)
    success_count = 0
    for idx, row in enumerate(new_rows, 1):
        mid, mt, content = row["id"], row["msgType"], row["content"]
        if mt == 1:
            preview = content.replace("\n", " ")[:40]; label = "文本"
        elif mt == 3:
            preview = content.split("/")[-1][:30]; label = "图片"
        else: continue

        print(f"\n  ({idx}/{total}) [{label}] id={mid} {preview}...")

        img_path = None
        if mt == 3:
            img_path = download_image(content, save_dir=tmp_dir)
            if not img_path:
                print(f"    图片下载失败，跳过")
                append_sent_id(str(mid)); continue

        all_sent = True
        for who in CONTACTS:
            try:
                chatname = _chat_with_smart(wx, who)
                if not chatname:
                    all_sent = False; continue
                print(f"    → {chatname}")
                if mt == 1: wx.SendMsg(content, who=None)
                elif mt == 3: wx.SendFiles(img_path, who=None)
            except Exception as e:
                all_sent = False
                print(f"    ✗ 发给 {who} 失败: {e}")

        append_sent_id(str(mid))
        if all_sent: success_count += 1
        if img_path and os.path.exists(img_path):
            try: os.remove(img_path)
            except Exception: pass
        if idx < total:
            time.sleep(SEND_INTERVAL)

    # 清理临时目录
    try:
        if os.path.isdir(tmp_dir):
            for f in os.listdir(tmp_dir):
                try: os.remove(os.path.join(tmp_dir, f))
                except Exception: pass
            os.rmdir(tmp_dir)
    except Exception: pass

    print(f"\n  --- 本轮完成 --- 成功 {success_count}/{total}")
    return success_count


def run_once(auth: dict) -> int:
    """一次性模式：选群 + 跑一轮就退出"""
    print("\n[1/2] 拉取群聊源头列表...")
    cr_list, need_relogin = fetch_cr_list(auth)
    if need_relogin: print("  token 失效"); return -1
    if not cr_list: print("  没有可用群聊"); return 0

    print("\n[2/2] 请选择要转发的群聊源头...")
    cr = prompt_select_cr(cr_list)
    if not cr: return 0
    _save_selected_cr(cr)

    return run_polling_cycle(auth, cr)


def run_once_OLD(auth: dict) -> int:
    """旧版：newcomerGoodsList + share/info，已废弃"""
    return 0


def _select_cr_once(auth: dict) -> dict | None:
    """选择源头群：每次都让用户选，不自动用上次的"""
    cr_list, need_relogin = fetch_cr_list(auth)
    if need_relogin: return None
    if not cr_list: print("  没有可用群聊"); return None

    print("\n  请选择要转发的源头群（输入编号，回车）：")
    for i, cr in enumerate(cr_list):
        print(f"    [{i}] {cr['crName']} (id={cr['crId']})")
    print(f"    [q] 退出")

    while True:
        choice = input(f"  输入编号 (默认0): ").strip()
        if choice in ("q", "Q"): return None
        if choice == "": choice = "0"
        try:
            idx = int(choice)
            if 0 <= idx < len(cr_list):
                cr = cr_list[idx]
                _save_selected_cr(cr)
                return cr
        except ValueError: pass
        print("  无效输入")


def main() -> None:
    load_runtime_config()

    print("=" * 50)
    print(f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"微信版本：{_WX_VER}")
    print(f"目标联系人（{len(CONTACTS)} 个）：{', '.join(CONTACTS)}")
    print(f"发送间隔：{SEND_INTERVAL}s")
    print(f"循环间隔：{LOOP_INTERVAL} 分钟")
    print("=" * 50)

    auth = get_auth()
    if not auth:
        print("未登录，退出"); return

    # 选群（启动时只做一次）
    cr = _select_cr_once(auth)
    if not cr:
        print("未选择群聊，退出"); return

    print(f"\n✅ 持续监听模式已启动")
    print(f"   源头群：{cr['crName']}")
    print(f"   每隔 {LOOP_INTERVAL} 分钟自动拉一次新消息")
    print(f"   按 Ctrl+C 可随时退出\n")

    cycle = 0
    while True:
        cycle += 1
        print(f"\n{'='*50}")
        print(f"⏰ 第 {cycle} 轮 @ {time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"{'='*50}")

        try:
            ret = run_polling_cycle(auth, cr)
            if ret == -1:
                print("\n⚠️  token 过期，尝试重新登录...")
                clear_token()
                auth = get_auth()
                if not auth:
                    print("登录失败，退出循环"); break
                print("✓ 重新登录成功")
        except KeyboardInterrupt:
            print("\n\n👋 用户按 Ctrl+C 退出"); break
        except Exception as e:
            print(f"\n✗ 本轮异常: {e}")
            traceback.print_exc()

        wait_sec = LOOP_INTERVAL * 60
        next_time = time.strftime('%H:%M:%S', time.localtime(time.time() + wait_sec))
        print(f"\n😴 等待 {LOOP_INTERVAL} 分钟，下次拉取时间：{next_time}")
        print("   （按 Ctrl+C 可退出）")
        try:
            for _ in range(wait_sec):
                time.sleep(1)
        except KeyboardInterrupt:
            print("\n\n👋 用户按 Ctrl+C 退出"); break

    print("\n脚本已停止。")


def _write_crash_log(exc_type, exc_value, exc_tb) -> None:
    """把未捕获的异常写到 crash_log.txt，避免 exe 闪退看不到原因"""
    try:
        log_path = os.path.join(base_dir(), "crash_log.txt")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
        print(f"\n[错误] 发生异常，详情已写入 crash_log.txt")
    except Exception:
        pass


if __name__ == "__main__":
    sys.excepthook = _write_crash_log
    try:
        main()
    except KeyboardInterrupt:
        print("\n已取消")
