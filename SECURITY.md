# Security Policy / 安全策略

This project runs a voice pipeline on a Windows machine and holds sensitive credentials, including model API keys, robot SSH credentials, access tokens, and TLS private keys. The console is exposed over a LAN or a public tunnel. This document describes the supported versions and how to report vulnerabilities.

本项目在一台 Windows 电脑上运行语音链路，并持有敏感凭据，包括模型 API Key、机器人 SSH 凭据、访问令牌与 TLS 私钥。控制台通过局域网或公网隧道对外提供访问。本文档说明受支持的版本以及如何报告漏洞。

## Supported Versions / 受支持的版本

Both product lines are under active maintenance: `1.0.x` is the stable release line, and `1.0-beta1` is the pre-release line. Security fixes are delivered to both lines.

两条产品线都在持续维护：`1.0.x` 为正式版，`1.0-beta1` 为预发布线。安全修复会同时进入两条线。

| Version / 版本 | Supported / 是否支持 |
| -------------- | -------------------- |
| 1.0.x          | :white_check_mark:   |
| 1.0-beta1      | :white_check_mark:   |
| < 1.0          | :x:                  |

The version number can be verified in three places, which should be consistent with each other: `v1.0` shown in the launcher footer, `CONSOLE_VERSION` in `voice_console/app.py`, and `VERSION` in `robot_voice/agent.py`.

版本号可在三处查看，三者应保持一致：启动器页脚显示的 `v1.0`、`voice_console/app.py` 中的 `CONSOLE_VERSION`，以及 `robot_voice/agent.py` 中的 `VERSION`。

## Reporting a Vulnerability / 报告漏洞

**Please do not disclose vulnerability details through public issues.**&#8203;

**请勿通过公开 Issue 披露漏洞细节。**&#8203;

The preferred channel is a private GitHub security advisory:

首选渠道是 GitHub 私密漏洞报告：

<https://github.com/JiemingZhouWX/Robot-Smart-Voice/security/advisories/new>

Please include the following in your report:

提交时请包含以下内容：

- The affected version (e.g., `1.0` or `1.0-beta1`) and the deployment method (direct LAN access, LAN with TLS, or a public tunnel);

  受影响版本（如 `1.0` 或 `1.0-beta1`）与部署方式（局域网直连、局域网 TLS 或公网隧道）；

- The operating system version, Python version, and whether the bundled FFmpeg is used;

  操作系统版本、Python 版本，以及是否使用随包 FFmpeg；

- Reproduction steps or a minimal reproducible environment, along with the actual and expected results;

  复现步骤或最小复现环境，以及实际结果与预期结果；

- An impact assessment (what can be read, what actions can be performed, and whether authentication is required);

  影响判断（可读到什么、可执行什么动作、是否需要登录）；

- Relevant log excerpts, with access tokens, API keys, SSH passwords, and internal network addresses redacted before submission.

  相关日志片段，提交前删除访问令牌、API Key、SSH 密码与内网地址。
