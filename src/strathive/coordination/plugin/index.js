import {randomUUID} from "node:crypto";
import {readFileSync} from "node:fs";
import {join} from "node:path";

const output = result => ({content: [{type:"text", text:JSON.stringify(result)}], details:result});
const schema = (properties, required) => ({type:"object", additionalProperties:false, properties, required});
const str = {type:"string"};

const integer = {type:"integer", minimum:1};
const change = {side:{type:"string",enum:["buy","sell"]}, security:str, quantity:integer,
  price:{type:["string","number"],description:"实际成交价，如 0.678"}, reason:str,note:str,
  effective_at:{type:"string",description:"实际成交时间，ISO 8601 北京时间。未说时间可省略。"},
  overrides:schema({commission:str,transfer_fee:str,stamp_duty:str},[])};
const fill = {...change, strategy_id:integer, instruction_id:integer, external_source:str, external_trade_id:str,
  distinct_fill:{type:"boolean",description:"收到完全相同的成交提醒，结合上下文确认是独立另一笔时传 true。只重新提交该笔。"},
  finish_reason:{type:"string",description:"仅本人明确要求结束剩余指令时使用"}};
const strategy = {strategy_id:integer};
const deskTools = [
  ["strategy_query","查询可用策略和编号，查全部传 {}，查单个传 {strategy_id:1}。",schema(strategy,[])],
  ["security_lookup","按代码或名称查询证券。",schema({query:str},["query"])],
  ["position_query","查询策略的资金及持仓，如 {strategy_id:1}。",schema(strategy,["strategy_id"])],
  ["instruction_query","查询指令，传 {instruction_id:28} 或 {strategy_id:1}。",schema({...strategy,instruction_id:integer},[])],
  ["trade_query","按策略、指令或成交编号查成交，三选一。策略查询可按证券和日期筛选。",
    schema({...strategy,instruction_id:integer,trade_id:integer,security:str,date:str},[])],
  ["trade_record","仅记本人实际成交。单笔直接填字段，多笔只填 trades。指令成交提供指令号、数量和价格。人工成交还要策略号、证券和方向。逐笔检查结果。",
    schema({...fill,trades:{type:"array",items:schema(fill,[])}},[])],
  ["trade_correct","仅修改指定成交的错误字段。可以更正指令关联，传 null 解除关联。",
    schema({trade_id:integer,changes:schema({...change,instruction_id:{type:["integer","null"],minimum:1}},[]),reason:str},["trade_id","changes"])],
  ["trade_void","作废本人明确要求撤销的成交，目标不清时先查询或澄清。",
    schema({trade_id:integer,reason:str},["trade_id"])],
  ["instruction_feedback","不执行或结束剩余用 stop，备注用 note。",
    schema({instruction_id:integer,action:{type:"string",enum:["stop","note"]},reason:str},["instruction_id","action"])],
  ["pending_fill_query","查询账户待归属回单。",schema({account_id:integer},["account_id"])],
  ["pending_fill_receive","仅登记无法归属的真实回单。",schema({account_id:integer,source:str,reason:str,
    payload:schema({security:str,count:integer,price:str,side:change.side,effective_at:str},["security","count","price","side","effective_at"]),
    candidate_strategy_id:integer,external_trade_id:str},["account_id","source","reason","payload"])],
  ["pending_fill_resolve","核对账户回单后认领。",schema({fact_id:integer,...strategy,trade_id:integer},["fact_id","strategy_id"])]
];

export default {
  id: "strathive-bridge",
  name: "StratHive",
  register(api) {
    const {directory, port, owner, chat} = api.pluginConfig;
    const manager = /^sh-[a-f0-9]{12}-\d+$/;
    const direct = "agent:main:feishu:direct:" + owner;
    const desk = "agent:instruction:feishu:group:" + chat;
    const fromOwner = (sender, channel) => (!channel || channel === "feishu") &&
      [owner, "feishu:" + owner].includes(sender);
    const ownerTurn = ctx => !ctx.backgroundRun && fromOwner(ctx.requesterSenderId, ctx.messageChannel) &&
      (!ctx.inputProvenance || ctx.inputProvenance.kind === "external_user");
    const assistant = ctx => ctx.agentId === "main" && ctx.sessionKey === direct && ownerTurn(ctx);

    // An internal follow-up can share the owner's DM. Keep native tools (including exec
    // in admin mode) out of unattributed turns as well as the two Bridge tools below.
    api.on("before_tool_call", (event, ctx) => {
      // OpenClaw's send list grants an agent, not a particular session on that agent.
      if (manager.test(ctx.agentId) && event.toolName === "sessions_send") {
        const {sessionKey, agentId} = event.params;
        if ((agentId === "main" || /^agent:main:/i.test(sessionKey)) && sessionKey !== direct) {
          return {block:true, blockReason:"请使用 TOOLS.md 指定的助理会话。"};
        }
      }
      if (ctx.agentId === "main" && ctx.sessionKey === direct &&
          !fromOwner(ctx.requester?.senderId, ctx.requester?.channel)) {
        return {block:true, blockReason:"内部协作只能答复来源方，操作请由本人在飞书私聊发起。"};
      }
    });

    async function post(payload, timeout=90000) {
      const secret = readFileSync(join(directory, "bridge.token"), "utf8").trim();
      const res = await fetch("http://127.0.0.1:" + port + "/bridge", {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(timeout),
        headers: {"Content-Type":"application/json", Authorization:"Bearer " + secret},
        body: JSON.stringify(payload)
      });
      return res.json();
    }

    for (const [name, description, parameters] of deskTools) {
      api.registerTool(ctx => {
        if (ctx.agentId !== "instruction" || ctx.sessionKey !== desk || !ownerTurn(ctx)) return null;
        return {name, label:description, description, parameters,
          async execute(id, fields) {
            try {
              // Namespace the tool call ID only for transport retries. It is not a conversation key.
              const invocation = JSON.stringify([ctx.runId, id || randomUUID()]);
              const data = await post({op:"desk",session:desk,agent:"instruction",invocation,sender:owner,tool:name,fields});
              return output(data.result ?? data);
            } catch {
              return output({status:"unknown",message:"中台暂无回执，请先核对成交，不要另起一笔。"});
            }
          }};
      }, {name, optional:true});
    }

    api.registerTool(ctx => {
      const session = ctx.sessionKey;
      const agent = ctx.agentId;
      if (ctx.backgroundRun || !session || !(assistant(ctx) ||
          manager.test(agent) && session.startsWith("agent:" + agent + ":"))) return null;
      return {
        name:"strathive_call", label:"StratHive",
        description:"调用授权的业务工具。tool 填工具名，args 填 JSON 对象字符串。tools/list 传 {} 列出工具，传 name 查参数结构。写入须使用稳定的 request_id。",
        parameters:schema({tool:str,args:str},["tool","args"]),
        async execute(id, {tool,args}) {
          return output(await post({op:"call",session,agent,tool,args:JSON.parse(args),
            ...(agent === "main" ? {sender:owner} : {})}));
        }
      };
    }, {name:"strathive_call", optional:true});

    api.registerTool(ctx => {
      if (!assistant(ctx)) return null;
      return {
        name:"strathive_host", label:"投资经理托管",
        description:"list 查看登记，register 为已有策略配置 managed 或 external。托管时可选 model (provider/model)、runtime (经理专属运行时)、thinking (推理强度)、display_name (显示名)。首次自动问候，核实未送达后才能 retry_welcome。route 获取 sessions_send 的内部会话键。mention 设置托管经理群是否必须 @：require_mention=false 时本人在该群直接发言即可，默认 true。",
        parameters:schema({op:{type:"string",enum:["list","register","route","mention","retry_welcome"]},
          strategy:{type:"integer", minimum:1}, mode:{type:"string", enum:["managed","external"]},
          model:str, runtime:{type:"string",enum:["openclaw","codex","claude-cli"]},
          thinking:str, display_name:str, require_mention:{type:"boolean"}}, ["op"]),
        async execute(id, {op,strategy,mode,model,runtime,thinking,display_name,require_mention}) {
          if (op === "register" && thinking && model && runtime) {
            const [provider,...rest] = model.split("/");
            const policy = api.runtime.agent.resolveThinkingPolicy({provider, model:rest.join("/"), agentRuntime:runtime});
            const allowed = policy.levels.map(level => level.id);
            if (!allowed.includes(thinking)) return output({error:"invalid_thinking", allowed});
          }
          return output(await post({op,strategy,mode,model,runtime,thinking,display_name,require_mention,session:direct,agent:"main",sender:owner}));
        }
      };
    }, {name:"strathive_host", optional:true});
  }
};
