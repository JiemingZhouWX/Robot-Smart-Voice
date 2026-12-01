# 随包 Python 运行环境

仓库不包含 Miniconda 安装程序：单文件约 154 MB，超过 GitHub 单文件 100 MB 的限制。

使用「一键安装」且本机没有可借用的 Anaconda / Miniconda、`PATH` 上也没有 CPython 3.11 时，把官方安装包放进本目录：

```
Miniconda3-py311_26.9.4-1-Windows-x86_64.exe
```

下载地址：<https://docs.conda.io/en/latest/miniconda.html>（Windows x86_64 / Python 3.11）。

安装器会静默安装到 `runtime/miniconda3`，不写注册表、不改 PATH、不留快捷方式。本目录的安装包不会入库。
