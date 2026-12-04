# Muse 侧文件部署包说明（`heci_001_muse`）

本目录提供 Muse 远端环境所需的打包说明与定时运行入口；核心模块位于仓库 `src/`，**全部仅依赖 Python 标准库（3.10+）**，可直接打包复制到 Muse 机器运行。

## 1. 需要放到 Muse 机器的文件清单（共 6 个 `.py`）

1. `src/core_client.py` —— HTTP SDK（含自动重试、指数退避与 Phase 1/2 接口）
2. `src/core_sync.py` —— SQLite WAL 持久化发件箱、断网缓存、双端回环去重、裁决反馈
3. `src/muse_node.py` —— `MuseNode` 封装（五维运行监控、诚实纪要来源边界、状态建议、任务执行）
4. `src/muse_heartbeat.py` —— 云端零成本心跳规则引擎与微信出站落盘
5. `src/muse_check.py` —— 单文件连通性与幂等自检工具
6. `deploy/muse/muse_runner.py` —— 定时任务（cron）单轮同步与云端微信心跳入口

> 同目录下的 `muse-bundle.zip` 已将上述 6 个文件与本说明打成单包，可直接上传解压使用。

## 2. 配置环境变量

```bash
export HEXI_BASE="https://你的Gateway域名"        # 或临时直连 https://<tailnet-host>.ts.net:8443
export HEXI_TOKEN="heci_001_muse 的独立令牌"
export HEXI_STATE_DIR="$HOME/.heci_muse_sync"    # 本地发件箱与游标持久化目录
export MUSE_WEIXIN_OUTBOX="$HOME/.weixin-relay/outbox"  # 可选：云端心跳直接写入微信出站目录（免开电脑/免梯子）
```

## 3. 自检与运行

```bash
# 1) 连通性与幂等自检
python muse_check.py --base "$HEXI_BASE" --token "$HEXI_TOKEN"

# 2) 单轮同步（补传发件箱 + 拉取事件 + 拉取裁决反馈 + 上报心跳）
python muse_runner.py
```

## 4. 关键约束

- `MuseNode.submit_summary()` 会自动标注 `event_type="muse_summary"` 与 `provenance="muse_summary/not_raw_transcript"`，禁止把摘要纪要伪装成 Muse 原始聊天记录。
- `MuseNode.propose_state_change()` 仅进入 `memory_candidates(pending)` 或 Gateway 中继缓冲，不能直接修改本地正式记忆。
