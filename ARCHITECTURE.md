# flowforge-mcp 架构设计

版本：v15（2026-12-21，登录已写好并经过两次独立复查，见 6.1.1。第二阶段的功能都已写好。Docker 和 Claude Code 连 HTTP 都手动测过一次，但那是在加登录之前）。范围是现有代码的类型、函数签名和模块边界。这份文档不含实现。

每个结论后面标了依据：**实测**是原型跑出来的，**推断**是读 SDK 源码或文档得出的，**未验证**是还没有证据的。

## 1. 原型先回答的问题

原型在 `/tmp/flowforge-proto`，是一次性代码，不进仓库。SDK 版本是 `mcp 2.4.0`。

| 问题 | 结果 | 依据 |
| --- | --- | --- |
| PRD 写的 FastMCP 还能用吗 | 不能。`mcp.server.fastmcp` 在 2.x 里只剩一条报错，类改名为 `mcp.server.mcpserver.MCPServer` | 实测 |
| 流程定义能声明成强类型参数吗 | 不该这样做。参数不合法时 SDK 在进入工具之前就返回纯文本错误，`structured_content` 为空，绕过统一返回结构 | 实测 |
| stdio 进程能按环境变量区分身份吗 | 能。子进程读到 `FLOWFORGE_USER`，返回值里的 `actor` 是 `alice` | 实测 |
| 泛型信封能生成结构化输出吗 | 能。`ToolResult[T]` 生成了输出 schema，客户端拿到的 `structured_content` 是 `{ok, data, error}` | 实测 |
| 工具里直接调 `ctx.elicit()` 可行吗 | 旧协议可行。新协议（2026-07-28）抛 `NoBackChannelError`，因为服务端不能再主动向客户端发请求 | 实测 |
| 有没有一条路新旧协议都通 | 有。SDK 的 `Resolve` 加 `Elicit`。接受、拒绝、客户端没有声明能力、带令牌这四种情况在两种协议下都返回了预期结果 | 实测 |

还有一个实测结果约束设计：新协议下，一次被接受的确认会让 resolver 运行两次、工具体运行一次。所以工具体之前的代码不能写库。

## 2. 一次工具调用经过哪些地方

```mermaid
flowchart LR
	C[Claude Code] -->|tools/call| S[tools.py]
	S --> I[解析身份<br/>Principal]
	I --> P[查角色表]
	P --> R[预演<br/>只读]
	R --> Q{已确认?}
	Q -->|是，或工具不需要确认| U[usecases/<br/>一个写事务]
	Q -->|否| E[返回错误信封]
	U --> K[core<br/>纯函数]
	U --> D[(SQLite 或 PostgreSQL)]
	U --> A[审计一行<br/>加各阶段的用时]
	A --> O[返回信封]
```

有两种跑法：

- **stdio**：一个用户一个进程。示例配置起五个进程，共用一个 SQLite 文件，也可以共用一个 PostgreSQL 库。进程之间不通信，数据库是唯一的共享点。
- **HTTP**：`flowforge serve-http` 只起一个进程，所有用户都连它。每个人在浏览器里登录，每次请求按 Bearer token 认人，见 6.1、6.1.1 和 7.2 节。

两种跑法可以同时用同一个文件。图里从“解析身份”往后的部分完全一样。

## 3. 两种形状，选第二种

| | A：服务层直接改 ORM 行 | B：纯内核加薄外壳 |
| --- | --- | --- |
| 流转语义写在哪 | 服务方法里按节点类型分支，直接改 SQLAlchemy 对象 | 一个纯函数 `advance()`，输入输出都是不可变值 |
| 校验器怎么检查并行配对 | 自己再写一套图遍历 | 复用 `advance()`，穷举网关选择 |
| simulate 干跑 | 第三套遍历，或者改造服务层支持不落库 | 调同一个 `start()`，结果不保存 |
| 确认前的预检 | 每个敏感工具写一对 `prepare_x` 和 `execute_x`，两边的检查可能不一致 | 同一个用例跑两次，第一次回滚 |
| 测引擎需要数据库吗 | 需要 | 不需要 |
| 额外成本 | 无 | 行与不可变值之间要写一层读写映射 |

选 B。流转语义只有一个出处，运行、校验、干跑三个调用方用的是同一段代码。A 的服务层在加并行网关时已经需要第二套遍历，加 simulate 时需要第三套。

## 4. 模块边界

```
src/flowforge/
	core/                纯函数。不 import sqlalchemy，不 import mcp
		definition.py    流程定义的 Pydantic 模型、parse_definition()、ValidatedDefinition
		validation.py    validate()、explore()、Issue
		describe.py      把定义写成人能读的文字：每个字段一行，每条连线一行
		form.py          parse_form()、条件求值
		state.py         一笔单的状态、命令和事件，只有类型
		engine.py        start()、apply()、advance()：从一个状态到下一个状态
		replay.py        replay()：从最初的表单和命令重放一笔单，每条命令一帧。differences() 比两个状态
		directory.py     Principal、Directory
		text.py          哪些字符看得见，一段文字算不算空白，客户端自报的名字怎样才能给人看
		errors.py        ErrorCode、DomainError
	audit_detail.py      审计记录里 detail 的类型，以及写和读它的一对函数
	examples/            三份示例定义（JSON）
	seed.py              种子数据：部门和用户，以及公开的演示密码
	policy.py            角色表
	store/               数据库。别的模块只从 flowforge.store 导入
		schema.py        全部的表
		backends.py      SQLite 和 PostgreSQL 的全部差别：连接、事务、锁、建表、写法不同的 SQL
		database.py      Store：事务、写入种子数据，以及 load_directory()
		processes.py     流程和版本，published_definition()
		instances.py     单据的读写，还有通知、催办、幂等键
		outbox.py        发件箱：要告诉外部系统的通知，认领、记结果、重发
		visibility.py    谁能看哪些单据，以及用到这条规则的查询
		audit.py         审计记录
		copying.py       copy_all()：把一个 SQLite 文件整个搬进空的 PostgreSQL 库
		feed.py          Watcher：发现任何进程的提交，给订阅和实时页面用
		history.py       从审计记录还原一笔单的表单和命令，重放后和存下的状态比较
		confirmations.py 确认令牌
		sign_ins.py      登录用的五张表：密码、客户端、登录、token、登录记录
	delivery.py          把发件箱里的通知发给外部系统，见 7.3 节
	views.py             单据、任务和审计行的返回形状。工具和页面共用
	usecases/            每个工具一个函数，加上只给资源用的几个
		authoring.py     建草稿、改草稿、校验、发布、派生新草稿，读流程和定义的 schema
		starting.py      发起，以及重试发起
		simulating.py    干跑
		backtesting.py   回测：用过去的单据比较草稿和已发布的版本
		deciding.py      待办、批准、驳回、转交、催办、重新提交、意见素材
		reading.py       看单据、检索、查审计
		resources.py     只有资源才显示的内容：流程列表、某个版本、单据经过、某人的待办。还有参数补全
		changes.py       审计里某一行之后改了哪些单据、待办和流程版本，给订阅用
		guards.py        几个用例共用的检查：能不能看、草稿合不合格、参数对不对
		done.py          Done：结果，加上审计要记的内容
	stages.py            一次调用经过的阶段：各用多久，结论是什么
	confirm.py           预演、指纹、令牌、摘要
	identity.py          一个请求代表谁，以及 FLOWFORGE_TOKENS 里的固定 token
	signin/              登录：授权服务器、登录页、密码。各文件见 6.1.1
	calls.py             一次调用外面的全部步骤：身份、角色、确认、事务、审计、信封
	tools.py             agent 读到的全部文字：server 说明、20 个工具、参数说明
	resources.py         agent 读到的资源文字，缓存提示，补全的入口
	prompts.py           三个 prompt 的文字，以及放进去的数据
	subscriptions.py     订阅：谁能订阅什么，发现改动，发通知。只有它用 SDK 的中间件
	server.py            build_server()：把工具、资源、prompt 和身份装成 MCPServer
	web/                 实时页面和 REST，只读
		__init__.py      FastAPI 应用、事件流、启动
		api.py           REST 接口
		board.py         一次事务读出页面要的全部内容
		layout.py        流程图布局，纯函数
		pipeline.py      最近的调用各自走完了哪些阶段
		telemetry.py     库里有多少数据，最近一分钟的负载
		runs.py          docs/bench/ 里几份压测报告的并排比较
		steps.py         一张单据从审计记录逐步重放，以及结果和数据库是否一致
		paths.py         一个流程版本的四级检查和走过的路径
		fitting.py       长答案只留装得下的部分
		stream.py        事件流：先发整块内容，再只发变化
		static/          页面本身，没有构建步骤。app.js 是流程和单据，board.js 把变化并进页面手里的内容，calls.js 是调用列表，steps.js 是单据的逐步回放，checks.js 是流程的发布前检查，player.js 是两者共用的滑块和播放按钮，place.js 决定地址里的第几步算不算数，answers.js 记住已经读过的答案，load.js 是负载与规模，views.js 在三个视图之间切换，feed.js 接收事件流，format.js 写时间和数字，diagram.js 画流程图，geometry.js 算图上每样东西的位置，words.js 放两种语言的全部文字
	http.py              一个进程、一个端口：MCP、REST 和页面
	__main__.py          flowforge serve | serve-http | worker | deliveries | resend | discard-deliveries | watch | set-password | sign-ins | verify | reset | copy-to-postgres
tests/
README.md                英文说明
docs/demo.md             手动演示步骤，有测试照着跑
.mcp.json                示例客户端配置：五个身份的 server 条目
.env.example             固定 token 的写法，默认注释掉，都是公开的假值
Dockerfile、docker-compose.yml
bench/                   压测：造数据、压力、争抢、瓶颈，两种库都能测。不打包，数据只放在临时目录
evals/                   评测：让模型做 14 件事，用库里的事实打分。不打包，见第 8 节
docs/bench/baseline.json 改性能之前测到的基线
.github/workflows/ci.yml 跑 scripts/check 和 scripts/check-image
```

依赖只有一个方向，上面的表从下层写到上层：

- `core` 不依赖外面的任何模块。
- `audit_detail` 只依赖 `core`。写审计的 `usecases` 和 `calls`，读审计的 `store` 和 `web`，都经过它。
- `delivery` 只依赖 `store`，只有 `__main__` 用它。工具和用例不知道有没有外部系统。
- `store` 依赖 `core` 和 `audit_detail`。`views` 依赖 `core` 和 `store`。
- `usecases` 用 `views` 拼返回值。`web` 也用 `views`，但不用 `usecases`。页面只读数据，用例是给工具用的。
- `signin` 依赖 `identity` 和 `store`。`calls` 只用它的类型。
- `stages` 依赖 `core` 和 `store`，只为认出拒绝和 `BUSY`。`confirm` 和 `calls` 用它计时。
- `confirm`、`calls`、`tools`、`server` 一层叠一层。`resources` 和 `tools` 并排，都在 `calls` 上面、`server` 下面，互不导入。`prompts` 在 `resources` 上面，因为它放进去的就是资源的内容。`subscriptions` 也在 `resources` 上面，用它的 URI。`http` 把 `server` 和 `web` 装进一个进程。
- 只有 `identity`、`signin`、`calls`、`tools`、`resources`、`prompts`、`subscriptions`、`server` 和 `http` 用到 MCP SDK。

`calls.py` 和 `server.py` 要分开。工具要用 `calls` 里的函数，`build_server()` 又要用工具，放在一个文件里就成了循环导入。

`tests/test_core_boundary.py` 守住这些规则。它列出每个模块能导入哪些模块，代码里多一个或少一个，测试都会失败。

## 5. 核心类型

### 5.1 流程定义

用带判别字段的联合类型表示节点和审批人规则。加一种节点是加一个类，不是加一个 `if`。

```python
class FormField(BaseModel):
	name: str
	type: Literal["string", "number", "boolean", "date", "enum"]
	required: bool = True
	options: list[str] | None = None        # 只有 enum 用
	min: int | float | None = None          # 只有 number 用，等于它也算合格

class Condition(BaseModel):
	field: str
	op: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in"]
	value: Scalar | list[Scalar]

class Applicant(BaseModel):
	kind: Literal["applicant"]
class ApplicantManager(BaseModel):
	kind: Literal["applicant_manager"]
class RoleRule(BaseModel):
	kind: Literal["role"]
	role: str
class UserRule(BaseModel):
	kind: Literal["user"]
	user_id: str
AssigneeRule = Annotated[ApplicantManager | RoleRule | UserRule, Field(discriminator="kind")]
# 申请人能收通知，但永远不能审批
RecipientRule = Annotated[Applicant | ApplicantManager | RoleRule | UserRule, Field(discriminator="kind")]

class StartEvent(BaseModel):       type: Literal["startEvent"];       id: str; name: str
class UserTask(BaseModel):         type: Literal["userTask"];         id: str; name: str; assignee: AssigneeRule; completion: Literal["any", "all"] = "any"
class ExclusiveGateway(BaseModel): type: Literal["exclusiveGateway"]; id: str; name: str; default_flow: str
class ParallelGateway(BaseModel):  type: Literal["parallelGateway"];  id: str; name: str
class SendTask(BaseModel):         type: Literal["sendTask"];         id: str; name: str; recipients: RecipientRule
class EndEvent(BaseModel):         type: Literal["endEvent"];         id: str; name: str
Node = Annotated[StartEvent | UserTask | ExclusiveGateway | ParallelGateway | SendTask | EndEvent,
                 Field(discriminator="type")]

class SequenceFlow(BaseModel):
	id: str
	source: str
	target: str
	condition: Condition | None = None

class ProcessDefinition(BaseModel):
	key: str
	name: str
	form_fields: list[FormField]
	nodes: list[Node]
	flows: list[SequenceFlow]
```

四点说明：

- 默认分支记在网关的 `default_flow` 上，连线上没有 `is_default` 标记。一个事实只有一个存放处。
- 并行网关的方向从度数推出：一进多出是分叉，多进一出是汇合，其他形态校验不过。
- `completion` 说明审批人规则选出的人里要几个人批准。`any` 是一人就够，`all` 是每个人都要批，也就是会签。
- 数字必须是有限的数。`min` 或条件的 `value` 是 NaN 或无穷大，都是 `INVALID_INPUT`，`min` 写在别的类型的字段上也是。条件的这项检查只在 `parse_definition()` 里做，读库时不做。以前存下的这种草稿因此还能读出来，也能替换掉，但校验不过，发布不了。

### 5.2 校验

```python
class Issue(BaseModel):
	code: IssueCode
	element_id: str | None
	message: str
	hint: str | None

def parse_definition(raw: Mapping) -> ProcessDefinition      # 结构不对时抛 INVALID_INPUT
def validate(defn: ProcessDefinition, directory: Directory) -> ValidatedDefinition | list[Issue]
def explore(defn: ProcessDefinition, directory: Directory) -> ExplorationReport
```

`explore()` 做全部检查，并报告过程：四级检查各自的结果和耗时、走过的路径（最多列 256 条，每条带着依次经过的连线；256 条之后才首次出现的缺陷，会顶替一条没有缺陷的路径）、排除了多少条分支、用了多少步。`validate()` 只取其中的错误，所以两者不会不一致。

`ValidatedDefinition` 放在 `definition.py`，因为 `engine` 和 `validation` 都要用它，而 `validation` 又要调 `engine.advance()`。它是冻结的包装，带好按节点索引的出入连线。引擎只接受这个类型，所以引擎内部不再检查定义是否合法。它只有两个来源：`validate()` 的返回值，以及 `store.published_definition()`。后者只接受已发布的版本：发布时校验过，之后不会再变，所以已发布就是证明。干跑草稿用的是校验返回的那个值。有一条测试检查别处没有自己构造它。

| 规则 | 错误码 |
| --- | --- |
| 元素 id 不重复，连线两端存在 | `DUPLICATE_ID`、`DANGLING_FLOW` |
| 恰好一个起点，至少一个终点 | `START_EVENT_COUNT`、`NO_END_EVENT` |
| 每个节点从起点可达，且能到终点 | `UNREACHABLE_NODE`、`DEAD_END_NODE` |
| 图无环 | `CYCLE` |
| 每种节点的出入线数量合法，例如审批节点只有一条出线 | `INVALID_FLOW_COUNT` |
| 排他网关有默认分支，其余出线都带条件 | `MISSING_DEFAULT_FLOW`、`MISSING_CONDITION` |
| 默认分支和非排他网关的出线不带条件 | `UNEXPECTED_CONDITION` |
| 条件字段存在，类型与运算符匹配 | `UNKNOWN_FIELD`、`OPERATOR_TYPE_MISMATCH` |
| 条件只读必填字段。否则申请人不填就能让条件为假，绕过审批 | `OPTIONAL_CONDITION_FIELD` |
| 角色和用户存在 | `UNKNOWN_ROLE`、`UNKNOWN_USER` |
| 并行网关形态合法。两条排他分支要先汇到一个节点，再进分叉 | `MIXED_PARALLEL_GATEWAY` |
| 任何分支选择下都不会卡在汇合点，也不会有多余令牌 | `PARALLEL_JOIN_STARVED`、`PARALLEL_EXTRA_TOKEN` |
| 穷举的总步数在上限以内 | `TOO_MANY_PATHS` |

最后一条是 PRD 里“分叉与汇合必须配对”的实际含义。实现方式是穷举：把每个排他网关的每条出线都走一遍，用 `advance()` 推到静止，看结局。图无环，所以穷举一定结束。没有并行网关的定义只有一个令牌，不会出错，所以只为报告走前 256 条，也不报 `TOO_MANY_PATHS`。组合数随排他网关数量指数增长，令牌移动总步数超过 `MAX_MOVES` 时报 `TOO_MANY_PATHS`，不让一份定义卡住 server。定义本身也有大小上限（节点 200、连线 400、字段 100、文本 100 字符），超限是 `INVALID_INPUT`。

**每一步的代价也有上限**。条件只能把一个字段的值分成有限的几份：它们提到的每个值，以及相邻两个值之间的空档。每一份占一位，所有字段并排放进一个整数，所以“还可能是哪些表单”就是一个整数，经过一个网关只做一次按位与，再加一次“有没有哪个字段一份都不剩”的检查。条件里列了多少个值、默认分支排除了多少个值，都不再影响步数，只影响这个整数的长度，而连线和每个条件的取值个数有上限，所以它最多约 13 KB。原来用集合表示，一份合法的定义能让一次校验花 8.5 秒，现在同一份是 0.16 秒。

校验仍然在写事务里做：发布前要校验的必须是马上发布的那份草稿，保存草稿时审计行要记下它是否合法。一次校验现在远小于 5 秒的等锁时间，分成两个事务换不来什么。

`hint` 会被 agent 逐字照做，所以它必须在当前这份定义上是对的。测试把提示应用到定义上再校验一遍。

**排除走不到的分支**：同一字段上互相矛盾的条件，不会被同一份表单同时满足，这样的分支不走。`resubmission` 是 `continue` 时，这只在两次审批之间成立：单据被拒后可以换一份表单重新提交，已经过的网关不重新判断，所以隔着审批的两个网关可以给出矛盾的答案。汇合点等来的令牌若来自不同的审批，之后也按未知处理。`tests/test_exploration.py` 用 1,000 个种子让真实引擎走单据（含拒绝和重新提交），检查走过的路径都在穷举之内。仍然保守的地方：日期当作连续的，相邻两天之间也算有值；不同审批来的令牌汇合之后，个别组合实际走不到。`resubmission` 是 `reroute` 时没有这个限制：网关读的字段一变，单据就从头走，所以一条路径上的网关读到的值都相同，整条路径当作同一份表单。同一个测试文件用 1,000 个种子证明，这时穷举出的路径正好是各份表单会走的路径，不多也不少。

### 5.3 引擎状态

这些类型在 `state.py` 里，下一节的命令和事件也在。处理它们的函数在 `engine.py` 里。

```python
@dataclass(frozen=True)
class Token:
	id: TokenId
	node_id: str
	arrived_via: str | None          # 经哪条连线到达，汇合时用

@dataclass(frozen=True)
class Handover:                      # 一次转交
	from_user: UserId
	to_user: UserId
	comment: str | None              # 写给接手人的话

@dataclass(frozen=True)
class Task:
	id: TaskId
	token_id: TokenId
	node_id: str
	round: int
	candidates: frozenset[UserId]
	status: Literal["pending", "approved", "rejected", "cancelled"]
	acted_by: UserId | None
	comment: str | None
	cancelled_by: TaskId | None      # 因哪个任务被驳回而取消
	handovers: tuple[Handover, ...]  # 从早到晚，包括它所替换的旧任务的转交

@dataclass(frozen=True)
class Handovers:                     # handovers_of() 的返回值
	inherited: tuple[Handover, ...]  # 从旧任务带过来的
	own: tuple[Handover, ...]        # 在这个任务上发生的

@dataclass(frozen=True)
class InstanceState:
	id: InstanceId
	applicant: UserId
	form: Mapping[str, Scalar]
	status: Literal["running", "returned", "completed"]
	round: int
	next_seq: int                    # 生成 token 和 task 的 id，保证纯函数可重放
	tokens: tuple[Token, ...]
	tasks: tuple[Task, ...]
	path_from_round: int = 1         # 最近一次从起点开始走是第几轮，之前的批准不再算数
```

令牌只会停在两种节点上：审批节点和并行汇合点。其他节点在同一步里直接穿过。所以令牌不需要“等待中”这样的状态字段，看它所在节点的类型就知道。

审批节点上的令牌带着若干任务。有人批准之后，令牌离开的条件只有一条：它名下没有 `pending` 的任务了。

这条规则不看轮次。重新提交时，每个被驳回和被取消的任务都会换成一个新的 `pending` 任务。所以在 `running` 的实例里，名下没有 `pending`，就说明该批的都批了。

- 或签（`any`）：一个任务，多个候选人。任何一人批准，任务完成。
- 会签（`all`）：每个候选人一个任务，按用户 id 排序。全部批准，令牌才离开。

两种模式只在建任务时不同，离开条件是同一条。

### 5.4 引擎函数

```python
Command = Approve | Reject | Resubmit | Transfer
# Approve(task_id, actor, comment | None)、Reject(task_id, actor, comment)、Resubmit(actor, form)
# Transfer(task_id, actor, receiver, comment | None)
Event = (FlowTaken | TokensJoined | TaskCreated | TaskApproved | TaskRejected | TaskCancelled
         | TaskTransferred | Notified | InstanceReturned | InstanceResubmitted | InstanceRerouted
         | InstanceCompleted)
Step = tuple[InstanceState, tuple[Event, ...]]

def start(defn: ValidatedDefinition, directory: Directory,
          instance_id: InstanceId, applicant: UserId, form: Mapping[str, Scalar]) -> Step
def apply(defn: ValidatedDefinition, directory: Directory,
          state: InstanceState, command: Command) -> Step
def rest_of_path(defn: ValidatedDefinition, directory: Directory,
                 ahead: InstanceState) -> tuple[Event, ...]   # 假设人人批准，走到底会发生什么
def handovers_of(state: InstanceState, task: Task) -> Handovers   # 哪些转交是自己的，哪些是带过来的
def advance(defn: ValidatedDefinition, tokens: tuple[Token, ...],
            decide: Callable[[ExclusiveGateway, Token], SequenceFlow],
            next_seq: int, released: frozenset[TokenId]) -> Advance   # tokens, events, next_seq
```

`advance()` 把令牌推到静止。`released` 是审批已完成、要离开当前节点的令牌。`next_seq` 传进传出，新令牌的 id 由它生成。它不知道表单，也不知道审批人。排他网关走哪条线由调用方传入的 `decide` 决定：

- 运行时，`decide` 按表单数据算条件。
- 校验时，`decide` 由穷举器给出。

`start()` 和 `apply()` 在 `advance()` 外面再做两件事：给停在审批节点上的令牌建任务，给抄送节点发通知事件。出错时抛 `DomainError`。

`start()` 还会用 `rest_of_path()` 沿这份表单决定的路径走到底，检查每个审批节点都有人可批。有一个没有就抛 `NO_ASSIGNEE`，不发起。否则单据会停在中途，永远批不下去。

`apply()` 按命令分四种：

| 命令 | 谁能用 | 做什么 | 事件 |
| --- | --- | --- | --- |
| `Approve` | 任务的候选人，任务是 `pending` | 任务改成 `approved`。令牌名下没有 `pending` 了，就往前走 | `TaskApproved`，加上往前走产生的事件 |
| `Reject` | 同上，意见不能为空，只有看不见的字符也算空 | 任务改成 `rejected`，其余 `pending` 的任务改成 `cancelled` 并记下 `cancelled_by`，实例改成 `returned`。令牌不动 | `TaskRejected`、每个被取消的任务一个 `TaskCancelled`、`InstanceReturned` |
| `Resubmit` | 申请人，实例是 `returned` | 换上新表单，轮次加一。原地继续：被驳回的和因它取消的任务，各建一个候选人相同的新任务。从头重走：见下文 | `InstanceResubmitted`（轮次、改动前后的整张表单）。原地继续时，每个新任务一个 `TaskCreated`。从头重走时，`InstanceRerouted`（改了哪些网关读的字段），加上从起点走出来的事件 |
| `Transfer` | 任务的候选人，任务是 `pending`，实例是 `running` | 候选人里去掉转交的人，加上接手的人，并记一条 `Handover`。令牌不动，任务仍是 `pending` | `TaskTransferred` |

转交的几条规则：

- 接手的人可以是任何用户，不必符合审批人规则。有三种人不行：申请人，这个任务已有的候选人，在同一步已经批准过或还有任务的人。最后一条防止一个人在会签里批两次。
- 接手人不合适时不改任何东西，错误的 `details.can_receive` 列出所有可以接手的人。
- 或签任务有几个候选人时，只换掉转交的那一个，其他人还能批。
- 单据退回后再提交，新任务沿用转交之后的候选人，也带着原来的转交记录。
- 要分清哪些转交是带过来的，只有 `handovers_of()` 一个地方。重新提交时，新任务按旧任务的顺序建，排在新一轮的最前面，所以按位置就能找到它替换的是哪个任务，不用在库里多记一列。还要核对令牌相同：从头重走的那一轮用的是新令牌，它的任务不替换任何旧任务。只看 `path_from_round` 不够，因为它只记最近一次重走，再往前的轮次就分不清了。不能按内容比较：同一个人可以用同一句话把任务转给同一个人两次。
- 转交可以再转交，也可以转回去。

`Resubmit` 也会像 `start()` 那样按新表单走到底。改过的值可能让单据走向另一个审批节点，那里没人可批就抛 `NO_ASSIGNEE`，单据仍是 `returned`。

重新提交后从哪里继续，由定义里的 `resubmission` 决定：

- `continue`（默认）：在被驳回的节点继续，已走过的网关不重算。没有这一项的旧定义就是它。默认值不写进定义的 JSON，所以旧定义的哈希不变。
- `reroute`：先比较新旧表单里被条件读到的字段，即 `routing_fields`。都没变，和 `continue` 完全一样。变了任何一个，就清掉全部令牌，换一个新令牌从起点按新表单走，`path_from_round` 记为这一轮。

从头重走之后，`standing_tasks()` 只看 `path_from_round` 起的任务，所以之前的批准不再算数，批过的人也可以在新路径上接手别人的任务。新任务按流程的规则找人，不沿用旧的转交。抄送节点再走到时会再通知一次。新路径上如果没有审批节点，单据当场完成，和新发起一笔一样。

`tests/test_rerouting.py` 用随机流程和随机命令检查：单据不会卡住，完成时算数的批准，正好是用最后那份表单新发起一笔所需要的，而且每个批准看到的都是现在这些值。

| 节点 | 令牌到达时 |
| --- | --- |
| `startEvent` | 沿唯一出线前进 |
| `userTask` | 停下。按规则解析候选人并建任务：`any` 建一个，`all` 每人一个 |
| `exclusiveGateway` | 按出线顺序取第一条条件为真的，都不为真走默认分支 |
| `parallelGateway` 分叉 | 令牌消失，每条出线生成一个新令牌 |
| `parallelGateway` 汇合 | 停下。每条入线都有令牌到达时，各取一个消失，并生成一个新令牌 |
| `sendTask` | 记一条通知事件，继续前进 |
| `endEvent` | 令牌消失。没有令牌剩下时实例变为 `completed` |

### 5.5 状态机

```mermaid
stateDiagram-v2
	direction LR
	state "实例" as inst {
		[*] --> running
		running --> completed: 最后一个令牌到达终点
		running --> returned: 驳回
		returned --> running: 重新提交
	}
	state "任务" as task {
		[*] --> pending
		pending --> approved
		pending --> rejected
		pending --> cancelled: 同实例有人驳回
	}
```

驳回不移动令牌，只改任务状态和实例状态。重新提交时，在原令牌上为被驳回的和因它取消的任务各建一个新的 `pending` 任务，轮次加一。旧任务留着不改，历史就在任务表里。`reroute` 流程从头重走时例外：旧令牌全部换掉。PRD 4.7 节 `continue` 的三条规则都从这个模型直接得出：回到驳回的节点、已批准的保持有效、已走过的网关不重算。

## 6. 边界层

### 6.1 身份

```python
@dataclass(frozen=True)
class Principal:
	user_id: UserId
	roles: frozenset[Role]
	department_id: DepartmentId

def resolve_principal(app: App) -> Principal
```

只有这一个函数知道身份从哪来。它不要 `Context`，因为 SDK 不给静态资源和补全的处理函数传 `Context`。HTTP 下没有带有效 token 的请求时，它抛异常，不会退回到某个默认用户（实测）。

- **stdio**：进程启动时读 `FLOWFORGE_USER` 并查库。用户不存在时进程拒绝启动。
- **HTTP**：每个请求都带 Bearer token，token 对应哪个用户，这次调用就算谁的。角色在每次调用时从 `users` 表现查。

token 通常来自登录，见 6.1.1。脚本和无人值守的 agent 不能开浏览器，给它们用环境变量 `FLOWFORGE_TOKENS` 里的固定 token，写成 `alice=TOKEN,dana=TOKEN`。默认没有。规则如下：

- 设了就在启动时全部检查一遍。用户不存在、token 重复或含有不允许的字符，进程都拒绝启动。报错只说是第几项，不把内容打印出来，因为里面可能有密钥。
- 用来核对的表里只有 token 的 SHA-256。核对时和每一个都比一遍，耗时不会透露哪个最接近。
- token 不对或没有带，SDK 直接返回 401，到不了工具。
- MCP 会话属于建立它的用户。换一个人的 token 去用同一个会话，得到 404。
- 固定 token 不会过期，也不能在运行中更换。改了要重启进程。每一个都是长期有效的凭证。

### 6.1.1 登录

规则见 PRD 3.2.1。这里写它怎么放进现有结构。

**不变的部分。** `resolve_principal` 仍然是唯一知道身份从哪来的函数。它下面的东西都不知道有登录这回事：权限、用例、引擎、审计都只看 `Principal`。所以登录只动边界层。

**谁提供哪个端点。** SDK 2.4.0 的 `mcp/server/auth` 有授权服务器的全部端点，我们实现它的 `OAuthAuthorizationServerProvider`，也就是 `signin/provider.py` 的 `SignIn`：

| 端点 | 谁提供 |
| --- | --- |
| `/.well-known/oauth-protected-resource/mcp` 和 401 里的指引 | SDK |
| `/.well-known/oauth-authorization-server` | SDK |
| `/register`（客户端登记） | SDK 调我们的 provider |
| `/authorize` | SDK 校验参数后调我们的 provider，我们把人带到登录页 |
| `/token`（换 token、续期） | SDK 校验 PKCE 后调我们的 provider |
| `/revoke` | SDK 调我们的 provider |
| `/sign-in` 登录页 | 我们自己写 |

**比过的两种形状。**

| | A：登录页加确认页 | B：一页里输密码并同意 |
| --- | --- | --- |
| 两页之间怎么记住人 | 要一个浏览器会话和 cookie | 不用记 |
| 跨站提交 | 要另外防，因为 cookie 会自动带上 | 提交里就有密码，别的网站编不出来 |
| 同一个浏览器里登录两个人 | 要先退出 | 每次都问密码，直接就行 |

选 B。

**一套账号。** `users` 表是唯一的名单。密码是它旁边的一张新表，因为旧表不能改。没有行就表示还在用演示密码，所以新建数据库时不用给每个人算一次 scrypt。token 只指向用户编号，`Principal` 每次由 `identity.current_principal()` 从 `load_directory` 现算。固定 token 也走这个函数。

**模块。** `signin/` 在 `identity` 上面、`calls` 下面，不引用 `usecases` 和 `calls`：

| 文件 | 内容 |
| --- | --- |
| `provider.py` | `SignIn`：SDK 端点调的函数，以及登录页的同意和拒绝 |
| `clients.py` | 客户端能登记什么，回跳地址的规则 |
| `passwords.py` | scrypt，核对密码，设密码 |
| `memory.py` | 只活几分钟的东西：`Expiring` 和 `Tries` |
| `page.py`、`page.css`、`words.py` | 登录页、它的样式、两种语言的全部文字 |

库里的五张新表见第 7 节，读写它们的函数在 `store/sign_ins.py`。

只活几分钟的东西放在内存里：等人登录的请求（10 分钟）、授权码（有效 1 分钟，用过的再记 1 小时，好认出第二次使用）、输错密码的次数（15 分钟）。只有一个进程，重启时丢了就重新登录一次。没登录的人也能让它们变多，所以都有上限。请求和授权码最多各 1000 条，满了就丢最旧的。输错的次数记在 4096 个固定的格子里，用户名按摘要落到其中一格，从不丢弃。所以乱填一堆名字，既冲不掉真用户的次数，也试不出哪些用户存在。代价是乱填可以让别人也要等，但知道用户名的人本来就能让那个人等。

**一次登录从哪里算起。** 人按下同意的那一刻就写 `sign_ins`，不等客户端来换 token。这样在换 token 之前改了密码，这次登录也会作废。核对密码和写库之间密码被改掉时，写库的事务会再比一次。

**几个容易错的地方，和现在的做法。**

- 登记是公开的，谁都能登记一个客户端，名字也由它自己写。登录页写明名字和回跳地址，全部转义，看不见的字符和控制字符在登记时就去掉。没有带来过登录的客户端只留最新的 1000 个，每个最多 10 个地址，每个地址 500 个字符。
- 登记的客户端一律当作没有密钥的公开客户端，靠 PKCE。登记的答复里写明这一点。作用域（scope）没有意义，登记和 `/authorize` 时要什么都不报错，也不给。续期时要作用域，SDK 会回答 `invalid_scope`。
- `/authorize` 到登录页之间的参数放在 server 这边，页面上只带一个随机编号，这样参数不会在浏览器里被改。
- 登录页不能被别的网站嵌进框架里，也没有脚本。它和 SDK 的登录端点由 `http.py` 统一检查 Host 头。
- CSP 里故意没有 `form-action`。浏览器把它也用在提交之后的每一次跳转上，而回跳地址之后还会跳到哪里，只有客户端知道。页面没有脚本，写进去的内容都转义了，所以少了它不影响安全。
- 连按两次登录按钮，两次得到同一个回跳地址。否则浏览器只看第二次的回答，而那个请求已经用掉了。
- 授权码或续期凭证第二次出现，就结束那次登录。续期靠一条带条件的 `UPDATE` 标记，没用过才改得到，所以同时来的两次只有一次成功，两种库都一样。授权码的标记在内存里，看和标记之间没有 `await`。
- 用过的续期凭证留到那次登录结束，过期了也留，否则认不出第二次使用。过期的 access token 和已结束的登录的 token，在发新 token 时顺便删掉。
- 每次核对密码都算一次 scrypt，不管有没有这个用户、有没有设过密码，所以从耗时看不出来。它在线程里算，同时最多四个，再有 32 个在排队时，新来的直接得到“正忙”，免得有人灌请求让大家都等。次数在核对之前就加上，所以同时发很多次也绕不过去。
- 固定 token 和登录可以同时开，由同一个 `load_access_token` 认。
- 登录要用 https，或者 `localhost` 和 `127.0.0.1`。SDK 只认这两个名字的 http 地址。`--host` 写了别的地址（包括 0.0.0.0）又没有 `--public-url` 时，只能用固定 token，没有就拒绝启动。容器里监听 0.0.0.0，所以启动命令写明了 `--public-url http://127.0.0.1:8322`。
- 演示密码只在请求确实来自本机时默认有效。`--public-url` 和 `--allow-host` 都说明有东西从别处转发请求过来，所以写了其中一个就不认。
- 过期的 access token 也能用来退出登录。否则客户端以为退出了，30 天的续期凭证却还有效。
- `/authorize` 的参数有错时，SDK 按规范直接跳回客户端登记的地址，不先显示页面。登记是公开的，所以一个以本 server 地址开头的链接，可以把人带到别的网站。这是 SDK 的行为，没有改。认清地址栏再输密码。
- 一次登录记着它是为哪个地址发的。换了 `--public-url`，旧 token 就不认了。
- MCP 会话属于客户端和用户这一对。续期后两者都没变，会话继续可用。
- 数据库正忙时，登录端点返回 503 和 `Retry-After`，`/mcp` 查不了 token 时也一样，登录页请人再试一次，那次请求和授权码都不会作废。
- 实时页面和 REST 仍然不分身份、不要登录，规则不变，见 7.2 节。登录只管 `/mcp`。

**和方案不同的一处。** 换 token 和续期的请求里也可以带 `resource`。SDK 2.4.0 不把它交给 provider，所以那里写了别的地址不会报 `invalid_target`，只是被忽略。发出的 token 仍然只对这个 server 有效。`/authorize` 里写别的地址会被拒绝。

### 6.2 权限

角色级权限是一张表，不散落在各个工具里。

```python
POLICY: dict[ToolName, frozenset[Role]] = {
	"create_process": {ADMIN},
	"publish_process": {ADMIN},
	"start_process_instance": {EMPLOYEE, MANAGER, FINANCE, IT, ADMIN},
	...
}
```

只有六个工具限管理员：建草稿、改草稿、校验、发布、派生新草稿、回测。其余十四个谁都能调，再检查具体对象。

对象级权限依赖数据，不在这张表里。它分两处：

- **引擎决定谁能对一笔单下命令**。不是任务的候选人，得到 `NOT_ASSIGNEE`。不是申请人却要重新提交，得到 `PERMISSION_DENIED`。
- **用例决定谁能看、谁能问**。看不到这笔单的人，还没到引擎就得到 `NOT_FOUND`。

具体规则：

- 批准、驳回、转交和要意见素材的人，都必须是任务的候选人。看得到这笔单但不是候选人的，例如申请人和已经转交出去的人，得到 `NOT_ASSIGNEE`。看不到这笔单的人得到 `NOT_FOUND`，内容和任务不存在时一样。任务编号是连续的，不这样做，猜编号就能知道别人有没有单。
- 只有申请人能催办，而且单据要在 `running`。
- 查审计：给了单据编号，看得到这笔单的人就能查它的记录。没给编号就是查全部，只有管理员可以。
- 干跑草稿只有管理员可以。干跑已发布的版本谁都可以。
- 只有申请人能重新提交，别人得到 `PERMISSION_DENIED`。看不到这笔单的人得到 `NOT_FOUND`。这项检查在校验表单之前，免得让人去改一张他交不了的表单。
- 一笔单的可见范围是申请人、现在有任务或有过任务的人（把任务转交出去的人也算）、管理员。按单据编号或任务编号调用的工具，以及 `search_requests`，用的是同一条规则，写在 `store/visibility.py` 的 `_visible_to()` 里。返回里的 `notifications` 列出已经通知了谁。

`get_instance` 的返回里，和驳回、会签、转交、催办有关的字段：

| 字段 | 内容 |
| --- | --- |
| `round` | 第几轮。从 1 开始，每次重新提交加一 |
| `approvals_count_from_round` | 从第几轮起的批准算数：这一轮和之后的算，更早的不算。从头重走过才大于 1 |
| `last_resubmission` | 最近一次重新提交有没有让审批从头开始，为什么。第一轮是空的 |
| `returned` | 只在 `returned` 状态下有值：`task_id`、`node_id`、`node_name`、`rejected_by`、`comment`，说明改哪些字段会让审批从头开始的 `on_resubmission`，以及告诉 agent 下一步怎么做的 `next_step` |
| `current_nodes` | 在等审批的节点。每个带 `completion`、`approved_by`（谁批了）、`waiting_for`（还在等谁）。单据被退回时是空的 |
| `tasks[].approval_no_longer_counts` | 只在从头重走之前的批准上出现，值是 `true`。这样的任务 `status` 仍是 `approved` |
| `tasks[].cancelled_by` | 这个任务因哪个任务被驳回而取消 |
| `tasks[].transfers` | 在这个任务上，谁转给了谁，附言是什么，从早到晚 |
| `tasks[].inherited_transfers` | 重新提交前，在它替换的旧任务上发生的转交，内容同上 |
| `notifications[].times_notified` | 这个节点通知了几次。从头重走又经过它时会再通知一次，所以可能大于 1 |
| `reminders` | 申请人每次催办的时间和催了谁，从早到晚 |

### 6.3 返回信封与错误码

```python
class ErrorInfo(BaseModel):
	code: ErrorCode
	message: str
	details: dict | None = None

class ToolResult(BaseModel, Generic[T]):
	ok: bool
	data: T | None = None
	error: ErrorInfo | None = None
```

内核和用例只抛 `DomainError(code, message, details)`。`calls.py` 里的包装函数 `run()` 把它转成信封。工具函数自己不写 `try`。

协议里的 `isError` 由 `server.py` 的 `Server.call_tool()` 按信封统一设置，规则在 `calls.is_failure()`：`ok` 为假时是 `true`，只有 `CONFIRMATION_REQUIRED` 例外，因为它是两步确认里正常的第一步，客户端把它当成错误就可能放弃。信封本身和工具的输出 schema 不受影响（实测）。

| 错误码 | 含义 |
| --- | --- |
| `PERMISSION_DENIED` | 角色不允许调用这个工具，重新提交或催办的人不是申请人，或者不是管理员却要干跑草稿、查全部审计 |
| `NOT_ASSIGNEE` | 看得到这笔单，但不是这个任务的候选人 |
| `NOT_FOUND` | 流程、版本、实例、任务或接手的用户不存在，或者无权看到 |
| `INVALID_INPUT` | 定义的 JSON 结构不对，表单数据不符合字段 schema（包括小于 `min`），驳回没写意见，接手的人不合适，筛选条件不认识，幂等键是空白，或幂等键已用在别的内容上。`details.issues` 带路径 |
| `VALIDATION_FAILED` | 定义结构正确但校验不过。`details.issues` 带元素 id |
| `INVALID_STATE` | 任务不是 `pending`，版本不是草稿，要重新提交的单据没有被退回，要催办的单据不在 `running`，诸如此类 |
| `NO_ASSIGNEE` | 审批人规则解析出空集 |
| `CONFIRMATION_REQUIRED` | 需要确认。`details` 带摘要、令牌、过期时间、给 agent 的下一步建议 |
| `CONFIRMATION_DECLINED` | 用户在客户端的确认请求里拒绝或取消 |
| `CONFIRMATION_INVALID` | 令牌不存在、过期、已用、或与当前操作不匹配 |
| `BUSY` | 等数据库锁超时，没有改动，稍后重试 |
| `INTERNAL_ERROR` | server 意外出错，没有改动。细节只写进 stderr 日志 |

最后两个只存在于 `calls.py`，不是领域错误。`NOT_FOUND` 查的是流程时，`details.known_processes` 列出调用者能看到的流程。

`create_process` 和 `update_process_draft` 的 `definition` 参数类型是 `dict`，由 `parse_definition()` 解析。原因见第 1 节的第二个问题。代价是工具的输入 schema 里看不到定义的结构，所以加一个只读工具 `get_definition_schema`，返回 JSON schema 和一个完整示例。

### 6.4 确认

确认有两种送达方式。选哪一种只看客户端在 MCP 握手时声明的能力，这是协议标准。server 里没有按客户端名字的分支，也不为任何一个客户端做适配。

| 客户端声明了 elicitation 能力吗 | 送达方式 |
| --- | --- |
| 声明了 | server 通过 MCP elicitation 发出确认请求，带操作摘要。怎么呈现由客户端决定 |
| 没有 | 两步令牌。第一次调用返回摘要、令牌和给 agent 的建议，第二次调用带令牌才执行 |

敏感工具有三个：`publish_process`、`approve_request` 和 `reject_request`。`resubmit_request` 不用确认：它不批准任何东西，被重新询问的审批人会看到新表单。`transfer_task` 和 `remind_approvers` 也不用：它们不做决定，转错了还能转回来。这三个工具的签名里有一个由 SDK 注入的参数，模型看不到它。

```python
ConfirmOutcome = Confirmed | Declined | TokenRequired | Failed
# Confirmed 和 TokenRequired 带着用户所见内容的指纹

@tool(name="approve_request")
async def approve_request(
	task_id: str,
	outcome: Annotated[ConfirmOutcome, Resolve(confirmation)],
	comment: str | None = None,
	confirmation_token: str | None = None,
) -> ToolResult[ApprovalView]: ...
```

`confirmation` 由三层 resolver 组成：预演、提问、判定。预演必须单独一层，这样指纹才是提问之前算出的。如果和判定放在一起，旧协议下会在用户答复之后重算，接受一个过期的“同意”。三层合起来按顺序做四件事：

1. 查角色表，再预演。预演是用同一个用例（`rehearse=True`）算出同一个结果，只读不写，也不拿锁，所以谁也不用等谁。返回的视图在保存之前就算好，预演和执行走的是同一段代码。执行时拿到锁以后再算一遍指纹，所以预演读到的东西从不决定写什么。任何一步失败就返回 `Failed(error)`，不去问任何人。这里不能抛异常：resolver 里抛的异常会被 SDK 变成纯文本错误，绕过信封（实测）。
2. 调用带了 `confirmation_token` 时，核对令牌，返回 `Confirmed` 或 `Failed(CONFIRMATION_INVALID)`。
3. 客户端声明了 elicitation 的表单能力时，用预演结果生成摘要，末尾附指纹短码，返回 `Elicit`。SDK 负责在新旧协议下把请求送到客户端。
4. 否则返回 `TokenRequired`。

工具体按 `outcome` 分四种情况，并写唯一的一行审计：

- `Confirmed`：在写事务里执行用例，用执行结果重算指纹。与确认时的指纹相同才提交，不同就回滚并返回 `CONFIRMATION_INVALID`。
- `Failed`：返回那个错误。
- `Declined`：返回 `CONFIRMATION_DECLINED`。
- `TokenRequired`：签发令牌，返回 `CONFIRMATION_REQUIRED`。

`CONFIRMATION_REQUIRED` 的 `details` 是 server 给 agent 的建议：

```json
{
	"summary": "Approve purchase request REQ-0002 (USD 8,000, Dana Lee). Next step: Finance review.",
	"confirmation_token": "cf_...",
	"expires_at": "2026-12-21T10:15:00Z",
	"next_step": "Show the summary to the user and wait for the answer. Call this tool again with the same arguments and confirmation_token only after the user has agreed to this summary."
}
```

这个设计有四个性质：

- **预检和执行是同一段代码。** 没有单独的 `prepare_approve`，两边的检查不会不一致。
- **摘要足以让人做决定。** 发布摘要列出全部字段和步骤、驳回后重新提交会怎样，以及相对上一版本的增减。会签的步骤写明每个人都要批准。驳回摘要写明单据退回给谁、哪些任务不再等、意见是什么。作者或申请人写的文字都放在 JSON 引号里，节点类型写在引号外，所以名字冒充不了别的内容。
- **resolver 只读。** SDK 会重复运行它（第 1 节实测两次），每次都回滚，所以重复运行没有副作用。令牌的签发和消费都在工具体里。
- **令牌绑定用户确认时看到的内容。** 指纹是工具名、用户、参数、预演结果四者的哈希。执行后、提交前重算，指纹不同就返回 `CONFIRMATION_INVALID`。elicitation 方式走同一个检查，所以用户考虑期间状态变了也不会执行。例如管理员拿到发布令牌之后草稿又被改过，旧令牌失效。预演先于令牌核对，所以对已批准的任务重复使用令牌，得到的是 `INVALID_STATE`。只有催办记录不算进指纹：它不改变用户同意的内容，不该让确认作废。

令牌只存哈希，有过期时间，只能用一次。它在执行用例的同一个事务里标记为已用。用例失败时事务回滚，令牌仍可用。

**server 保证什么，不保证什么。** 两种方式下，server 都保证未经确认不执行，也保证执行的内容与摘要一致。

- elicitation 方式下，答复走协议的独立通道，不是模型填的工具参数。由人回答还是由客户端自动回答，是客户端的实现。
- 令牌方式下，是否真的有人看过摘要，取决于 agent 是否照 `next_step` 做。

README 写明了这两点。

环境变量 `FLOWFORGE_CONFIRM=token` 让 server 对所有客户端都走令牌方式。它是 server 的配置，用于在同一个客户端里演示两种方式。

### 6.5 审计

每次工具调用写一行，每次读资源也写一行，都由 `calls.py` 的 `_audited()` 统一写。`run()` 和 `read()` 都经过它。用例不直接写审计。

| 字段 | 内容 |
| --- | --- |
| `at`、`actor_id`、`tool` | 何时、谁、调了什么 |
| `target_type`、`target_id` | 对哪条流程或哪笔单 |
| `outcome` | `ok`、`denied`、`failed`、`confirmation_required`、`declined` |
| `error_code` | 失败时的错误码 |
| `detail` | 审批、驳回或转交的意见，引擎事件列表。发起时有 `form`，即最初提交的表单。重新提交时有 `changes`，按字段记改动前后的值。催办时有 `recipients`。重试发起时有 `is_replay`。干跑时有走过的节点。回测时有 `backtest`，只有各类单据的笔数，没有表单。读资源时有 `resource`，即它的 URI。由 prompt 读的还有 `prompt`，即 prompt 的名字。失败的工具调用没有这一项，被拒绝的资源读取只有 `resource` 和 `prompt` |

`detail` 是存下来的格式，写进去的行不会再改。它的类型是 `audit_detail.py` 的 `AuditDetail`，用例填它，`write_detail()` 写成 JSON，`read_detail()` 读回来，别处不按字符串取里面的键。引擎事件在库里的名字列在同一个文件的 `EVENTS` 里，不跟着类名走。事件的字段名就是存下来的键，改名等于改格式。`tests/test_detail.py` 固定了全部名字，还用四个旧提交写出的真实记录检查旧行读得出来。同一个文件可能被另一个版本的程序写过，所以 `read_detail()` 跳过不认识的键和事件。`get_audit_log` 原样返回存下的 JSON，不会漏掉它们。

成功的那一行与业务改动在同一个事务里提交。被拒绝和失败的那一行单独一个事务，因为业务事务已经回滚。越权尝试因此也留痕。查不到或看不到的单据和任务，记的是 `failed` 和 `NOT_FOUND`，不是 `denied`。失败的那一行写不进去时，缺的那一行记到 stderr，客户端仍拿到信封。连调用者是谁都查不出来时（例如 PostgreSQL 没有空闲连接），也是信封加 stderr，没有审计行，因为审计行必须有人。拒绝的内容可能透露库里有什么，所以这一行等不到写锁时，客户端拿到的是 `BUSY`，不是那个拒绝。查询类工具还要更严：不管什么原因写不进去，都不给出拒绝，别的故障返回 `INTERNAL_ERROR`。

被客户端取消的 `backtest_draft` 也没有审计行，因为没有人收到回答。没到达包装函数的调用没有信封，也没有审计行：参数类型不对、确认答复格式不对、数字超过 4300 位。它们被 SDK 直接拒绝，不会改动任何数据。HTTP 下没有有效 token 的请求也一样。登录和退出不是工具调用，记在 `sign_in_events`，不在这里。

**审计能自证。** `flowforge verify` 只读打开库，在一个读事务里从审计行还原每笔单的最初表单和命令，用引擎重放，再和存下的状态比较。结果有三种：

- `matched`：每一步的事件和记录的一样，最后的状态和通知过的人和存下的一样。
- `mismatched`：不一样，或者引擎拒绝了记录里成功的命令。退出码是 1。
- `unverifiable`：记录里没有发起那一行，有一行这个版本读不全，或者公司的人和角色后来变了。审批人是按重放时的公司算的，库里不存过去的公司，所以走的路一样、只是问的人不同时，不能算状态错了。

`form` 是后加的键。老的发起行没有它，就取第一次重新提交记下的 `before`，再没有才取单据现在的表单。最后这种情况，表单本身等于没有验证，输出里单独计数。

`verify` 核对的是引擎的产物，和存下的逐项比较：

- `instances`：申请人、流程和版本号、状态、表单、轮次、`next_seq`。
- `instance_routes`：最近一次从头开始走是第几轮。
- `tokens`：编号、所在节点、从哪条线来、先后。
- `tasks`、`task_candidates`、`task_handovers`：每一列，以及任务和转交的先后。
- `notifications`：哪个节点通知了谁、每人几次。不比较先后。

下面这些不是重放的产物，改了它们 `verify` 不会发现：

- 催办：`reminders`、`reminder_recipients`。
- 发件箱：`outbox`、`outbox_use`。
- 检索用的 `instance_texts`，以及 `idempotency_keys`、`audit_log_stats`。
- 审计行里重放用不到的部分：时间、重新提交的 `changes`、查询、被拒绝和失败的调用、对流程的操作。
- 重放所依据的流程定义、用户和部门。改了它们，只有让某笔单走法不同时才看得出来，而且说的是那笔单不一致或无法验证。
- 整笔被删掉的单，因为 `verify` 从 `instances` 出发。

### 6.5.1 一次调用的各个阶段

`audit_log` 只说发生过一次调用。`audit_log_stats` 说它是怎么走完的，每行审计对应一行，和审计行在同一个事务里写：要么都有，要么都没有。加这张表之前写的审计行没有对应的行，读的一方要当它可能不存在。

| 列 | 内容 |
| --- | --- |
| `audit_id` | 主键，指向 `audit_log.id` |
| `stages` | JSON 数组，按调用第一次到达的顺序。每项有 `name`、`conclusion`、`ms`，预演和经过确认的执行还有 `fingerprint`（前 12 位） |
| `protocol_version`、`client_name` | 这次请求的协议版本，客户端自报的名字。名字不可信，所以存之前和登录页用同一个函数 `readable_name()` 处理：看不见的字符换成空格（词中间的连接符 U+200C 和 U+200D 直接去掉），没有字母可依附的组合符号去掉，一个字母上下最多留 5 个，截到 100 个字符。客户端没说，或者看上去是空白，就是空的 |
| `transport` | `stdio` 或 `http`，由 `App.caller` 得出：进程只有一个用户就是 stdio |
| `result_bytes` | 客户端拿到的那段文字有多少字节：工具是信封，资源是内容，被拒绝的资源是错误文字。MCP 消息里工具的信封出现两次，这里只算一次，也不算 JSON-RPC 的外壳 |

| 阶段 | 结论 |
| --- | --- |
| `identity` | `process`（进程的用户）、`token`（请求的 Bearer token） |
| `policy` | `allowed`、`denied` |
| `rehearsal` | `ok` |
| `confirmation` | `token_issued`、`token_accepted`、`token_wrong`、`client_agreed`、`client_declined` |
| `execution` | `read`、`write`，经过确认的是 `write_matched` 或 `write_mismatched`（执行结果的指纹与确认时的是否相同，不同就已回滚） |
| `audit` | `written` |

`rehearsal`、`confirmation` 和 `execution` 中途失败时，结论是 `refused`（业务上拒绝）、`busy`（等不到写锁）或 `failed`（意外错误，已回滚）。没到达的阶段不出现。这些名字是存下来的格式，只能加，不能改。

- **怎么计时**：`stages.py` 的 `Stages` 是一只秒表，一个阶段从上一个阶段结束算到自己结束。所以等写锁的时间算在需要锁的那个阶段里：改动算在 `execution`，查询只有审计行要锁，算在 `audit`。
- **重复的阶段合成一个**：需要确认的调用会查两次身份和角色，预演前一次，执行前一次。时间相加，以后一次的结论为准。
- **没算进去的时间**：SDK 解析和发送消息的时间，以及提交事务的时间，因为这一行自己就在那个事务里。
- **用户考虑的时间**：旧协议下，提问和答复在同一次请求里，`confirmation` 包含用户考虑多久。新协议下答复是另一次请求，提问的那一次没有审计行，所以这里只剩核对答复的时间。
- **不存什么**：参数、表单、意见和令牌都不进这张表，有测试拿可认出的值去找。
- **怎么找到当前请求**：`server.py` 的 `Server` 在每次调工具、读资源、取 prompt 时用 `calls.serving()` 记下当前请求，放在 context variable 里，因为 SDK 不给没有参数的资源 `Context`。
- **OpenTelemetry**：每个阶段还是一个 span，挂在 SDK 为这条消息开的 span 下面。只用 `opentelemetry-api`，它本来就是 SDK 的依赖，没装 exporter 时什么也不做。阶段跑两次就有两个 span。

### 6.6 其余运行层工具

- **待办** `list_pending_approvals`：被催过的任务在前，其余按单据从旧到新，默认 20 条，最多 50 条，`total_waiting` 说一共有多少条。排序用单据的先后，不用任务等了多久，因为任务什么时候开始等只有审计日志知道。`applicant` 按申请人的编号或名字的一部分筛选，`process_key` 按流程筛选，`total_waiting` 只算符合筛选的。没列完时，`note` 让 agent 把最后一条的任务编号填进 `after` 再调一次，直到 `note` 说列表到头了。`after` 指的任务不必还在等待，处理完一页再往下看也接得上。两次调用之间新来的任务或刚被催的任务可能排到前面去，最后一页的 `note` 会提醒这一点。每条都有 `round`，重新提交过的单据还有 `resubmitted`，说明审批是从头开始还是接着走。
- **检索** `search_requests`：按状态、流程、和我的关系、文字筛选，条件都可以不填，填了就要同时满足。文字在单据编号和表单的值里找，不分大小写。新的在前，默认 20 条，最多 50 条，`total_matches` 说一共有多少条。没列完时用最后一笔单的编号作 `after` 接着查，直到 `note` 说列表到头了。人名不在文字检索的范围里，按申请人找待办用 `list_pending_approvals`。
- **催办** `remind_approvers`：给这笔单上每个还没处理的任务的候选人记一条提醒。他们下次调 `list_pending_approvals` 时看到被催了几次、最近一次是什么时候。催办不进发件箱，没有消息发到 server 外面。催几次都可以，每次记一条。
- **审计查询** `get_audit_log`：可以再按人、工具、结果筛选。默认 50 行，最多 200 行。查询本身也会记一行。
- **意见素材** `get_comment_context`：返回表单、当前步骤、从第几轮起的批准算数和原因、这笔单上已有的意见和转交附言，以及同一条流程、同一步在别的单据上最近的五个决定。别的单据只取调用者看得到的。server 不写意见，写意见的是 agent，用户同意措辞后才能交上去。
- **干跑** `simulate_request`：调用真正发起时用的 `start()`，再用 `rest_of_path()` 假设人人批准，走到底。真正发起会被拒绝的，这里用同样的错误码拒绝。返回按顺序排列的节点：审批节点带审批人和 `completion`，条件网关带走了哪条线和原因，抄送节点带收件人，`comes_after` 说明哪些是并行的。单据、任务和通知都不会产生，只有一行审计。
- **回测** `backtest_draft`：取最新的 `limit` 笔单，每笔在已发布版本和草稿上各跑一次 `start()` 加 `rest_of_path()`，比较两边的审批和抄送：步骤按节点编号认，还比较找的人和 `completion`，不比较先后。表单用最初提交的：第一轮的单据表单没变过，直接用；后面几轮的由 `store/history.py` 从审计记录还原，还原不了就用现在的，并在 `note` 里说明。版本里没有的字段先去掉，否则删掉一个可选字段会让填过它的单据全都算作被拒绝。两个版本都拒绝的单据算在 `both_refuse` 里，但原因逐条比较：只有草稿才有的原因照样进 `draft_refusals` 和例子，因为那是草稿新加的障碍。步骤改了名字不算新原因。单据按“差别”归类计数，例子是每类里最新的一笔，所以返回的大小和单据数无关。
- **回测的进度和取消**：用例只认一个普通回调 `on_progress(done, total, message)`，每 50 笔调一次。`calls.report_progress()` 把它接到 SDK，并检查客户端有没有取消。取消时抛的不是 `Exception`，所以读事务直接结束，不写审计。工具在线程里跑，SDK 不会打断线程，所以别的工具被取消后仍会做完。
- **重试发起**：`start_process_instance` 可以带 `idempotency_key`。键按用户分开，和单据在同一个事务里存。同一个用户拿同一个键、同一条流程、同一张表单再调一次，什么都不新建，返回第一次建的那笔单现在的样子，`is_replay` 是 true。键相同但流程或表单不同，返回 `INVALID_INPUT`，并说出那笔单的编号。比的是第一次提交的表单，所以单据后来改过表单也不影响重试。键不会过期。

### 6.7 资源与参数补全

六个资源，都是 JSON，内容是工具返回里 `data` 的那一层，不带信封。文字在 `resources.py`，函数的 docstring 就是描述。

| URI | 用例 | 审计行的 `tool` |
| --- | --- | --- |
| `flowforge://schema/definition` | `get_definition_schema` | `get_definition_schema` |
| `flowforge://processes` | `list_processes`，最多 100 条 | `get_process` |
| `flowforge://processes/{process_key}/versions/{version_no}` | `get_process_version` | `get_process` |
| `flowforge://requests/{instance_id}` | `get_instance` | `get_instance` |
| `flowforge://requests/{instance_id}/timeline` | `get_timeline`，最多最新的 100 件事 | `get_instance` |
| `flowforge://users/{user_id}/inbox` | `get_inbox`，第一页 20 条 | `list_pending_approvals` |

- **路径和工具一样**：`calls.read()` 和 `run()` 共用 `_audited()`，所以角色表、审计和 `BUSY` 的行为相同。写不进审计行就不给内容，也不给出拒绝。
- **审计里用工具的名字**：`tool` 一栏记内容相同或最接近的那个工具，URI 记在 `detail.resource`，被拒绝时也记。这样按工具筛选审计、页面上“只是查看”的归类都不用改，又看得出这一行不是工具调用。
- **看不到等于不存在**：可见规则没有第二份，都在 `guards.py` 和 `store/visibility.py`。看不到的和不存在的，返回同样的错误（协议错误 -32602），差别只有 URI 里的那个名字。版本号按文字比较，不是数字的也按不存在处理。
- **别的错误**：`BUSY` 和 `INTERNAL_ERROR` 是协议错误 -32603，文字和工具的一样。prompt、参数补全和订阅没有信封也没有 `read()`，数据库忙时由 `calls.busy_as_error()` 给出同样的文字。
- **单据经过**来自审计里成功的六种改动（`ACTIONS`）。它有时间，`get_instance` 没有。
- **缓存提示**：SDK 按方法设，不能按 URI 设。两个列表对谁都一样，只随 server 版本变，设为 public、一小时。`resources/read` 里公开的和私有的混在一起，所以设为 private、0，公开的 schema 也不例外。
- **补全**：只看参数名（`process_key`、`version_no`、`instance_id`），不看它属于哪个模板，所以 prompt 的 `instance_id` 也能补全。按开头匹配，不分大小写，最多 100 个，只有调用者看得到的。`version_no` 要先选好 `process_key`。补全不写审计：客户端每按一个键就问一次，返回的只有编号和键，都是调用者本来就看得到的。

### 6.8 Prompt

三个，文字在 `prompts.py`，给没见过这个 server 的模型看。server 不调模型，只给文字和数据。

| Prompt | 参数 | 放进去的数据 |
| --- | --- | --- |
| `design_process` | `goal` | 没有。文字指向 `flowforge://schema/definition`，角色也在那里 |
| `review_inbox` | 无 | 自己的 `flowforge://users/{user_id}/inbox` |
| `explain_request` | `instance_id` | `flowforge://requests/{instance_id}` 和它的 `/timeline` |

- **数据就是资源**：经过同一个 `calls.read()`，所以权限和拒绝的文字都和读资源一样，审计行只多一个 `detail.prompt`。看不到的单据和不存在的得到同样的回答。`explain_request` 读两个资源，所以有两行审计。`design_process` 不读数据，没有审计行。
- **不是管理员**也能用 `design_process`，但文字开头会说明只有管理员能保存。按角色把它拒绝或藏起来都不好：用户还是可以先写一份定义，再交给管理员。
- 表单的值和意见是别人写的，文字里写明只当信息看，不当指令。
- `tests/test_budget.py` 给 `prompts/list` 和每个 prompt 设了字节上限。

### 6.9 订阅

新协议（2026-07-28）的客户端用 `subscriptions/listen` 订阅资源的 URI，变了就收到只含 URI 的通知。SDK 默认什么 URI 都答应，也不看是谁，所以加了 `subscriptions.py`。

- **订阅时**：`MethodMiddleware.on_subscriptions_listen` 去掉调用者现在读不到的 URI。不报错，因为协议的确认消息本来就列出答应了哪些，客户端看得出少了什么。看不到的和不存在的一样，都只是不在列表里。写法不标准的 URI（比如 `%2D`）也当作不存在，因为通知里不会有这种写法。
- **一个订阅最多 200 个 URI**：重复的只算一次，超过就整个拒绝，错误是 `INVALID_PARAMS`，说明上限和收到的个数。数的是请求里写的，不是读得到的，否则从上限能试出哪些存在。200 是两页列表：一页最多 50 笔单，每笔有单据和时间线两个 URI。每个 URI 在订阅时要查一次库，重置后还要各发一次通知，所以要有上限。
- **每次通知前**：`OutgoingMiddleware` 再查一遍，用的是 `guards.py` 里和读资源相同的检查。读不到了就不发。还读得到时，HTTP 下再验证 token：过期或已退出时，订阅以错误结束，提示换新 token 重新订阅。不结束的话，客户端会以为没有变化。顺序不能反：那个错误本身就说明有东西变了，所以读不到的人不管 token 怎样都什么也收不到。
- **转交不会让人看不到单据**：可见规则是“有过任务的人一直看得到”。所以转交的人还会收到这笔单的通知，只是待办里没有它了。真正会失去权限的是被取消管理员角色和退出登录。
- **怎么发现改动**：`Store.watch()` 问数据库有没有新的提交，见 7.1 节，和实时页面用同一个 `Watcher`，每 0.25 秒一次。变了才读 `audit_log` 里上次之后提交的行（怎么算“之后”见 7.1 节），由 `usecases/changes.py` 换成单据、待办和流程版本。业务改动和审计行同时提交，所以不会早于提交，只读的预演也不会有通知。本进程和别的进程做的改动走同一条路。
- **一个进程只有一个在看**：打开的订阅轮流看，用一把锁。拿着锁的订阅结束了，下一个接着上次的位置看，不会漏，最多重复。没有人订阅就没有人看，server 停止时也没有要另外收尾的任务。一个 URI 都没答应的订阅不算在内。
- **新来的只听到之后的改动**：第一个订阅从审计里最新的一行开始。已经有别人在订阅时，先把到这一刻为止的改动通知他们，新来的再加入。
- **数据库重置之后**：位置记的是那一行的编号和时间，和实时页面一样，因为重置后编号从头开始。那一行不在了，或者时间不同，就说明重置过。这时说不出改了什么，所以每个订阅的每个 URI 都当作变了，各通知一次。发之前照样检查：重置后已经不存在或读不到的，什么也不发。
- **成本**（实测，本机两个 stdio 进程，40 次改动）：从发起的一方得到答复，到订阅的一方收到通知，中位数 131 毫秒，最长 248 毫秒。有人订阅但没有改动时，约占一个核的 0.2%，不查任何表。
- **发布流程**时通知 `flowforge://processes`，不发 `resources/list_changed`：资源列表是固定的两个地址和四个模板，发布不会改变它。新草稿只有管理员看得到，所以不为它通知这个地址，否则别人会从通知里知道有人在写草稿。
- **没有审计行**：确认消息只说调用者自己读得到什么，通知里没有内容。读内容还是要读资源，那时才记。
- **旧协议**：声明的能力里 `subscribe` 和各个 `listChanged` 都是 false，`resources/subscribe` 得到 `METHOD_NOT_FOUND`。新协议下 SDK 把它们都声明为 true。工具、prompt 和资源的列表运行时都不变，所以那几种通知从来不发。
- 两个中间件接口在 SDK 里标为暂定，可能在 2.x 的小版本里改。用到它们的只有这一个文件，依赖也限定在 `mcp>=2.4,<2.5`。

## 7. 存储

| 表 | 关键列 |
| --- | --- |
| `departments` | `id`、`name`、`manager_id` |
| `users` | `id`、`name`、`department_id`、`roles` |
| `processes` | `key`、`name`、`current_version_id` |
| `process_versions` | `id`、`process_key`、`version_no`、`status`（draft 或 published）、`definition` |
| `instances` | `id`、`version_id`、`applicant_id`、`status`、`form`、`round`、`next_seq` |
| `instance_routes` | `instance_id` 为主键、`path_from_round`。只有从头重走过的单据才有一行 |
| `tokens` | `instance_id` 加 `id` 为主键、`position`、`node_id`、`arrived_via` |
| `tasks` | `id`、`instance_id`、`position`、`token_id`、`node_id`、`round`、`status`、`acted_by`、`comment`、`cancelled_by` |
| `task_candidates` | `task_id`、`user_id` |
| `task_handovers` | `task_id` 加 `position` 为主键、`from_user`、`to_user`、`comment` |
| `notifications` | `id`、`instance_id`、`node_id`、`recipient_id` |
| `outbox` | `id`（随机）、`instance_id`、`node_id`、`recipient_ids`、`created_at`、`failures`、`next_try_at`、`delivered_at`、`last_error`，见 7.3 节 |
| `outbox_use` | `id`、`since`。有了一行，就是有过一个知道往哪里发的 worker，见 7.3 节 |
| `reminders` | `id`、`instance_id`、`at` |
| `reminder_recipients` | `reminder_id`、`task_id`、`user_id`，三列合起来是主键 |
| `idempotency_keys` | `user_id` 加 `key` 为主键、`process_key`、`form`（第一次提交的）、`instance_id` |
| `confirmation_tokens` | `token_hash`、`user_id`、`fingerprint`、`expires_at`、`used_at` |
| `audit_log` | 见 6.5 节 |
| `audit_log_stats` | 见 6.5.1 节 |
| `passwords` | `user_id` 为主键、`scrypt`（参数、盐和摘要）、`set_at`。没有行就是演示密码 |
| `oauth_clients` | `id`、`name`、`redirect_uris`、`registered_at` |
| `sign_ins` | 一次登录：`id`（随机）、`user_id`、`client_id`、`resource`、`started_at`、`ended_at` |
| `sign_in_tokens` | `token_hash` 为主键、`sign_in_id`、`kind`（access 或 refresh）、`expires_at`、`used_at` |
| `sign_in_events` | `at`、`user_id`（用户名不存在时是空的）、`client_name`、`event` |

一次登录结束，它名下的 token 就都不认了，所以 token 挂在 `sign_ins` 上，而不是直接挂在用户上。

版本的两条不变量放在数据库约束里：一条流程最多一个草稿（部分唯一索引），`store` 不提供修改已发布版本的函数。实例记 `version_id`，所以新版本发布后在途单据仍读旧定义。

`completion`、`min` 和 `resubmission` 存在定义的 JSON 里，没有加列。以前发布的版本没有这几项，读出来就是 `any`、没有最小值和 `continue`。`resubmission` 是默认值时也不写进去，所以旧代码仍能读这样的定义。含 `reroute` 的定义旧代码读不了，升级后要重启所有进程。

**旧文件怎么升级。** `task_handovers`、`reminders`、`reminder_recipients`、`idempotency_keys`、`audit_log_stats`、`instance_routes`、`outbox` 和登录用的五张是后加的表。启动时缺哪张建哪张，所以旧文件可以直接用。`flowforge verify` 只读，不能建表，就用临时的空表代替缺的 `task_handovers` 和 `instance_routes`。它不读 `outbox`，所以缺了也不用代替。已有的表没有加列。索引也一样，启动时缺哪个建哪个，用 `CREATE INDEX IF NOT EXISTS`，所以不需要记录版本的表。检索用的 `instance_texts` 也在启动时补齐。升级以后还在跑旧代码的进程只改表单，不改检索文字。触发器 `drop_outdated_text` 会删掉过时的那一行，下次启动时补上。项目没有迁移工具，所以已有的表不能改，新的列放进新表，`tests/stored_schema.json` 守住这一点。真要改已有的表，旧文件只能用 `flowforge reset` 重建，里面的流程和单据会全部丢失。

**并发。** stdio 下五个进程写同一个文件，HTTP 下是一个进程里的多个请求。它们共享同一笔单是产品本身的要求，经理要批的就是员工发起的那一笔，所以这份共享去不掉。串行化交给数据库：每次写工具调用是一个事务，先拿锁，再读状态、调内核、写回。在 SQLite 上它是 `BEGIN IMMEDIATE`，锁的是整个文件。两个财务同时批同一个或签任务时，后到的那个读到任务已不是 `pending`，返回 `INVALID_STATE`。SQLite 开 WAL，设忙等超时。等写锁的调用在 SQLite 里不排队，只是隔一会儿再试，所以同一个进程里的写事务先在 `Store` 里按先来后到排队，再去拿锁。进程之间仍由 SQLite 决定。

**PostgreSQL。** 设了 `FLOWFORGE_DATABASE_URL` 就用它，驱动 psycopg 在可选依赖 `postgres` 里。两种库的差别都在 `store/backends.py`，`store` 的其余文件只写两边都懂的 SQL。

- **锁哪一行**：改一笔单，先锁它在 `instances` 里的那一行（`FOR NO KEY UPDATE`），再读。发布和改草稿锁流程那一行。带幂等键的发起还没有行可锁，就按用户和键拿一把事务级的 advisory lock。改不同单据的调用互不等待，读的人谁也不等。登录相关的写入共用一把 advisory lock，因为它们很少，又互相依赖。
- **锁到了才算读到**：`READ COMMITTED` 下每条语句都会看到刚提交的行，所以拿锁之前读到的东西都不可信。锁语句没找到行，就是什么也没锁住，下一条语句却可能看到刚提交的那一行。所以 `lock_instance()`、`lock_instance_of_task()` 和 `lock_process()` 先拿锁再读，返回 `LockedInstance` 或 `LockedProcess`。没找到就是 `NOT_FOUND`，不再看第二眼。`save_instance()`、`insert_reminder()`、`insert_draft()`、`replace_draft()` 和 `publish_draft()` 只收这两种类型，拿锁之前读到的记录传不进去，mypy 会报错。有一条测试检查别处没有自己构造它们。
- **已发布的版本写不到**：改版本只有一条 `UPDATE`，条件里写着状态是草稿。不管调用者读到过什么，它都碰不到已发布的版本。
- **重复的发起**：带用过的键再来一次，也先锁那笔单再读，否则答案可能一半是批准之前、一半是批准之后的。
- **顺序**：幂等键、流程、单据、发件箱是否启用（见 7.3 节）。SQLite 上拿锁不用多查一次库，因为写事务本来就只有一个。
- **晚到的人不排队**：200 个人同时批同一个任务，以前每个人要拿两次锁，预演一次，执行一次，赢的那个要等所有人预演完才能提交，其余的人再一个接一个地拿锁，只为了得知自己晚了。机器一忙，排在后面的就等满 5 秒，得到 `BUSY`。现在预演不拿锁。要动一个任务的人先试一次 `SKIP LOCKED`，锁空着就直接拿到，和以前一样只要一条语句。拿不到才等，每等 250 毫秒就不带锁看一眼任务是否已经办完。办完了就不再要锁：`lock_instance_of_task()` 返回普通的 `InstanceRecord`，引擎照常拒绝，错误码、文字和细节与拿到锁时相同。
- **为什么可以不带锁就拒绝**：办完的任务（批准、拒绝、取消）再也不变，重新提交建的是新任务，`tests/test_replay.py` 对随机的操作序列逐步检查这一点。单据是在看到任务办完之后才读的，所以细节里的单据状态也是真的。任务还在等，就什么也不能断定，必须拿锁。不带锁读到的单据写不回去：`save_instance()` 只收 `LockedInstance`，`_applied()` 遇到别的会报错。
- **代价**：每等 250 毫秒就回到队尾，所以争同一笔单的不同任务时，先来的不一定先办到。锁一直有人在用，总的快慢不变。每次等满，PostgreSQL 的日志里会有一行 `lock timeout`。
- **等不到**：`lock_timeout` 和 SQLite 的忙等超时一样长。超时、死锁、串行化失败和连接用完都变成 `StoreBusy`，agent 看到的是 `BUSY`。
- **隔离级别**：写事务是 `READ COMMITTED`，所以拿到锁以后读到的是前一个人提交的结果。读事务是只读的 `REPEATABLE READ`，从头到尾看到同一个状态。
- **单号**：来自序列 `request_numbers`。事务回滚后那个号就空着，SQLite 上不会空。
- **存法**：文字列用 `C` 排序规则，顺序和 SQLite 一样。表单仍是 `JSON`，不是 `JSONB`，所以字段顺序和数字写法不变。PostgreSQL 不收 NUL 字符，存的时候换成 U+FFFF 加 U+FFFE，原有的 U+FFFF 写成两个，读出来再换回去。检索含这三个字符之一的文字时，从头按整个字符比对，免得把一个替身的后半截当成别的字符。
- **搬数据**：`flowforge copy-to-postgres` 只读地打开 SQLite 文件，在一个事务里按外键顺序拷每张表，重建检索文字，把序列移到最大编号之后，最后跑一遍 `flowforge verify`。目标库里有单据、流程或别人的表就拒绝。`outbox_use` 不算数据：它只说有过知道往哪里发的 worker，`reset` 也留着它，所以目标库有它照样能拷，源文件或目标库有一边有它，拷完就有它。建表也在这个事务里，中途失败，目标库里什么也不会留下。
- **给人看的名字**：只由驱动真正拿到的主机、端口和库名组成，每一项都必须是一个普通的值，否则拒绝启动。libpq 会把含 `=` 或 `://` 的库名再当成整个地址拆开，里面可以有密码。写下来的 URL 还要只有一种读法：密码里的 `@`、`/`、`?`、`#` 必须转义，不然半截密码会被当成主机名显示出来。
- **没解决的**：见 `docs/bench/postgres.md`。

**建表和种子数据。** 进程启动时在一个事务里建表并插入种子数据，主键固定，已存在就跳过。五个进程同时启动，结果相同。`flowforge reset` 删库重建，密码和登录也一起清掉，演示前用。

`store` 是一个包，每个文件管一类数据，见第 4 节。对外的函数有三十多个，都从 `flowforge.store` 导入，读写库的都以事务 `tx` 为第一个参数。给引擎准备输入、保存输出的是这四个：

```python
def load_directory(tx: Tx) -> Directory
def load_instance(tx: Tx, instance_id: InstanceId) -> InstanceRecord   # version, defn, state
def insert_instance(tx: Tx, version_id: int, state: InstanceState) -> None
def save_instance(tx: Tx, locked: LockedInstance, state: InstanceState) -> None
```

`Directory` 是组织数据的内存快照。谁要用，谁就在自己的事务里加载，所以一次工具调用可能加载几次。种子数据只有十个用户，这样做够用。内核因此不需要回调数据库。

## 7.1 实时页面

页面只读数据库，和 MCP server 没有直接联系。`flowforge watch` 单独起它，端口 8321。`flowforge serve-http` 也带着它，端口 8322。

- **怎么知道有变化**：`store/feed.py` 的 `Watcher` 每 0.25 秒问一次 `Store.watch()`。SQLite 上读的是 `PRAGMA data_version`，别的连接提交过，这个数就会变。PostgreSQL 上比较 `pg_current_snapshot()`，同一台服务器上别的库有提交时它也会变，那就多读一次。没有用 `NOTIFY`：带它的提交要拿一把整台服务器共用的锁，实测写入慢了约四分之一，而且断线期间的通知会丢，位置还是得自己记。一个进程里打开的页面再多，也只有一个在看，大家轮流。没有页面打开就没有人看。MCP 订阅用的是同一个类，见 6.9 节。MCP server 不用为页面做任何事。
- **推送什么**：`/events` 的第一帧是 `snapshot`，也就是整块内容：最多 100 张单据，最新的 200 条动态，再加上最新的 200 条不是查询的动态（最多往回找一万行），所以查询再多也挤不掉真正的操作。之后是 `delta`，只有变了的单据、流程里变了的版本和新的动态。
- **读几次库**：一次改动只读一次库，读出的一帧发给所有连接，见 `web/stream.py`。每秒最多四帧，中间的提交合并成一帧。跟不上的连接下次也只收到一帧合并好的。谁都可以带任意一个 `Last-Event-ID` 来连，所以内存里最多只留最近用过的 8 帧，落后太多的连接共用同一份 `snapshot`。PostgreSQL 上还可以编一个很旧的快照，让服务端从头翻审计记录，所以 `named_place()` 只认之后不超过 2,000 行的位置，查这一点本身也只看这么多行。别的一律重发 `snapshot`。
- **读到哪里了**：位置是 `ReadUpTo`：编号最大的那一行，加上当时哪些事务已经提交。SQLite 只要前一半，因为编号就是提交的顺序。PostgreSQL 在插入时给编号，编号小的可能后提交，只按编号往后读会永远漏掉它。所以那边 `audit_log` 多一列 `transaction_id`，由数据库填，位置里记 `pg_current_snapshot()`。写入它的事务在那个快照里还没结束的行，才算新的，因此每行恰好在一次读取里是新的。晚到的行编号较小，页面按编号把它插回原处。这一列不在 `schema.py` 里，因为 SQLite 没有它。
- **断线之后**：帧的 `id` 是上面说的位置，SQLite 上就是最新一行审计的编号。浏览器重连时带上 `Last-Event-ID`，就从那里接着发。错过 200 行以上，或者没有这个编号，就重发 `snapshot`。`delta` 的 `after` 是起点那一行的时间，和页面手里的对不上，说明数据库重置过，页面就重新开始。
- **单据走过哪里**：取自审计记录里的 `FlowTaken` 事件，它和状态在同一个事务里写入。页面播放的是真实发生的流转，不是推算出来的。
- **每一步站在哪里**：由服务端算好，放在单据的 `steps` 里，页面只管画。每个节点一项：`status`、`approved_by`、`waiting_for`、`rejected_by`、`cancelled_for`、`transfers`（每个任务最近一次转交）和 `held_by`（现在在谁手上，退回时是申请人）。`status` 有七种：`not_reached`、`pending`、`rejected`、`cancelled`、`approved`、`joining`（在汇合处等别的分支）、`passed`（不用人批的节点已经走过）。哪些任务还算数由引擎的 `standing_tasks()` 决定，再由 `views.py` 的 `standing_at()` 整理成名单。`get_instance` 的 `current_nodes` 用的是同一个函数，所以两边不会各说各话。
- **驳回和会签**：驳回不移动令牌，所以单据的标签停在原来的节点，换成申请人部门的颜色。服务端给出每个任务的轮次、`cancelled_by`，以及退回这笔单的任务 `returned_by`。改动前后的值取自审计记录的 `changes`。
- **转交和催办**：转交后，节点换成接手人的名字和部门颜色，下沿挂一张标签，写谁转给谁和附言。同一步有几个任务转交过，标签只写个数。审批表里每次转交都有一行，重新提交后带过来的旧转交不再重复列。哪些是带过来的由服务端给出，页面不自己判断。催办写在审批表上面：催了几次，最近一次是什么时候、催了谁。
- **什么都没创建的调用**：重试发起和干跑在动态里单独说明没有创建单据。它们也不会让单据或流程亮起“有变化”的圆点。
- **调用怎么走完的**：“调用”视图列出最新的 100 次调用，数据来自 `/api/pipeline`，由 `pipeline.py` 从 `audit_log` 和 `audit_log_stats` 读出。六个阶段总是全部给出，每个阶段的 `status` 由服务端算好：`passed`、`stopped`（停在这里）、`not_needed`（没经过它就到了更后面的阶段）、`not_reached`。没有阶段记录的旧调用，`pipeline` 是空的，页面直说不知道。
- **调用列表怎么更新**：不另外轮询。事件流说有变化，而且这个视图开着，页面才去取一次 `/api/pipeline`。取的过程中又有变化，只再取一次。没有变化或者视图没打开，就没有请求。调用写下后不再变，所以页面只在最前面加新的行，已经打开的行和键盘焦点都留在原处。
- **逐步回放**：单据的“逐步回放”读 `/api/requests/{id}/steps`。`steps.py` 用 `store.verify_instance()` 重放一次，边放边收集，每条命令一步：命令、之前的令牌、引擎事件、之后的样子。“之后”和 `RequestBoard` 字段同名，节点状态也由同一个 `steps_of()` 算，所以同一段画图代码能画任何一步，最后一步和实时页面一样。徽章就是这一次重放的结论，和 `flowforge verify` 用的是同一段代码。引擎拒绝了记录里的某条命令时，步骤到那里为止。`taken_before` 是最近一次从头重走之前的路径。
- **发布前检查**：流程的“发布前检查”读 `/api/processes/{key}/versions/{no}/paths`，内容就是 `explore()` 的报告，已发布的版本也重新查一遍。页面把一条路径当成一张“试走单”来画。最近 16 份定义的报告留在内存里。
- **这两个答案有多大**：步骤最多 100 步，取最新的；路径最多 256 条。两者都只留装得进 500 kB 的部分，见 `fitting.py`。装不下时，步骤留新的，但最新一步总在；路径先留有缺陷的。只有四级检查的错误另算，它们的数量受定义大小限制。
- **这两个视图什么时候读**：打开时读一次。单据或流程版本变了，页面手里换成新的对象，才再读。拖动滑块不发请求。打开它们会关掉“跟随最新动态”，免得页面自己跳走。它们有自己的地址，例如 `#request/REQ-0001/steps/3`。
- **哪些是 prompt**：prompt 读的每个资源各有一行审计，`detail.prompt` 是它的名字。这样的行 `kind` 是 `prompt`，`name` 是 prompt 的名字，`resource` 是读的 URI。不读数据的 `design_process` 没有行。记名字之前写的旧行仍显示为 `resource`，因为看不出来。
- **这个查询的成本**：从审计表的末尾往回读，读够就停，每行再按主键取一次阶段记录。不给总数，因为数一遍要读完整张表。实测取 100 行，库里有一千行和一百万行时中位数都是 0.7 毫秒，包括解析。
- **负载从哪里来**：“负载”视图的实时数字都取自 `audit_log` 和 `audit_log_stats`，没有加表、列或索引，写入的一方也不多做事。每秒调用数按审计行的 `at` 数，它是写这一行之前的时刻，不是调用开始的时刻。用时是各阶段之和，不算 `confirmation`，因为它可能包含人考虑的时间，也不含 SDK、网络和提交。`INVALID_STATE` 多半是别人先办了，但日志分不出真的争抢和单纯的晚到。`BUSY` 只数得到后来写下了审计行的那些，所以是下限。
- **负载怎么读**：`at` 没有索引，加一个会让每次调用都多写一次。所以 `telemetry.py` 的 `LoadMeter` 记住最近一分钟，每次只按主键读上次之后的行。第一次从表尾往回读，读到一分钟前就停。一次最多读 5000 行，更早的几秒就标为没读到，不当作零。审计行数取最大的编号，因为这张表从不删行，数一遍又要读完整张表。SQLite 的编号连续，所以这个数是准的。PostgreSQL 上回滚过的事务会用掉编号，所以它是上限，答案里的 `audit_rows_are_exact` 是 false，页面写“最多”。
- **晚提交的调用**：PostgreSQL 上编号小的行可能比编号大的晚提交。`LoadMeter` 记下跳过的编号，一分钟之内每次都按主键再找一遍，所以这样的调用最迟在它提交后的下一次读取时计入。最多记 10,000 个，再多就先忘掉最早看到的。SQLite 不会跳号，也就不多查。
- **负载多久读一次**：答案只含整秒，在下一个整秒之前一直有效，所以打开的页面再多，一秒也只读一次库。页面在视图打开时和事件流说有变化时才问，之后每秒问一次，直到满一分钟没有调用。没人看就不读。
- **压测的数字**：`runs.py` 只从 `docs/bench/` 的报告里取数，不自己算。没有报告的一栏显示“还没有测”。SQLite 和 PostgreSQL 两栏是同一天、同一份数据、同一种测法的 `phase4_sqlite.json` 和 `phase4_pg.json`。报告的 `database` 写明用的是哪种库、在哪里跑，页面照着写出两边条件不同。打包时这个目录会复制进 `flowforge/bench_reports`，所以容器里也有。
- **谁能看**：页面不分身份，显示全部数据，所以 `flowforge watch` 只监听 127.0.0.1，没有改地址的选项。它还检查 Host 头，防止外部网站借域名解析读到它。`serve-http` 见 7.2 节。
- **文字**：服务端只给数据和代码，两种语言的文字都在 `words.js`。有测试保证每个校验码、每个工具、每个阶段和每种结论都有对应的文字。流程名、客户端自报的名字等内容只作为纯文本插入页面。

## 7.2 HTTP：一个进程，一个端口

`flowforge serve-http` 默认监听 127.0.0.1:8322：

| 地址 | 内容 | 要登录吗 |
| --- | --- | --- |
| `/mcp` | MCP，Streamable HTTP | 要 |
| `/sign-in`、`/authorize`、`/token`、`/register`、`/revoke`、`/.well-known/...` | 登录用的，见 6.1.1 | 不要 |
| `/` 和 `/events` | 实时页面和它的事件流 | 不要 |
| `/health` | 能读数据库就返回 `{"status": "ok"}`。数据库忙时，这里和 `/api/*` 都返回 503 和 `Retry-After` | 不要 |
| `/api/processes` | 全部流程和它们的每个版本，包括草稿 | 不要 |
| `/api/requests` | 最新的 100 张单据，以及还有多少张更早的 | 不要 |
| `/api/requests/{id}` | 一张单据，没有就是 404 | 不要 |
| `/api/requests/{id}/steps` | 一张单据逐步重放的结果，见 7.1 节 | 不要 |
| `/api/processes/{key}/versions/{no}/paths` | 一个版本的检查和走过的路径，见 7.1 节 | 不要 |
| `/api/audit?limit=50` | 最新的审计记录，`limit` 是 1 到 200 | 不要 |
| `/api/pipeline?limit=100` | 最新的调用各自走完了哪些阶段，`limit` 是 1 到 200，见 7.1 节 | 不要 |
| `/api/telemetry` | 库里有多少数据，最近一分钟的负载，见 7.1 节 | 不要 |
| `/api/telemetry/runs` | 几份压测报告的并排比较，见 7.1 节 | 不要 |

- **怎么装在一起**：外层是 SDK 的 Starlette 应用，因为它要管自己的启动和停止。页面和 REST 挂在它的 `/` 下面。
- **REST 和页面同一份数据**：两者都调 `board.py` 和 `pipeline.py`，所以不会各说各话。单据里的任务用 `views.py` 的 `TaskView`，字段和 `get_instance` 的一样，只少一个 `node_name`，因为节点名在流程版本里已经有了。`steps` 里的 `approved_by` 和 `waiting_for` 与 `get_instance` 的 `current_nodes` 同名同义，只是 `steps` 列出全部节点，见 7.1 节。`watch` 也有同样的 REST 接口。REST 只有 GET，其他方法返回 405。
- **为什么页面和 REST 不要登录**：它们不分身份，显示全部数据，所以默认只给本机看。
- **监听别的地址**：`--host` 可以改监听地址，只支持 IPv4。别的机器够得着的地址上，默认只有 `/mcp`、`/health` 和登录用的地址，其余都是 404。加了 `--with-page` 才有页面、`/events` 和 `/api/*`，这等于把全部数据公开给够得着这个端口的人。看的是实际监听到的地址，不是参数怎么写。Host 头挡不住别的机器，因为谁都可以写 `Host: localhost`。
- **远程客户端用什么名字连**：默认只认 `localhost`、`127.0.0.1` 和 `--host` 写的名字。用 `--allow-host` 可以再加主机名或 IPv4 地址，可以写多次。不接受通配符。`--public-url` 的主机名自动加进来。
- **防外部网站**：所有地址都检查 Host 头，外部网站不能把自己的域名指到这个端口来读数据。Origin 头只在 `/mcp` 上检查，不认识的来源得到 403。`/token`、`/register`、`/revoke` 和 `/.well-known/` 由 SDK 发 CORS 头，因为有的客户端跑在浏览器里。它们不靠 cookie，所以别的网站拿不到多余的东西。页面和 REST 不看 Origin：它们只读，也不发 CORS 头，所以浏览器不会把内容交给别的网站。
- **反向代理**：监听 127.0.0.1 时页面总是在的。前面放一个反向代理，页面也就跟着公开了，要由代理挡住除 `/mcp` 和登录地址以外的地址。设了 `--public-url` 时，启动输出会提醒这一点。
- **停止**：收到信号后最多等 2 秒，不会被一直连着的客户端拖住。

**Docker**：`Dockerfile` 和 `docker-compose.yml` 已经写好，容器里跑的就是 `serve-http`。数据库放在卷里，端口只对本机开放。容器内监听 0.0.0.0，带 `--with-page`、`--demo-passwords` 和 `--public-url http://127.0.0.1:8322`，对外由 compose 限制在 127.0.0.1。没有 `.env` 也能启动。直接用 `docker run -p 8322:8322` 就没有这层限制，全部数据会对网络公开，谁都能用公开的密码登录，要写成 `-p 127.0.0.1:8322:8322`。手动测过一次：镜像能构建，容器正常启动，一张单能在里面走完，重启后数据还在。那是在加登录之前。CI 用 `scripts/check-image` 构建镜像、启动容器并检查 `/health`。自动测试只验证启动命令和健康检查命令本身。

## 7.3 发件箱：告诉外部系统

单据走到抄送节点时，可以告诉一个外部系统。保证是：**每条已提交的通知至少送达一次，并带一个去重用的键**。不是“恰好一次”：发出去和记下来是两个系统里的两件事，中间总可能崩溃。连续失败五次就停下，等人重发，这是“送达”的边界。

- **同一个事务写入**：`insert_notifications()` 写通知时，每个 `Notified` 事件写一行 `outbox`。预演只读，不会有这一行。写的进程不知道别的进程有没有配置外部系统，所以由 worker 在库里留话，见下一条。
- **第一个 worker 之前不写**：`delivering()` 开始时先在 `outbox_use` 里写一行，提交，然后才发送。没有这一行，通知就不进发件箱，从来没配置过外部系统的库也就不会越攒越多。有了这一行，所有进程都写，worker 停着的时候也写。PostgreSQL 上，没看到这一行的写事务共用一把 advisory lock 再看一次，写这一行的要独占它，所以会等它们都结束。因此在它提交之后才提交的通知一定有一行发件箱。这一行不会自己消失，`flowforge reset` 也留着它，因为 worker 可能还在跑。积压用 `flowforge discard-deliveries` 删掉。
- **一行有三种状态**：`next_try_at` 有值是在等，`delivered_at` 有值是送到了，两个都空是彻底失败。
- **认领就是推迟**：`claim_delivery()` 用一条 `UPDATE` 取到期最久的一行，把 `next_try_at` 推到 60 秒后，提交，然后才发送。进程死了不用清理，到时间自然又到期。两个 worker 不会拿到同一行：SQLite 同时只有一个写事务，PostgreSQL 上里层查询用 `FOR UPDATE SKIP LOCKED` 锁住找到的行，跳过别人正在认领的，见 `backends.py` 的 `only_free()`。
- **一次只认领一行**：所以一个 worker 崩溃一次最多造成一次重复，代价是一个 worker 的速度受接收端快慢限制。要快就多起几个。
- **迟到的结果**：超时才返回的失败，要 `next_try_at` 仍是自己认领时的值才记，否则会盖掉别的 worker 的结果。迟到的成功照记，因为接收端确实收到了。
- **数据库忙的时候**：发完之后记不下来就一直试到认领到期，因为丢了结果就等于多发一次。PostgreSQL 的连接在这时断开则不重试，这一条会在认领到期后再发一次（实测）。
- **时钟**：到期与否按 worker 自己的时钟算。几台机器共用一个 PostgreSQL 时，时钟相差接近一分钟就可能多发。
- **行的编号是随机的**：它就是 `Idempotency-Key`。用自增号的话，`flowforge reset` 之后又从 1 开始，接收端会把新通知当成重复的丢掉。
- **重试**：失败后隔 10 秒、1 分钟、10 分钟、1 小时，第五次失败后停下。只有 2xx 算成功。崩溃不算失败。查域名、连接、TLS、发送和读完回答的头，合起来只有 5 秒，回答最多读 64 KiB。套接字自己的超时每收到一个字节就重新算，所以期限在读的那一层自己算。TLS 握手不用，Python 对整个握手只算一个期限（实测，有测试）。整个交换在单独的线程里，因为查域名没有办法中途停下。`flowforge deliveries` 列出没送到的，`flowforge resend` 重发彻底失败的。
- **地址只来自环境变量** `FLOWFORGE_WEBHOOK_URL` 和 `FLOWFORGE_WEBHOOK_SECRET`。流程定义和工具参数里没有渠道，因为现在只有一个外部系统。不是 http 或 https 的地址启动时就拒绝，不跟随重定向，也不用环境里的代理。日志和报错只写协议、主机和端口，因为路径也可能是密钥。
- **内容只有编号**：`event_id`、`instance_id`、`node_id`、`recipient_ids`。签名是请求体的 HMAC-SHA256，`event_id` 在请求体里，所以去重的键也受签名保护。
- **在哪里跑**：`flowforge worker` 单独跑，或者在配置了地址的 `serve-http` 里占一个线程。stdio 的 `serve` 只写不发。收到 SIGTERM 时最多等 2 秒，让它记下正在发的那一条，然后退出。没等到的那一条在认领到期后再发。uvicorn 停下后会把信号再发一遍，默认会直接结束进程，所以 `__main__` 换掉了它的处理函数。
- **`open_world_hint`**：`start_process_instance`、`approve_request` 和 `resubmit_request` 是 true，因为只有它们能让单据走到抄送节点。没有配置时也是 true，因为写的进程不知道别的进程有没有配置。

`bench/outbox.py` 用真的进程验证：600 条通知，两个 worker 被 SIGKILL 十次，一半在接收端回答之前，一半在回答之后，另有 100 次只预演不确认的批准。2026-12-26 在一台机器上跑了四次（实测）：每次 600 条全部送到，9 或 10 条到了两次，键和内容都与第一次相同，预演一条也没有发出。同一天加上 `--url` 在 PostgreSQL 16.16 上跑了两次（实测）：每次 600 条全部送到，10 条到了两次，没有更多次的。

## 8. 测试的六个接缝

| 层 | 怎么测 | 需要什么 |
| --- | --- | --- |
| `core` | 直接构造值，断言返回值 | 无数据库，无 SDK |
| `usecases` 加 `store` | 临时 SQLite 文件，或者 PostgreSQL 里临时的 schema | 无 SDK |
| `calls`、`tools`、`server` | SDK 的进程内 `Client(server)` | 带或不带 `elicitation_callback`，`mode` 取 `auto` 和 `legacy` |
| `http` 和 `web` | 起一个真的进程，用 SDK 的 HTTP 客户端和普通 HTTP 请求去连 | 空闲端口 |
| `delivery` | 测试自己在 127.0.0.1 上起一个接收端，时钟由测试拨动。停止和日志用真的进程测 | 空闲端口 |
| `signin` | 同上。用 SDK 自带的 OAuth 客户端走完整流程，测试代替人去提交登录页，其余规则用手写的请求一条一条试 | 空闲端口。时间靠改库里的过期时间，或者给 `SignIn` 一个假的时钟 |

**两种库。** 要用数据库的测试都从 fixture `new_database` 拿到它。平时是临时的 SQLite 文件。`pytest --postgres` 时是 `FLOWFORGE_TEST_POSTGRES_URL` 那个库里的一个新 schema，每个测试一个，用完删掉。只在一种库上有意义的测试带标记 `sqlite` 或 `postgres`，并写明原因。`tests/test_feed.py` 让事务按编号的反序提交。`tests/test_concurrency.py` 先占住锁，等所有调用都在等了再放开，所以不靠运气碰出竞争。`tests/test_interleavings.py` 让一个调用停在指定的语句上，别人在那时提交，然后它再往下走。

几个测试文件共用的东西只有一份：`tests/conftest.py` 放 fixture，`tests/databases.py` 是两种库在测试里的差别，`tests/definitions.py` 造采购流程，`tests/office.py` 的 `Office` 让人经过真的 server 调工具。页面数据的测试也用 `Office`，所以走的是真的包装函数。每一步的状态在 `tests/test_web.py` 里按页面收到的数据测，页面自己没有规则要测。

确认机制测两组：

- elicitation 方式：接受、拒绝，各在新旧两种协议下测一遍，共四个用例。
- 令牌方式：不带令牌、带有效令牌、令牌过期、令牌重复使用、令牌用于另一个操作、签发之后状态变了，共六个用例。

客户端一侧用 SDK 自带的进程内客户端。测试不依赖任何具体的 MCP 客户端产品。

### 8.1 评测

测试验证 server 的行为，`evals/` 验证 agent 用它能不能把事办成。server 不调模型，评测是它的一个客户端。

- **一件事一个库**：每件事都在临时目录里新建数据库，起一个真的 `serve-http`，用固定 token 连上，结束或出错时停掉并删除。
- **模型只有一个接口**：给出对话和工具列表，返回下一轮。`claude.py` 接 Anthropic Messages API，`anthropic` 包只在可选依赖组 `evals` 里。
- **用户由数据扮演**：说什么、对确认答应还是拒绝，都写在 `tasks.py` 里。
- **只按事实打分**：前后两份库的内容、审计行和它的各阶段，以及用户什么时候说了同意。指纹把一次执行和它的摘要对上，所以能查出用户同意之前就用掉的令牌。没有模型当裁判。审计不记列表从哪里翻起、一页多长，所以 `showed.py` 重做可能的每一页，按 `result_bytes` 认出是哪一页，这样才知道有没有翻到底。答案里同一类的候选（单号、人、角色、金额）只能有对的那些，列一堆来碰运气不算数。
- **不用模型也能证明打分是对的**：一份脚本把每件事都做对，另有一批各犯一个错。`tests/test_evals.py` 要求每个错误恰好被指定的检查抓到。
- 还没有用真的模型跑过。

## 9. 第一阶段的构建顺序（已完成）

每一步以一个能跑的检查收尾，过了再做下一步。

1. 脚手架、`definition.py`、`validation.py`。检查：校验器每条规则各有通过和失败的测试。
2. `engine.py`。检查：采购流程 3000 与 8000 走不同路径，设备流程两个分支都批准后才汇合。
3. `store` 和 `usecases`，不含确认。检查：用临时库从建草稿跑到批准；改阈值发新版本后，旧单据仍按旧版本流转。
4. 边界层：身份、角色表、信封、审计。检查：进程内客户端列出全部工具；员工调 `create_process` 得到 `PERMISSION_DENIED`，审计里有这一行。
5. `confirm.py`。检查：第 8 节的十个用例。
6. `.mcp.json` 和 `docs/demo.md`。检查：在一个 MCP 客户端里按文档手动跑通。演示用 Claude Code，server 里没有针对它的代码。

## 10. 决定

这些决定限定了设计的范围：

- 确认保留 MCP elicitation，按客户端声明的协议能力选用，没有声明时走两步令牌。server 不为任何一个客户端做适配，也不验证某个客户端怎么呈现确认请求。
- 多一个只读工具 `get_definition_schema`。
- 申请人不能审批自己的单。候选人集合排除申请人，为空时返回 `NO_ASSIGNEE`，所以部门经理自己提单会失败。
- 第一阶段只做 stdio。Streamable HTTP 和 Docker 放在第二阶段，现在都写好了。
- 流程图必须无环。退回修改由引擎处理，不靠连线回指。
- 用 `mcp>=2.4,<2.5` 的 `MCPServer`。1.x 的 FastMCP 写法在当前 SDK 里已不存在。
- 并行配对用穷举检查。它复用引擎，不写第二套图算法，保守之处见 5.2 节。

## 11. 仍未证明的事

- Docker 只手动测过一次，见 7.2 节，而且是在加登录之前。2026-12-26 又试过不带 `.env` 的 compose 和 `scale` 这个 profile：两个 server 都健康，PostgreSQL 上的单据在 `down` 再 `up` 之后还在。`env_file` 的 `required: false` 要 Docker Compose 2.24 以上（根据文档）。CI 用 `scripts/check-image` 构建镜像、启动容器并检查 `/health`。
- Claude Code 只用固定 token 连过 HTTP，没有自动测试。它列不出资源模板，还会把 server 对资源的拒绝换成自己的一句话。各客户端试过什么，见 README 的 Clients 一节。自动测试用的是 SDK 自己的客户端。
- `evals/` 还没有用真的模型跑过，所以不知道哪个模型能做成多少件。
- 登录没有用 Claude Code 试过。手动试过的是：SDK 的 OAuth 客户端配真的 Chrome，两个人各一个会话，员工发起、经理批准；以及 MCP Inspector 2.20 的命令行方式。
- Claude Code 对同一个地址的两个条目，会不会共用一次登录。它的文档只说“按端点保存登录”。演示文档因此让两个人各开一个会话，并写明共用时要先退出。
- Claude Code 在非交互方式下不能登录，文档写明了。所以无人值守的验收仍然要用固定 token，或者先登录好再跑。
- PostgreSQL 只在一台 Mac 的虚拟机里压测过，结果在 `docs/bench/phase4.md`。独立硬件上能到多少没有测过。证明了的是：同时来的调用不丢、不重；24 个客户端同时写时，页面和订阅对每次改动都恰好听到一次。CI 里的 `postgres:16-alpine` 这一段写好了，还没有跑过。
- 协议草案把客户端登记标成了过时，推荐客户端用一个网址当自己的编号。SDK 2.4.0 的 server 端只有登记，没有后一种。
- `--public-url` 没有在真的 TLS 反向代理后面试过。自动测试只换 Host 头，看地址写得对不对。
- 退出登录后，已经打开的订阅不会立刻断开，要到下一次该发通知、而且那个用户还读得到时才以错误结束，那条通知不会发出去（实测）。新的请求会得到 401。
- Claude Desktop 没有试过，也不打算试。
- MCP Inspector 2.20 只用命令行方式手动试过一次：HTTP 和 stdio 都能连上，列出 19 个工具，调用成功。加了登录之后又试过一次登录加调用，也成功。2026-12-25 又用固定 token 和 stdio 试过列出和读取资源、资源模板和 prompt，都成功。它的网页界面没有打开过。

- 发件箱只对着本机的接收端试过，用的是 http。没有试过 https 的接收端，也没有试过真的外部系统。`bench/outbox.py` 杀的是单独的 `flowforge worker`。换成带着 worker 的 `serve-http` 只手动跑过一次，结果相同。

原来的两条设计前提都已实测：

- 两个网关判断同一字段时，穷举校验曾经会误报。现在排除了走不到的分支，见 5.2 节。
- 新协议下，摘要文本变化时 SDK 丢弃旧答复并重新提问。它只比较文本，所以摘要要带指纹短码。

各个客户端怎么呈现 elicitation 请求，不在这个项目的验证范围内。
