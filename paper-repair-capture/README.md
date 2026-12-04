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
- 在拍摄台后端之上新增**双人质检（QC）与验收单**业务：管理员为某次修补
  开质检单、选定已提交且未撤下的版本、指定两名不同阅片员并为每张照片
  分配单内唯一槽位；阅片员分批离线/在线交稿，带轮次与上一条判定编号做
  整批乐观冲突校验；复拍仍走原提交功能，管理员把质检单推进到更高版本并
  给出槽位↔新照片的一一对应（恰好用完该版照片）；按实际字节比较，换序号
  但字节不变的合格判定继续有效，任一轮次切换发生过字节变化则该槽位历史
  合格判定永久失效（换回旧字节也不恢复）；需整改记录不随复拍消失，只有
  提出问题的阅片员提交当下有效的新合格判定才能闭合其全部未闭合问题；
  放行要求所有槽位两人均有有效合格判定且无未闭合问题，成功后生成固定
  验收单（含最终对应关系、历次整改/闭合所依据的判定与照片坐标、证据索引），
  可凭验收单编号读取各轮证据原字节。QC 证据在票据目录下独立保存副本，
  不申请读租约、不阻止撤下/回收；原组被 GC 删除后质检证据仍完整可读。
- 在同一本地入口上新增**修复浆糊批次与召回（Materials/Recall）**：整毫克
  领入原料批号并可查结存；混配从一个或多个现有批号扣减指定重量、产生全新
  批号且成品重量恰等于投入总量，部分取用保留余量；每份混配都登记全部投入
  批及其来源闭包，余量耗尽后仍可追溯；工作人员为一个已登记条码补录实际处理
  （用料批号与各自耗用量），可按处理编号与预期当前版本更正整份明细，只冲回
  现行版本的耗用并替换，旧版本留档、只有现行版本作为实际用料依据，任何
  混配/补录/更正记账失败整笔拒绝；负责人可对任一已登记批号开召回，按现行
  事实列出命中的纸本、处理编号/版本、从召回批到实际用料批的路径、当前保管方
  （含联系人）、在途运单与逐命中处置状态；馆方/工作室按召回编号确认一册已
  处置时须提交全部命中版本，少一项、已过时或无命中即拒绝并保留处置记录，新
  的补录/更正带来未确认版本时该册重新待处置、其他已确认命中仍有效，各宗召回
  独立核对，任一未确认即拦下原交运入口的下一次发运（一并报出条码与召回编号，
  不改写已签发运单/验收单/交运回执）。
- 在同一本地入口上新增**实体纸本交接服务（Handover）**，用
  `python3 -m capture_station.cli handover ...` 模拟**工作室 / 承运人 /
  接收馆**三个角色：每册登记唯一条码、当前保管方与修补编号；纸本可装入
  内盒或直接装入外箱，外箱可装内盒，每册与每个内盒同时只属于一个包装；
  封签号全局唯一且覆盖包装全部内容，已封包装及其内容不可直接改动，交运前
  可拆封重箱且重封必须用新号；交运指定承运人、接收馆与若干相互独立的
  已封包装，逐册校验仍由发货方保管且未暂停，并为每册指定一张属于该修补、
  原质检已正式放行的验收单（`ACC-...`，照片验收与证据仍由 QC 服务管理），
  整批原子转为承运人保管，运单冻结当时的包装树、封签与逐册验收单编号；
  保管方（运输途中即承运人）可对册暂停/解除暂停（如受潮），暂停随册转移、
  接收馆可点收暂停册并接管责任，解除前不能再次交运，但不改变原照片验收
  结论；接收馆按运单扫码，完好封签可整箱/整盒点收，拆封登记后可点收已
  露出的完整内盒（按完好封签）或单册，拆封本身不动保管方，只转移实际
  点收范围，未点收仍归承运人、可稍后续收，已点收纸本可重新装箱再交运
  （即使上一单仍有欠交）；错单、错封签、重复点收、从未拆包装里单点一册/
  一盒均整批明确拒绝；交运与点收均带操作编号，同号同内容重送返回当时
  结果、同号改内容拒绝；按册查保管方/暂停状态，按运单查发运清单、拆封与
  点收记录、已交/欠交条码，后续重装箱或再交运不覆盖旧运单事实；全局
  `flock` 保证不同进程的发货/暂停/拆封/收货可并发且同一册不可能同时属于
  两笔未点收运输，重启后已确认保管结果全部保留。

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
  locks/                            # operation-*.lock / repair-*.lock / qc-order-*.lock
  qc/                               # 双人质检业务（与原归档完全独立的证据副本）
    orders/<order-id>.json          # 质检单聚合：轮次映射、判定链、问题、批次索引
    batches/<batch-id>.json         # 每份交稿的审计票据（幂等重试依据）
    acceptances/ACC-<order-id>.json # 固定验收单
    evidence/<order-id>/round-<R>/slot-<NNNN>.bin  # 每轮每槽位照片原字节副本
    evidence-staging/copy-<nonce>/  # 证据复制的私有暂存（重启可整体清除）
    locks/qc-order-<order-id>.lock
  handover/                          # 实体纸本交接业务（只引用 ACC 编号，不存照片证据）
    parties/<party-id>.json         # 工作室/承运人/接收馆等本地角色
    volumes/<barcode>.json           # 每册：修补编号、当前保管方、暂停状态与保管历史
    packages/<package-id>.json       # 内盒/外箱：当前子项、父外箱、封签状态
    seals/<seal-no>.json             # 全局唯一封签台账（含拆封时间/原因/所属运单）
    waybills/<waybill-id>.json      # 运单：发运快照（包装树/封签/逐册验收单）+ 拆封与点收记录
    operations/<op-id>.json          # 交运/点收操作编号的幂等台账与当时结果
    locks/handover-global.lock       # 跨进程全局事务锁
  materials/                         # 修复浆糊批次、实际用料与召回（单一原子台账）
    ledger.json                      # 批次/处理版本/召回/处置/操作幂等（一次 replace 提交）
    locks/materials-global.lock      # 跨进程材料事务锁
```

代码默认不创建数据库。所有提交事实都是 JSON 文件或不可变照片目录；原子性来自
`os.rename` / `os.replace`，持久性来自文件 `fsync` 和父目录 `fsync`。

## 快速验证

在项目根目录（本文件所在目录）执行：

```bash
# 109 个单元/集成测试，约 85 秒；覆盖拍摄协议、租约/GC、12 断电点、
# 双人质检（含真实子进程 QC 全流程与 8 线程跨 Station 并发合入）、
# 实体纸本交接（包装/封签/交运闸门/点收规则/暂停随册/幂等/重启/
# 跨线程同册竞争）以及修复浆糊批次/处理版本/召回隔离（整数记账/
# 更正重算/完整核对/发运拦截/重启/并发），另有内存磁盘上的 10 万无关
# 文件快路径测试
python3 -m unittest discover -s tests -v

# 12 个断电点矩阵 + 已回包修补重启 + 租约/撤下/释放/GC 全场景
python3 -m capture_station.cli fault-matrix \
  --output docs/fault-matrix-report.json

# 真实子进程跑完 QC 全业务：冲突整批回滚、并发交稿、复拍推进、字节变化
# 失效/离线陈旧批拒绝、整改闭合、验收单、GC 后证据读取、重启恢复
python3 scripts/qc_workflow_check.py --root runtime/qc-workflow

# 真实子进程（每个业务动作一个 CLI 进程）跑完实体交接三角色全业务：
# 登记/装箱/封签/交运快照、暂停、错单错封签与未拆包装单点拒绝、
# 整箱/整盒/拆封后单册点收、暂停册随接、欠交续收、已收册重装箱再交运、
# 旧运单历史不变、重启恢复、两进程抢运同册恰好一胜、操作号幂等/改内容拒绝、
# QC 验收结论与证据不受影响。24 项断言全部通过并打印 JSON 报告
python3 scripts/handover_workflow_check.py --root runtime/handover-workflow

# 真实子进程（每个材料动作一个 CLI 进程）跑完全业务：领入/混配/部分取用/
# 余量用尽追溯、补录与更正、两宗召回、命中路径与保管方联系人、完整核对与
# 旧版本确认拒绝、独立召回、交运入口拦截条码+召回编号、确认后放行、
# 更正后重新待处置、承运/点收不改写原运单、重启重取回执、并发召回与发运
# 可对应完整办理次序。37 项断言全部通过并打印 JSON 报告
python3 scripts/materials_recall_check.py --root runtime/materials-recall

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

- `docs/unittest.log`：`Ran 109 tests ... OK`
- `docs/fault-matrix-report.json`：`12/12 crash points passed`，
  `acknowledged reboot=true`，`lease/gc scenario=true`
- `docs/fast-path-100k-report.json`：100,000 个诱饵文件创建后，恢复仅列出
  `ticket-files/operations`、`ticket-files/leases`、`ticket-files/withdrawals`
  三个票据目录，`decoy_listing_hits=[]`；恢复耗时约 `0.006s`。
- `docs/materials-recall-report.json`：37 项断言全部通过的多进程材料召回
  工作流报告（含混配守恒、更正重算、完整核对、发运闸门、并发与重启）。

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

## 双人质检与验收单（QC）

质检业务复用同一套 `CaptureStation` 本地后端与 JSON 票据/原子提交原语，
入口是 `station.qc`（`capture_station.qc.QcService`），并在 `CaptureStation`
上提供 `create_qc_order / submit_qc_batch / advance_qc_round /
release_qc_order / qc_order_view / read_qc_acceptance_bytes / recover_qc`
等委托方法。所有 QC 事实位于票据目录的 `qc/` 下，与照片归档目录分离。

### 语义要点

- **开单**：指定 `repair_id`、已提交且未撤下的 `version`、两名不同阅片员
  （支持中文姓名），以及 `slot_no -> (page, sequence)` 的槽位分配；分配
  必须与该版本照片构成双射（槽号单内唯一、每张照片恰好一个槽）。不传
  分配时按 `(page, sequence)` 排序自动编号 `1..N`。
- **交稿**：一批只属于一名指定阅片员，带 `round`（阅片轮次）和逐槽位的
  `prev_judgment_id`（首次为 `null`）。判定为 `pass`/`rework`（也接受
  `合格`/`需整改` 等别名），`rework` 必须填说明。批内同一槽位至多一次。
  任一 `prev` 与当前链头不一致（含“原本为空却已被填入”）、槽位未知/
  批内重复，或离线批所判槽位自其阅片轮次以来发生过字节变化，**整批冲突
  且不生效**（`QcConflictError.conflicts` 列出全部原因）。`batch_id`
  相同且载荷相同的重试返回原结果。
- **判定链与失效**：每条已接受判定固化 `judgment_id`、轮次、实际版本、
  照片坐标/哈希和 QC 证据路径。某槽位在轮次切换 `R -> R+1` 时字节不同，
  则所有“阅片轮次 ≤ R”的合格判定失效；该事件按槽位锁存，之后即使映射
  回初始字节也不恢复旧合格判定。新一轮上的新判定不受此前切换影响。
- **整改闭合**：每条 `rework` 生成一个未闭合问题（`issue_id` 即判定号）。
  同一阅片员在该槽位提交一条当下有效的 `pass` 时，闭合其在该槽位的全部
  未闭合问题，并把闭合判定号与照片坐标写入问题记录；整改记录本身永不因
  复拍消失。
- **推进复拍**：复拍仍用 `submit_repair`（或 CLI `submit`）产生更高版本；
  `advance_qc_round` 要求目标版本已提交、未撤下、版本号更高，并给出全部
  原槽位到新版本照片的一一映射且恰好用完该版照片。切换时逐槽位比较
  SHA-256（即实际字节），记录每次切换的变化明细。
- **放行与验收单**：`release_qc_order` 校验所有槽位两名阅片员均有当前
  有效 `pass` 且全局无未闭合问题；通过后写入固定验收单
  `ACC-<order_id>`（编号对同一质检单恒定，重复放行/崩溃重试都返回原
  编号与原文档）。验收单含最终照片对应关系、各轮映射与切换明细、全部
  判定、历次整改及开合依据（判定号 + 照片坐标）、`evidence_index`。
  放行后质检单冻结，任何交稿/推进都抛 `QcStateError`。
- **证据独立与撤下回收**：每一轮被映射照片的字节在轮次票据提交前复制到
  `qc/evidence/<order>/round-<R>/slot-<NNNN>.bin` 并 fsync、哈希校验；
  QC 不签发读租约、不接入 GC 引用计数。因此原版本被 `withdraw_version`
  + `garbage_collect` 删除后，`qc show`、`qc evidence`、
  `qc verify-acceptance` 与 `read_qc_acceptance_bytes(acceptance_id, ...)`
  仍可读取各轮原字节；没有 QC 或租约引用的撤下照片照常回收，撤下操作
  永远不会被质检功能禁止。
- **重启与未完成操作**：订单聚合 JSON 原子替换，证据先 durable 落位再
  提交轮次/订单；`recover_qc()`（CLI `qc recover`，标准 `recover`
  也会附带执行）清除 `evidence-staging/` 私暂存、删除未被订单引用的
  轮次/订单证据目录（未完成操作整体取消），补齐缺失的批次审计票据和
  验收单，并逐条目校验证据哈希。用稳定 `order_id`/`batch_id` 的重试
  也可把中断的开单/交稿整体完成。

### Python 接口示例

```python
from pathlib import Path
from capture_station import CaptureStation, test_bytes, PhotoInput, SubmitRequest

station = CaptureStation("/mnt/photo-disk/archive", "/mnt/ticket-disk/tickets")

# 1) 原有提交功能产生 v1（这里用确定性测试字节模拟照片）。
COORDS = [("front", 1), ("front", 2), ("back", 1), ("back", 2)]

def submit(operation, seeds):
    photos = [
        PhotoInput(page=page, sequence=seq, data=test_bytes(seed, 48))
        for (page, seq), seed in zip(COORDS, seeds)
    ]
    return station.submit_repair(
        SubmitRequest(operation_id=operation, repair_id="R-1", photos=tuple(photos))
    )

submit("op-v1", ["s1", "s2", "s3", "s4"])

# 2) 管理员开质检单：两名不同阅片员 + 槽位到照片的唯一分配。
view = station.create_qc_order(
    "R-1", 1, ["alice", "bob"],
    [
        {"slot_no": 1, "page": "front", "sequence": 1},
        {"slot_no": 2, "page": "front", "sequence": 2},
        {"slot_no": 3, "page": "back", "sequence": 1},
        {"slot_no": 4, "page": "back", "sequence": 2},
    ],
    order_id="QC-20261204-001",
)

# 3) 阅片员交稿（可离线攒批、不同人/不同槽位合入；整批乐观校验）。
station.submit_qc_batch("QC-20261204-001", "alice", 1, [
    {"slot_no": 1, "verdict": "pass", "prev_judgment_id": None},
    {"slot_no": 2, "verdict": "rework", "note": "折痕", "prev_judgment_id": None},
], batch_id="B-alice-r1")
station.submit_qc_batch("QC-20261204-001", "bob", 1, [
    {"slot_no": 1, "verdict": "pass"},
    {"slot_no": 2, "verdict": "rework", "note": "同样可见折痕"},
    {"slot_no": 3, "verdict": "pass"},
    {"slot_no": 4, "verdict": "pass"},
], batch_id="B-bob-r1")

# 4) 复拍仍走原提交；管理员把单子推进到 v2 并给出一一映射（用完 4 张）。
submit("op-v2", ["v2-slot2-new", "s1", "s3", "v2-slot4-new"])
station.advance_qc_round("QC-20261204-001", 2, [
    {"slot_no": 1, "page": "front", "sequence": 2},  # 字节仍是 s1，仅序号换了
    {"slot_no": 2, "page": "front", "sequence": 1},
    {"slot_no": 3, "page": "back", "sequence": 1},
    {"slot_no": 4, "page": "back", "sequence": 2},
])

# 5) 提出问题的阅片员在新轮次提交当下有效的合格判定闭合问题……
# 6) 放行并取得固定验收单。
result = station.release_qc_order("QC-20261204-001")
acceptance_id = result["acceptance_id"]          # ACC-QC-20261204-001
again = station.release_qc_order("QC-20261204-001")
assert again["idempotent_replay"] is True

# 凭验收单编号读取任意证据原字节（evidence_id / judgment_id / round+slot）。
data, meta = station.read_qc_acceptance_bytes(
    acceptance_id, evidence_id="EV-R2-S0002"
)
closure_bytes, _ = station.read_qc_acceptance_bytes(
    acceptance_id, judgment_id="J000009"
)
```

### QC 命令行

```bash
ROOT=/tmp/paper-repair-qc
# 开单（--reviewer 出现两次；分配文件也可用 --assignments-file）
python3 -m capture_station.cli qc create \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --repair R-1 --version 1 \
  --reviewer alice --reviewer bob \
  --order-id QC-001 --assignments-file assignments.json

# 交稿：items 文件为 {"reviewer":..., "round":1, "batch_id":..., "items":[...]}
python3 -m capture_station.cli qc submit \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --order QC-001 --items-file batch-alice-r1.json

# 推进复拍版本（mapping 文件为 {"mapping":[{"slot_no":1,"page":"front","sequence":2},...]}）
python3 -m capture_station.cli qc advance \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --order QC-001 --version 2 --mapping-file mapping-v2.json

# 查询按槽位的两人状态、未闭合问题与各轮判定
python3 -m capture_station.cli qc show \
  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" --order QC-001

# 放行 / 查看验收单 / 凭编号读证据 / 全量哈希核验 / 重启恢复
python3 -m capture_station.cli qc release  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" --order QC-001
python3 -m capture_station.cli qc acceptance --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" --acceptance-id ACC-QC-001
python3 -m capture_station.cli qc evidence --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --acceptance-id ACC-QC-001 --evidence-id EV-R2-S0002 --output slot2-r2.bin
# 质检进行中也可按订单读取任意轮次/槽位的独立证据副本：
python3 -m capture_station.cli qc order-evidence --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" \
  --order QC-001 --round 2 --slot 2 --output slot2-r2.bin
python3 -m capture_station.cli qc verify-acceptance --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets" --acceptance-id ACC-QC-001
python3 -m capture_station.cli qc recover  --archive-dir "$ROOT/archive" --ticket-dir "$ROOT/tickets"

# 交稿/复拍/撤下回收/放行可由不同进程执行；scripts/qc_workflow_check.py
# 用真实子进程把上述全流程（含并发交稿、冲突、GC 后取证、重启）跑一遍。
python3 scripts/qc_workflow_check.py --root "$ROOT/workflow"
```

`submit` 还支持可选的 `--photos-json manifest.json`，按
`{"photos":[{"page":"front","sequence":1,"seed":"any-seed"}]}` 用
`test_bytes(seed, size)` 生成测试字节，便于在不同版本/坐标间精确构造
“字节相同/变化”的复拍场景；不传时保持原有 `--pages/--seed` 行为不变。

## 实体纸本交接服务（Handover：工作室 / 承运人 / 接收馆）

在拍摄台与 QC 验收单之上新增 `capture_station.handover.HandoverService`
（`station.handover`）与 `python3 -m capture_station.cli handover ...`
本地入口。它只管理**实体纸本的保管、包装、封签、运单与点收**；交运时
逐册引用原 QC 服务已正式放行的验收单编号（`ACC-<order_id>`），照片验收
结论与证据仍由 QC 服务管理，交接业务不复制任何证据字节。所有交接事实
都是 `<ticket-root>/handover/` 下的原子 JSON 票据；每个变更事务持有同一把
跨进程 `flock`（`handover/locks/handover-global.lock`），因此不同进程的
发货、暂停、拆封、收货串行提交，整批校验通过后才一次性落盘。

### 语义要点

- **登记**：每册一个全局唯一条码 `barcode`，记录 `repair_id`（修补编号）
  与初始保管方 `custodian`；重复条码直接冲突。可选登记角色方
  （`studio`/`carrier`/`library`/`other`，支持中文角色名）。
- **包装树**：`inner`（内盒）与 `outer`（外箱）两类包装；册可直接进内盒
  或外箱，外箱可装内盒。每册的直接容器至多一个、每个内盒的父外箱至多
  一个；加入已在别处的册/内盒会被拒绝。只有包装当前保管方可以装/拆。
- **封签**：封签号全局唯一且永久不可复用（拆封后重封必须用新号）。
  `seal` 后包装 `state=sealed`，其内容（含子内盒）不可增删；
  `break`/`unseal` 登记拆封后包装回到可编辑状态并保留旧封签台账。
  封签记录覆盖包装子树全部条码（`covers_barcodes`）。
- **交运 `ship`**：请求带稳定操作编号 `operation_id`（即运单号
  `waybill_id`）、`sender/carrier/receiver`、若干**相互独立**的已封顶层
  包装，以及 `{barcode: acceptance_id}`（必须恰好覆盖包装树内全部册）。
  逐册校验：验收单存在且其 QC 订单 `released`、验收单 `status=issued`、
  `acceptance.repair_id == 册.repair_id`；册仍由 `sender` 保管；未暂停；
  不在另一笔未完成运单上。任一不满足则整笔拒绝（`HandoverRejectionError`
  的 `reasons` 带稳定 `code`），不写任何状态。通过后：全部册与包装节点
  保管方转为承运人、册写入 `open_waybill_id`；运单文档冻结发运时的包装
  树（每节点封签/直接子项/子树条码）、全部封签与逐册验收单编号。
- **幂等**：交运/点收操作号写入 `handover/operations/<op>.json` 并保存
  请求指纹。同号同内容重送返回当时结果（`idempotent_replay=true`）；
  同号不同内容抛 `HandoverConflictError`。崩溃后若运单票据已存在而操作
  台账缺失，重试会按运单收敛；`handover recover`（标准 `recover` 也会
  附带执行）重建缺失台账并清理原子写临时文件。
- **暂停放行**：`suspend/resume` 只允许**当前保管方**操作（省略 actor
  时以当前保管方身份执行）。工作室装箱后可暂停（如受潮）；交运后保管方
  是承运人，由承运人在途登记/解除；接收馆整箱或逐册点收时暂停册照样
  接管保管责任，`suspended` 与原因/历史随册保留；未解除的册不能再次
  `ship`。暂停完全不触碰 QC 验收单。
- **点收 `receive`**：一笔点收带操作号与一组扫码行，每行是
  `{type:"package", seal_no|package_id}`（整封包装）或
  `{type:"volume", barcode}`（单册）。校验全部针对该运单的冻结快照：
  运单不存在→`wrong_waybill`；封签不在该运单上→`wrong_seal`；包装不在
  运单上→`package_not_on_waybill`；条码不在运单上→
  `barcode_not_on_waybill`；封签已拆→`seal_already_broken`；目标或其
  密封祖先未登记拆封→`not_exposed`（从尚未拆开的包装里单点一册/一盒）；
  目标子树已有部分/全部已交→`package_partially_received`/
  `duplicate_receipt`；同批扫码范围重叠→`batch_scope_overlap`。整批任一
  失败则整批不生效。
- **范围转移**：整封点收把该包装**整棵子树**的册与包装节点保管方转给
  接收馆；单册点收只转该册，并把它从已拆开的活动容器子项中移除
  （运单快照保留原包装事实）。`break` 只追加运单拆封事件、更新封签/
  包装状态，**不改变任何册的保管方**。未点收条码仍挂在承运人/原运单上，
  运单状态在 `partially_received` 与 `completed` 间推进，可分多次、跨进程、
  跨重启续收。
- **再交运与历史**：已点收的册（保管方已是接收馆、`open_waybill_id`
  清空）可拆旧箱/单册移出后装入新包装、用新封签，以接收馆为 `sender`
  发起新运单——即使旧运单仍有欠交。旧运单文档只追加拆封/点收记录，
  发运清单与当时已交记录永不被后续装箱/再交运改写。
- **并发与重启**：全局锁 + 每事务原子 JSON 提交保证“同一册不能同时属于
  两笔未点收运输”（线程与真实进程竞争均有测试）；新 `CaptureStation`
  指向同一 `--ticket-dir` 即可读到全部已确认保管结果。

### Python 接口示例

```python
from capture_station import CaptureStation, ShipmentRequest, ReceiptRequest

station = CaptureStation("/mnt/archive", "/mnt/tickets")
h = station.handover

# 三个本地角色（id 即可，name 可中文）；不注册也可直接用 id
h.register_party("STUDIO", "studio", "纸本修复工作室")
h.register_party("CARRIER", "carrier", "承运人甲")
h.register_party("LIBRARY", "library", "省图书馆接收馆")

# 登记册：条码 -> 修补编号 -> 当前保管方
h.register_volume("BC-A1", repair_id="R-2026-001", custodian="STUDIO")

# 装箱：内盒装册，外箱装内盒（也可直接装册）
h.create_package("IN-1", "inner", custodian="STUDIO")
h.create_package("OUT-1", "outer", custodian="STUDIO")
h.add_volume_to_package("IN-1", "BC-A1", custodian="STUDIO")
h.add_inner_package("OUT-1", "IN-1", custodian="STUDIO")
h.seal_package("IN-1", "SEAL-0001", operator="packer")
h.seal_package("OUT-1", "SEAL-0002", operator="packer")

# 交运：每册一张属于该修补且已正式放行的验收单（由 QC 服务签发）
result = h.ship(ShipmentRequest.coerce({
    "operation_id": "WB-2026-001",          # 同时是运单号
    "sender": "STUDIO", "carrier": "CARRIER", "receiver": "LIBRARY",
    "packages": ["OUT-1"],
    "volume_acceptances": {"BC-A1": "ACC-QC-20261204-001"},
    "operator": "shipping-clerk",
}))
assert result["status"] == "in_transit"

# 承运人在途暂停（如受潮）；接收馆仍可点收
h.suspend_volume("BC-A1", actor="CARRIER", reason="运输途中受潮迹象")
h.report_seal_broken(waybill_id="WB-2026-001", seal_no="SEAL-0002",
                     operator="lib-clerk", reason="到馆拆外箱")
receipt = h.receive(ReceiptRequest.coerce({
    "operation_id": "RC-0001", "waybill_id": "WB-2026-001",
    "operator": "lib-clerk",
    "scans": [{"type": "package", "seal_no": "SEAL-0001"}],  # 整内盒点收
}))
assert receipt["received_barcodes"] == ["BC-A1"]
assert h.volume_status("BC-A1")["custodian"] == "LIBRARY"
assert h.volume_status("BC-A1")["suspended"] is True   # 暂停随册保留

# 查询：按册 / 按运单
h.volume_status("BC-A1")
h.waybill_view("WB-2026-001")   # 发运清单、拆封事件、点收记录、已交/欠交
h.list_waybills()
h.recover()                     # 重启后对账/补台账
```

`HandoverRejectionError.reasons` 给出整批拒绝的全部结构化原因
（`code` 见上文语义要点）；`HandoverConflictError` 用于操作号同号改内容、
条码/封签/包装 id 唯一冲突与同册重复在运。

### 命令行示例（三个角色都走同一个本地入口）

```bash
ROOT=/tmp/paper-handover-demo
A="--archive-dir $ROOT/archive --ticket-dir $ROOT/tickets"

# 角色登记与册登记（验收单仍由既有 qc release 产生，如 ACC-QC-001）
python3 -m capture_station.cli handover party-register $A \
  --party STUDIO --role studio --name 工作室
python3 -m capture_station.cli handover party-register $A \
  --party CARRIER --role carrier --name 承运人
python3 -m capture_station.cli handover party-register $A \
  --party LIBRARY --role library --name 接收馆
python3 -m capture_station.cli handover volume-register $A \
  --barcode BC-1 --repair R-1 --custodian STUDIO

# 装箱、封签（封签号唯一；拆封后重封用新号）
python3 -m capture_station.cli handover package-create $A \
  --package IN-1 --kind inner --custodian STUDIO
python3 -m capture_station.cli handover package-create $A \
  --package OUT-1 --kind outer --custodian STUDIO
python3 -m capture_station.cli handover package-add-volume $A \
  --package IN-1 --barcode BC-1 --custodian STUDIO
python3 -m capture_station.cli handover package-add-inner $A \
  --outer OUT-1 --inner IN-1 --custodian STUDIO
python3 -m capture_station.cli handover seal $A --package IN-1 --seal SEAL-1
python3 -m capture_station.cli handover seal $A --package OUT-1 --seal SEAL-2

# 交运载荷文件：{"operation_id","sender","carrier","receiver",
#               "packages":[...],"volume_acceptances":{"BC-1":"ACC-QC-001"}}
python3 -m capture_station.cli handover ship $A --payload-file ship.json

# 暂停 / 拆封登记（不改变保管方）/ 点收载荷
python3 -m capture_station.cli handover suspend $A \
  --barcode BC-1 --actor CARRIER --reason 受潮
python3 -m capture_station.cli handover break $A --waybill WB-1 --seal SEAL-2
python3 -m capture_station.cli handover receive $A --payload-file receive.json
# receive.json: {"operation_id":"RC-1","waybill_id":"WB-1","operator":"lib",
#   "scans":[{"type":"package","seal_no":"SEAL-1"}]}
#   或 {"type":"volume","barcode":"BC-1"}

# 查询与重启恢复
python3 -m capture_station.cli handover volume-show  $A --barcode BC-1
python3 -m capture_station.cli handover volumes      $A --custodian LIBRARY
python3 -m capture_station.cli handover waybill-show $A --waybill WB-1
python3 -m capture_station.cli handover waybills     $A
python3 -m capture_station.cli handover operation-show $A --op RC-1
python3 -m capture_station.cli handover recover     $A
```

业务拒绝时 CLI 在 stderr 输出
`{"error":{"type":"HandoverRejectionError","message":...,"reasons":[...]}}`
并以退出码 2 结束，便于脚本/外部入口按 `code` 分支处理。

### 可复跑本地测试

- `python3 -m unittest tests.test_handover -v`：43 个用例，覆盖登记唯一性、
  包装/封签不变量、交运全部闸门与原子拒绝、幂等/改内容冲突、暂停随册、
  四类点收拒绝、整箱/整盒/单册范围、部分点收与续收、重装箱再交运与旧单
  历史不变、重启恢复与台账补建、8 线程并发不相交交运与同册竞争恰好一胜、
  进程内 CLI 冒烟，以及真实子进程工作流脚本。
- `python3 scripts/handover_workflow_check.py --root runtime/handover-workflow`：
  约 13 秒、25 项断言的真实多进程三角色全流程（含两进程抢运同册与
  QC 结论不变校验），stdout 打印 JSON 报告；`./run_checks.sh` 会自动执行
  并校验关键断言。

## 修复浆糊批次与召回（Materials / Recall）

在拍摄台、QC 验收单和实体交接之上新增
`capture_station.materials.MaterialsService`（`station.materials`）与
`python3 -m capture_station.cli materials ...` 本地入口。它管理**浆糊批次
记账、纸本实际用料（处理）版本与召回隔离**，并只在交运闸门处读取自己的
结果；照片验收、包装/封签/运单/点收仍归原服务。全部材料事实保存在
`<ticket-root>/materials/ledger.json` 一个文档里：混配/更正会同时改动多个
批号与一个处理聚合，单文档原子替换即让整笔记账具备崩溃原子性；所有材料
变更及“处置确认 + 交运/点收”共用的临界区由一把跨进程 `flock`
（`materials/locks/materials-global.lock`；交运闸门按材料→交接顺序取锁）串行化。

### 语义要点

- **整数毫克与结存**：`register_batch` 只接受正整数毫克；`batch_balance`
  返回当前结存（= 领入/产出总量 − 已扣减总量）。
- **混配守恒**：`mix_batches` 从若干现有批号各扣减指定重量，生成全新
  批号，成品重量恰等于投入总量；任一未知批号或余额不足整笔拒绝且不扣
  任何批号。只取用一部分时余量保留；混合批的 `sources` 是全部投入批
  来源的传递闭包（含自身），所以原料余量耗尽后仍能追溯到它。
- **实际处理版本**：`record_usage(barcode, [(batch, mg)...])` 为已登记
  条码补录一次实际处理，生成 `treatment_id` 与 v1；现行版本是唯一实际
  用料依据，历史版本永久可查。`correct_usage(treatment_id,
  expected_version, usage)` 必须与现行版本一致；整份明细替换：先冲回现行
  版本的耗用再记本次耗用，任一余额为负则整笔拒绝、版本与结存都不变。
  混配、补录、更正的任一步无法完整记账都整笔拒绝。
- **召回查询**：`open_recall(batch_id)` 可针对任一已登记批号开启；`recall_impact`
  按**现行**处理版本列出命中纸本，每个命中给出 `treatment_id`、`version`、
  至少一条 `batch → ... → 实际用料批` 的 `paths`，并显示当前保管方及
  其联系人、在途运单（如有）与逐命中及整册处置状态（`pending`/`confirmed`）。
  历史发运/已点收纸本同样纳入，联系人随当前保管方变化。
- **开具召回后的录料**：补录/更正照常受理；命中按更正后的现行事实重算，
  旧命中消失、新命中出现，均不影响已签发运单/验收单/交运回执。
- **处置确认**：`confirm_disposition` 只允许当前由馆方或工作室实际保管、
  且无待点收运单的纸本；必须提交该召回下该册**全部**现行命中
  `(treatment_id, version)`。少一项、已过时或当前无命中都整笔拒绝且不
  记处置。确认后新补录/更正带来的未确认版本使该册重新 `pending`，其他
  已确认且仍命中的版本继续有效；每宗召回单独核对。`volume_material_view`
  汇总一册的现行处理、各召回状态与待处置召回编号。
- **发运闸门**：原 `handover ship` 在同一临界区内按材料台账检查要发的每
  一册；任一宗开启中的召回还有未确认命中就整批拒绝，`reasons` 中每条
  `recall_pending` 同时给出 `barcode`、`recall_id` 与命中明细。已签发运单
  与点收流程不变，承运人仍按原流程交付。
- **幂等与重启**：`register_batch`/`mix_batches`/`record_usage`/
  `correct_usage`/`open_recall`/`confirm_disposition` 都接受稳定
  `operation_id`，同号同内容重送返回当时回包，同号改内容拒绝；重启后
  `recover_materials()`（标准 `recover` 也会附带执行）清理原子写临时文件
  并校验台账引用完整性。

### Python 接口示例

```python
from capture_station import CaptureStation, RecallDispositionConfirmation

station = CaptureStation("/mnt/archive", "/mnt/tickets")
m = station.materials

# 领入原料并混配（成品 = 投入总量；部分取用保留余量）
m.register_batch("RAW-A", 1000, material="小麦淀粉浆糊")
m.register_batch("RAW-B", 500)
mixed = m.mix_batches({"RAW-A": 350, "RAW-B": 150}, output_batch_id="MIX-1")
assert mixed["batch"]["balance_mg"] == 500
assert m.batch_balance("RAW-A")["balance_mg"] == 650
assert "RAW-A" in m.batch_balance("MIX-1")["sources"]

# 为一个已登记条码补录实际处理，并按预期现行版本更正整份明细
m.record_usage("BC-1", {"MIX-1": 20}, treatment_id="TRT-1", repair_id="R-1")
corrected = m.correct_usage("TRT-1", 1, {"RAW-A": 30, "MIX-1": 5})
assert corrected["treatment"]["current_version"] == 2
assert len(m.get_treatment("TRT-1")["versions"]) == 2  # v1 仍可查

# 开召回并查看现行命中、路径、保管方/联系人与在途运单
recall = m.open_recall("RAW-A", recall_id="RCL-1", reason="原料受潮")
impact = m.recall_impact("RCL-1")
volume = impact["volumes"][0]
assert volume["treatments"][0]["paths"][0][0] == "RAW-A"
assert volume["contact"]["name"] and volume["status"] == "pending"

# 保管方按召回编号确认该册全部命中（少一项/过时/无命中都拒绝）
m.confirm_disposition(RecallDispositionConfirmation.coerce({
    "recall_id": "RCL-1", "barcode": "BC-1",
    "hits": [{"treatment_id": "TRT-1", "version": 2}],
}))
assert m.recall_impact("RCL-1")["pending_count"] == 0
assert station.volume_material_status("BC-1")["has_pending_recall"] is False
```

`HandoverRejectionError.reasons` 的 `recall_pending` 原因带 `barcode`、
`recall_id`、`recalled_batch_id`、`recall_ids` 与逐命中明细；材料业务
拒绝统一是 `MaterialsRejectionError.reasons`（`unknown_batch`、
`insufficient_balance`、`missing_hit`、`stale_hit`、`no_current_hit` 等
稳定 `code`），同号改内容用 `MaterialsConflictError`，状态不允许用
`MaterialsStateError`。

### 材料命令行

```bash
ROOT=/tmp/paper-repair-materials
A="--archive-dir $ROOT/archive --ticket-dir $ROOT/tickets"

# 领入、结存、混配（inputs 文件为 {"batch_id": mg} 或 [{batch_id,amount_mg}]）
python3 -m capture_station.cli materials batch-register $A   --batch RAW-A --weight-mg 1000 --material 小麦淀粉浆糊 --op MAT-RAW-A
python3 -m capture_station.cli materials balance $A --batch RAW-A
python3 -m capture_station.cli materials mix $A   --output MIX-1 --inputs-json '{"RAW-A": 350, "RAW-B": 150}' --op MAT-MIX-1
python3 -m capture_station.cli materials batch-lineage $A --batch RAW-A

# 补录/更正实际处理（usage 文件为 {"batch_id": mg} 或列表）
python3 -m capture_station.cli materials record-usage $A   --barcode BC-1 --treatment TRT-1 --usage-json '{"MIX-1": 20}' --op MAT-USE-1
python3 -m capture_station.cli materials correct-usage $A   --treatment TRT-1 --expected-version 1 --usage-json '{"RAW-A": 30, "MIX-1": 5}'
python3 -m capture_station.cli materials treatment-show $A --treatment TRT-1
python3 -m capture_station.cli materials volume-show $A --barcode BC-1

# 开召回 / 查看现行命中 / 按召回编号确认处置（--hit 每条为 treatment_id@版本）
python3 -m capture_station.cli materials recall-open $A   --batch RAW-A --recall RCL-1 --reason 原料受潮 --manager STUDIO-manager
python3 -m capture_station.cli materials recall-show $A --recall RCL-1
python3 -m capture_station.cli materials confirm-disposition $A   --recall RCL-1 --barcode BC-1 --hit TRT-1@2 --party STUDIO --op MAT-CONF-1
python3 -m capture_station.cli materials overview $A
python3 -m capture_station.cli materials recover $A
```

材料拒绝时 CLI 在 stderr 输出
`{"error":{"type":"Materials...","message":...,"reasons":[...]}}` 并以退出
码 2 结束。

### 可复跑本地测试

- `python3 -m unittest tests.test_materials -v`：19 个用例，覆盖整数毫克/
  部分取用/混配守恒、未知批号与余额不足整笔拒绝、补录与按版本更正（旧版
  本留档、越界更正整笔拒绝）、余量耗尽仍可追溯、召回现行命中/路径/保管方
  联系人、召回后更正重算、完整核对与旧版本/无命中拒绝、重新待处置与仍有效
  的已确认命中、两宗召回独立、交运闸门报条码+召回编号、馆方接收后确认、
  幂等重送/改内容冲突、重启恢复、并发混配不出现负结存。
- `python3 scripts/materials_recall_check.py --root runtime/materials-recall`：
  约 14 秒、37 项断言的真实多进程全流程（每个材料动作一个 CLI 进程，含
  并发召回/发运与重启重取回执），stdout 打印 JSON 报告；`./run_checks.sh`
  会自动执行并校验关键断言。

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
