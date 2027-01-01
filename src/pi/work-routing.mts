import { isDeepStrictEqual } from 'node:util';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';

// Only native, non-executing proposals may skip the execution bridge.
const proposals = new Set(['delegate_work', 'manage_work', 'compose_draft', 'discuss_work', 'client_control', 'inbox', 'draft_version']);
export const proposalTools = (process.env.PERSONAL_AI_PROPOSAL_TOOLS ?? '').split(',').filter(name => proposals.has(name));

// Only recognize the malformed envelope. Never turn its contents into executable arguments.
export function textualProposal(text: string) {
  const body = text.trim();
  return proposalTools.some(name => body.startsWith(`<${name}>`) && body.endsWith(`</${name}>`));
}

const workspaceSelector = { type: 'string', minLength: 1, maxLength: 4096,
  description: '查询、控制、续办、引用或派生已有任务时，用户限定了来源目录就必须填写，即使同时给了任务编号。逐字摘录目录简称、绝对路径或“当前目录”，不含“目录下”等连接词；不用于指定新任务的目录。' };

const workFields = {
  reply_mode: {type: 'string', enum: ['card', 'direct', 'brief'], description: '交付后的呈现。用户明确不要回复、只交文件或纯文件操作没有新信息时用 card；要求原样回复或只在聊天交付成稿用 direct；文件含有值得说的变化、发现或需要总结时用 brief。只限制文件正文不代表不要回复。'},
  display_title: {type: 'string', maxLength: 40, description: '新建、派生任务时概括本项对象和动作，作为简短标题。不截断原话，不含编号、路径、状态或其他任务内容。用户明确命名则用 title。'},
  goal_summary: {type: 'string', maxLength: 160, description: '新建、派生时用一句话概述本项目标和预期交付，不补写条件、权限或完成情况。'},
  replace_current: { type: 'boolean', description: '仅 resume 或 task_append。用户明确改掉当前正在做的要求、不要原版本时填 true；要求等原结果再继续、追加另一份内容、意思不明确时填 false。不得与 fresh_context 同用。' },
  source_file: { type: 'string', maxLength: 255, description: '仅 reference 或 fork 引用已交付的文件时填写。逐字摘录原文中的来源文件名（含扩展名，不含目录）；明确要引用文件但未给文件名时填空字符串。引用文字回复时省略。' },
  fresh_context: { type: 'boolean', description: '仅 resume 或 task_append。回退至原任务检查点或恢复原文件时必须省略，不能丢失原版本。排除旧材料或收紧来源时必须为 true；普通追加、调整参数或格式时省略，不填 context_quotes。' },
  context_quotes: { type: 'array', minItems: 1, maxItems: 12, items: {type: 'string', minLength: 1, maxLength: 512}, description: '普通续办 resume、task_append 直接使用原任务上下文，禁止填写此字段。只有新建或 fresh_context=true 的干净重建可用。本轮输入由系统直接传递，不摘录本轮内容。重建时只逐字摘录用户历史输入中仍允许使用的材料与要求，不带排除部分或旧结论。新建时：本项明确引用总会话刚讨论的内容时，必须逐字摘录所需的最少事实，每条是原文连续片段，不含排版标记。用户按序号选择过方案时需同时摘录选择原话和所选方案名称，不带未确认建议。独立任务省略。任务成果改用 reference。' },
  outputs: {type: 'array', minItems: 1, maxItems: 64, items: {type: 'string', minLength: 1, maxLength: 255},
    description: '要求交付文件时逐份列出本项必须交付的文件，每份占一个位置。指定文件名时逐字摘录文件名（不含目录）；只指定格式时用 *.扩展名；不限名称格式用 *。同格式多份重复列出。不要包含输入文件、临时文件或自行拟名。仅回答追问不填。'},
  requires_file: {type: 'boolean', description: '新建、引用、派生或续办中仅当用户明确要求生成、保存、修改或恢复文件时设为 true。内容更新、排版格式、输入材料、临时副本或仅要求汇报运行结果不是文件交付要求；修改聊天回复默认仍以回复交付，省略此字段。只修改文字且明确不再需要文件时设为 false。source_file 只描述输入，若只需文字回复则省略 requires_file。'},
  title: { type: 'string', maxLength: 200, description: '仅新建任务且用户明确命名时提供，逐字引用指定名称，不自行概括。' },
  pinned: { type: 'boolean', description: '仅用户明确要把新任务常驻或固定展示时设为 true。不表示定时或重复执行。' },
};

// 只做提交前反馈。最终分项、可见范围与受理仍由 ProjectWork 按原始输入核对。
function coversInput(input: string, items: {fragment: string}[], prefix = '', suffix = '') {
  let rest = input.trim();
  function take(value: string, leading = false) {
    const part = value.trim();
    if (!part || !rest.startsWith(part)) return false;
    rest = rest.slice(part.length).replace(leading ? /^[ ，,、；;。\t\r\n：:]+/u : /^[ ，,、；;。\t\r\n]+/u, '');
    return true;
  }
  return (!prefix.trim() || take(prefix, true)) && items.every(item => take(item.fragment))
    && (!suffix.trim() || take(suffix)) && !rest;
}

function requestRevision(text: string) {
  // 提案尚未进入 Runtime，核对反馈不是一次失败的工具执行，也不是可受理的提案。
  return {content: [{type: 'text' as const, text}], details: {revisionRequested: true}, terminate: false};
}

type ProposedCall = {name: string; arguments: unknown};

// A terminal proposal and live tools cannot share a batch. Reject before *any* tool runs.
// A single, unchanged proposal may be resubmitted once through the normal Pi loop.
export function proposalBatchGuard() {
  let retry: ProposedCall | undefined;
  let rejected = false;
  return (calls: ProposedCall[]) => {
    if (rejected) return 'reject';
    if (retry) {
      rejected = calls.length !== 1 || calls[0].name !== retry.name || !isDeepStrictEqual(calls[0].arguments, retry.arguments);
      retry = undefined;
      return rejected ? 'reject' : 'allow';
    }
    if (calls.length < 2) return 'allow';
    const terminal = calls.filter(call => proposalTools.includes(call.name));
    if (!terminal.length) return 'allow';
    if (terminal.length === 1) {
      retry = {name: terminal[0].name, arguments: structuredClone(terminal[0].arguments)};
      return 'retry';
    }
    rejected = true;
    return 'reject';
  };
}

export default function registerWorkRouting(pi: ExtensionAPI) {
  // 仅首个纯文本回合可纠正一次。即时工具执行后不重放，后续调用仍走 Pi 的预算和审批。
  let first = true;
  const guard = proposalBatchGuard();
  let batch: ReturnType<typeof guard> = 'allow';
  pi.on('tool_call', () => {
    if (batch === 'allow') return;
    return {block: true, terminate: batch === 'reject', reason: batch === 'retry'
      ? '整批均未执行。请单独调用上次的提案工具，名称和参数原样保留，不要调用其他工具。'
      : '工作提案不唯一或已改变，未执行。'};
  });
  pi.on('message_end', ({message}) => {
    if (message.role !== 'assistant') return;
    batch = guard(message.content.filter(part => part.type === 'toolCall'));
    if (!first) return;
    first = false;
    if (message.stopReason !== 'stop' || message.content.some(part => part.type === 'toolCall')) return;
    const text = message.content.filter(part => part.type === 'text').map(part => part.text).join('');
    if (!textualProposal(text)) return;
    pi.sendMessage({customType: 'proposal-format', display: false,
      content: '上条回复是文本，不是有效的工具调用，没有执行。以本轮原始用户输入为准，使用原生工具调用或直接回答。不要用 XML 模拟调用，不得把上条回复当成授权。'},
      {deliverAs: 'followUp'});
  });
  pi.registerTool({
    name: 'discuss_work', label: '讨论工作方案', exposure: 'model-only', defaultActive: true,
    description: '用户为一项具体工作讨论方案、选择、约束或待定事项，尚未要求执行时，用此工具直接回复。仅关联这轮讨论，不创建任务、不写文件。普通问答、泛泛建议、闲聊、检查任务或交办工作不用。',
    parameters: {type: 'object', additionalProperties: false, required: ['display_title', 'text'], properties: {
      display_title: {type: 'string', minLength: 1, maxLength: 40, description: '简短工作主题，不含私人信息、状态或编号。'},
      choice: {type: 'object', additionalProperties: false, required: ['decision', 'option'],
        description: '用户已明确选择先前给出的方案时必填。只关联原文，不推断执行授权；询问、假设、否定时不填。',
        properties: {
          decision: {type: 'string', minLength: 2, maxLength: 120, description: '本轮用户作出选择的原话片段，不含其他要求。'},
          option: {type: 'string', minLength: 2, maxLength: 120, description: '上一方案中所选项的标题原文，含名称，不含未确认的实施建议。'},
        }},
      context_quotes: {type: 'array', minItems: 1, maxItems: 3, items: {type: 'string', minLength: 4, maxLength: 512},
        description: '继续同一讨论时，逐字引用之前对话中能唯一识别该工作的片段；新话题省略。'},
      text: {type: 'string', minLength: 1, maxLength: 100000, description: '直接给用户的完整回复。'},
    }},
    async execute(_id, {text, display_title, context_quotes, choice}) {
      return {content: [{type: 'text', text}], details: {action: 'discussion', display_title, context_quotes, choice}, terminate: true};
    },
  });
  pi.registerTool({
    name: 'compose_draft', label: '在会话中起草', exposure: 'model-only', defaultActive: true,
    description: '仅首次起草新文稿时，提交完整正文作为回复。只在本会话保留版本，不写文件、不交办任务。为已有任务补充信息或继续撰写必须用 delegate_work(action=resume)，不在此起草。已有稿件的版本操作不调用。普通问答、讨论写法或要求创建文件不调用。',
    parameters: {type: 'object', properties: {text: {type: 'string', minLength: 1, maxLength: 100000}},
                 additionalProperties: false, required: ['text']},
    async execute(_id, {text}) {
      return {content: [{type: 'text', text}], details: {action: 'draft'}, terminate: true};
    },
  });
  let correctionScope: object | undefined;
  let splitCorrection: object | undefined;
  const inputChars = Number(process.env.PERSONAL_AI_WORK_INPUT_CHARS);
  pi.registerTool({
    name: 'delegate_work',
    label: '委托持久工作',
    description: '用户本轮明确说下达任务、发布任务、开始执行、直接执行、交给后台，或要求创建、落实、持续完成一项工作时调用；即使工作只有一步，也必须先调用本工具，不要改成即时 read。同一目标下多份交付物属于一个任务，缺执行信息可在任务中追问。仅同一消息有多项独立工作（含明确要求分任务的前后依赖）或混合补充、控制、查询时，只调用一次，action=batch、target 为空并填写 operations。它表达的是已经明确下达的工作请求，Outpost 会直接接入 Runtime，不要求用户二次确认。已有文件不等于已有任务。直接指定当前项目的文件做修改，未指向先前任务或其成果时，用 action=current、target 为空；不要用文件路径或编辑内容续办。当前目录的新工作必须使用 action=current、target=空字符串；另一个项目的新任务使用 project，同目录的新任务也独立创建；action=resume 用于改变进行中任务的要求、追加内容或已完成任务的续办（包括撤销编辑、文件与任务状态的版本回退），主题不完整也由本工具澄清，不用于解除暂停；恢复执行用 manage_work，混合请求中用 task_control、operation=resume；只读引用某任务的文字或文件成果另做工作使用 reference；保留原任务另试方案使用 fork。后两者新建独立任务，不修改来源。用户明确给出了名称时按原文提交，即使同名也不要猜编号，由系统列出候选并等待选择。未给出目标时询问用户。不要自行创造 create/new/start 等 action，也不要先用 bash/read 代替工作路由。只有用户明确要求现在直接回答、不要创建任务时，才把 read 当作即时工具。',
    parameters: {
      type: 'object',
      properties: {
        action: { type: 'string', enum: ['current', 'project', 'resume', 'batch', 'reference', 'fork'] },
        ...workFields,
        skill_hint: {type: 'string', maxLength: 256, description: '仅当前新工作有同级 Skill 候选且能从用户意图明确区分时，原样填写候选调用名，否则省略。'},
        workspace: workspaceSelector,
        shared_prefix: { type: 'string', maxLength: 4096, description: '仅 batch：原文开头的共同引导语（包括冒号前的交办说明）和明确适用于所有独立项的共同约束，逐字引用。没有则省略。' },
        shared_suffix: { type: 'string', maxLength: 4096, description: '仅 batch：原文末尾明确适用于所有独立项的共同约束，逐字引用。不要漏掉或只给最后一项。没有则省略。' },
        operations: {
          type: 'array', minItems: 2, maxItems: 12,
          description: '只在 batch 时使用。按原文顺序逐字切分，连同条件、限制和连接词，不遗漏、不重叠。共同约束用 shared_prefix、shared_suffix，不在 fragment 重复。用户要求分任务且后项使用前项文字结果时必须拆分，用 depends_on 标记依赖；要求整体执行则不拆。控制动作明确但对象不明时仍用 task_control，填写 operation 并留空 target，由用户选择。动作或依赖不明的项用 ambiguous，仅填写必填字段，不填文件交付或操作参数。',
          items: { type: 'object', additionalProperties: false, required: ['kind', 'fragment', 'target', 'resource_quotes'], properties: {
            attachment_indices: {type: 'array', maxItems: 16, uniqueItems: true,
              items: {type: 'integer', minimum: 1, maximum: 16},
              description: '本轮有附件且拆分任务时，每项只填该项要使用的附件序号（按本轮材料顺序从1开始）。共享材料在需要的各项分别列出。不需要附件填 []，不要按整批转发。'},
            resource_quotes: { type: 'array', maxItems: 12, items: {type: 'string', minLength: 1, maxLength: 4096},
              description: '每项必填。新任务要读写或使用本轮指定的具体资源时，列出实际资源名称原文，路径必须完整。仅使用前置回复或等待前置完成时，只填本项直接读写的资源，不填上游文件名或回复描述。确实要操作其他分项中的同一资源才回填所指资源的完整原文，不填代词，系统将核对本项能否独立定位。只用于核对，不会传给执行者。其他操作或未指定资源时填空数组。' },
            kind: { type: 'string', enum: ['new_task', 'task_append', 'task_control', 'task_query', 'reference', 'fork', 'ambiguous'] },
            ...workFields,
            depends_on: {type: 'array', minItems: 1, maxItems: 11, uniqueItems: true,
              items: {type: 'integer', minimum: 1, maximum: 12},
              description: '仅 new_task 明确要求等待或使用本批其他新任务的文字结果时必填。前置任务同时交付文件也可以依赖其回复，不会授予文件读取权限。填前置项在 operations 的序号（从1开始，不是任务编号），如第三项使用前两项则填 [1,2]。循环依赖也如实标记，由系统拒绝。独立项省略。'},
            workspace: workspaceSelector,
            fragment: { type: 'string', minLength: 1 },
            target: { type: 'string', maxLength: 4096, description: '新工作填项目或留空表示当前目录；其他逐字摘录片段中的任务编号、名称或主题，不从历史补编号，无明确指代留空。' },
            operation: { type: 'string', enum: ['pause', 'resume', 'retry', 'cancel', 'update', 'pin', 'expand', 'collapse', 'deny_tool', 'priority_high', 'priority_normal', 'priority_low', 'inspect', 'summarize'], description: '仅 task_control 和 task_query 必填；其他类型必须省略。补充和修改原任务用 task_append，不附加 operation。' },
          } },
        },
        target: { type: 'string', maxLength: 4096, description: '跨项目时逐字引用用户本轮给出的项目短名或路径。当前目录用空字符串。resume、reference、fork 逐字摘录本轮明确引用的 #编号、任务名或主题片段，不填目录，不从历史推断编号。' },
        progress: { type: 'boolean', description: '用户交办的是项目进度跟进或续办该进度会话时设为 true。' },
      },
      required: ['action', 'target'], additionalProperties: false,
    },
    exposure: 'model-only',
    defaultActive: true,
    promptSnippet: '仅在用户明确交办持久工作时使用',
    async execute(_id, args, _signal, _update, ctx) {
      // 只在本轮 Pi 内提示一次逐字摘录错误。最终可见范围和任务归属仍由后端校验。
      const items = args.operations ?? [args];
      if (splitCorrection || (args.action === 'batch' && args.operations && Number.isSafeInteger(inputChars) && inputChars > 0)) {
        const scope = {...args, shared_prefix: undefined, shared_suffix: undefined,
          operations: args.operations?.map(item => ({...item, fragment: undefined}))};
        if (splitCorrection && !isDeepStrictEqual(splitCorrection, scope)) {
          return {content: [{type: 'text', text: '拆分修正改变了操作范围，未派发。'}], details: {}, isError: true, terminate: true};
        }
        const entry = ctx.sessionManager.getBranch().findLast(e => e.type === 'message' && e.message.role === 'user');
        if (args.operations && entry?.type === 'message' && entry.message.role === 'user') {
          const content = entry.message.content;
          const text = typeof content === 'string' ? content : content.map(p => p.type === 'text' ? p.text : '').join('\n');
          const input = Array.from(text).slice(-inputChars).join('');
          if (!coversInput(input, args.operations, args.shared_prefix, args.shared_suffix) && !splitCorrection && !correctionScope) {
            splitCorrection = scope;
            return requestRevision('尚未派发。分项未逐字覆盖本轮用户原文。请重新调用 delegate_work，只修正 shared_prefix、fragment 和 shared_suffix。开头引导语、连接词、空格、编号和末尾限制都要原样保留，其他字段不变。');
          }
        }
      }
      const ordinaryAppend = (item: typeof items[number]) =>
        ('kind' in item ? item.kind === 'task_append' : args.action === 'resume') && !item.fresh_context;
      const quotes = items.flatMap(item => item.context_quotes ?? []);
      if (quotes.length || correctionScope) {
        const scope = {...args, operations: undefined, context_quotes: undefined,
          items: items.map(item => ({...item, context_quotes: !ordinaryAppend(item) && !!item.context_quotes?.length}))};
        if (correctionScope && !isDeepStrictEqual(correctionScope, scope)) {
          return {content: [{type: 'text', text: '材料修正改变了任务范围，未派发。'}], details: {}, isError: true, terminate: true};
        }
        // 普通续办由原 Worker 持有上下文，不能接受模型另带的材料或隐式改成重建。
        if (items.some(item => ordinaryAppend(item) && item.context_quotes?.length)) {
          if (correctionScope || splitCorrection) {
            return {content: [{type: 'text', text: '续办材料仍不符合要求，未派发。'}], details: {}, isError: true, terminate: true};
          }
          correctionScope = scope;
          return requestRevision('尚未派发。普通续办不接收 context_quotes。请仅删除普通续办项的该字段并重新提交，保持目标、原文和其他参数不变。若用户要求排除旧材料，请先澄清，不得取消材料限制。');
        }
        if (!correctionScope && !splitCorrection) {
          const entry = ctx.sessionManager.getBranch().findLast(e => e.type === 'message' && e.message.role === 'user');
          if (entry?.type === 'message' && entry.message.role === 'user') {
            const content = entry.message.content;
            const text = typeof content === 'string' ? content : content.map(p => p.type === 'text' ? p.text : '').join('\n');
            if (quotes.some(q => !text.includes(q) && !text.includes(JSON.stringify(q).slice(1, -1)))) {
              correctionScope = scope;
              return requestRevision('尚未派发。context_quotes 含非原文，请仅修正摘录，逐段照抄用户原话，保留数字、标点及空格，不要拼接或改写。不能核对时请用户补充，不得取消材料限制。');
            }
          }
        }
      }
      return { content: [{ type: 'text', text: '已将任务去向交给 Outpost 核对。' }], details: args, terminate: true };
    },
  });
  pi.registerTool({
    name: 'manage_work',
    label: '查看或管理工作',
    description: '只用于已有工作的查询、展示和执行控制。查找已交付的文件、查看最后成果只单独调用 inspect，由系统核对交付版本，不要通过 bash 或 read 猜测路径。回退到历史版本属于修改而非查询状态。要求改动内容或交付形式时不要调用本工具定位，直接用 delegate_work(action=resume)。查进度、状态、依赖或多个任务的情况用 inspect；只汇总已完成成果时用 summarize 并指定 state=completed。调整已有任务的调度顺序、加急、降低或恢复普通优先级，分别用 priority_high（优先办理）、priority_low（可以晚点做）、priority_normal（恢复普通）。不改变内容，不是置顶或暂停。固定展示用 pin，展开或取消固定用 expand，收起已完成工作用 collapse。展示操作不会续办、暂停或归档任务。明确拒绝某项工具首次授权用 deny_tool，不取消任务；询问待授权事项用 inspect。恢复暂停任务用 operation=resume；用户明确要求重试、按原要求重做或重新执行时用 operation=retry，包括已完成或已取消的任务。两者不追加新输入。变更要求时改用 delegate_work 的 resume。它不会直接执行暂停、继续、重试、取消、补充或切换；Outpost 会先定位工作并要求用户确认。普通聊天和新建持久工作不要调用。单项点名或给出编号时，target 必须逐字保留本轮名称或编号，同名也不留空、不猜编号。一次查询多个不同主题，或同时查编号和另一项工作，必须用 topics 分别列出编号和主题，target 留空；点名多个主题时 scope=latest 分别取各主题最新一项。未逐项点名而问最近几项时必须填写 recent_count；同时问不同状态时用 inspect 并省略 state。多个候选只调用一次。与其他工作混合时改用一次 delegate_work 的 batch。',
    parameters: {
      type: 'object',
      properties: {
        operation: { type: 'string', enum: ['inspect', 'summarize', 'pause', 'resume', 'retry', 'cancel', 'update', 'focus', 'approve', 'pin', 'expand', 'collapse', 'deny_tool', 'priority_high', 'priority_normal', 'priority_low'] },
        workspace: workspaceSelector,
        target: { type: 'string', maxLength: 4096, description: '单个编号用 #数字，查询多个编号或使用 topics 时留空。单主题即使有指代词，也必须逐字摘录主题的连续片段。不要包含泛称、引号或动作。只有完全没有主题或编号时才按范围筛选。' },
        topics: { type: 'array', minItems: 2, maxItems: 8, items: { type: 'string', minLength: 1, maxLength: 100 }, description: '仅 inspect、summarize 多主题或编号与主题混查时必填。混查时每个编号写成单独的 #数字，其余逐项摘录本轮原文中最有辨识度的连续关键词，不要带通用类别词、动作或指代，不补写历史词。多个编号无需填写。' },
        scope: { type: 'string', enum: ['all', 'focused', 'previous', 'latest'], description: '当前 focused、上一个焦点 previous、最近单项 latest。多主题默认每个主题最近一项，只有明确要求全部历史才用 all。未指定主题和范围时列出全部。' },
        state: { type: 'string', enum: ['active', 'attention', 'paused', 'completed', 'failed', 'blocked', 'running', 'cancelled'], description: '查询待处理、需要用户介入的工作时用 attention（含待审批和受阻），不要省略。active 表示所有未结束的工作。' },
        recent_count: { type: 'integer', minimum: 1, maximum: 8, description: '只用于 inspect 或 summarize 查询最近 N 项，数量未指定的最近几项用 5。省略 scope，不与 topics 同用。' },
        days_ago: { type: 'integer', minimum: 0, maximum: 36500, description: '按本地更新日期筛选，今天为 0，昨天为 1。没有时间约束则省略。' },
      },
      required: ['operation', 'target'], additionalProperties: false,
    },
    exposure: 'model-only',
    defaultActive: true,
    promptSnippet: '仅在用户查看或管理已有工作时使用',
    async execute(_id, args) {
      return { content: [{ type: 'text', text: '已将工作进展请求交给 Outpost 核对。' }], details: { action: 'manage_work', ...args }, terminate: true };
    },
  });
  const all = Object.entries(JSON.parse(process.env.PERSONAL_AI_CLIENT_CONTROLS ?? '{}'));
  const inbox = Object.fromEntries(all.filter(([key]) => key.startsWith('inbox.')));
  const versions = all.filter(([key]) => key.startsWith('draft.')).map(([key]) => key.slice(6));
  const controls = Object.fromEntries(all.filter(([key]) => !key.startsWith('inbox.') && !key.startsWith('draft.')));
  if (versions.length) pi.registerTool({
    name: 'draft_version', label: '使用已有稿件', exposure: 'model-only', defaultActive: true,
    description: '用户指定已有稿件时按最终目的选择：revise 从指定版本改写，view 只看原文，save 另存，others 列出其他稿件。改写无需先查看，本机会读取选定底稿。',
    parameters: {type: 'object', additionalProperties: false, required: ['operation'], properties: {
      operation: {type: 'string', enum: versions},
      quote: {type: 'string', minLength: 1, maxLength: 64, description: '除 others 外必填，只逐字引用本轮版本称呼，如“初稿”。'},
    }},
    async execute(_id, {operation, quote}) {
      return {content: [{type: 'text', text: '已交给本机核对稿件。'}],
              details: {action: 'client_control', target: 'draft.' + operation, quote}, terminate: true};
    },
  });
  if (Object.keys(inbox).length) pi.registerTool({
    name: 'inbox', label: '收件箱材料', exposure: 'model-only', defaultActive: true,
    description: '用户明确要求查找、选择、留存或处理收件箱材料时使用。仅提案，不执行。说明、否定和讨论不调用。' + JSON.stringify(inbox),
    parameters: {type: 'object', additionalProperties: false, required: ['target', 'source'], properties: {
      target: {type: 'string', enum: Object.keys(inbox)},
      source: {type: 'string', enum: ['search', 'shown'], description: 'search 按本轮原文查找；shown 引用刚展示的清单或附件。'},
      positions: {type: 'array', maxItems: 16, uniqueItems: true, items: {type: 'integer', minimum: 1, maximum: 100}, description: '仅 shown：按指定顺序填写清单序号，从 1 开始，不猜编号。'},
      together: {type: 'boolean', description: '用户明确选择多份材料一起操作时为真。'},
    }},
    async execute(_id, {target, ...materials}) {
      return {content: [{type: 'text', text: '已交给本机核对材料。'}], details: {action: 'client_control', target, materials}, terminate: true};
    },
  });
  if (Object.keys(controls).length) pi.registerTool({
    name: 'client_control', label: '本机控制', exposure: 'model-only', defaultActive: true,
    description: '仅当用户明确请求以下本机操作时选择。仅返回提案，不执行、不代表授权。说明、否定和讨论不调用。' + JSON.stringify(controls),
    parameters: {type: 'object', properties: {target: {type: 'string', enum: Object.keys(controls)},
                 reference: {type: 'integer', minimum: 1, description: '仅填写本轮明确指定的记录、话题、文件申请、记忆、计划编号或额度次数。'},
                 next_topic: {type: 'string', minLength: 1, maxLength: 64, description: '仅在用户要求搁置或结束当前聊天话题并切换时，逐字摘录下一话题标题。'},
                 quote: {type: 'string', minLength: 1, maxLength: 2000, description: '仅在需要标题、查找词、更正内容、记忆正文或新时间时逐字引用用户本轮连续原文，不含命令和编号。保存记忆必须保留完整范围和期限。'}},
                 required: ['target'], additionalProperties: false},
    async execute(_id, args) {
      return {content: [{type: 'text', text: '已交给本机核对。'}], details: {action: 'client_control', ...args}, terminate: true};
    },
  });
}
