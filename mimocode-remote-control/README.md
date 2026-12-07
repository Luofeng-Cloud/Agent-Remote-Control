<div align="center">

<img src="static/icon-192.png" alt="MiMo Desktop Remote Control" width="72" height="72" />

# MiMo Desktop Remote Control

**Xiaomi MiMo 桌面端实时 SSE 远程控制台（支持离线 SQLite 历史回退）**

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg?style=flat-square)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Tunnel](https://img.shields.io/badge/Tunnel-Tailscale_Serve-0F172A?style=flat-square&logo=tailscale&logoColor=white)](https://tailscale.com/)

</div>

---

> [!IMPORTANT]
> 本模块设计为**100% 独立运行单元**（所属总套件 [Agent-Remote-Control](https://github.com/Luofeng-Cloud/Agent-Remote-Control)），仅绑定 `127.0.0.1:9221`，建议搭配 Tailscale Serve 访问，不向公网裸露任何端口。

## 环境准备

- **系统与运行时**：Windows 10 / 11，Python 3.10+（无需额外 `pip` 包）
- **前置条件**：需安装小米 MiMo 桌面客户端并登录账号
- **可选隧道**：安装并登录 [Tailscale](https://tailscale.com/) 客户端

## 从源码运行 (Run from Source)

1. **Windows 一键启动**：直接双击当前目录的 **`启动网站.bat`**。
   - 首次启动会自动复制 `.env.example` 初始化 `.env`、生成随机初始密码与随机签名密钥、拉起单实例守护并配置 Tailscale Serve（访问路径 `/mimo`）。
   - 关闭服务请双击 **`停止网站.bat`**。
2. **命令行启动**：

```powershell
copy .env.example .env
python -X utf8 server.py
```

- **本机访问地址**：`http://127.0.0.1:9221/mimo/`
- **Tailscale 访问路径**：`/mimo`

## 开源协议

基于 **[Apache License 2.0](./LICENSE)** 协议开源。
