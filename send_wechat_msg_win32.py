"""
微信消息发送 —— 方案 B：win32 + pyautogui + pyperclip

适用于：微信 4.0.6+（包括 4.1.x、4.2.x），这些版本封了 UIAutomation，wxauto4 找不到窗口
原理：
  1. win32gui.FindWindow 找微信主窗口（class=Qt51514QWindowIcon, title=微信）
  2. SetForegroundWindow 激活 + 置顶
  3. Ctrl+F 搜索联系人 → Enter 选中
  4. Ctrl+V 粘贴文本 → Enter 发送
  5. 图片/文件用 CF_HDROP 剪贴板文件列表 → Ctrl+V 粘贴 → Enter 发送

依赖：pyautogui, pyperclip, psutil, pywin32, requests
打包时只收集这些，不再依赖 wxauto4/wxauto。

2026-11-04 实战验证：微信 4.2.0.12 Win10 64-bit
  ✓ 找窗口 FindWindow OK
  ✓ 切联系人 Ctrl+F 搜索 OK
  ✓ 发文本 Ctrl+V+Enter OK
  ✓ 发图片 CF_HDROP + Ctrl+V + Enter OK
"""

import json
import os
import re
import struct
import sys
import tempfile
import time
import traceback
import uuid
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

import win32api
import win32clipboard
import win32con
import win32gui

import pyautogui
import pyperclip

# ---- pyautogui 安全设置 ----
pyautogui.FAILSAFE = True    # 鼠标移到左上角会中止
pyautogui.PAUSE = 0.15       # 每步间隔 150ms


# ==================== 微信 4.x 自动化核心 ====================

def find_wechat_hwnd() -> int | None:
    """找微信主窗口（4.x: class=Qt51514QWindowIcon, 3.9: class=WeChatMainWndForPC）"""
    candidates = []
    def cb(hwnd, _):
        c = win32gui.GetClassName(hwnd)
        t = win32gui.GetWindowText(hwnd)
        is_wx4 = 'Qt51514' in c and ('微信' in t or t in ('Weixin', 'WeChat'))
        is_wx39 = 'WeChatMainWndForPC' in c
        if is_wx4 or is_wx39:
            candidates.append((hwnd, t, c, win32gui.IsIconic(hwnd), win32gui.IsWindowVisible(hwnd)))
    win32gui.EnumWindows(cb, None)
    if not candidates:
        return None
    # 优先 visible + iconic=False 的
    candidates.sort(key=lambda x: (x[3], not x[4]))
    return candidates[0][0]


def activate_wechat(hwnd: int | None = None, max_retry: int = 3) -> int | None:
    """激活微信窗口到前台。返回 hwnd 或 None。"""
    if hwnd is None:
        hwnd = find_wechat_hwnd()
    if not hwnd:
        return None
    for attempt in range(max_retry):
        try:
            if win32gui.IsIconic(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                time.sleep(0.4)
            elif not win32gui.IsWindowVisible(hwnd):
                win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
                time.sleep(0.4)
            # 强制置顶
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.3)
            return hwnd
        except Exception:
            # SetForegroundWindow 可能被系统拒绝，用 ALT trick
            win32api.keybd_event(0x12, 0, 0, 0)   # VK_MENU down
            win32gui.SetForegroundWindow(hwnd)
            win32api.keybd_event(0x12, 0, 2, 0)   # VK_MENU up
            time.sleep(0.3)
    return hwnd


def chat_with(name: str, exact: bool = True) -> bool:
    """Ctrl+F 搜索联系人并进入聊天窗口。成功返回 True。"""
    # 聚焦搜索框
    pyautogui.hotkey('ctrl', 'f')
    time.sleep(0.6)
    # 清空已有内容
    pyautogui.hotkey('ctrl', 'a')
    time.sleep(0.05)
    pyautogui.press('delete')
    time.sleep(0.1)
    # 粘贴搜索词
    pyperclip.copy(name)
    pyautogui.hotkey('ctrl', 'v')
    time.sleep(1.5)
    # 选中第一个结果
    pyautogui.press('enter')
    time.sleep(0.8)
    return True


def send_text(text: str) -> bool:
    """发送文本到当前聊天窗口。"""
    # 先聚焦聊天输入框：点一下窗口底部中央
    try:
        hwnd = find_wechat_hwnd()
        if hwnd:
            rect = win32gui.GetWindowRect(hwnd)
            cx = (rect[0] + rect[2]) // 2
            cy = rect[3] - 60  # 底部偏上一点（输入框位置）
            pyautogui.click(cx, cy)
            time.sleep(0.3)
    except Exception:
        pass

    pyperclip.copy(text)
    pyautogui.hotkey('ctrl', 'v')
    time.sleep(0.3)
    pyautogui.press('enter')
    time.sleep(0.4)
    return True


def _set_clipboard_files(file_paths: list[str]) -> None:
    """把文件路径列表写入剪贴板（CF_HDROP 格式，微信可直接 Ctrl+V 粘贴为文件）"""
    CF_HDROP = 15  # 剪贴板标准格式号
    files_str = '\0'.join(file_paths) + '\0\0'
    # DROPFILES 结构 20 字节头
    header = struct.pack('IIIII',
        20,   # pFiles offset
        0, 0, # pt.x, pt.y
        0,    # fNC
        1)    # fWide=1 (Unicode)
    data = header + files_str.encode('utf-16-le')
    win32clipboard.OpenClipboard()
    try:
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(CF_HDROP, data)
    finally:
        win32clipboard.CloseClipboard()


def send_file(filepath: str) -> bool:
    """发送文件/图片到当前聊天窗口。"""
    if not os.path.isfile(filepath):
        print(f"  [警告] 文件不存在: {filepath}")
        return False
    # 聚焦输入框
    try:
        hwnd = find_wechat_hwnd()
        if hwnd:
            rect = win32gui.GetWindowRect(hwnd)
            cx = (rect[0] + rect[2]) // 2
            cy = rect[3] - 60
            pyautogui.click(cx, cy)
            time.sleep(0.3)
    except Exception:
        pass
    _set_clipboard_files([filepath])
    time.sleep(0.2)
    pyautogui.hotkey('ctrl', 'v')
    time.sleep(1.0)   # 文件粘贴需要稍长时间
    pyautogui.press('enter')
    time.sleep(0.8)
    return True


# ==================== 业务层：复用原来的 API 逻辑 ====================

def _session() -> requests.Session:
    s = requests.Session()
    retry = Retry(total=2, backoff_factor=1, status_forcelist=(500, 502, 503, 504))
    s.mount("http://", HTTPAdapter(max_retries=retry))
    s.mount("https://", HTTPAdapter(max_retries=retry))
    return s


# ---- 路径 ----
def base_dir() -> str:
    if getattr(sys, 'frozen', False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

TOKEN_PATH = lambda: os.path.join(base_dir(), "token.json")
SENT_PATH  = lambda: os.path.join(base_dir(), "已发送记录.txt")
IMG_DIR    = lambda: os.path.join(base_dir(), "_img_tmp")

# ---- 鉴权接口 ----
BASE_URL = "https://msapi.maishou88.com"
SPBP_HOST = "https://spbp.maishou88.com"
MSAPI_HOST = "https://msapi.maishou88.com"
COMMON_HEADERS_BASE = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
}

def _spbp_body(auth: dict, **extra) -> dict:
    d = {"appId": 1, "openid": auth["openid"], "openId": auth["openid"], "token": auth["token"]}
    d.update(extra)
    return d

def build_spbp_headers() -> dict:
    return {
        **COMMON_HEADERS_BASE,
        "Origin": "https://spbp1.taobaoketool.com",
        "Referer": "https://spbp1.taobaoketool.com/",
        "Content-Type": "application/json",
        "requestTraceId": str(uuid.uuid4()),
    }

def build_msapi_headers() -> dict:
    return {
        **COMMON_HEADERS_BASE,
        "Origin": "https://h5.maishou88.com",
        "Content-Type": "application/json",
        "requestTraceId": str(uuid.uuid4()),
    }


# ---- 登录 ----
def send_sms(mobile: str) -> bool:
    headers = {**COMMON_HEADERS_BASE, "Host": "msapi.maishou88.com",
               "Content-Type": "application/x-www-form-urlencoded", "Authorization": "", "openid": ""}
    try:
        r = _session().post(f"{BASE_URL}/api/v1/send/loginSms",
            data={"area": "86", "mobile": mobile}, headers=headers, timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误：{e}"); return False
    except Exception as e:
        print(f"  请求异常：{e}"); return False
    if d.get("code") == 200:
        print("  验证码已发送，请查收短信"); return True
    print(f"  发送失败：{d.get('message')}"); return False

def sms_login(mobile: str, code: str) -> dict:
    headers = {**COMMON_HEADERS_BASE, "Host": "msapi.maishou88.com",
               "Content-Type": "application/x-www-form-urlencoded", "Authorization": "", "openid": ""}
    try:
        r = _session().post(f"{BASE_URL}/api/v1/auth/smsLogin",
            data={"area":"86","code":code,"mobile":mobile,"wxUid":"","tbUid":"","mtUid":""},
            headers=headers, timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误：{e}"); return {}
    except Exception as e:
        print(f"  请求异常：{e}"); return {}
    if d.get("code") != 200:
        print(f"  登录失败：{d.get('message')}"); return {}
    data = d.get("data") or {}
    token, openid = data.get("accessToken",""), data.get("openId","")
    if token and openid:
        return {"token": token, "openid": openid}
    return {}

def load_token() -> dict | None:
    try:
        with open(TOKEN_PATH(), encoding="utf-8") as f:
            return json.load(f)
    except Exception: return None

def save_token(auth: dict) -> None:
    with open(TOKEN_PATH(), "w", encoding="utf-8") as f:
        json.dump(auth, f, ensure_ascii=False, indent=2)

def clear_token() -> None:
    try: os.remove(TOKEN_PATH())
    except FileNotFoundError: pass

def _check_relogin(resp: dict) -> bool:
    msg = (resp.get("message") or "").lower()
    code = resp.get("code")
    if code in (401, 403) or "token" in msg or "login" in msg or "auth" in msg or "expired" in msg:
        return True
    return False

def do_login_interactive() -> dict | None:
    print("\n--- 需要登录 maishou88 ---")
    while True:
        try:
            mobile = input("请输入手机号: ").strip()
        except EOFError:
            return None
        if not mobile: continue
        if not send_sms(mobile):
            if input("验证码发送失败，换手机号？(y/n): ").strip().lower() == 'y': continue
            return None
        code = input("请输入短信验证码: ").strip()
        auth = sms_login(mobile, code)
        if auth:
            save_token(auth)
            print("  ✓ 登录成功"); return auth
        if input("登录失败，重新输入验证码？(y/n): ").strip().lower() != 'y': return None

def get_auth() -> dict | None:
    auth = load_token()
    if auth:
        print("--- 使用已保存的 token ---")
        # 简单校验：试拉一次群列表，看 token 过不过
        body = _spbp_body(auth, spbb="1")
        try:
            r = _session().post(f"{SPBP_HOST}/api/v1/source/chatRoom/crGroup",
                              json=body, headers=build_spbp_headers(), timeout=20)
            d = r.json()
            if not _check_relogin(d):
                return auth
        except Exception: pass
        print("  token 已过期")
        clear_token()
    return do_login_interactive()


# ---- 业务接口 ----
def fetch_cr_list(auth: dict) -> tuple:
    body = _spbp_body(auth, spbb="1")
    try:
        r = _session().post(f"{SPBP_HOST}/api/v1/source/chatRoom/crGroup",
                          json=body, headers=build_spbp_headers(), timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误（拉群）：{e}"); return [], False
    except Exception as e:
        print(f"  异常（拉群）：{e}"); return [], False
    if _check_relogin(d): return [], True
    return (d.get("data") or []), False

def fetch_preview(auth: dict, cr_id: int, last_id: int = 0) -> tuple:
    body = _spbp_body(auth, sourceChatRoomId=str(cr_id), lastId=last_id)
    try:
        r = _session().post(f"{SPBP_HOST}/api/v1/source/chatRoom/preview",
                          json=body, headers=build_spbp_headers(), timeout=20)
        d = r.json()
    except requests.RequestException as e:
        print(f"  网络错误（拉消息）：{e}"); return [], False
    except Exception as e:
        print(f"  异常（拉消息）：{e}"); return [], False
    if _check_relogin(d): return [], True
    data = d.get("data") or []
    rows = []
    for group in data:
        for row in group.get("rows", []):
            mt = row.get("msgType")
            content = row.get("content", "")
            if not content or mt not in (1, 3): continue
            rows.append({"id": row["id"], "msgType": mt, "content": content, "msgTime": row.get("msgTime","")})
    return rows, False

def download_image(url: str, save_dir: str | None = None) -> str | None:
    if not url.startswith("http"): return None
    try:
        r = _session().get(url, timeout=30, stream=True)
        if r.status_code != 200: return None
        ext = os.path.splitext(url.split("?")[0])[1] or ".jpg"
        tmp_dir = save_dir or tempfile.gettempdir()
        os.makedirs(tmp_dir, exist_ok=True)
        fname = f"wx_send_{uuid.uuid4().hex}{ext}"
        fpath = os.path.join(tmp_dir, fname)
        with open(fpath, "wb") as f:
            for chunk in r.iter_content(8192): f.write(chunk)
        return os.path.abspath(fpath)
    except Exception as e:
        print(f"  [警告] 图片下载失败: {url[:60]} - {e}"); return None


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
        print(f"  [警告] 转链网络错误：{e}"); return chain_content
    except Exception as e:
        print(f"  [警告] 转链异常：{e}"); return chain_content
    if _check_relogin(d):
        return ""  # 约定：返回空 = token 过期
    if d.get("code") != 200:
        return chain_content
    # ★ 直接取 data.content —— 这就是全部链接都转好的完整文案
    data = d.get("data") or {}
    new_content = data.get("content")
    if new_content and isinstance(new_content, str) and new_content.strip():
        return new_content
    # 兜底：如果 data.content 空，退回原文案
    return chain_content


# ---- 群聊选择 ----
def prompt_select_cr(cr_list: list) -> dict | None:
    print("\n--- 可用群聊源头 ---")
    for i, cr in enumerate(cr_list):
        name = cr.get("crName", "?")
        label = (cr.get("label") or [])
        print(f"  [{i+1:>2}] {name}   labels={label}")
    while True:
        try:
            raw = input(f"\n请输入序号 (1-{len(cr_list)}): ").strip()
        except EOFError: return None
        if not raw: continue
        if raw in ('q', 'quit', 'exit'): return None
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(cr_list):
                return cr_list[idx]
        except ValueError:
            pass
        print(f"  请输入 1~{len(cr_list)} 之间的数字")


# ---- 去重 ----
def load_sent_ids() -> set:
    sent = set()
    if os.path.exists(SENT_PATH()):
        try:
            with open(SENT_PATH(), encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line: sent.add(line)
        except Exception: pass
    return sent

def save_sent_ids(ids: set) -> None:
    try:
        with open(SENT_PATH(), "w", encoding="utf-8") as f:
            for mid in sorted(ids):
                f.write(str(mid) + "\n")
    except Exception: pass


# ---- 运行配置 ----
CONTACTS = ["文件传输助手"]
SEND_INTERVAL = 5
LOOP_INTERVAL = 5   # 分钟，持续模式每隔多久拉一次群消息

def load_runtime_config() -> None:
    global CONTACTS, SEND_INTERVAL, LOOP_INTERVAL
    cfg = os.path.join(base_dir(), "运行配置.txt")
    if not os.path.exists(cfg): return
    kv = {}
    for enc in ("utf-8-sig", "gbk"):
        try:
            with open(cfg, encoding=enc) as f:
                for line in f:
                    line = line.strip()
                    if "=" in line and not line.startswith("#"):
                        k, v = line.split("=", 1); kv[k.strip()] = v.strip()
            break
        except UnicodeDecodeError: continue
    if "联系人" in kv:
        raw = kv["联系人"].replace("，",",").replace("；",",").replace(";",",")
        CONTACTS = [c.strip() for c in raw.split(",") if c.strip()]
    if "发送间隔" in kv:
        try: SEND_INTERVAL = int(kv["发送间隔"])
        except ValueError: pass
    if "循环间隔" in kv:
        try: LOOP_INTERVAL = int(kv["循环间隔"])
        except ValueError: pass


# ---- 群聊源头选择持久化 ----
def _cr_config_path() -> str:
    return os.path.join(base_dir(), "cr_selected.json")

def _save_selected_cr(cr: dict) -> None:
    """把选中的源头群存下来，下次启动直接用"""
    try:
        with open(_cr_config_path(), "w", encoding="utf-8") as f:
            json.dump({"crId": cr["crId"], "crName": cr["crName"]}, f, ensure_ascii=False)
    except Exception: pass

def _load_selected_cr() -> dict | None:
    """读取上次选中的源头群"""
    p = _cr_config_path()
    if not os.path.exists(p): return None
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception: return None


# ==================== 主流程 ====================

def run_polling_cycle(auth: dict, cr: dict) -> int:
    """给定源头群，跑一次完整的 拉消息→转链→发送 周期
    返回: >=0 发送成功数, -1 token 失效"""

    # 1. 拉消息
    print(f"\n  从【{cr['crName']}】拉群消息...")
    rows, need_relogin = fetch_preview(auth, cr_id=cr["crId"])
    if need_relogin: print("  token 失效"); return -1
    print(f"  拉到 {len(rows)} 条（含文本+图片）")

    sent = load_sent_ids()
    new_rows = [r for r in rows if str(r["id"]) not in sent]
    print(f"  已发送 {len(sent)} 条，待发 {len(new_rows)} 条")
    if not new_rows:
        print("  无新消息"); return 0

    # 2. 转链
    text_total = sum(1 for r in new_rows if r["msgType"] == 1)
    chain_count = 0
    relogin_chain = False
    for r in new_rows:
        if r["msgType"] != 1: continue
        original = r["content"]
        new_content = fetch_chain_content(auth, original, cr["crId"], cr["crName"])
        if new_content == "":
            relogin_chain = True; break
        if new_content and new_content != original:
            r["content"] = new_content
            chain_count += 1
    if relogin_chain:
        print("  转链接口返回 token 失效"); return -1
    print(f"  转链完成：{chain_count}/{text_total} 条被替换链接")

    # 3. 连接微信
    print("  激活微信窗口...")
    hwnd = activate_wechat()
    if not hwnd:
        print("  ✗ 找不到微信主窗口"); return 0

    # 4. 逐条发送
    tmp_dir = IMG_DIR()
    os.makedirs(tmp_dir, exist_ok=True)

    total = len(new_rows)
    success = 0
    cur_sent = set(sent)

    for idx, row in enumerate(new_rows, 1):
        mid, mt, content = row["id"], row["msgType"], row["content"]
        if mt == 1:  label, preview = "文本", content.replace("\n"," ")[:40]
        elif mt == 3: label, preview = "图片", content.split("/")[-1][:30]
        else: continue

        print(f"\n  ({idx}/{total}) [{label}] id={mid} {preview}...")

        for contact in CONTACTS:
            print(f"    → {contact}")
            try:
                chat_with(contact)
                time.sleep(0.3)

                if mt == 1:
                    send_text(content)
                elif mt == 3:
                    fpath = download_image(content, tmp_dir)
                    if fpath:
                        send_file(fpath)
                        try: os.remove(fpath)
                        except: pass
                    else:
                        print(f"      图片下载失败，跳过")
                        continue

                cur_sent.add(str(mid))
                success += 1
                print(f"      ✓ 发送成功")
            except Exception as e:
                print(f"      ✗ 发送失败: {e}")
                traceback.print_exc()
            time.sleep(max(1, SEND_INTERVAL))

        if idx % 5 == 0:
            save_sent_ids(cur_sent)

    save_sent_ids(cur_sent)
    print(f"\n  --- 本轮完成 --- 成功 {success}/{total}")
    return success


def run_once(auth: dict) -> int:
    """一次性模式：选群 + 跑一轮就退出"""
    print("\n[1/2] 拉取群聊源头列表...")
    cr_list, need_relogin = fetch_cr_list(auth)
    if need_relogin: print("  token 失效"); return -1
    if not cr_list: print("  没有可用群聊"); return 0
    print(f"  共 {len(cr_list)} 个")

    print("\n[2/2] 请选择要转发的群聊...")
    cr = prompt_select_cr(cr_list)
    if not cr: return 0
    _save_selected_cr(cr)

    return run_polling_cycle(auth, cr)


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
    print(f"方案：win32 + pyautogui（微信 4.0.6+ 通用）")
    print(f"目标联系人（{len(CONTACTS)} 个）：{', '.join(CONTACTS)}")
    print(f"发送间隔：{SEND_INTERVAL}s")
    print(f"循环间隔：{LOOP_INTERVAL} 分钟")
    print("=" * 50)

    auth = get_auth()
    if not auth: print("未登录，退出"); return

    # 选群（启动时只做一次）
    cr = _select_cr_once(auth)
    if not cr: print("未选择群聊，退出"); return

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

        # 等 LOOP_INTERVAL 分钟（支持 Ctrl+C 随时打断）
        wait_sec = int(LOOP_INTERVAL * 60)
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
    try:
        log_path = os.path.join(base_dir(), "crash_log.txt")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
            traceback.print_exception(exc_type, exc_value, exc_tb, file=f)
        print(f"\n[错误] 发生异常，详情写入 crash_log.txt")
    except Exception: pass


if __name__ == "__main__":
    sys.excepthook = _write_crash_log
    try: main()
    except KeyboardInterrupt: print("\n已取消")
