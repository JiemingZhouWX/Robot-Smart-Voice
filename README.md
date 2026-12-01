# ELF3 智能语音工作台 1.0

面向 ELF3 人形服务机器人的实时语音交互系统。机器人本体只负责**采音与放音**，唤醒词识别、语音对话、唱歌、动作指令与全部界面都运行在一台 Windows 电脑上。

一套系统包含三部分：

- **本机控制台**（Python + FastAPI）：唤醒词、实时语音链路、点歌与唱歌、语音动作、资料库问答、天气、机器人管理；
- **浏览器界面**：启动器、登录页、控制台主界面，全部本地访问；
- **机器人端代理**（单文件 `agent.py`）：`arecord` 推流、`aplay` 放音、表情桥接，不做任何语义处理。

```
Robot (ELF3)                              本机 Windows
┌──────────────────────┐                  ┌───────────────────────────────┐
│ agent.py             │   WS 16 kHz PCM  │ voice_console/                │
│  arecord → 上行       │ ───────────────▶ │  唤醒词（sherpa-onnx KWS）     │
│  aplay   ← 下行       │ ◀─────────────── │  豆包 / 通义千问 实时语音      │
│  /head_face/set 表情  │   WS 24 kHz PCM  │  音乐库 · 动作 · 天气 · 资料库 │
└──────────────────────┘                  │  浏览器界面 :8770              │
                                          └───────────────────────────────┘
```

## 与 v1.0-beta1 的差异

对照版本：[v1.0-beta1](https://github.com/JiemingZhouWX/Robot-Smart-Voice/tree/v1.0-beta1)

| 项目 | v1.0-beta1 | 1.0 |
| --- | --- | --- |
| 版本标识 | 控制台构建号 8.3，静态资源 `?v=52` | 统一 1.0，静态资源 `?v=1.0`，安装包 `elf3-voice-console-v1.0` |
| 音频解码 | 依赖本机解码器（miniaudio / wave） | 随包 FFmpeg（`tools/ffmpeg.exe` + 运行库），mp3 / m4a / flac 开箱即用，仍保留 miniaudio / wave 兜底 |
| 资料解析 | PDF / docx 解析路径有限 | PDF 用 PyMuPDF、docx 用 python-docx，均随包离线安装 |
| 退出流程 | 停止服务时未校验加密服务是否关闭 | 确认后台进程已退出、关闭 8443 加密监听；任一步失败返回明确原因，不再出现「界面已退出、8443 仍在监听」 |
| 离线依赖 | 35 个 wheel | 38 个 wheel（新增 PyMuPDF、python-docx、lxml） |
| 唤醒词模型 | 36 MB，包含多组未使用的 onnx | 13 MB，只保留实际加载的 epoch-12 三件套与开流音频 |
| 源码体积 | `app.py` 279 KB、`settings.py` 24 KB | `app.py` 228 KB、`settings.py` 8.8 KB（重构与注释收敛） |
| 接口 | — | HTTP / WebSocket 路径集合与 beta 完全一致，逐条比对无新增、无删除 |
| 未使用代码 | 保留 `robot_voice/providers.py` 兼容层 | 已移除 |

## 功能

| 模块 | 说明 |
| --- | --- |
| 唤醒 | 本地 sherpa-onnx 关键词检测，默认唤醒词「小纤小纤」，可自定义多个词；支持免唤醒连续对话 |
| 实时对话 | 豆包 Seeduplex 或通义千问实时语音，端到端语音进、语音出；人设、音色、语速、音量可调 |
| 唱歌 | 曲库内歌曲直接播放；曲库没有的歌由实时模型现场演唱（千问不支持唱歌，界面会提前提示） |
| 音乐库 | 上传、扫描目录、按歌名点播、停止词打断、开唱前播报；随包 FFmpeg 负责解码 |
| 语音动作 | 鼓掌 / 挥手 / 握手 / 敬礼 / 跳舞，先二次确认再执行，带冷却与超时；动作由机器人网关话题下发 |
| 表情联动 | 仅 `awkward` / `think` / `dance` 三种状态表情，跟随待机、思考、说话自动切换 |
| 资料库问答 | 上传 docx / pdf / txt / md，提炼要点后作为迎宾知识；可逐条启用、改写要点 |
| 天气与地区 | 按城市或经纬度查询，多数据源，缓存时长可调 |
| 多机器人 | 同一网络多台机器人共存，同一时刻只有被选中的一台参与语音；掉线不自动改选 |
| 接入方式 | 局域网直连或局域网 TLS（Caddy 自签，8443），或 cloudflared 隧道跨网；切换前会确认网络条件 |
| 一键部署 | 安装器负责 Python 环境、38 个离线依赖、机器人端文件同步、服务安装与体检 |

## 目录结构

```
.
├─ 一键安装.bat               # 新电脑第一步：装环境
├─ install_config.json        # 安装器配置（Python 版本、依赖位置、同步脚本）
├─ 操作手册.md                # 面向使用者的操作说明
├─ 新电脑部署.md              # 从零部署到一台新电脑
├─ voice_console/             # 本机控制台
│  ├─ app.py                  # FastAPI 应用、实时链路、全部接口
│  ├─ launcher.py             # 启动器：起停服务、令牌、Caddy 生命周期
│  ├─ kws_assets.py           # 唤醒词资源清单（模型文件名与开流音频）
│  ├─ providers/              # 豆包 / 通义千问 适配层
│  ├─ static/                 # 控制台前端（原生 JS，无构建步骤）
│  ├─ launcher/               # 启动器前端
│  ├─ models/                 # 唤醒词模型（3 个 onnx + tokens + 开流音频）
│  ├─ tools/                  # caddy.exe、cloudflared.exe、ffmpeg.exe 及运行库
│  └─ data/                   # 运行时生成；仅 caddy/Caddyfile 入库
├─ robot_voice/               # 机器人端
│  ├─ agent.py                # 推流 / 放音 / 表情桥接
│  ├─ install.sh              # systemd 用户服务安装脚本
│  ├─ offline_install.py      # 离线安装 websockets
│  ├─ vendor/                 # 离线 wheel
│  └─ face/                   # 表情资源、桥接服务、udev 规则
└─ installer/                 # 安装器
   ├─ install.py              # 环境准备、依赖校验、打包自检
   ├─ requirements.lock.txt   # 38 个依赖的完整闭包
   ├─ packages/               # 与锁文件同版本的离线 wheel
   └─ sync_net.py             # 把本机地址同步给机器人
```

## 环境要求

| 项 | 要求 |
| --- | --- |
| 电脑系统 | Windows 10 / 11，64 位 |
| Python | 3.11（安装器准备独立环境，不碰系统 Python / Anaconda） |
| 磁盘 | 仓库约 330 MB；装完依赖再占约 300 MB |
| 网络 | 与机器人同一局域网，或使用公网隧道 |
| 机器人 | Ubuntu 22.04 / x86_64，系统 `python3` ≥ 3.10，当前用户在 `audio` 组 |

## 快速开始

1. **准备 Python 基座**：仓库不含 Miniconda 安装包（单文件约 154 MB，超过 GitHub 限制）。下面三条满足任一条即可：
   - 把 `Miniconda3-py311_*-Windows-x86_64.exe` 放进 `installer/miniconda/`，安装器会静默装到 `runtime/miniconda3`；
   - 或让本机已有 Anaconda / Miniconda，安装器会借它的 base 建独立 venv；
   - 或让本机 `PATH` 上有 CPython 3.11（3.10 / 3.12 不行，离线 wheel 是 cp311），安装器直接拿它建独立 venv。

   三条都不满足时，安装会在第 2 步停下并提示缺 Python 3.11；整个过程不碰系统 Python 与 PATH。

2. 把整个目录放到**纯英文、无空格**的路径下（例如 `D:\elf3-voice`），再双击 `一键安装.bat`。
3. 安装器依次检查包完整性、准备 Python 3.11、建 `runtime/pyenv`、离线安装 38 个依赖、校验模块与版本、写入运行环境、同步机器人地址。
4. 双击 `voice_console\打开控制台.bat`，浏览器打开启动器。
5. 在启动器里点「查看访问令牌」，点「启动」，再点「打开控制台」，用令牌登录。
6. 进入「语音模型」页填入豆包或通义千问的 API Key；在「人设与资料」页设置人设与业务资料。
7. 进入「机器人链路」页，填机器人 SSH 地址与密码，点「一键配置机器人」。

只看包完整不完整、不安装任何东西（装之前就能跑，用本机任意 Python 3.10 以上；自检只读文件、不建环境）：

```bat
python installer\install.py --check
```

装好之后复核包与依赖，用独立环境的解释器跑同一条命令：

```bat
runtime\pyenv\Scripts\python.exe installer\install.py --check
```

## 配置说明

配置保存在 `voice_console/data/config.json`，界面保存时按页深合并，不会互相覆盖。

| 配置段 | 关键项 |
| --- | --- |
| `server` | 监听地址与端口、访问令牌、登录限流、是否启用 TLS |
| `robot` | 机器人地址、SSH 端口 / 用户 / 密码、麦克风与扬声器设备 |
| `models` | 当前模型、豆包 / 千问的 Key、音色、语速、音量、唱歌开关 |
| `wake` | 唤醒词表、阈值、得分、免唤醒 |
| `session` | 空闲超时、提示音、欢迎语、自动表情 |
| `actions` | 动作开关、确认超时与确认词、跳舞时长与配乐 |
| `music` | 曲库目录、匹配阈值、停止词、打断策略 |
| `region` / `weather` | 城市、经纬度、数据源、缓存时长 |

访问令牌在首次启动时随机生成，也可以在启动器里轮换。机器人端从 `~/voice_link/token` 读取同一个令牌。

## 机器人端

一键配置会完成：登录 → 补齐程序与表情资源 → 写令牌 → 离线装依赖 → 开 Linger（开机自启）→ 推送根证书（局域网 TLS）→ 安装 `voice-agent.service` → 体检 → 启动表情桥。

也可以手工部署：

```bash
# 机器人上
mkdir -p ~/voice_link && cd ~/voice_link
# 把 agent.py / install.sh / offline_install.py / requirements.txt / vendor/ 传进来
printf '%s' '<与控制台一致的令牌>' > token && chmod 600 token
python3 offline_install.py --vendor ./vendor --requirements ./requirements.txt
chmod +x install.sh && ./install.sh ws://<电脑IP>:8770/robot
```

服务管理：

```bash
systemctl --user status voice-agent
systemctl --user restart voice-agent
journalctl --user -u voice-agent -f
```

## 接入方式

| 形态 | 适用场景 | 机器人回连地址 |
| --- | --- | --- |
| 局域网 | 电脑与机器人同一网段 | `ws://<电脑IP>:8770/robot` |
| 局域网 TLS | 需要加密局域网音频与令牌 | `wss://elf3-console.local:8443/robot`，证书由本机 Caddy 自签 |
| 公网隧道 | 机器人在别的网络，电脑没有公网 IP | `wss://<随机子域>.trycloudflare.com/robot` |

切换接入模式需要 SSH 登录机器人改写配置，因此切换前会确认本机与机器人处于同一局域网。隧道断开后会自动重启并把新地址同步给机器人。

## 退出与停止

启动器持有控制台与 Caddy 两个子进程，「停止并退出」按顺序执行：

1. 公网模式先请求控制台关闭隧道；
2. 结束后台进程，并确认 8770 不再响应；
3. 关闭本机 Caddy，释放 8443 加密监听；
4. 任一步失败会返回具体原因，界面据此提示，不会把失败当成成功。

## 安全说明

- 配置、令牌、日志、曲库都留在本机 `voice_console/data/`，不上传任何服务器。
- 语音音频会实时发送给所选模型厂商（豆包 / 通义千问）用于识别与合成，这是实时语音链路的必要环节。
- 访问令牌同时用于浏览器登录与机器人通道鉴权；配置文件、日志与 TLS 私钥会收紧到当前系统用户可读。
- 公网暴露时建议开启局域网 TLS 或只通过隧道访问，不要直接映射 8770 端口。
- 动作执行前有二次确认，确认词本地判定，不依赖云端。

## 常见问题

**机器人一直离线**：先看电脑防火墙是否放行 8770（TLS 为 8443）；再看机器人端 `journalctl --user -u voice-agent -f`；令牌不一致时服务端会直接关闭连接。

**有连接但没有声音**：在机器人上单独录一段音检查峰值。长期个位数说明麦克风本体没有信号。

**两端版本不一致**：机器人上的 `agent.py` 已更新但服务仍跑旧进程，重启 `voice-agent` 即可。

**换了电脑或 IP**：点一次「一键接入机器人」，它会重写机器人端地址并重启服务。

**安装器提示未找到随包 Miniconda**：这是提示，不是中断。安装器会继续找本机 Python 3.11（Anaconda / Miniconda 的 base，或 `PATH` 上的 CPython 3.11）。第 2 步仍报「没有可用的 Python 3.11」时，把官方安装包放进 `installer/miniconda/` 再试。

**安装器提示路径不合格**：Miniconda 静默安装不接受空格、中文与 8.3 短路径，把目录移到 `D:\elf3-voice` 这类路径再试。

更多排障见 `新电脑部署.md` 与 `操作手册.md`。

## 第三方组件

| 组件 | 用途 | 许可证 |
| --- | --- | --- |
| [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) | 本地唤醒词推理 | Apache-2.0 |
| [sherpa-onnx KWS 模型](https://www.modelscope.cn/models/pkufool/sherpa-onnx-kws-zipformer-wenetspeech-3.3M-2024-01-01) | 中文唤醒词模型 | Apache-2.0 |
| [Caddy](https://caddyserver.com/) | 本机反向代理与自签证书 | Apache-2.0 |
| [cloudflared](https://github.com/cloudflare/cloudflared) | 跨网隧道 | Apache-2.0 |
| [FFmpeg](https://ffmpeg.org/) | 音频解码 | GPLv3，许可证全文见 `voice_console/tools/FFmpeg-LICENSE.txt` |
| [FastAPI](https://fastapi.tiangolo.com/) / [uvicorn](https://www.uvicorn.org/) | 本机 HTTP 与 WebSocket 服务 | MIT / BSD-3-Clause |
| [PyMuPDF](https://pymupdf.readthedocs.io/) / [python-docx](https://python-docx.readthedocs.io/) | PDF / docx 文本提取 | AGPL-3.0 / MIT |

`voice_console/tools/` 下的可执行文件与运行库是上述项目的官方 Windows 构建，未做修改，遵循各自许可证。

## 许可证

本项目使用 MIT 许可证，见 `LICENSE`。第三方组件与模型遵循各自许可证。
