/**
 * Every word of the interface, in both languages. Names, form fields and comments are data: an
 * agent or a person wrote them, so they stay as they are.
 *
 * {who}, {what} and the like are filled in by `sentence`.
 */

const en = {
  language: "en",
  other: ["中文", "zh-CN"],
  skip: "Skip to the diagram",
  lists: "Processes and requests",
  show: "Show",
  follow: "Follow live",
  lookups: "Show look-ups",
  steps: "Steps",
  versions: "Versions",
  changed: "Changed",
  connecting: "Connecting",
  live: "Live",
  lost: "Not connected. Trying again",

  processes: "Processes",
  requests: "Requests",
  inProgress: "In progress",
  completed: "Completed",
  noProcesses: "None yet",
  noRequests: "No requests in progress",
  olderRequests: (count) => `${count} older requests are not shown`,
  version: (no) => `Version ${no}`,
  versionInUse: (no) => `Version ${no}, in use`,
  draftOf: (no) => `Draft of version ${no}`,
  draft: "Draft",
  newDraft: "new draft",
  comma: ", ",
  listComma: ", ",
  or: "or",
  and: "and",
  holder: (departments) => `With ${departments}`,
  severalDepartments: "several departments",

  emptyTitle: "No processes yet",
  emptyLead: "Ask your agent to build one, and it appears here while the agent works. For example:",
  prompt:
    "As the admin, create a purchase approval process with the key purchase_approval. The form " +
    "has an item, an amount in USD that has to be above zero, and an optional justification. The " +
    "applicant's department manager approves first. Above 5,000 USD, someone in finance reviews it too. When it is " +
    "approved, notify olivia in office administration.",
  copy: "Copy prompt",
  copied: "Copied",
  copyFailed: "Select the text to copy it",
  noSteps: "This draft has no steps yet.",

  waitingFor: (step) => `Waiting for ${step}`,
  returnedTo: (who) => `Returned to ${who}`,
  rejection: "{who} rejected it at {step}. It waits for {applicant} to correct and resubmit it.",
  round: (no) => `Round ${no}`,
  origin: "{applicant}, {department}, on {process} version {version}",
  departmentColours: "Department colours",
  applicant: "Applicant",
  applicantsManager: "Applicant's manager",
  role: (role) => `Role "${role}"`,
  otherwise: "otherwise",
  manyPeople: (count) => `${count} people`,
  told: (people) => `Told ${people}`,
  rejectedBy: (who) => `${who} rejected`,
  everyone: "Everyone must approve",
  to: "to",
  transferredTasks: (count) => `${count} tasks transferred`,
  states: {
    not_reached: "not reached",
    pending: "waiting for approval",
    approved: "approved",
    rejected: "rejected",
    cancelled: "cancelled by the rejection",
    joining: "waiting for the other branch",
    passed: "passed",
  },

  approvals: "Approvals",
  approvalColumns: ["Step", "Person", "Decision", "Comment"],
  countersign: "Everyone has to approve {step}. Approved: {approved}. Still waiting for {awaited}.",
  nobodyYet: "nobody yet",
  transferred: "{from} transferred this task to {to}",
  reminded: (count) =>
    count === 1
      ? "{applicant} sent one reminder, to {people} at {time}."
      : `{applicant} sent ${count} reminders, the last one to {people} at {time}.`,
  decisions: { pending: "Waiting", approved: "Approved", rejected: "Rejected", cancelled: "Cancelled" },
  form: "Request form",
  formColumns: ["Field", "Type", "Required"],
  types: { string: "Text", number: "Number", boolean: "Yes or no", date: "Date" },
  oneOf: (options) => `One of ${options}`,
  atLeast: (type, least) => `${type}, ${least} or more`,
  yes: "Yes",
  no: "No",
  noFields: "This process asks for nothing.",
  problems: (count) => `Problems to fix before publishing (${count})`,
  issue: (issue, where) => (where ? `${issue.message} On the diagram: ${where}.` : issue.message),
  step: (name) => `“${name}”`,
  branch: (label, from, to) => (label ? `the branch “${label}” to ${to}` : `the line from ${from} to ${to}`),
  refusedHere: (who) => `${who} was refused`,

  activity: "Activity",
  noActivity: "Nothing has happened yet. Every call an agent makes is listed here.",
  quote: (comment) => `“${comment}”`,
  colon: ": ",
  becomes: "changed to",
  empty: "empty",
  unchanged: "The form was not changed.",
  unnamed: "a process without a key",
  nothingCreated: {
    repeated_start: "The idempotency key was the same, so no second request was created.",
    simulate_request: "No request was created, and nobody was asked.",
  },
  outcomes: {
    denied: "{who} was not allowed to {act}",
    failed: "{who} could not {act}",
    confirmation_required: "{who} was asked for confirmation to {act}",
    declined: "{who} decided not to {act}",
  },
  deeds: {
    create_process: ["{who} created {what}", "create {what}"],
    update_process_draft: ["{who} changed the draft of {what}", "change the draft of {what}"],
    validate_process: ["{who} checked the draft of {what}", "check the draft of {what}"],
    create_draft_from_published: ["{who} opened a new draft of {what}", "open a new draft of {what}"],
    publish_process: ["{who} published {what}, version {version}", "publish {what}"],
    start_process_instance: ["{who} started {what}", "start a request on {what}"],
    repeated_start: ["{who} repeated the start of {what}", "repeat the start of {what}"],
    approve_request: ["{who} approved {what}", "approve {what}"],
    reject_request: ["{who} rejected {what}", "reject {what}"],
    resubmit_request: ["{who} resubmitted {what}", "resubmit {what}"],
    get_process: ["{who} looked up {what}", "look up {what}"],
    get_instance: ["{who} looked up {what}", "look up {what}"],
    list_pending_approvals: ["{who} looked for waiting approvals", "look for waiting approvals"],
    search_requests: ["{who} searched for requests", "search for requests"],
    transfer_task: ["{who} transferred a task on {what} to {to}", "transfer a task on {what}"],
    remind_approvers: ["{who} reminded {to} about {what}", "remind the approvers of {what}"],
    get_audit_log: ["{who} read the audit log", "read the audit log"],
    get_request_audit_log: ["{who} read the audit log of {what}", "read the audit log of {what}"],
    get_comment_context: ["{who} asked for help with a comment on {what}", "get help with a comment on {what}"],
    simulate_request: ["{who} did a dry run of {what}", "do a dry run of {what}"],
    get_definition_schema: ["{who} read how definitions are written", "read how definitions are written"],
  },
};

const PROBLEMS = {
  DUPLICATE_ID: "有多个元素共用 id “{id}”。",
  DANGLING_FLOW: "{at} 的一端指向不存在的节点。",
  START_EVENT_COUNT: "流程必须有且只有一个起点。",
  NO_END_EVENT: "流程没有终点。",
  INVALID_FLOW_COUNT: "{at} 进出的连线数量不对。",
  UNREACHABLE_NODE: "没有连线通向 {at}，流程永远走不到这里。",
  DEAD_END_NODE: "{at} 没有出去的连线，流程走到这里就结束不了。",
  CYCLE: "{at} 绕回了前面的节点，流程里不能有环。",
  MISSING_DEFAULT_FLOW: "{at} 没有有效的默认分支。",
  MISSING_CONDITION: "{at} 从条件网关出来，却既没有条件，也不是默认分支。",
  UNEXPECTED_CONDITION: "{at} 不该带条件。",
  UNKNOWN_FIELD: "{at} 的条件引用了表单里没有的字段。",
  OPTIONAL_CONDITION_FIELD: "{at} 的条件引用了选填字段，申请人不填就能绕过。",
  OPERATOR_TYPE_MISMATCH: "{at} 的条件与字段类型不匹配。",
  UNKNOWN_ROLE: "{at} 指定的角色不存在。",
  UNKNOWN_USER: "{at} 指定的用户不存在。",
  MIXED_PARALLEL_GATEWAY: "{at} 同时有多条进线和多条出线，既不是分叉也不是汇合。",
  PARALLEL_JOIN_STARVED: "{at} 会一直等一条到不了的分支。",
  PARALLEL_EXTRA_TOKEN: "并行分支没有汇合就到了 {at}，流程会结束多次。",
  TOO_MANY_PATHS: "条件网关组合出的路径太多，无法逐一检查。",
};

const zh = {
  language: "zh-CN",
  other: ["English", "en"],
  skip: "跳到流程图",
  lists: "流程和单据",
  show: "查看",
  follow: "跟随最新动态",
  lookups: "显示查询操作",
  steps: "步骤",
  versions: "版本",
  changed: "有变化",
  connecting: "正在连接",
  live: "实时更新中",
  lost: "连接已断开，正在重试",

  processes: "流程",
  requests: "单据",
  inProgress: "进行中",
  completed: "已完成",
  noProcesses: "还没有流程",
  noRequests: "没有进行中的单据",
  olderRequests: (count) => `另有 ${count} 张较早的单据未显示`,
  version: (no) => `第 ${no} 版`,
  versionInUse: (no) => `第 ${no} 版，使用中`,
  draftOf: (no) => `第 ${no} 版草稿`,
  draft: "草稿",
  newDraft: "有新草稿",
  comma: "，",
  listComma: "、",
  or: "或",
  and: "和",
  holder: (departments) => `等待 ${departments} 处理`,
  severalDepartments: "多个部门",

  emptyTitle: "还没有流程",
  emptyLead: "让你的 agent 建一个，它边做，这里边显示。比如这样说：",
  prompt:
    "用管理员身份创建一个采购审批流程，key 是 purchase_approval。表单有物品、金额（美元，必须大于零）和选填的理由。" +
    "先由申请人的部门经理审批；超过 5,000 美元时，还要财务复核。批准后通知行政的 olivia。",
  copy: "复制提示词",
  copied: "已复制",
  copyFailed: "复制失败，请选中文字手动复制",
  noSteps: "这份草稿还没有步骤。",

  waitingFor: (step) => `等待：${step}`,
  returnedTo: (who) => `已退回给 ${who}`,
  rejection: "{who} 在 {step} 驳回了。等 {applicant} 修改后重新提交。",
  round: (no) => `第 ${no} 轮`,
  origin: "{applicant}（{department}）提交，按 {process} 第 {version} 版流转",
  departmentColours: "部门颜色",
  applicant: "申请人",
  applicantsManager: "申请人的部门经理",
  role: (role) => `角色 “${role}”`,
  otherwise: "其他情况",
  manyPeople: (count) => `${count} 人`,
  told: (people) => `已通知 ${people}`,
  rejectedBy: (who) => `${who} 已驳回`,
  everyone: "需每人都批准",
  to: "转交给",
  transferredTasks: (count) => `已转交 ${count} 个任务`,
  states: {
    not_reached: "未到达",
    pending: "等待审批",
    approved: "已批准",
    rejected: "已驳回",
    cancelled: "因驳回而取消",
    joining: "等待另一条分支",
    passed: "已经过",
  },

  approvals: "审批记录",
  approvalColumns: ["步骤", "处理人", "结果", "意见"],
  countersign: "{step} 需要每个人都批准。已批准：{approved}。还在等：{awaited}。",
  nobodyYet: "还没有人",
  transferred: "{from} 把这个任务转交给了 {to}",
  reminded: (count) =>
    count === 1
      ? "{applicant} 在 {time} 催办过 {people}。"
      : `{applicant} 催办过 ${count} 次，最近一次在 {time}，催的是 {people}。`,
  decisions: { pending: "等待中", approved: "已批准", rejected: "已驳回", cancelled: "已取消" },
  form: "申请表单",
  formColumns: ["字段", "类型", "必填"],
  types: { string: "文本", number: "数字", boolean: "是或否", date: "日期" },
  oneOf: (options) => `选项：${options}`,
  atLeast: (type, least) => `${type}，不小于 ${least}`,
  yes: "是",
  no: "否",
  noFields: "这个流程不需要填表。",
  problems: (count) => `发布前要解决的问题（${count}）`,
  issue: (issue, where) =>
    PROBLEMS[issue.code]
      ?.replace("{id}", issue.element_id)
      .replace("{at}", where ?? `“${issue.element_id}”`) ?? issue.message,
  step: (name) => `“${name}”`,
  branch: (label, from, to) =>
    label ? `通往 ${to} 的分支 “${label}”` : `从 ${from} 到 ${to} 的连线`,
  refusedHere: (who) => `${who} 被拒绝`,

  activity: "动态",
  noActivity: "还没有任何操作。agent 的每次调用都会列在这里。",
  quote: (comment) => `“${comment}”`,
  colon: "：",
  becomes: "改为",
  empty: "未填",
  unchanged: "表单没有改动。",
  unnamed: "一个没有 key 的流程",
  nothingCreated: {
    repeated_start: "幂等键相同，没有再创建单据。",
    simulate_request: "只是试跑，没有创建单据，也没有找任何人审批。",
  },
  outcomes: {
    denied: "{who} 无权{act}",
    failed: "{who} 未能{act}",
    confirmation_required: "{who} 需要先确认，才能{act}",
    declined: "{who} 取消了操作：{act}",
  },
  deeds: {
    create_process: ["{who} 创建了 {what}", "创建 {what}"],
    update_process_draft: ["{who} 修改了 {what} 的草稿", "修改 {what} 的草稿"],
    validate_process: ["{who} 检查了 {what} 的草稿", "检查 {what} 的草稿"],
    create_draft_from_published: ["{who} 为 {what} 开了新草稿", "为 {what} 开新草稿"],
    publish_process: ["{who} 发布了 {what} 第 {version} 版", "发布 {what}"],
    start_process_instance: ["{who} 发起了 {what}", "发起 {what}"],
    repeated_start: ["{who} 重发了 {what} 的发起调用", "重发 {what} 的发起调用"],
    approve_request: ["{who} 批准了 {what}", "批准 {what}"],
    reject_request: ["{who} 驳回了 {what}", "驳回 {what}"],
    resubmit_request: ["{who} 重新提交了 {what}", "重新提交 {what}"],
    get_process: ["{who} 查看了 {what}", "查看 {what}"],
    get_instance: ["{who} 查看了 {what}", "查看 {what}"],
    list_pending_approvals: ["{who} 查看了待办", "查看待办"],
    search_requests: ["{who} 查找了单据", "查找单据"],
    transfer_task: ["{who} 把 {what} 的审批任务转交给了 {to}", "转交 {what} 的审批任务"],
    remind_approvers: ["{who} 就 {what} 催办了 {to}", "催办 {what}"],
    get_audit_log: ["{who} 查看了审计记录", "查看审计记录"],
    get_request_audit_log: ["{who} 查看了 {what} 的审计记录", "查看 {what} 的审计记录"],
    get_comment_context: ["{who} 查了资料，准备为 {what} 写审批意见", "为撰写 {what} 的审批意见查资料"],
    simulate_request: ["{who} 试跑了 {what}", "试跑 {what}"],
    get_definition_schema: ["{who} 查看了流程定义的写法", "查看流程定义的写法"],
  },
};

const REMEMBERED = "flowforge-language";
export let t = localStorage.getItem(REMEMBERED) === "en" ? en : zh;

export function switchLanguage() {
  t = t === zh ? en : zh;
  localStorage.setItem(REMEMBERED, t.language);
}

/** The parts of a sentence, with what belongs in each place put there. */
export const sentence = (pattern, places) =>
  pattern
    .split(/\{(\w+)\}/)
    .map((part, index) => (index % 2 ? places[part] : part))
    .filter((part) => part !== "");

// The word between two names stays on the line of the first one.
const list = (items, last) =>
  items.length < 2
    ? items.join("")
    : `${items.slice(0, -1).join(t.listComma)}\u00a0${last} ${items.at(-1)}`;
export const anyOf = (items) => list(items, t.or);
export const allOf = (items) => list(items, t.and);
