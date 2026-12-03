# 纸本修复工作室 · 便携拍摄台模拟系统

一个仅依赖 Python 标准库的故障安全模拟实现。它模拟便携拍摄台在本机采集一次修补
的前后两页照片（每张照片用确定性测试字节代替），并实现：

- 一次提交最多 **10,000** 个照片文件；字节先无锁复制到暂存区；
- 前后两页的完整 `page-directory` 在整组照片全部持久化后，通过原子目录重命名 /
  原子 JSON 发布同时可见；
- 照片归档目录与拍摄台票据目录完全分离，**不使用数据库、SQLite 或跨目录事务**；
- 持久化顺序为“照片字节与目录项 → 操作/版本票据 → 当前目录指针 → 成功回包”；
- 同一 `operation_id` 重试返回第一次成功版号；未回包的操作重启后可整组完成或保持
  未完成；
- 两个拍摄进程可并发冲洗互不相交的修补（基于每操作/每修补的 `flock`，没有全局
  提交锁）；
- 阅览员获得可持久化的读凭据，可固定旧版本目录；新版本发布后仍可逐张读旧组；
  进程重启后只要凭据和租约票据未丢失即可恢复阅读；
- 旧组可人工撤下；存在有效读租约时 GC 保留照片，释放全部租约后才回收；
- 恢复/GC 只读取票据索引和已知组路径，不扫描十万个无关照片文件；
- 内置确定性故障模拟器，覆盖 12 个断电边界，包括题目给出的
  **目录重命名应答已出现、但照片父目录项尚未 fsync 落盘**。

## 目录布局

```text
<archive-root>/                     # 照片归档磁盘目录（建议独立挂载）
  staging/<repair-id>/<operation>-<nonce>/
    pages/front/00000001.bin
    pages/back/00000001.bin
    page-directory.json
  groups/<repair-id>/v<version>/    # 原子 rename 后的不可变整组
    pages/...
    page-directory.json
  catalog/directories/<repair-id>/v<version>.json
  catalog/current/<repair-id>.json  # 原子 replace 的当前页目录指针
  trash/                            # GC 两阶段回收的中转目录

<ticket-root>/                      # 拍摄台票据目录（与照片目录不同磁盘/挂载）
  operations/<operation-id>.json     # 幂等操作记录和第一次成功结果
  repair-tickets/<repair-id>/v<N>.json
  counters/<repair-id>.json         # 每修补版本号预留
  leases/<lease-id>.json            # 读租约（只存 token 的 SHA-256）
  withdrawals/<repair-id>__v<N>.json
  gc/<repair-id>__v<N>__<nonce>.json
  locks/                            # operation-*.lock / repair-*.lock
```

代码默认不创建数据库。所有提交事实都是 JSON 文件或不可变照片目录；原子性来自
`os.rename` / `os.replace`，持久性来自文件 `fsync` 和父目录 `fsync`。

## 快速验证

在项目根目录（本文件所在目录）执行：

```bash
# 17 个单元/集成测试，约 9 秒；其中包含内存磁盘上的 10 万无关文件快路径测试
python3 -m unittest discover -s tests -v

# 12 个断电点矩阵 + 已回包修补重启 + 租约/撤下/释放/GC 全场景
python3 -m capture_station.cli fault-matrix \
  --output docs/fault-matrix-report.json

# 两个真实进程并发提交两个不相交修补
python3 scripts/concurrency_check.py \
  --rounds 1 --photos-per-page 20 --size 32

# 真实子进程在“rename 应答后、父目录 fsync 前”退出，再重启恢复并重试
python3 scripts/process_fault_check.py

# 真实文件系统上创建 100,000 个无关占位照片，验证恢复不扫描它们
python3 scripts/fast_path_check.py \
  --root /tmp/paper-repair-fast-path --decoy-count 100000
```

最近一次完整验证结果已保存在：

- `docs/unittest.log`：`Ran 17 tests ... OK`
- `docs/fault-matrix-report.json`：`12/12 crash points passed`，
  `acknowledged reboot=true`，`lease/gc scenario=true`
- `docs/fast-path-100k-report.json`：100,000 个诱饵文件创建后，恢复仅列出
  `ticket-files/operations`、`ticket-files/leases`、`ticket-files/withdrawals`
  三个票据目录，`decoy_listing_hits=[]`；恢复耗时约 `0.006s`。

## 编程接口示例

```python
from pathlib import Path
from capture_station import CaptureStation, make_demo_request

station = CaptureStation(
    archive_root="/mnt/photo-disk/paper-repair-archive",
    ticket_root="/mnt/ticket-disk/paper-repair-tickets",
)

# 一次修补同时包含 front/back 两页；这里的字节是测试字节。
request = make_demo_request(
    operation_id="op-20261203-0001",
    repair_id="R-RESTORATION-10023",
    pages=("front", "back"),
    per_page=12,
    size=256,
)
result = station.submit_repair(request)
print(result.version, result.photo_count)  # 1 24

# 阅览员打开当前目录并逐张读取。
reader = station.open_current_reader("R-RESTORATION-10023", holder="archivist")
for info, data in reader.iter_photos("front"):
    assert len(data) == info.size

# 凭据可以序列化给阅览端；拍摄台进程重启后用它恢复。
credential_json = reader.credential.to_json()

restarted = CaptureStation(
    "/mnt/photo-disk/paper-repair-archive",
    "/mnt/ticket-disk/paper-repair-tickets",
)
restarted.recover()
old_reader = restarted.resume_reader(credential_json)
assert old_reader.version == result.version

# 人工撤下旧组；只要 old_reader 的租约仍 active，照片就不会被回收。
restarted.withdraw_version("R-RESTORATION-10023", result.version)
gc_report = restarted.garbage_collect()  # 该版本出现在 pinned 中

old_reader.release()
gc_report = restarted.garbage_collect()  # 无引用后移动到 trash 并删除
```

重复同一操作：

```python
again = station.submit_repair(request)
assert again.version == result.version
assert again.idempotent_replay is True
```

若同一个 `operation_id` 携带不同照片指纹，会抛出 `OperationConflictError`，避免把
不同修补误认为同一操作。

## 命令行示例

```bash
ROOT=/tmp/paper-repair-demo
python3 -m capture_station.cli submit \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --operation op-demo-1 --repair R-DEMO \
  --pages front:3,back:2 --size 64 --seed demo

python3 -m capture_station.cli recover \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets"

python3 -m capture_station.cli lease \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --repair R-DEMO --version 1 --credential-out "$ROOT/cred.json"

python3 -m capture_station.cli read \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --credential-file "$ROOT/cred.json" --page front --sequence 1

python3 -m capture_station.cli withdraw \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --repair R-DEMO --version 1
python3 -m capture_station.cli gc \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets"
python3 -m capture_station.cli release \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --credential-file "$ROOT/cred.json"
python3 -m capture_station.cli gc \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets"
```

## 断电顺序与故障模拟器

核心提交路径中的关键边界由 `capture_station/faults.py` 命名：

1. `archive.photos_staged`：照片字节复制并 fsync 后；
2. `ticket.op_claim_persisted`：幂等操作记录和版本预留持久化后；
3. `archive.manifest_staged`：完整 `page-directory.json` 写入暂存目录后；
4. `archive.before_group_rename`：原子重命名前；
5. **`archive.group_rename_ack_before_entry_fsync`**：`rename()` 已返回，
   但目标/源父目录尚未 fsync；
6. `archive.group_directory_persisted`：重命名后的整组目录和目录项已持久化；
7. `ticket.committed_written` / `ticket.operation_committed` /
   `ticket.counter_committed`：票据侧逐步提交；
8. `catalog.versioned_written` / `catalog.current_published`：页目录发布；
9. `station.before_success_response`：成功回包前。

`SimulatedPowerDisk` 维护 live tree 与 durable tree：

- `fsync_file()` 才把文件当前字节标记为已持久化；
- `fsync_dir()` 才把该目录当前的子项（含重命名/删除）同步到 durable tree；
- `power_cycle()` 用 durable tree 重建 live tree，因此未 fsync 的写入和目录项会
  按题目允许的方式消失。

`capture_station/fault_sim.py` 对每个点执行“新进程提交 → 注入一次断电 →
新 Station 重启并 `recover()` → 同一 operation 重试 → 打开版本目录并逐张哈希
校验”。在第 5 点还会直接观察到：

```text
final_group_after_crash_exists = false   # 目录 rename 应答了，但目录项未持久化
stage_after_crash_exists       = true     # 完整暂存组仍可被重启恢复
```

随后重启恢复把同一 `v1` 组发布为完整修补，重试得到第一次版号 `v1`，4 张测试
照片字节全部一致。

真实 OS 上普通进程退出不会模拟整机断电后的页缓存丢失，因此另一个
`scripts/process_fault_check.py` 用子进程在第 5 点以退出码 42 终止，再由新的
CLI 进程恢复；精确的“未 fsync 目录项消失”由上述内存断电模型确定性覆盖。

## 并发与快路径保证

- 操作锁文件：`ticket-files/locks/operation-<id>.lock`；
- 修补版本锁：`ticket-files/locks/repair-<repair>.lock`；
- 不相交修补使用不同锁和不同 JSON 索引，可由两个进程同时冲洗；
- 旧版本目录路径不可变，当前指针切换不会影响已签发租约；
- `recover()` 只遍历 `operations/`、`leases/`、`withdrawals/` 这些票据小目录，
  并按记录中的已知相对路径访问照片组；
- `garbage_collect()` 只遍历人工撤下记录和租约记录，然后处理已知组路径或
  `trash/`，绝不递归扫描 `groups/` 下的全部照片。

## 生产部署建议

把 `--archive-dir` 放在照片磁盘/挂载点，把 `--ticket-dir` 放在另一块磁盘或至少
独立目录/挂载点；两者位于同一文件系统时，原子目录重命名仍只用于照片归档内部的
暂存→正式组切换。部署后使用 systemd 或等效进程守护重启 `cli recover` / 服务；
调用方应使用稳定的 `operation_id` 重试，而不是每次生成新 ID。
