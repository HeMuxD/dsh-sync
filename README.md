# dsh-sync

把 DSH (DeepSeek Harness) 的工作区同步到你自己的服务器：项目文件、会话记录、环境清单。
自建服务端，数据全在自己手里。

> 状态：**服务端已完成并通过测试，客户端尚未开始。**
> 这是一个进行中的项目，见 [路线图](#路线图)。

## 为什么不是「云盘同步」

云盘同步的是文件，而开发连续性需要的是**状态**：

- **会话记录要跟着走。** DSH 的会话日志是 zstd 分帧的追加式日志，恢复时还必须改写
  header 里的 `cwd`，否则在新机器上打开的会是错的目录。
- **不能整份重传。** 工作区动辄几个 GB，按内容寻址 + 滚动哈希分块，追加 64 KB 只需
  上传受影响的几个块。
- **两边都改过要能收敛。** 三方合并，规则保守：本地独有的文件**永不删除**，覆盖前一律留档。

## 组成

| 部分 | 语言 | 状态 |
|---|---|---|
| `server/` | Python 3.11+（**零依赖**，纯标准库） | ✅ 完成，96 个测试 |
| `client/` | Node.js（DSH 插件 + 同步引擎） | ⏳ 未开始 |

服务端只做三件事：**存字节、存 revision、发租约**。它不理解 manifest 的含义，所以
客户端的同步格式可以自由演进而不用改服务端。

## 快速开始（服务端）

```bash
cd server

# 发一个 token（只显示一次）
python -m dsh_sync_server --data-dir ./data token add my-laptop

# 启动
python -m dsh_sync_server --data-dir ./data serve --host 0.0.0.0 --port 8787
```

或者用 Docker：

```bash
cd server
docker compose up -d
docker compose exec dsh-sync python -m dsh_sync_server --data-dir /data token add my-laptop
```

服务端是纯标准库实现，镜像构建**不需要网络、不需要 pip**。

## 设计要点

### 服务端不理解数据

客户端上传对象 → 写 manifest → 最后设 `HEAD`。服务端拒绝指向不存在 snapshot 的
`HEAD`，所以读者永远看不到无法解析的 revision。这一条规则取代了「服务端要懂格式」。

### 对象不 fsync，提交点必须 fsync

实测：每个对象 fsync 会让吞吐从 **2572 obj/s 降到 34 obj/s**（75 倍）。

跳过是安全的——对象内容寻址，丢了的对象在拉取时会对不上 hash、客户端能精确重传，
**不会静默损坏**。而提交点（`HEAD.json` + manifest）先 fsync 再 rename，所以
revision 要么完整可见，要么不存在。

### 租约而不是「文件锁超过 N 分钟算过期」

旧式的 stale 判定会被「首次推送 14 GB、耗时超过阈值」打破：第二台机器抢锁，
两边同时写 HEAD。现在由服务端时钟决定租约到期，持有者定时续约。

### 名字当作敌意输入

仓库名会成为 `data/repos/` 下的路径组件，对象名会成为两级目录。两者都先过严格白名单
再拼路径，上传的对象服务端**重新计算 sha256**，与 URL 不符直接拒绝。

## 测试

```bash
cd server
python -m unittest discover -s tests -t tests -v
```

96 个用例，纯标准库（不需要 pytest、不需要网络）：

| 文件 | 覆盖 |
|---|---|
| `test_protocol.py` | 协议规则、鉴权、快照可见性、对象幂等 |
| `test_leases.py` | 租约获取/续约/释放、过期接管、8 并发抢锁只有 1 个赢 |
| `test_naming.py` | 路径穿越、非法字符、长度上限 |
| `test_config.py` | TOML 解析、BOM、覆盖优先级、TLS 配对校验 |
| `test_tokens.py` | 只存摘要、作用域、撤销、跨进程重载 |
| `test_publication.py` | 发布顺序、重启后数据仍在 |
| `test_live.py` | 真 socket 往返、keep-alive、204 无 Content-Length、chunked 拒绝、gc |

## 路线图

- [x] 服务端：对象库、快照、租约、鉴权、gc、Docker
- [ ] 客户端引擎：`httpstore.js`（约 250 行，把现有引擎的存储抽象接到 HTTP）
- [ ] DSH 插件：设置页第三种传输方式（URL + Token）
- [ ] 附件同步（会话日志引用图片，目前会悬空）
- [ ] 会话跨机续写（需要 fork 语义，见下）

### 关于「会话不能跨机续写」

DSH 的会话日志是**单写者、seq 连续、只追加**的。两台机器各自续写同一条会话，物理上
无法原地合并。所以当前的策略是「已存在的会话不覆盖」。正解是产出**分叉会话**
（`seed` + `inheritedEventCount`），这是客户端层的设计问题，不是服务端能解决的。

## 归属

同步模型（内容寻址对象库、不可变快照、三方合并、CDC 分块参数、会话日志约定）源自
[HouxRay/DSH-remote-sync](https://github.com/HouxRay/DSH-remote-sync)，MIT 许可。
服务端的 HTTP 协议、租约、令牌模型和实现是本项目新写的。详见
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 许可

MIT
