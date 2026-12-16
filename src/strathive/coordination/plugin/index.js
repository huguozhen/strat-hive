import {installCards} from "./cards.js";
import {readFileSync} from "node:fs";
import {join} from "node:path";

const output = result => ({content: [{type:"text", text:JSON.stringify(result)}], details:{}});
const schema = (properties, required) => ({type:"object", additionalProperties:false, properties, required});
const str = {type:"string"};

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

    if (api.logger) installCards({chat, owner, post, session:desk}, api.logger);

    api.on("before_dispatch", async (event, ctx) => {
      if ((ctx.sessionKey ?? event.sessionKey) !== desk) return;
      const sender = ctx.senderId ?? event.senderId;
      if (sender !== owner && sender !== "feishu:" + owner) return {handled:true};
      try {
        const data = await post({op:"reply", session:desk, sender:owner,
          message:ctx.messageId ?? event.messageId,
          parent:ctx.replyToIdFull ?? event.replyToIdFull ?? ctx.replyToId ?? event.replyToId});
        if (data.result?.dispatch === true) return;
        if (data.result?.sent === true || data.result?.duplicate === true) return {handled:true};
        return {handled:true, text:data.result ?? data.message ?? "处理未确认，请核对记录。"};
      } catch {
        return {handled:true, text:"未取得中台回执，请核对账本，勿重复提交。"};
      }
    });

    api.registerTool(ctx => {
      if (ctx.agentId !== "instruction" || ctx.sessionKey !== desk || ctx.backgroundRun) return null;
      return {
        name:"strathive_desk", label:"指令和成交记账",
        description:"先 inspect 核对本轮原文和指令。其他动作带回 turn。追问前用 clarify，预览用 fields 填 JSON 对象字符串。停止和备注填 reason，独立人工成交填 strategy_id, security, side, quantity, price, reason。指令成交只填实际 quantity 和 price。本人给出成交时间时用北京时间填 effective_at。未给出时省略。券商和编号可省略。人工表单可带已知字段。收到 receipt 才算成功，preview 需本人确认。查询成交按 strategy_id 或 trade_id。",
        parameters:schema({action:{type:"string",enum:["inspect","clarify","停止","备注","成交","人工成交","人工表单","查询成交","更正","作废","待归属","认领"]},
          turn:str, fields:str},["action"]),
        async execute(id, {action,turn,fields}) {
          return output(await post({op:"desk",session:desk,agent:"instruction",action,turn,
            fields:JSON.parse(fields ?? "{}")}));
        }
      };
    }, {name:"strathive_desk", optional:true});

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
