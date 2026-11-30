# 机器人端语音代理

机器人端只有一层很薄的代理：把麦克风音频推给控制台，把控制台回传的音频放出来，
顺带把表情指令转给本机 ROS 话题。单独成文件夹，改一下 `--server` 就能拷到别的 ELF3。

## 它做什么

- 收到 `{"type":"capture","on":true}` 才开始 `arecord` 采集，16 kHz / 单声道 / 20 ms 一帧推上去
- 收到 `{"type":"capture","on":false}` 立刻终止 arecord，释放麦克风，不再有任何音频上行
- 把控制台回传的 24 kHz PCM 交给 `aplay` 播放
- 收到 `{"type":"face"}` 时往 `/head_face/set` 发一条表情指令（可选，纯屏显）

它**不做**语音识别、不做唤醒判断、不解析语义、不调用任何运动接口。
机器人只是一个带网络的麦克风 + 音箱，而且**默认不采集**。

## 访问令牌

令牌不写在命令行参数里（`ps` 看得到），而是放在 `~/voice_link/token`，权限 600：

```bash
mkdir -p ~/voice_link
printf '%s' '<令牌>' > ~/voice_link/token
chmod 600 ~/voice_link/token
```

读取优先级：`--token-file` → 同目录 `token` 文件 → 环境变量 `VOICE_TOKEN` → `--token`。

最省事的方式：在控制台「机器人链路」里点「一键配置机器人」，
它会自动传文件、写令牌、装服务并跑体检。

## 安装 / 更新

```bash
# 1. 传代码（在电脑上执行，任选其一）
scp agent.py install.sh offline_install.py requirements.txt bxi@elf3-119.local:~/voice_link/
scp -r vendor bxi@elf3-119.local:~/voice_link/

# 2. 机器人上写令牌 + 装依赖 + 安装服务
cd ~/voice_link
python3 offline_install.py --vendor ./vendor --requirements ./requirements.txt
chmod +x install.sh
./install.sh ws://<电脑IP>:8770/robot
```

`install.sh` 参数：`<ws 地址> [令牌]`。不传令牌时走 `~/voice_link/token` 文件（推荐）。
换成公网隧道地址即可跨网：

```bash
~/voice_link/install.sh wss://xxx.trycloudflare.com/robot
```

`install.sh` 必须保持 LF 换行；仓库里的 `.gitattributes` 已固定这一点。

## 常用命令

```bash
systemctl --user status voice-agent     # 状态
systemctl --user restart voice-agent    # 重启
journalctl --user -u voice-agent -f     # 实时日志
```

## 迁移到另一台机器人

1. 把整个 `robot_voice/` 目录拷过去（或至少 `agent.py` + `vendor/` + `offline_install.py`）。
2. 确认 Python ≥ 3.10（`websockets 16.1.1` 的下限）。
3. 自检录放：`python3 agent.py --selftest`（录 3 秒再放 3 秒）。
4. 安装服务：`./install.sh ws://<电脑IP>:8770/robot <令牌>`。

如果那台机器人的声卡编号不同：

```bash
arecord -l    # 看 capture 设备，例如 card 1 -> hw:1,0
aplay -l      # 看 playback 设备
python3 agent.py --server ws://... --mic hw:2,0 --speaker default
```

多数情况下直接 `--mic default --speaker default`（走 PulseAudio）最省事，
只有 PulseAudio 没起来时才需要指定 `hw:x,y`。

## 参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--server` | 环境变量 `VOICE_SERVER` | `ws://IP:8770/robot` 或 `wss://公网/robot` |
| `--token` | 环境变量 `VOICE_TOKEN` | 与控制台 `server.token` 一致 |
| `--token-file` | 同目录 `token` | 推荐方式，避免出现在 `ps` 里 |
| `--mic` | `default` | arecord 设备 |
| `--speaker` | `default` | aplay 设备 |
| `--selftest` | — | 本地录放自检 |

## 表情资源

`face/` 下是屏显表情资源与桥接服务：

- `expression_map.json`：状态到表情的映射，只用 `awkward` / `think` / `dance` 三种；
- `face_bridge.py`：订阅 `/head_face/set` 并转发到屏；
- `expression_map.json` 与 `.service` 由「一键配置机器人」补齐，手工部署时用 `install_service.sh`。

## 排查

**日志一直重连**：电脑端没启动，或防火墙拦了 8770，或 token 不一致（服务端会直接关闭连接）。

**有连接但没声音**：先在机器人上单独测麦克风

```bash
arecord -D default -f S16_LE -r 16000 -c 1 -t raw -d 3 /tmp/t.pcm
python3 -c "import array;d=open('/tmp/t.pcm','rb').read();a=array.array('h');a.frombytes(d);print(max(abs(x) for x in a))"
```

说话时峰值应到几百以上；长期个位数说明麦克风本体没信号（硬件问题）。

**播放卡顿/断续**：`aplay` 缓冲被频繁重置，通常是模型插话检测过灵敏，
可在控制台把通义的轮次检测换成 `server_vad` 或调大 `silence_ms`。

**动作没反应**：动作走网关的安全节点，急停或零力矩状态下不会执行；
先用 `journalctl` 确认动作话题与 ROS 环境是否正常。
