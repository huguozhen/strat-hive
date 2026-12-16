import {readFileSync} from "node:fs";
import {join} from "node:path";

const output = result => ({content: [{type:"text", text:JSON.stringify(result)}], details:result});
const schema = (properties, required) => ({type:"object", additionalProperties:false, properties, required});
const str = {type:"string"};

const integer = {type:"integer", minimum:1};
const flag = {type:"boolean"};
const change = {side:{type:"string",enum:["buy","sell"]}, security:str, quantity:integer,
  price:{type:"string",description:"实际成交价，如 0.678"}, reason:str,note:str,
  effective_at:{type:"string",description:"实际成交时间，ISO 8601 北京时间。未说时间可省略。"},
  overrides:schema({commission:str,transfer_fee:str,stamp_duty:str},[])};
const fill = {...change, strategy_id:integer, instruction_id:integer, external_source:str, external_trade_id:str,
  another:{type:"boolean",description:"仅本人明确说明另有相同一笔成交时使用"},
  finish_reason:{type:"string",description:"仅本人明确要求结束剩余指令时使用"}};
const strategy = {strategy_id:integer};
const deskTools = [
  ["desk_context","首先用空参数核对当前消息、引用、卡片意图和已有操作。仅在提示多条消息时传本轮原文 source_text。",schema({source_text:str},[])],
  ["strategy_query","查询可用策略和编号，查全部传 {}，查单个传 {strategy_id:1}。",schema(strategy,[])],
  ["security_lookup","按代码或名称查询证券。",schema({query:str},["query"])],
  ["position_query","查询策略的资金及持仓，如 {strategy_id:1}。",schema(strategy,["strategy_id"])],
  ["instruction_query","查询指令，传 {instruction_id:28} 或 {strategy_id:1}。",schema({...strategy,instruction_id:integer},[])],
  ["trade_query","按策略、指令或成交编号查成交，三选一。策略查询可按证券和日期筛选。",
    schema({...strategy,instruction_id:integer,trade_id:integer,security:str,date:str},[])],
  ["trade_record","仅记本人实际成交。单笔直接填字段，多笔只填 trades。指令成交提供指令号、数量和价格。人工成交还要策略号、证券和方向。逐笔检查结果。",
    schema({...fill,trades:{type:"array",items:schema(fill,[])}},[])],
  ["trade_correct","仅修改指定成交的错误字段。需确认时等本人下一条消息明确同意。",
    schema({trade_id:integer,changes:schema(change,[]),reason:str,confirm:flag},["trade_id"])],
  ["trade_void","先预览作废影响，等本人下一条消息确认后再传 confirm=true。",
    schema({trade_id:integer,reason:str,confirm:flag},["trade_id"])],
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
    const direct = "agent:main:feishu:direct:" + owner;
    const desk = "agent:instruction:feishu:group:" + chat;
    async function post(payload, timeout=90000) {
      const secret = readFileSync(join(directory, "bridge.token"), "utf8").trim();
      const res = await fetch("http://127.0.0.1:" + port + "/bridge", {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(timeout),
        headers: {"Content-Type":"application/json", Authorization:"Bearer " + secret},
        body: JSON.stringify(payload)
      });
      return res.json();
    }

    api.on("before_dispatch", async (event, ctx) => {
      if ((ctx.sessionKey ?? event.sessionKey) !== desk) return;
      const sender = ctx.senderId ?? event.senderId;
      if (sender !== owner && sender !== "feishu:" + owner) return {handled:true};
      const message = ctx.messageId ?? event.messageId;
      try {
        const data = await post({op:"reply", session:desk, sender:owner, message,
          parent:ctx.replyToIdFull ?? event.replyToIdFull ?? ctx.replyToId ?? event.replyToId,
          ...(message?.startsWith("card-action-") ? {actionText:event.content} : {})});
        if (data.result?.dispatch) return;
        if (data.result?.duplicate) return {handled:true};
        return {handled:true, text:data.message ?? "处理未确认，请核对记录。"};
      } catch {
        return {handled:true, text:"未取得中台回执，请核对账本，勿重复提交。"};
      }
    });

    for (const [name, description, parameters] of deskTools) {
      api.registerTool(ctx => {
        if (ctx.agentId !== "instruction" || ctx.sessionKey !== desk || ctx.backgroundRun ||
            !ctx.runId || ![owner,"feishu:"+owner].includes(ctx.requesterSenderId)) return null;
        return {name, label:description, description, parameters,
          async execute(id, fields) {
            try {
              const data = await post({op:"desk",session:desk,agent:"instruction",run:ctx.runId,sender:owner,tool:name,fields});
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
      if (ctx.backgroundRun || !session || !(agent === "main" && session === direct ||
          /^sh-[a-f0-9]{12}-\d+$/.test(agent) && session.startsWith("agent:" + agent + ":"))) return null;
      return {
        name:"strathive_call", label:"StratHive",
        description:"调用授权的业务工具。tool 填工具名，args 填 JSON 对象字符串。tools/list 传 {} 列出工具，传 name 查参数结构。写入须使用稳定的 request_id。",
        parameters:schema({tool:str,args:str},["tool","args"]),
        async execute(id, {tool,args}) {
          return output(await post({op:"call",session,agent,tool,args:JSON.parse(args)}));
        }
      };
    }, {name:"strathive_call", optional:true});

    api.registerTool(ctx => {
      if (ctx.agentId !== "main" || ctx.sessionKey !== direct || ctx.backgroundRun) return null;
      return {
        name:"strathive_host", label:"投资经理托管",
        description:"list 查看登记，register 为已有策略配置 managed 或 external。route 获取 sessions_send 的内部会话键。mention 设置托管经理群是否必须 @：require_mention=false 时本人在该群直接发言即可，默认 true。",
        parameters:schema({op:{type:"string",enum:["list","register","route","mention"]},
          strategy:{type:"integer", minimum:1}, mode:{type:"string", enum:["managed","external"]},
          require_mention:{type:"boolean"}}, ["op"]),
        async execute(id, {op,strategy,mode,require_mention}) {
          return output(await post({op,strategy,mode,require_mention,session:direct,agent:"main"}));
        }
      };
    }, {name:"strathive_host", optional:true});
  }
};
