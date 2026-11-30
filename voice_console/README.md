# 本机控制台（voice_console）

机器人只做两件事：把麦克风音频推上来、把收到的音频放出来。唤醒、识别、对话、唱歌、动作指令与界面全部在这台电脑上完成。

## 快速开始

日常只用双击 `打开控制台.bat`：

1. 浏览器自动打开**启动器**（`127.0.0.1:8771`），停在一级「01 服务」；
2. 点「启动」→ 拉起服务 → 服务就绪 → 签发令牌，三步逐条打勾；
3. 点「打开控制台」：首次会先落到「访问令牌」页（令牌默认是圆点，点一下才显示），复制后再进登录页粘贴；
4. 登录一次管 7 天。想停服务就点「停止并退出」，服务、Caddy 与启动器一起收掉。

启动器只显示错误行，完整输出在 `data/service.log`，启动器自身日志在 `data/launcher.log`。

调试时也可以直接用命令行启动，行为一致，只是多一个黑窗口：

```bash
cd voice_console
python app.py
```

浏览器打开 `http://127.0.0.1:8770`，用启动器令牌页里的令牌登录。

## 目录结构

```
voice_console/
├─ app.py                 # FastAPI 应用：实时链路、动作、音乐、资料库、机器人管理
├─ launcher.py            # 启动器：起停服务、生成令牌、托管 Caddy
├─ settings.py            # 配置默认值、深合并、令牌轮换、文件权限收紧
├─ robots.py              # 多机器人选择层（纯计算，可离线测）
├─ robotpair.py           # 一键接入：SSH 写配置、补依赖、装服务、体检
├─ tunnel.py              # cloudflared 隧道与地址同步
├─ netlink.py             # 局域网地址探测、接入模式切换
├─ switchplan.py          # 切换模型 / 音色的耗时预估
├─ tlsinfo.py             # 本机证书信息（SAN、有效期、指纹）
├─ wakeword.py            # sherpa-onnx 关键词检测与词表生成
├─ greeting.py            # 欢迎语与短提示音的合成缓存
├─ providers/             # 豆包、通义千问适配层（统一 build_session 接口）
├─ static/                # 控制台前端（原生 JS，无构建）
├─ launcher/              # 启动器前端
├─ models/                # 唤醒词模型（KWS，含开流触发音频）
├─ tools/                 # caddy.exe、cloudflared.exe
└─ data/                  # 运行时生成，不入库
```

## 数据流

```
浏览器 ── HTTP/WS ──▶ app.py ──▶ providers（豆包 / 千问）──▶ 云端实时语音
                        │
机器人 ── WS 16k PCM ──▶ │ 唤醒词 → 会话 → 意图（动作 / 点歌 / 天气 / 问答）
                        │
机器人 ◀─ WS 24k PCM ──┘ 回答、欢迎语、音乐、提示音
```

- 上行固定 16 kHz、单声道、20 ms 一帧；下行固定 24 kHz。
- 只有被选中的机器人会收到下行音频；待接入机器人的上行帧在服务端直接丢弃。
- 麦克风只在「开启实时语音」并且会话需要时采集；关闭后不再有任何上行。

## 访问控制

- 访问令牌同时用于浏览器登录和机器人通道鉴权，32 位 URL 安全随机串，首次启动自动生成。
- 登录失败按累计次数递增冷却：8 次 60 秒、20 次 600 秒、50 次 3600 秒；本机回环来源不计数。
- 令牌只以掩码形式下发到前端，完整值只在启动器令牌页显示 10 秒。
- `data/config.json`、`data/service.log`、`data/tls/` 下的私钥都会收紧到当前系统用户可读。
- 启动器只接受回环 Host，写操作要求自定义请求头，避免恶意网页跨站调用。

## 网络方案

| 形态 | 说明 |
| --- | --- |
| 局域网 | 机器人回连 `ws://<电脑IP>:8770/robot`；电脑换 IP 后点一次「一键接入机器人」重写地址 |
| 局域网 TLS | Caddy 在本机终结 TLS，机器人走 `wss://elf3-console.local:8443/robot`，证书自签、12 小时自动续期 |
| 公网隧道 | cloudflared 出站连接，拿到 `wss://<随机子域>.trycloudflare.com/robot`；断线自动重启并同步新地址 |

切换接入模式需要通过 SSH 登录机器人改写配置，所以只允许在同一局域网内切换，且切换前会二次确认。

## 唤醒与欢迎语

- 唤醒词用 sherpa-onnx KWS 本地推理，词表由界面上的标签生成拼音 token 文件 `data/keywords.txt`。
- 停止词、确认词各有一份独立词表，互不覆盖。
- 唤醒后先播固定欢迎语：文本、音色、模型任一变化都会重新合成并缓存到 `data/greeting.pcm`。
- 动作确认、点歌播报等短提示同样预合成，按 `(provider, voice, text)` 分开缓存到 `data/prompts/`。
- 免唤醒模式不检测唤醒词，也不播欢迎语，适合连续对话；嘈杂环境容易误收环境音。

## 模型与音色

| 模型 | 能力 |
| --- | --- |
| 豆包 Seeduplex | 实时语音对话、唱歌、可调语速与音量 |
| 通义千问 Qwen-Audio | 实时语音对话、资料库要点提炼；不支持唱歌 |

切换模型或音色会结束当前会话、重新合成欢迎语、再自动重建会话。界面会先给出预计耗时，切换完成后按实测校准。

## 人设与资料库

- 两个模型共用一份人设，保存在 `config.persona.text`（界面入口「人设与资料」）。
- 资料库支持 `txt / md / pdf / docx`，单文件 ≤ 5 MB；上传后用千问实时语音模型提炼要点。
- 要点追加在人设之后作为回答参考，末尾附「关键信息原文」段，保证价格、电话等字符串逐字照抄。
- 索引在 `data/qa_docs.json`，原文件在 `data/qa_docs/`；每篇可单独启用、改写要点或重新整理。

## 音乐

- 曲库目录默认 `data/music`，可改到任意绝对路径并整体搬移。
- 支持 WAV / MP3 / FLAC / OGG / M4A / AAC / OPUS，单文件 ≤ 40 MB；上传后解码成 24 kHz PCM 缓存。
- 点歌先查曲库：命中放原曲，未命中由豆包现场演唱；千问只做语音说明。
- 播放期间只处理停止词与新的点歌请求，避免歌词触发动作；动作请求会先停歌再确认。
- 索引 `data/music.json`，播放审计 `data/music.jsonl`。

## 天气

- 地区可手填城市，或按公网 IP 粗略识别；经纬度回填后缓存在 `data/geo_cache.json`。
- 数据源 Open-Meteo / wttr.in，缓存 10 / 20 / 30 分钟三档；请求失败时沿用最近一次结果并标注取数时间。
- 对话里的优先级：停止 > 点歌 > 天气 > 动作。

## 语音动作

- 白名单只有五个：鼓掌、挥手、握手、敬礼、跳舞；控制台与机器人端各校验一次。
- 识别到动作先播报确认语，30 秒内等到肯定答复才执行；否定、犹豫、疑问一律取消。
- 11 个确认词由本机 KWS 直接判定，播报结束即生效；其余说法走云端转写，延迟更高。
- 动作经机器人网关 `/control/intent` 下发，走原厂安全节点，不绕过急停与零力矩保护。
- 跳舞默认 12 秒自动收，也可用停止词提前结束；执行记录写入 `data/actions.jsonl`。

## 多机器人

- 同一网络可以有多台机器人同时连上，但只有「当前连接机器人」拿语音通道。
- 待接入机器人保持连接、麦克风关闭、上行帧丢弃，不会被踢下线（踢了会重连互抢）。
- 当前机器人掉线不自动改选，重连后自动接回；退出控制台不保留选择记录，下次以第一台上线者为准。

## 主要接口

| 分组 | 接口 |
| --- | --- |
| 认证 | `POST /api/auth/login`、`POST /api/auth/logout`、`GET /api/auth/status`、`POST /api/auth/rotate` |
| 配置 | `GET /api/bootstrap`、`POST /api/config` |
| 语音 | `POST /api/voice/start`、`POST /api/voice/stop`、`POST /api/voice/toggle`、`POST /api/voice/hands-free`、`POST /api/interrupt` |
| 唤醒 | `POST /api/wake/test`、`POST /api/greeting/synth` |
| 机器人 | `GET /api/robots`、`POST /api/robots/select`、`POST /api/robot/pair`、`POST /api/robot/provision`、`GET /api/robot/url`、`GET /api/robot/install` |
| 链路 | `GET /api/link`、`POST /api/link/mode`、`POST /api/link/lan`、`POST /api/link/ssh/*`、`POST /api/link/sync` |
| 音乐 | `GET /api/music/list`、`POST /api/music/upload`、`POST /api/music/play`、`POST /api/music/stop`、`POST /api/music/sing`、`POST /api/music/scan` |
| 资料库 | `GET /api/qa/list`、`POST /api/qa/upload`、`POST /api/qa/{id}/summary`、`POST /api/qa/{id}/toggle`、`DELETE /api/qa/{id}` |
| 天气 | `GET /api/weather`、`POST /api/weather/speak`、`GET /api/region`、`POST /api/region`、`POST /api/region/locate` |
| 通道 | `WS /robot`（机器人）、`WS /ws/console`（浏览器状态推送） |

## 配置

`data/config.json` 由 `settings.py` 的默认值深合并生成，界面每次只提交当前页的字段，不会清掉其它页。

| 段 | 内容 |
| --- | --- |
| `server` | 监听地址与端口、令牌、登录限流、TLS 开关、代理信任 |
| `robot` | 机器人地址、SSH 账号、麦克风与扬声器设备、主机指纹 |
| `region` / `weather` | 城市与经纬度、数据源、缓存时长、播报开关 |
| `models` | 当前模型、两家 Key、音色、语速、音量、唱歌开关、人设 |
| `wake` | 唤醒词、阈值、得分、免唤醒 |
| `session` | 空闲超时、提示音、欢迎语、自动表情、本机播放 |
| `actions` | 动作开关、确认超时与确认词、跳舞时长与配乐 |
| `music` | 曲库目录、匹配阈值、停止词、打断策略、上传上限 |

## 依赖

`requirements.txt` 是顶层依赖，`installer/requirements.lock.txt` 是完整闭包（35 条）。安装器会从 `installer/packages` 离线安装并逐条核对版本。

- Web：fastapi、uvicorn、websockets、httpx
- 音频与唤醒：numpy、sherpa-onnx、sentencepiece、pypinyin
- 机器人接入：paramiko
