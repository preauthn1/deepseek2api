# DeepSeek2API

![DeepSeek2API hero](readme/assets/hero.svg)

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-compatible-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Docker](https://img.shields.io/badge/Docker-ready-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![License: GPLv3](https://img.shields.io/badge/License-GPLv3-blue.svg)](LICENSE)

**DeepSeek2API** 是一个面向自托管场景的 FastAPI 网关和 Python 客户端：将 DeepSeek App 协议封装为 OpenAI 风格接口，支持流式输出、思考内容、多账号轮换、临时失败切换，以及基于 DeepSeek TTS 的音频接口。

> [!IMPORTANT]
> 本仓库只包含网关、客户端、协议实现和公开配置示例。注册机、批量注册、验证码/邮箱自动化、代理桥、浏览器 profile、账号池、token、密码、session、日志和生产部署文件均不发布。

## 功能

- `GET /v1/models`：返回当前网关模型目录。
- `POST /v1/chat/completions`：OpenAI Chat Completions 风格接口，支持非流式和 SSE 流式响应。
- 思考模式：通过 `thinking.type` 或 `reasoning_effort` 控制，并返回 `reasoning_content`。
- 多账号轮换：按配置中的账号轮询；认证失败、限流和临时传输故障进入内存冷却并自动切换。
- 会话隔离：不传会话 ID 时创建独立根会话；传 `X-Conversation-Id` 时在网关进程内复用会话。
- TTS：`GET /v1/audio/voices`、`POST /v1/audio/speech`，接收 Opus 后可转换为 MP3。
- Python 客户端：包含请求签名所需的 AES/RSA 加密、DeepSeekHashV1 PoW、SSE 解析和聊天会话操作。
- `/docs`、`/redoc` 和 `/healthz`：用于本地调试和轻量健康检查。

## 边界与兼容性

| 项目 | 说明 |
| --- | --- |
| 上游协议 | DeepSeek Android App 协议；协议变化可能导致接口失效 |
| 对外协议 | OpenAI 风格 `/v1/models`、`/v1/chat/completions`，以及 OpenAI 风格音频路径 |
| 模型 | `deepseek-flash`、`deepseek-v4-pro`；旧名称是否可用取决于网关版本 |
| 鉴权 | 网关配置中的 `keys`；未配置 key 时不启用网关鉴权 |
| 账号 | 由使用者自行提供合法、可用的 session token；本仓库不提供账号或 token |
| 状态 | 账号冷却、连接池和会话映射均为进程内内存状态 |
| 许可 | 本项目 GPLv3；DeepSeek 服务、模型和商标归其各自权利人所有 |

请遵守 DeepSeek 服务条款、适用法律和上游限流规则。逆向或非官方协议具有不稳定性；生产环境应优先评估官方 API。

## 快速开始

### 1. 准备配置

复制示例并填写自己的值。不要把真实配置提交到 Git：

```bash
cp config.example.json config.json
```

`config.json` 最小结构：

```json
{
  "keys": ["change-me-to-a-random-client-key"],
  "accounts": [
    {
      "email": "operator@example.com",
      "token": "your-own-session-token"
    }
  ]
}
```

网关只要求 `accounts[].token`。`email` 仅作为账号池的稳定标识，不用于登录；密码、验证码和注册流程不属于本项目。

### 2. 准备 Android 会话元数据

客户端需要设备元数据来构造上游请求头。把你自己的脱敏 session 文件放在本机安全路径，并通过环境变量指定：

```bash
export DS_APP_SESSION="$HOME/.config/deepseek2api/session.json"
export DS2API_CONFIG="$PWD/config.json"
```

示例 session：

```json
{
  "device_id": "replace-with-a-random-device-id",
  "shumei_device_id": "replace-with-a-random-device-id",
  "locale": "en_US",
  "android_sdk": 34,
  "app_version": "2.8.0"
}
```

不要把 token 放进这个示例；运行时 token 从 `config.json` 读取。

### 3. 本地运行

```bash
python3.11 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
DS2API_CONFIG="$PWD/config.json" DS_APP_SESSION="$HOME/.config/deepseek2api/session.json" \
  python gateway.py
```

服务默认监听 `0.0.0.0:5001`。可以用 `DS_HOST` 和 `DS_PORT` 覆盖：

```bash
DS_HOST=127.0.0.1 DS_PORT=5001 python gateway.py
```

健康检查：

```bash
curl http://127.0.0.1:5001/healthz
```

### 4. Docker

```bash
cp config.example.json config.json
# 编辑 config.json，填写自己的 key 和 token
DS_APP_SESSION="$HOME/.config/deepseek2api/session.json" docker compose up -d --build
curl http://127.0.0.1:5001/healthz
```

Docker Compose 以只读方式挂载 `config.json` 和 session 文件。请在反向代理、访问控制和网络层保护网关，不要把带有上游能力的服务直接暴露给公网。

## API 示例

### 模型列表

```bash
curl -H 'Authorization: Bearer change-me-to-a-random-client-key' \
  http://127.0.0.1:5001/v1/models
```

### 普通对话

```bash
curl http://127.0.0.1:5001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer change-me-to-a-random-client-key' \
  -d '{
    "model": "deepseek-flash",
    "messages": [{"role": "user", "content": "用一句话解释哈希表"}],
    "thinking": {"type": "disabled"},
    "stream": false
  }'
```

### 流式对话

```bash
curl -N http://127.0.0.1:5001/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer change-me-to-a-random-client-key' \
  -d '{
    "model": "deepseek-flash",
    "messages": [{"role": "user", "content": "写一个简短的 Python 例子"}],
    "thinking": {"type": "enabled"},
    "stream": true
  }'
```

### TTS

```bash
curl -H 'Authorization: Bearer change-me-to-a-random-client-key' \
  http://127.0.0.1:5001/v1/audio/voices

curl http://127.0.0.1:5001/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer change-me-to-a-random-client-key' \
  -d '{"input":"你好，这是一个语音测试。", "voice":"mira", "response_format":"mp3"}' \
  --output speech.mp3
```

TTS 上游当前以 Opus 帧传输，网关会封装为 Ogg/Opus；请求 `mp3` 时还需要镜像或主机中存在 `ffmpeg`。

## Python 客户端

```python
from deepseek_client import DeepSeekClient

client = DeepSeekClient(token="your-own-session-token")
try:
    session_id = client.create_session()["chat_session"]["id"]
    result = client.completion(
        session_id,
        "解释什么是向量数据库",
        thinking_enabled=True,
        search_enabled=False,
    )
    print(result["text"])
finally:
    client.close()
```

低层客户端还提供 `completion_stream`、会话管理、消息历史、编辑、重新生成、文件上传、分享和 TTS 相关方法。请以 `deepseek_client/client.py` 的实际签名为准。

## 目录结构

```text
.
├── gateway.py                         # FastAPI 网关与 OpenAI 风格路由
├── deepseek_client/
│   ├── client.py                      # 上游客户端、SSE 和会话操作
│   ├── crypto.py                      # RSA-OAEP + AES-CBC 请求加密
│   └── pow_solver.py                  # DeepSeekHashV1 WASM PoW
├── ds_tts.py                          # Opus WebSocket 接收、Ogg 封装和 MP3 转码
├── sha3_wasm_bg.7b9ca65ddd.wasm       # PoW 运行时
├── config.example.json                # 脱敏配置模板
├── Dockerfile
└── docker-compose.yml
```

## 开发与验证

本仓库禁止提交凭据、会话、运行数据、注册流程、验证码自动化和部署私密。提交前执行：

```bash
python3 -m compileall -q gateway.py ds_tts.py deepseek_client
python3 -m json.tool config.example.json >/dev/null
```

不需要上游账号即可完成语法和模板检查；真实上游请求需要你自己的账号、合法网络环境和服务端可用性。不要在日志、issue 或 CI 输出中打印 token、Authorization header、邮箱密码或完整响应。

## 贡献

欢迎提交协议兼容性修复、脱敏文档、测试和可复现的错误报告。请使用合成数据，不要提交生产日志、账号、session、浏览器 profile、代理凭据或验证码材料。

## 致谢

- [DeepSeek](https://www.deepseek.com/)：上游服务与模型。
- [FastAPI](https://fastapi.tiangolo.com/)、[httpx](https://www.python-httpx.org/)、[websockets](https://websockets.readthedocs.io/)、[wasmtime](https://wasmtime.dev/)。
- README 结构参考了 [readme-ai](https://github.com/eli64s/readme-ai) 与 [readmeX](https://github.com/aibox22/readmeX) 的文档组织方式。

## 许可证

本项目以 [GNU GPLv3](LICENSE) 发布。第三方依赖和上游服务仍受各自许可证、服务条款和使用限制约束。
