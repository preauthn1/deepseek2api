#!/usr/bin/env python3
"""批量注册 DeepSeek 邮箱账号（浏览器 + hCaptcha AgentV + Cloud Mail）。

用法: batch_register.py --count 100 [--start 0] [--delay 45]
产出: /opt/deepseek2api/accounts.jsonl  (email/password/token/ts)
      /opt/deepseek2api/config.json    (accounts[] 同步，供网关轮询)
可中断续跑: 已成功的条数即为起点。
"""
import argparse, asyncio, json, os, random, re, sys, time, uuid
sys.path.insert(0, "/opt/hcaptcha-challenger-run")
sys.path.insert(0, "/opt/claude-register")
sys.path.insert(0, "/opt/deepseek2api")
import yaml
from playwright.async_api import async_playwright
from hcaptcha_challenger.agent import AgentV, AgentConfig
from lib import mail as cloudmail
from deepseek_client.client import DeepSeekAPIError, DeepSeekClient
from deepseek_client.pow_solver import build_guest_pow_response_header
import hc_gemini

CDP = os.environ.get("DS_CDP", "http://127.0.0.1:9334")
SHARD = os.environ.get("DS_SHARD", "")
WORK = "/tmp/ds-pipeline" + SHARD
POOL = "/opt/deepseek2api/accounts.jsonl"
CFG = "/opt/deepseek2api/config.json"
def _password() -> str:
    """账号密码不进仓库：优先环境变量，其次本地 0600 文件。"""
    v = os.environ.get("DS_PASSWORD", "").strip()
    if v:
        return v
    try:
        return open("/opt/deepseek2api/.ds_password").read().strip()
    except OSError:
        return ""


PASSWORD = _password()
# 节点清单不进仓库：从本地 socks_list.txt 读取（代理凭据不落库）。
NODES: list[dict] = []


def load_nodes():
    out = []
    path = "/opt/claude-register/socks_list.txt"
    try:
        for line in open(path, encoding="utf-8-sig", errors="replace").read().splitlines()[1:]:
            p = line.split("\t")
            if len(p) < 4 or not re.match(r"^\d+\.\d+\.\d+\.\d+$", p[0]):
                continue
            cc = p[3].split()[-1] if p[3].split() else "??"
            # CN 出口只给手机注册，邮箱链路跳过。
            if cc == "CN":
                continue
            out.append({"host": p[0], "port": 1080, "user": p[1], "pass": p[2], "cc": cc})
    except Exception:
        pass
    return out or NODES


NODES = load_nodes()
UP_FILE = f"/opt/deepseek2api/upstream{SHARD}.json"


def node_alive(n, timeout=8):
    import socket
    s = socket.socket(); s.settimeout(timeout)
    try:
        s.connect((n["host"], int(n["port"])))
        s.sendall(b"\x05\x01\x02")
        if s.recv(2) != b"\x05\x02":
            return False
        user, pw = n["user"].encode(), n["pass"].encode()
        s.sendall(bytes([1, len(user)]) + user + bytes([len(pw)]) + pw)
        if s.recv(2) != b"\x01\x00":
            return False
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(b"api.ipify.org")]) + b"api.ipify.org" + b"\x00\x50")
        resp = s.recv(10)
        return len(resp) >= 2 and resp[1] == 0
    except Exception:
        return False
    finally:
        s.close()


def current_host():
    try:
        return json.load(open(UP_FILE))["host"]
    except Exception:
        return ""


USED_FILE = f"/opt/deepseek2api/used_hosts{SHARD}.json"


def used_hosts() -> set:
    try:
        return set(json.load(open(USED_FILE)))
    except Exception:
        return set()


def mark_used(host: str) -> None:
    d = used_hosts(); d.add(host)
    try:
        json.dump(sorted(d), open(USED_FILE, "w"))
    except Exception:
        pass


GOOD_FILE = f"/opt/deepseek2api/good_hosts{SHARD}.json"


def good_hosts() -> list:
    try:
        return json.load(open(GOOD_FILE))
    except Exception:
        return []


def mark_good(host: str) -> None:
    d = good_hosts()
    if host not in d:
        d.append(host)
        try:
            json.dump(d, open(GOOD_FILE, "w"))
        except Exception:
            pass


def use_node(i, avoid_host=""):
    cur = avoid_host or current_host()
    used = used_hosts()
    good = good_hosts()
    by_host = {n["host"]: n for n in NODES}
    # 1) 先用没试过的节点，2) 再用出过号的，3) 最后兜底。反复用同一个 IP 会被风控标记。
    order = [n for n in NODES[i:] + NODES[:i] if n["host"] not in used]
    if good:
        rotated = good[i % len(good):] + good[:i % len(good)]
        order += [by_host[h] for h in rotated if h in by_host]
    order += [n for n in NODES[i:] + NODES[:i]]
    for n in order:
        if n["host"] == cur:
            continue
        if node_alive(n):
            with open(UP_FILE, "w") as f:
                json.dump({k: n[k] for k in ("host", "port", "user", "pass")}, f)
            mark_used(n["host"])
            log(f"  出口切换 -> {n['cc']} {n['host']}")
            return n
        log(f"  跳过不通节点 {n['cc']} {n['host']}")
    n = NODES[i % len(NODES)]
    log(f"  全部节点探测失败，仍用 {n['cc']} {n['host']}")
    return n
os.makedirs(WORK, exist_ok=True)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def done_emails():
    if not os.path.exists(POOL):
        return set()
    out = set()
    for line in open(POOL):
        try:
            d = json.loads(line)
            if d.get("token"):
                out.add(d["email"])
        except Exception:
            pass
    return out


def save(acc):
    import fcntl
    with open(POOL, "a") as f:
        f.write(json.dumps(acc, ensure_ascii=False) + "\n")
    lk = open("/opt/deepseek2api/config.lock", "w")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            cfg = json.load(open(CFG))
        except Exception:
            cfg = {"keys": [], "accounts": []}
        cfg.setdefault("accounts", [])
        cfg["accounts"] = [a for a in cfg["accounts"] if a.get("email") != acc["email"]]
        cfg["accounts"].append({"email": acc["email"], "password": acc["password"], "token": acc["token"]})
        json.dump(cfg, open(CFG, "w"), indent=2, ensure_ascii=False)
    finally:
        fcntl.flock(lk, fcntl.LOCK_UN)
        lk.close()


def acfg():
    c = yaml.safe_load(open("/root/.hermes/profiles/bot3/config.yaml"))["providers"]["cliproxyapi"]
    os.environ.setdefault("GEMINI_BASE_URL", c["base_url"].rstrip("/").replace("/v1", ""))
    m = "gemini-4-hydrogen-xhigh"
    return AgentConfig(GEMINI_API_KEY=c["api_key"], CHALLENGE_CLASSIFIER_MODEL=m, IMAGE_CLASSIFIER_MODEL=m,
                       SPATIAL_POINT_REASONER_MODEL=m, SPATIAL_PATH_REASONER_MODEL=m,
                       EXECUTION_TIMEOUT=240, RESPONSE_TIMEOUT=90,
                       WAIT_FOR_CHALLENGE_VIEW_TO_RENDER_MS=3000,
                       cache_dir=f"{WORK}/c", challenge_dir=f"{WORK}/ch", captcha_response_dir=f"{WORK}/r")


DRAG_WORDS = ("Drag the letter", "matching shapes", "Drag each", "drag the")
FILL_JS = """([em,pw])=>{const set=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;
  const ins=[...document.querySelectorAll('input')];
  const fill=(e,v)=>{set.call(e,v);e.dispatchEvent(new Event('input',{bubbles:true}));};
  const m=ins.find(i=>/mail/i.test(i.placeholder||'')); if(m) fill(m,em);
  const pws=ins.filter(i=>i.type==='password'); if(pws.length>=2){fill(pws[0],pw);fill(pws[1],pw);}
  return 1;}"""


async def challenge_text(page):
    # 同一页会残留多个 hCaptcha frame；成功的旧 frame 只是隐藏，不应抢在新 register challenge 前面。
    best = None
    for f in page.frames:
        if "hcaptcha" not in f.url or "challenge" not in f.url:
            continue
        try:
            el = await f.frame_element()
            if not await el.is_visible():
                continue
            box = await el.bounding_box()
            if not box or box["width"] < 200 or box["height"] < 200:
                continue
            if box["y"] < -1000:
                await el.evaluate("e=>{e.style.position='fixed';e.style.left='60px';e.style.top='20px';e.style.zIndex='2147483646'}")
                await asyncio.sleep(0.2)
                box = await el.bounding_box()
            score = box["width"] * box["height"]
            if best is None or score > best[0]:
                best = (score, f)
        except Exception:
            continue
    if best:
        try:
            return (await best[1].evaluate("document.body.innerText.slice(0,90)")) or ""
        except Exception:
            pass
    return ""


async def solve_captcha(page, budget=400, hard_limit=3, send_resp=None):
    send_resp = send_resp if send_resp is not None else {}
    """按当前可见题型分流：拖拽/配对直接 Gemini，图片网格才启动 AgentV。"""
    kind0 = ""
    for i in range(40):
        # hCaptcha 可能直接放行、不出题：此时发码请求已经发出，视为通过
        if "create_email_verification_code" in json.dumps(send_resp):
            log("  无需解题，发码请求已发出")
            return True
        kind0 = await challenge_text(page)
        if kind0:
            log(f"  challenge_text[{i}] {kind0[:60]!r}")
        # 出口被 hCaptcha 标记时题面只有 Please try again，解完也不会给响应，直接换节点
        if kind0 and "Please try again" in kind0:
            body = kind0
            for w in ("Please try again", "⚠️", "⚠", "Skip", "EN", "Verify", "Submit", "Continue"):
                body = body.replace(w, "")
            if len(body.strip()) < 15:
                log("  出口被标记(Please try again)，换节点")
                return "switch"
        if kind0 and any(w in kind0 for w in DRAG_WORDS):
            log("  drag/配对题 -> Gemini: " + kind0.split("\n")[0][:34])
            try:
                return await hc_gemini.solve(page, log=log)
            except Exception as e:
                log("  gemini err " + type(e).__name__ + " " + str(e)[:50])
                return False
        if kind0:
            # 已确认是普通图片网格题，立即交给 AgentV，不再空等剩余预判窗口。
            break
        # 可见 challenge 但文字还没画出来，稍等；没有 frame 也等 register challenge 展开
        await asyncio.sleep(0.8)

    task = asyncio.create_task(AgentV(page=page, agent_config=acfg()).wait_for_challenge())
    t0 = time.time()
    try:
        while not task.done():
            await asyncio.sleep(1.5)
            kind = await challenge_text(page)
            if kind and any(w in kind for w in DRAG_WORDS):
                task.cancel()
                await asyncio.sleep(0.3)
                if os.environ.get("HC_TRY_GEMINI","1") == "1":
                    # 题框常被站点藏到屏幕外，先拉回视口再截图
                    for f in page.frames:
                        if "challenge" in f.url:
                            try:
                                await (await f.frame_element()).evaluate("e=>{e.style.position='fixed';e.style.left='60px';e.style.top='20px';e.style.zIndex='2147483646'}")
                            except Exception:
                                pass
                    await asyncio.sleep(0.4)
                    log("  drag/配对题 -> Gemini: " + kind.split("\n")[0][:34])
                    try:
                        ok = await hc_gemini.solve(page, log=log)
                        log(f"  gemini result {ok}")
                        return bool(ok)
                    except Exception as e:
                        log("  gemini err " + type(e).__name__ + " " + str(e)[:40])
                        return False
                solve_captcha.hard = getattr(solve_captcha, "hard", 0) + 1
                log(f"  skip 硬题型({solve_captcha.hard}): " + kind.split("\n")[0][:30])
                if solve_captcha.hard >= hard_limit:
                    solve_captcha.hard = 0
                    return "switch"
                return False
            if time.time() - t0 > 400 and not task.done():
                task.cancel()
                log("  abort 超时")
                return False
        sig = task.result()
        name = getattr(sig, "name", str(sig))
        log(f"  agentv signal {name}")
        return "SUCCESS" in str(name).upper()
    except Exception as e:
        log("  solve err " + type(e).__name__ + " " + str(e)[:40])
        return False
    finally:
        if not task.done():
            task.cancel()


async def fill_signup(page, email, send_resp):
    previous = cloudmail.newest_mail(email)
    after_id = int(previous["email_id"]) if previous else 0
    await page.wait_for_selector("input[placeholder*='mail' i]", timeout=45000)
    mail_el = page.locator("input[placeholder*='mail' i]").first
    pw = page.locator("input[type='password']")
    await mail_el.fill("")
    await mail_el.type(email, delay=25)
    await pw.nth(0).fill("")
    await pw.nth(0).type(PASSWORD, delay=35)
    await pw.nth(1).fill("")
    await pw.nth(1).type(PASSWORD, delay=35)
    # 回读确认 React 受控组件真的收到了值
    if await mail_el.input_value() != email or await pw.nth(0).input_value() != PASSWORD or await pw.nth(1).input_value() != PASSWORD:
        raise RuntimeError("signup form input state mismatch")
    await asyncio.sleep(0.8)
    await page.evaluate(
        """() => { window.__send = [];
          const of = window.fetch;
          window.fetch = async function(...a){
            const r = await of.apply(this, a);
            try { const u = String(a[0] && a[0].url || a[0]);
              if (u.includes('create_email_verification_code')) {
                const t = await r.clone().text();
                window.__send.push({s:r.status, b:t.slice(0,300)});
              } } catch(e) {}
            return r; }; }"""
    )
    await page.locator("div.ds-button:has-text('Send code')").first.click()
    await asyncio.sleep(6)
    state = ""
    try:
        state = await page.evaluate("()=>document.body.innerText.slice(0,160).replace(/\\s+/g,' ')")
    except Exception:
        state = ""
    log(f"  send_code resp {json.dumps(send_resp)[:180]} | page {state!r}")
    return after_id


async def register(ctx, email):
    page = await ctx.new_page()
    code_request = {}
    def capture_request(req):
        if "create_email_verification_code" not in req.url or req.method != "POST":
            return
        try:
            body = json.loads(req.post_data or "{}")
            code_request.clear(); code_request.update(body)
        except Exception:
            pass
    page.on("request", capture_request)
    send_resp = {}
    async def capture_send(resp):
        u = resp.url
        if resp.request.method != "POST" or "deepseek" not in u:
            return
        try:
            item = {"u": u.split("?")[0][-48:], "s": resp.status}
            if "create_email_verification_code" in u:
                try:
                    item["b"] = (await resp.text())[:260]
                except Exception:
                    item["b"] = "<no body>"
            send_resp.setdefault("hits", []).append(item)
        except Exception:
            pass
    page.on("response", lambda r: asyncio.create_task(capture_send(r)))
    try:
        # 每个号使用全新 BrowserContext；直接进入注册页。先访问首页再跳注册会额外触发一轮 WAF。
        ready = False
        for attempt in range(3):
            try:
                await page.goto("https://chat.deepseek.com/sign_up", wait_until="commit", timeout=60000)
                # WAF 返回 202 后会重导航并延迟渲染，避免 wait_for_selector 被上下文销毁；轮询 DOM。
                for _ in range(50):
                    try:
                        if await page.evaluate("()=>document.querySelectorAll('input').length") >= 3:
                            ready = True
                            break
                    except Exception:
                        pass
                    await asyncio.sleep(1)
                if ready:
                    break
                raise TimeoutError("signup inputs not rendered")
            except Exception as e:
                txt = ""
                try:
                    txt = (await page.inner_text("body"))[:80].replace("\n", " ")
                except Exception:
                    pass
                log(f"  nav retry {attempt+1}: {type(e).__name__} body={txt!r}")
                await asyncio.sleep(8 + attempt * 7)
        if not ready:
            return None
        await asyncio.sleep(random.uniform(1.0, 2.0))
        solved = False
        mail_after_id = 0
        for attempt in range(3):
            if attempt:
                log(f"  reroll #{attempt}")
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=45000)
                    mail_after_id = await fill_signup(page, email, send_resp)
                except Exception as e:
                    log("  reroll nav err " + str(e)[:50])
                    return None
            else:
                mail_after_id = await fill_signup(page, email, send_resp)
            solved = await solve_captcha(page, send_resp=send_resp)
            if solved == "switch":
                return "SWITCH"
            if not solved:
                # 同一出口解不动的题会反复出现，第二次失败就换 IP，别在死题上烧时间
                if attempt >= 1:
                    log("  连解失败，换出口")
                    return "SWITCH"
            if solved:
                solve_captcha.hard = 0
                await asyncio.sleep(3)
                btns = ""
                try:
                    btns = await page.evaluate("()=>[...document.querySelectorAll('div.ds-button')].map(e=>e.innerText.trim()).slice(0,4).join('|')")
                except Exception:
                    btns = ""
                log(f"  after solve hits={len(send_resp.get('hits',[]))} btns={btns!r} resp={json.dumps(send_resp)[:700]}")
                sent = "Resend" in btns or "create_email_verification_code" in json.dumps(send_resp)
                if sent:
                    log("  验证码已发送，转入收信")
                    break
                if "Send code" in btns:
                    for _ in range(3):
                        try:
                            btn = page.locator("div.ds-button:has-text('Send code')").first
                            box = await btn.bounding_box()
                            if box:
                                await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                            else:
                                await btn.click(force=True)
                        except Exception as e:
                            log(f"  reclick err {str(e)[:50]}")
                            break
                        await asyncio.sleep(6)
                        if "create_email_verification_code" in json.dumps(send_resp):
                            sent = True
                            log(f"  重试后验证码已发送 resp={json.dumps(send_resp)[:800]}")
                            break
                        try:
                            now = await page.evaluate("()=>[...document.querySelectorAll('div.ds-button')].map(e=>e.innerText.trim()).filter(Boolean).slice(0,3).join('|')")
                        except Exception:
                            now = "?"
                        log(f"  重试后按钮 {now!r} hits={len(send_resp.get('hits',[]))}")
                        if "Resend" in now:
                            sent = True
                            break
                if not sent:
                    # 按钮没触发发码时，直接带 hCaptcha token 走页面内 fetch 主动发码。
                    tok = await page.evaluate("""()=>{
                      const ta=document.querySelector('textarea[name="h-captcha-response"],textarea[name="g-recaptcha-response"]');
                      if(ta && ta.value && ta.value.length>20) return ta.value;
                      try{ if(window.hcaptcha && window.hcaptcha.getResponse){ const v=window.hcaptcha.getResponse(); if(v && v.length>20) return v; } }catch(e){}
                      return '';
                    }""")
                    log(f"  主动发码 token_len={len(tok or '')}")
                    if tok:
                        try:
                            rr = await page.evaluate("""async (args)=>{
                              const r=await fetch('/api/v0/users/create_email_verification_code',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({email:args.e,scenario:'register',hcaptcha_token:args.t})});
                              return {s:r.status, t:(await r.text()).slice(0,240)};
                            }""", {"e": email, "t": tok})
                            log(f"  主动发码 -> {rr}")
                            if isinstance(rr, dict) and str(rr.get("s")) == "200" and "biz_code" in (rr.get("t") or ""):
                                try:
                                    bj = json.loads(rr["t"])
                                    bd = bj.get("data") or {}
                                    bc = bd.get("biz_code", bj.get("biz_code"))
                                    if bc == 0:
                                        sent = True
                                except Exception:
                                    sent = True
                        except Exception as ex:
                            log("  主动发码 err " + type(ex).__name__ + " " + str(ex)[:70])
                if not sent:
                    # 发码没真正触发时 device_id 会是上一轮残留，继续注册必得 RISK_DEVICE_DETECTED
                    log("  发码未触发，弃用本轮")
                    return None
                break
        if not solved:
            log(f"  {email}: 验证码未通过")
            return None
        # 等验证码
        code = None
        for _ in range(20):
            # 优先本地 sink（不经 D1，也不受 cloud-mail 过滤影响）
            m = cloudmail.sink_newest(email)
            if not m:
                m = cloudmail.wait_for_mail(email, mail_after_id, timeout=4, poll=2,
                                            match="verification code")
            if m:
                blob = (m.get("text") or "") + (m.get("content") or "") + (m.get("subject") or "")
                dom_digits = re.sub(r"\D", "", email.split("@")[-1])
                cs = [c for c in re.findall(r"(?<!\d)(\d{6})(?!\d)", blob) if c != dom_digits]
                if cs:
                    code = cs[0]
                    break
            await asyncio.sleep(3)
        if not code:
            log(f"  {email}: 无验证码")
            return None
        # 1) 用真实键盘输入验证码（React 受控组件：只改 value 不会更新 state，按钮会被校验拦住）
        el = await page.query_selector("input[placeholder='Code']") or await page.query_selector("input[placeholder*='ode' i]")
        if not el:
            log(f"  {email}: 找不到验证码输入框")
            return None
        try:
            await el.click(timeout=8000)
        except Exception:
            await page.evaluate("()=>{document.querySelectorAll('iframe').forEach(f=>{if(/hcaptcha/.test(f.src||''))f.style.pointerEvents='none'})}")
            await el.click(timeout=8000, force=True)
        await page.keyboard.type(str(code), delay=70)
        await asyncio.sleep(0.8)
        got_val = await el.input_value()
        if str(got_val).strip() != str(code):
            log(f"  {email}: 验证码输入不一致 ({got_val!r})")
            return None

        # 同一浏览器上下文内注册：保留 WAF Cookie、TLS/浏览器指纹与网页 device_id。
        try:
            chal_resp = await page.evaluate("""async()=>{
              const r=await fetch('/api/v0/users/create_guest_challenge',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({target_path:'/v0/users/register'})});
              return {s:r.status,t:await r.text()};}""")
            cj = json.loads(chal_resp["t"])
            biz = (cj.get("data") or {}).get("biz_data") or cj.get("biz_data") or cj
            chal = biz.get("guest_challenge") or biz
            hdr = build_guest_pow_response_header(chal)
            plain = await page.evaluate("()=>sessionStorage.getItem('__ds_sensitive_plain')||''")
            plain_body = {}
            try:
                plain_body = json.loads(plain)
            except Exception:
                pass
            device_id = (plain_body.get("device_id") or code_request.get("device_id") or
                         await page.evaluate("()=>localStorage.getItem('deepseek-device-id:chat')||localStorage.getItem('__ds_remote_feature_did')||''"))
            log(f"  register device_id={device_id[:12] if device_id else '-'} source={'encrypted-plain' if plain_body.get('device_id') else 'fallback'}")
            if not device_id:
                log("  browser register ERR missing device_id")
                return None
            reg = None
            for _try in range(3):
                try:
                    reg = await page.evaluate("""async([em,pw,code,dev,pow])=>{
              const r=await fetch('/api/v0/users/register',{method:'POST',headers:{'Content-Type':'application/json','X-DS-Guest-Pow-Response':pow},body:JSON.stringify({region:'US',locale:'en_US',os:'web',device_id:dev,payload:{email:em,email_verification_code:code,password:pw}})});
              return {s:r.status,t:await r.text()};}""", [email, PASSWORD, code, device_id, hdr])
                    break
                except Exception as e:
                    log(f"  register fetch retry {_try+1}: {str(e)[:60]}")
                    await asyncio.sleep(3)
            if not reg:
                return "SWITCH"
            rj = json.loads(reg["t"])
            data = rj.get("data") or rj
            if data.get("biz_code") == 0:
                user = (data.get("biz_data") or {}).get("user") or {}
                tok = user.get("token")
                if tok:
                    log(f"  browser register OK {email}")
                    return tok
            log(f"  browser register ERR {reg['s']} code={data.get('biz_code')} msg={data.get('biz_msg')}")
            if data.get("biz_code") == 11:
                return "RISK"
        except Exception as e:
            log(f"  browser register ERR {type(e).__name__}: {str(e)[:100]}")
        return None

        # 网页/Android 客户端回退（正常不会进入）
        await page.evaluate("""()=>{
          if(window.__reg) return 1;
          window.__reg=[];
          const of=window.fetch;
          window.fetch=async function(...a){
            const r=await of.apply(this,a);
            try{const u=String((a[0]&&a[0].url)||a[0]||'');
              if(u.includes('/users/register')||u.includes('create_email')||u.includes('/users/login')){
                const t=await r.clone().text();
                window.__reg.push({u:u.split('?')[0],s:r.status,b:t.slice(0,400)});}
            }catch(e){}
            return r;};
          return 1;}""")
        # 3) 第一次 hCaptcha 仅用于发邮件；Sign up 会触发第二个 register challenge。
        # 只点击一次，然后等待：注册请求 / 第二次 challenge / token 三者之一。
        async def _fired():
            try:
                return bool(await page.evaluate("()=> (window.__reg||[]).length"))
            except Exception:
                return False

        async def _token():
            try:
                return await page.evaluate("(()=>{try{return JSON.parse(localStorage.getItem('userToken')).value}catch(e){return null}})()")
            except Exception:
                return None

        async def _active_challenge():
            for f in page.frames:
                if "hcaptcha" not in f.url or "challenge" not in f.url:
                    continue
                try:
                    e = await f.frame_element()
                    if not await e.is_visible():
                        continue
                    box = await e.bounding_box()
                    if box and box["width"] > 200 and box["height"] > 200 and box["y"] > -1000:
                        return True
                except Exception:
                    pass
            return False

        # 恢复 hCaptcha iframe 交互；发码阶段为避免遮挡可能改过 pointer-events，
        # 若不恢复，Sign up 的第二次 invisible execute 不会启动。
        await page.evaluate("()=>document.querySelectorAll('iframe').forEach(f=>{if(/hcaptcha/.test(f.src||''))f.style.pointerEvents=''})")
        btn = page.locator("div.ds-button:has-text('Sign up')").first
        if not await btn.count():
            log("  Sign up 按钮未找到")
            return None
        # 直接调用 React 绑定的真实 onClick，避免 hCaptcha iframe / DOM 覆盖层让物理点击静默失效。
        invoked = await page.evaluate("""()=>{
          const b=[...document.querySelectorAll('div.ds-button')].find(e=>/^\s*sign\s*up\s*$/i.test((e.innerText||'').trim()));
          if(!b)return false;
          const k=Object.keys(b).find(x=>x.startsWith('__reactProps$'));
          const fn=k&&b[k]&&b[k].onClick;
          if(typeof fn!=='function')return false;
          fn({currentTarget:b,target:b,nativeEvent:new MouseEvent('click'),preventDefault(){},stopPropagation(){},isDefaultPrevented(){return false},isPropagationStopped(){return false},persist(){}});
          return true;}""")
        if not invoked:
            try:
                await btn.click(timeout=8000)
            except Exception:
                await btn.click(force=True, timeout=5000)

        second_seen = False
        for _ in range(35):
            if await _token() or await _fired():
                break
            if await _active_challenge():
                second_seen = True
                log("  register hCaptcha -> solve")
                solved2 = await solve_captcha(page, budget=110)
                if not solved2:
                    log(f"  {email}: register hCaptcha 未通过")
                    return None
                # hCaptcha callback 通常自动续发 register；没有则再点一次按钮。
                await asyncio.sleep(2)
                if not await _fired() and not await _token():
                    try:
                        await btn.click(force=True, timeout=5000)
                    except Exception:
                        pass
            await asyncio.sleep(1)

        if not await _fired() and not await _token():
            diag = await page.evaluate("""()=>({
              toast:(document.querySelector('[class*=toast],[class*=message],[class*=error]')||{}).innerText||'',
              code:(()=>{const i=[...document.querySelectorAll('input')].find(x=>(x.placeholder||'')==='Code');return i?i.value:'-';})(),
              btns:[...document.querySelectorAll('div.ds-button,button')].map(e=>(e.innerText||'').trim()).filter(Boolean).slice(0,8)})""")
            log(f"  {email}: 注册未触发 second={second_seen} code={diag['code']} toast={diag['toast'][:60]!r} btns={diag['btns']}")
            return None
        await asyncio.sleep(5)
        # 先看 token：注册成功会直接跳进聊天页，body 文案各异，不能靠它判断
        tok = await page.evaluate("(()=>{try{return JSON.parse(localStorage.getItem('userToken')).value}catch(e){return null}})()")
        if not tok:
            for _ in range(10):
                await asyncio.sleep(2)
                tok = await page.evaluate("(()=>{try{return JSON.parse(localStorage.getItem('userToken')).value}catch(e){return null}})()")
                if tok:
                    break
        if tok:
            return tok
        body = (await page.inner_text("body"))[:160]
        if "New chat" in body:
            tok = await page.evaluate("(()=>{try{return JSON.parse(localStorage.getItem('userToken')).value}catch(e){return null}})()")
            if tok:
                return tok
            log(f"  {email}: 已登录但无 userToken")
            return None
        reg = await page.evaluate("()=>window.__reg||[]")
        if reg:
            last = reg[-1]
            log(f"  {email}: 注册返回 {last['s']} {last['b'][:110]}")
        else:
            log(f"  {email}: 未发出注册请求 body={body[:50]!r}")
        return None
        tok = await page.evaluate("(()=>{try{return JSON.parse(localStorage.getItem('userToken')).value}catch(e){return null}})()")
        if not tok:
            log(f"  {email}: 无 userToken")
            return None
        return tok
    finally:
        try:
            await page.close()
        except Exception:
            pass


async def new_context(browser):
    dp = json.load(open("/opt/deepseek2api/device_profile.json"))
    # 每个注册账号是一台全新设备，但同一账号的发码与注册阶段固定复用这一组 ID。
    dp["profile_id"] = os.urandom(8).hex()
    dp["device_id"] = str(uuid.uuid4())
    dp["remote_did"] = str(uuid.uuid4())
    ctx = await browser.new_context(
        viewport=dp["viewport"], screen=dp["screen"], user_agent=dp["ua"],
        locale=dp["locale"], timezone_id=dp["timezone"], device_scale_factor=1,
        is_mobile=False, has_touch=False,
        extra_http_headers={
            "sec-ch-ua": '"Google Chrome";v="156", "Chromium";v="156", "Not_A Brand";v="24"',
            "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
        },
    )
    await ctx.add_init_script("const p=" + json.dumps(dp) + ";(" + """(p)=>{
      const prop=(o,k,v)=>{try{Object.defineProperty(o,k,{get:()=>v,configurable:true})}catch(e){}};
      prop(Navigator.prototype,'platform',p.platform); prop(Navigator.prototype,'languages',p.languages);
      prop(Navigator.prototype,'language',p.languages[0]); prop(Navigator.prototype,'hardwareConcurrency',p.hardwareConcurrency);
      prop(Navigator.prototype,'deviceMemory',p.deviceMemory); prop(Navigator.prototype,'maxTouchPoints',0);
      prop(Navigator.prototype,'webdriver',false);
      for(const [k,v] of Object.entries(p.screen)) prop(Screen.prototype,k,v);
      if(navigator.userAgentData){
        prop(NavigatorUAData.prototype,'platform',p.platform_ch); prop(NavigatorUAData.prototype,'mobile',false);
        const old=NavigatorUAData.prototype.getHighEntropyValues;
        NavigatorUAData.prototype.getHighEntropyValues=async function(h){const r=await old.call(this,h);return {...r,platform:p.platform_ch,platformVersion:p.platform_version,architecture:p.arch,bitness:p.bitness,model:'',uaFullVersion:'156.0.0.0'};};
      }
      const gp=WebGLRenderingContext.prototype.getParameter;
      WebGLRenderingContext.prototype.getParameter=function(x){if(x===37445)return p.webgl_vendor;if(x===37446)return p.webgl_renderer;return gp.call(this,x)};
      const gp2=window.WebGL2RenderingContext&&WebGL2RenderingContext.prototype.getParameter;
      if(gp2)WebGL2RenderingContext.prototype.getParameter=function(x){if(x===37445)return p.webgl_vendor;if(x===37446)return p.webgl_renderer;return gp2.call(this,x)};
      // DeepSeek 会在发送前 AES-CBC 加密敏感 body；在 SubtleCrypto.encrypt 入口只读抓取明文，
      // 用于让 register 精确复用 create_email_verification_code 的 device_id。
      try{
        const enc=SubtleCrypto.prototype.encrypt;
        SubtleCrypto.prototype.encrypt=async function(alg,key,data){
          try{if(alg&&String(alg.name).toUpperCase()==='AES-CBC'){
            const txt=new TextDecoder().decode(data);
            if(txt.includes('device_id')&&(txt.includes('email')||txt.includes('verification_code'))){
              sessionStorage.setItem('__ds_sensitive_plain',txt);
            }
          }}catch(e){}
          return enc.call(this,alg,key,data);
        };
      }catch(e){}
      try{localStorage.setItem('deepseek-device-id:chat',p.device_id);localStorage.setItem('__ds_remote_feature_did',p.remote_did)}catch(e){}
    }""" + ")(p);")
    await hc_gemini.install_hooks(ctx)
    return ctx


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--count", type=int, default=100)
    ap.add_argument("--target-total", type=int, default=0,
                    help="账号池总目标；例如 100 会从当前已有数量继续补到 100")
    ap.add_argument("--delay", type=int, default=120)
    args = ap.parse_args()
    have = done_emails()
    if args.target_total:
        args.count = max(0, args.target_total - len(have))
    log(f"pool 已有 {len(have)} 个可用账号")
    ok = 0
    fails = 0
    node_i = 0
    # 启动时换到一个没用过的出口，避免沿用上次被风控标记的节点
    use_node(node_i)
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp(CDP)
        ctx = await new_context(b)
        while ok < args.count:
            # Cloud Mail Worker 暂时 5xx 时不要退出整个批跑；指数退避并保留断点。
            try:
                email = cloudmail.create_mailbox("ds" + str(random.randint(10, 99)))
            except Exception as e:
                wait = 20
                log(f"  mailbox ERR {type(e).__name__}: {str(e)[:100]} ; sleep {wait}s")
                await asyncio.sleep(wait)
                continue
            if email in have:
                continue
            try:
                rid = cloudmail.add_route(email)
                log(f"  sink 路由 {email} -> {'ok' if rid else 'FAIL'}")
            except Exception as e:
                log(f"  sink 路由 ERR {type(e).__name__} {str(e)[:60]}")
            log(f"[{ok+1}/{args.count}] {email}")
            try:
                tok = await register(ctx, email)
            except Exception as e:
                log(f"  err {type(e).__name__}: {str(e)[:80]}")
                tok = None
                if "TargetClosed" in type(e).__name__ or "has been closed" in str(e):
                    try:
                        b = await p.chromium.connect_over_cdp(CDP)
                        ctx = await new_context(b)
                        log("  浏览器重连完成")
                    except Exception as e2:
                        log(f"  重连失败 {str(e2)[:60]}")
            finally:
                try:
                    cloudmail.del_route(email)
                except Exception:
                    pass
            if tok in ("SWITCH", "RISK"):
                node_i += 1
                use_node(node_i)
                log("  设备风控，换出口和新指纹" if tok == "RISK" else "  换出口")
                try:
                    await ctx.close()
                except Exception:
                    pass
                ctx = await new_context(b)
                await asyncio.sleep(4)
                continue
            if tok:
                save({"email": email, "password": PASSWORD, "token": tok, "ts": int(time.time())})
                ok += 1
                fails = 0
                log(f"  OK token={tok[:12]}… (累计 {len(done_emails())})")
                mark_good(current_host())
                # 每个号换一次出口与完整设备指纹，避免同一 IP 累积标记。
                if ok < args.count:
                    node_i += 1
                    use_node(node_i)
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    ctx = await new_context(b)
                    await asyncio.sleep(5)
            else:
                msg = ""
                try:
                    msg = (await ctx.pages[-1].inner_text("body"))[:80] if ctx.pages else ""
                except Exception:
                    msg = ""
                risk = tok == "RISK"
                transient = risk or any(x in str(msg) for x in ("took too long", "ERR_", "can’t be reached", "can't be reached", "403 ERROR"))
                if transient:
                    log("  设备风控/出口不通，立刻换节点" if risk else "  出口不通，立刻换节点")
                    fails = 0
                    node_i += 1
                    use_node(node_i)
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    ctx = await new_context(b)
                    await asyncio.sleep(4)
                    continue
                fails += 1
                log(f"  FAIL ({fails})")
                if fails >= 2:
                    fails = 0
                    node_i += 1
                    use_node(node_i)
                    try:
                        await ctx.close()
                    except Exception:
                        pass
                    ctx = await new_context(b)
                    await asyncio.sleep(4)
            wait = args.delay + random.randint(0, 4)
            log(f"  sleep {wait}s")
            await asyncio.sleep(wait)
    log(f"DONE ok={ok}")


if __name__ == "__main__":
    asyncio.run(main())
