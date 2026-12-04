# unittest 顺序依赖最小化排查台

一个 Flask 小工具，用来定位 CI 里那种“单跑能过、跟在一串用例后就失败”的
**测试顺序依赖（test-order pollution）**问题，并自动找出最短复现序列。

## 它做什么

1. 在网页上从本地测试树发现的 unittest 用例中选择**目标用例**和一组
   **前置用例**，前置可调整相对顺序，并填写**试跑次数上限**与单次超时。
2. 先按给定的**原顺序**整串试跑，确认目标用例在它原本的断言处失败
   （记录失败断言指纹：源文件行号 + 异常类型 + 断言消息）。
3. 确认复现后，在**保持相对顺序**的前提下逐个删减前置用例（delta-debugging
   风格），只删除仍能复现的前置，直到找不到可删项，得到最短复现序列。
4. 对最短序列中**保留的每个前置逐项单删**试跑：只有所有单删都确认
   “未复现”，任务才标记为 `reproduced`（即已逐项验证，每个前置都必要）。
5. 网页列出全部试跑记录（含每次的序列、判定、耗时、临时工作目录、完整
   输出）和找到的最短复现序列。
6. （文件污染追踪）创建任务时可指定**临时工作目录内一个普通文件的相对
   路径**和**每次试跑的正文留存字节上限**。工具在加载用例前、每个实际
   执行用例的开始/结束时、整串结束时记录该文件的存在性与 SHA-256；
   详情页按试跑给出检查点时间线，把每次文件变化归属到具体用例（含夹具）
   或用例内外的加载/间隙/串尾区间，并可下载当时留存的正文副本。

### 每次试跑的隔离与判定规则

- 每次试跑都启动**全新的 Python 解释器进程**（`python -I`，隔离模式），
  并在**新建的临时工作目录**中执行；同一次试跑的前置与目标在**同一个进程**
  内按顺序跑完。
- 判定分五类，只有第一类算“复现”：

| 判定 | 含义 |
| --- | --- |
| `reproduced` | 目标执行了，且在与基线**相同的断言指纹**处失败 |
| `not_reproduced` | 目标执行了，但没有在原断言处失败（通过或在别处失败） |
| `target_not_run` | 进程正常结束但目标用例未执行 → **未判定** |
| `crashed` | 进程崩溃 / runner 异常 / 输出无法解析 → **未判定** |
| `timeout` | 进程超过单次超时被杀死 → **未判定** |

未判定结果不会被当成成功或失败用于删减，而是自动重试（最多基线 3 次、
删减/验证各 1 次重试）；预算耗尽仍未判定则任务标 `inconclusive` 或
`budget_exhausted`，并在页面说明。

## 文件污染追踪：查清“哪段执行留下了旧缓存”

CI 里“单跑能过、跟一串用例后读到旧缓存”的另一种常见形态是**文件型污染**：
某个用例或它的 `setUp` 夹具在工作目录里写下缓存文件且不清理，后面的目标
读到了旧正文。创建任务时在 ⑥ 区填写两个可选参数即可开启追踪：

| 表单字段 | 说明 |
| --- | --- |
| 监视文件相对路径 `watch_file` | 相对于**每次试跑新建的临时工作目录**的普通文件路径，如 `cache/ci_cache.json`。必须是相对路径，拒绝绝对路径与 `..` 越界；留空表示不追踪。 |
| 正文留存字节上限 `trace_body_limit` | **每次试跑**所有检查点留存正文副本的总字节数（默认 65536，范围 0–`DDM_TRACE_BODY_LIMIT_MAX`，默认上限 10 MiB）。填 `0` 表示只记摘要、不存正文。 |

### 检查点时机与记录内容

runner 子进程在以下时点各写一条**立即落盘**的检查点（JSONL 侧车 + 逐行
fsync），每条记录：序号、时点类型、关联用例 id、相对启动的毫秒数、文件
是否存在、字节大小、SHA-256 摘要，以及正文是否已留存/未留存原因：

| 时点 | kind | 覆盖范围 |
| --- | --- | --- |
| 加载用例前 | `before_load` | 尚未 import 任何测试模块，记录工作目录初始状态 |
| 用例加载完成后 | `after_load` | 所有 id 已加载（含模块级 import 副作用），尚未执行 |
| 每个实际执行用例开始 | `case_start` | `startTest`，早于该用例的 `setUp` 夹具 |
| 每个实际执行用例结束 | `case_end` | `stopTest`，晚于 `tearDown` 与 `addCleanup` |
| 整串结束 | `sequence_end` | 整条序列跑完（测试失败也会记录） |

详情页“文件污染检查点时间线（按试跑）”对每次试跑单列一张表：

- 每个检查点显示存在/不存在、大小、SHA-256（悬停看全量）、正文下载链接；
- 相邻检查点的变化分为**创建 / 删除 / 内容变化（哈希不同）/ 未变 / 仍不存在**，
  并给出**归属区间**：`case_start(c) → case_end(c)` 之间的变化归属于该用例
  （明确包含 setUp/tearDown 夹具）；`before_load→after_load` 归属于加载/
  模块导入阶段；`case_end→下一个 case_start` 归属于用例间隙；
  `最后一个 case_end→sequence_end` 归属于整串收尾——这些都是“用例内外”
  的区分依据。

### 正文预算与不可变性

- 预算按**单次试跑**累计：只有当某检查点文件的完整字节数 ≤ 剩余预算时，
  才把当时正文复制为不可变快照并计入已用字节；放不下时**只记录 SHA-256
  摘要**，该行标明“正文未保存（预算不足）”（预算为 0 时标“预算为 0”），
  页面顶部给出被跳过的检查点数量。
- 快照在试跑结束后由父进程导入 SQLite `file_checkpoints.body`（随
  `minimizer-data` 卷持久化），随后删除传输用侧车目录。因此**已留存的
  正文不受该文件之后被覆盖、删除，或后续检查点预算耗尽的影响**；每个
  检查点下载到的都是该时点的完整正文（下载文件名形如
  `cp004_ci_cache.json`）。
- 下载接口：`GET /jobs/<job>/attempts/<attempt>/checkpoints/<cp>/body`；
  机器可读时间线：`GET /jobs/<job>/attempts/<attempt>/checkpoints`。
  正文未保存的检查点下载接口返回 404。

### 崩溃 / 超时

检查点是增量落盘的，不依赖 runner 结束时的最终 JSON 报告。进程被
SIGKILL（用例自杀）或单次超时杀死时，父进程仍会导入侧车中**所有完整
记录的检查点**（末尾被撕裂的半行 JSON 自动丢弃）。若某个 `case_start`
没有对应的 `case_end`，时间线顶部显示黄色警告条，标出**未结束的用例**
id；该次试跑的原判定逻辑不变（`crashed` / `timeout`，属未判定，按原
规则重试与计入试跑预算）。

### 内置文件污染样例（网页可操作）

`samples/pollution` 测试树新增了一组文件缓存样例
（`tests/test_e_file_cache.py` + `tests/filecache.py`，监视路径
`cache/ci_cache.json`）：

- `test_fc_01_cache_miss_writes_clean`：全新工作目录中缓存不存在，写入
  干净缓存 `accounts=0`；
- `test_fc_02_legacy_step_leaves_stale_account`：模拟旧 CI 步骤写入
  `accounts=1` 的缓存且不清理；
- `TestFixtureSeededCache.test_fc_03_fixture_seeds_stale_cache`：
  **`setUp` 夹具**覆盖写入 `accounts=2` 的种子缓存且不清理（典型的“夹具
  留下旧文件”）；
- `TestCacheCleanup.test_fc_04_deletes_cache`：可选实验，删除缓存文件，
  可在时间线里看到“删除”检查点；
- 目标 `TestBillingFromCache.test_fc_05_target_reads_ci_cache`：期望缓存
  中 `accounts=0`，在 `test_e_file_cache.py:108` 的断言处失败。

首页 ⑥ 区点 **“一键载入文件污染样例”** 会自动填好
`fc_01 → fc_02 → fc_03` 前置顺序、目标 `fc_05`、监视路径与 64 KiB 预算
（并把试跑上限设为 40、超时 30s），提交即可。预期结果：

- 任务仍按原算法最小化并逐项验证，最短序列收敛为
  `test_fc_03...（夹具）→ test_fc_05...`，任务 `reproduced`——说明真正
  必要的污染来源是夹具用例；
- 但**基线试跑 #1** 的时间线完整展示 `fc01 写干净正文 → fc02 覆盖为
  legacy(accounts=1) → fc03 的 setUp 覆盖为 fixture-seed(accounts=2)`
  的每一跳，可逐份下载三个时点的正文对比，直接回答“是哪段执行留下的”；
- 把正文上限改成 `12` 再跑：样例 JSON 正文约 60 字节，所有检查点都放不下，
  时间线只显示摘要并标注预算不足；用本项目自测里的小文件树（正文 9–15
  字节、预算 12）可看到“首份正文留存、后续只记摘要”的混合情况；
- 在前置中追加 `test_fc_04_deletes_cache` 后，删除点之后目标读不到缓存
  而通过，基线将判定 `not_reproduced`，时间线中可看到文件被删除的一跳。

## 目录结构

```
app/                Flask 应用、执行引擎、子进程 runner、SQLite 存储
  config.py         环境变量配置
  discovery.py      unittest 用例发现（dotted id）
  runner.py         子进程入口：按指定顺序跑一条序列，输出 JSON 报告；
                    内置检查点挂钩（startTest/stopTest）与追踪参数
  tracing.py        文件检查点录制（JSONL+正文快照、字节预算）、
                    时间线变化归属模型与路径校验
  engine.py         判定分类、最小化算法、逐项验证、追踪结果导入
  database.py       SQLite 任务/试跑/检查点记录持久化（含旧库迁移）
  web.py            路由与后台 worker 线程（含正文下载/检查点 JSON）
  templates/        页面（任务构建页、任务详情页、检查点时间线）
samples/pollution/  可直接操作的顺序污染样例测试树
  tests/test_e_file_cache.py  文件缓存污染样例（含夹具污染与删除演示）
  tests/filecache.py          样例使用的缓存读写助手
selftests/          本项目自身的 28 个自测（含 12 个文件追踪专项）
Dockerfile, docker-compose.yml, requirements.txt, wsgi.py
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据（SQLite 库、每次试跑的临时工作目录）保存在 compose 卷
`minimizer-data`（容器内 `/data`），重启不丢任务记录。

### 跟着样例点一遍（3 分钟）

样例测试树 `samples/pollution` 模拟典型的模块级共享状态污染：

- `test_04_bootstraps_environment` 把共享状态置为“已初始化”且不清理；
- `test_05_creates_account` 仅在“已初始化”时创建账户（也不清理）；
- 目标 `test_06_billing_report_has_no_account` 单跑通过，但在这两个前置
  之后于 `test_d_billing.py:18` 的 `assertEqual` 处失败；
- `test_01/02/03` 是无关噪音，用来演示自动删减。

操作步骤：

1. 打开首页，左侧“可用用例”里选中
   `tests.test_a_noise.TestNoise.test_01_sanity`、
   `...test_02_string_ops`、`...test_03_resets_own_state`、
   `tests.test_b_envsetup.TestEnvSetup.test_04_bootstraps_environment`、
   `tests.test_c_account.TestAccountCreation.test_05_creates_account`，
   点“加入前置”（或点“全部加入”），用上下移调整成 01→02→03→04→05。
2. 目标用例下拉选
   `tests.test_d_billing.TestBillingReport.test_06_billing_report_has_no_account`。
3. 试跑次数上限填 `40`，超时保持 `60`，提交。
4. 任务页自动刷新，完成后可看到：
   - 最短复现序列：`test_04... → test_05... → test_06...`（3 个，噪音被删）；
   - 逐项验证表：删除 `test_04` 或 `test_05` 后均 `not_reproduced`，
     两项都标“必要，保留”，任务状态 `reproduced`；
   - 试跑记录表：基线 1 次、删减 5 次、逐项验证 2 次，每行可查看完整输出。

想直接看未判定分类：把目标选为
`tests.test_z_undetermined.TestUndeterminedDemos.test_99_hard_crashes_process`
（崩溃 → `crashed`）或 `test_98_loops_forever`（超时 → `timeout`），
任务最终为 `inconclusive`，且全程不会被误判成复现。

想体验本次新增的**文件污染追踪**（按检查点定位是哪个用例/夹具留下旧
缓存、下载当时正文、预算与崩溃保留）：直接在首页 ⑥ 区点
“一键载入文件污染样例”后提交，完整步骤见下文
[“文件污染追踪”](#文件污染追踪查清哪段执行留下了旧缓存) 一节。

## 排查自己项目的用例

方式一：挂载你的测试目录并覆盖环境变量。新建
`docker-compose.override.yml`：

```yaml
services:
  minimizer:
    environment:
      DDM_TEST_ROOT: /myproject/tests
      DDM_TEST_PATTERN: test_*.py
      DDM_RUN_TIMEOUT: "120"
    volumes:
      - minimizer-data:/data
      - /abs/path/to/your/project:/myproject:ro
```

然后 `docker compose up --build`。runner 会把 `DDM_TEST_ROOT` 加入
`sys.path`，用标准 unittest dotted id（`pkg.module.Class.method`）加载，
所以测试树需要是可导入的包结构（目录里有 `__init__.py`）。

支持的环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DDM_TEST_ROOT` | `samples/pollution` | 测试树根目录 |
| `DDM_TEST_PATTERN` | `test_*.py` | 发现用例的文件名模式 |
| `DDM_DB_PATH` | `data/minimizer.db` | SQLite 路径 |
| `DDM_DEFAULT_MAX_ATTEMPTS` | `30` | 表单默认试跑上限 |
| `DDM_RUN_TIMEOUT` | `60` | 单次试跑默认超时（秒） |
| `DDM_POLL_INTERVAL_MS` | `1500` | 任务页自动刷新间隔 |
| `DDM_DEFAULT_TRACE_BODY_LIMIT` | `65536` | 新建任务表单里“每次试跑正文留存字节上限”的默认值 |
| `DDM_TRACE_BODY_LIMIT_MAX` | `10485760` | 正文上限表单允许的最大值（字节，默认 10 MiB） |

方式二：不用 Docker（本机已有 Python 3.11+，并 `pip install -r
requirements.txt`）：

```bash
./run-local.sh            # flask 开发服务器
./run-local.sh gunicorn   # 或 gunicorn
```

## 运行本项目自测

```bash
pip install -r requirements.txt
python -m unittest discover -s selftests -t . -v
```

28 个自测覆盖：子进程 runner 的顺序保持/指纹/未知 id、五类判定分类
（含真实 SIGKILL 崩溃与真实超时）、端到端最小化与逐项验证、预算耗尽、
基线未复现短路、Flask 建任务与页面/输出接口；以及文件追踪专项
（`selftests/test_tracing.py`，12 个）：检查点时点与 SHA-256 正确性、
正文快照不受后续覆盖影响、字节预算累计与“放不下只记摘要”、崩溃/超时后
完整检查点保留与未结束用例标注、路径越界校验、时间线归属模型，外加
`test_web.py` 中经后台 worker 跑通内置文件样例的 HTTP 全链路
（时间线渲染、正文下载、JSON 接口、表单校验）。

## 设计边界（已知限制）

- 最小化以“断言指纹完全一致”（文件行号+异常类型+首行消息）判定复现；
  若被测代码行号频繁变动，可改用仅异常类型+消息（修改 `engine.py` 中
  指纹比较处）。
- 删减策略是保持顺序的单元素 delta-debugging，对前缀规模在几十个以内的
  场景足够；超大规模前缀可换 ddmin 分组策略。
- 单 gunicorn worker + 后台 worker 线程的设计同一时刻只串行处理一个任务；
  多任务在 SQLite 队列里排队，适合排查工具的吞吐场景。
- runner 用 `python -I` 隔离模式启动，不继承 `PYTHONPATH`；被测代码的
  导入路径只来自 `DDM_TEST_ROOT`，依赖需已安装在镜像/环境中。
- 文件追踪按需求只在“加载前 / 用例开始 / 用例结束 / 整串结束”等边界
  采样（另含一个加载完成点用于区分导入阶段），不做文件系统级实时审计；
  若进程在某用例执行期间被杀死，该用例内部最后一次写入不会产生独立
  检查点，但已记录的 `case_start` 等检查点完整保留，且该用例会被标为
  “未结束”。本功能面向“用例及夹具顺序读写同一文件”的排查场景。
- 正文快照以整份文件为单位、按每次试跑的字节预算累计留存；预算放不下
  某检查点的整份正文时只保留摘要（不做部分截断保存），已留存快照不做
  去重或淘汰。
