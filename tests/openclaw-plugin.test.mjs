import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import plugin from "../src/strathive/coordination/plugin/index.js";

test("session tools stay visible, only a verified owner turn forwards owner authority", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const tools = {}, calls = [], hooks = {};
  const agentId = "sh-aaaaaaaaaaaa-1";
  const registerTool = (factory, {name}) => {tools[name] = factory};
  plugin.register({pluginConfig:{directory, port:8644, owner:"ou_a", chat:"oc_d"},
    runtime:{agent:{resolveThinkingPolicy:({agentRuntime,model})=>{
      assert.equal(agentRuntime,"codex");
      assert.equal(model,"demo");
      return {levels:[{id:"high"}]};
    }}}, registerTool, on(name, fn) {hooks[name] = fn}});
  const direct = {agentId:"main", sessionKey:"agent:main:feishu:direct:ou_a"};
  const owner = {...direct,requesterSenderId:"feishu:ou_a",messageChannel:"feishu",
    inputProvenance:{kind:"external_user"}};
  // Code Mode's outer exec has no requester even in the owner's DM.
  // Only the individual StratHive factories have the trusted sender context.
  assert.equal(hooks.before_tool_call, undefined);
  for (const ctx of [direct, {...owner, requesterSenderId:"stranger"}, {...owner, messageChannel:"telegram"},
      {...owner, inputProvenance:{kind:"inter_session",sourceTool:"sessions_send"}},
      {...owner, inputProvenance:{kind:"internal_system"}}]) {
    assert.ok(tools.strathive_host(ctx));
    assert.ok(tools.strathive_call(ctx));
  }
  const manager = {agentId, sessionKey:"agent:"+agentId+":feishu:group:oc_b"};
  assert.ok(tools.strathive_host(owner));
  assert.ok(tools.strathive_call(manager));
  assert.ok(tools.strathive_call({...manager,sessionKey:"agent:"+agentId+":cron:daily:run:42"}));
  assert.ok(tools.strathive_call({...manager,backgroundRun:{}}));
  assert.equal(tools.strathive_host(manager), null);
  assert.ok(tools.strathive_host({...owner,backgroundRun:{}}));
  assert.ok(tools.strathive_call({...owner,sessionKey:"agent:main:main"}));
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url, "http://127.0.0.1:8644/bridge");
    assert.equal(opts.headers.Authorization, "Bearer test");
    calls.push(JSON.parse(opts.body));
    return {json: async () => ({result:"已记录"})};
  });
  const registration = {op:"register", strategy:5, mode:"managed", model:"openai/demo",
    runtime:"codex", thinking:"high", display_name:"自由探索经理"};
  await tools.strathive_host(owner).execute("register", {...registration,thinking:"adaptive"});
  assert.equal(calls.pop().thinking,"adaptive");
  await tools.strathive_host(owner).execute("register", registration);
  assert.deepEqual(calls.pop(), {...registration, session:owner.sessionKey, agent:owner.agentId, sender:"ou_a"});
  await tools.strathive_call(owner).execute("list",{tool:"tools/list",args:"{}"});
  assert.equal(calls.pop().sender,"ou_a");
  const desk = {agentId:"instruction",sessionKey:"agent:instruction:feishu:group:oc_d"};
  assert.equal(tools.desk_context,undefined);
  assert.equal(tools.trade_record(owner),null);
  assert.ok(tools.trade_record({...desk,backgroundRun:{}}));
  assert.ok(tools.trade_record({...desk,requesterSenderId:"stranger"}));
  const run = {...desk,requesterSenderId:"ou_a"};
  assert.ok(tools.trade_record({...run,backgroundRun:{}}));
  assert.equal(tools.trade_record({...run,sessionKey:manager.sessionKey}),null);
  assert.ok(tools.trade_record({...desk,runId:"unverified"}));
  const fields={instruction_id:28,price:"3.45",quantity:100};
  const executed = await tools.trade_record(run).execute("x",fields);
  assert.deepEqual(executed.details, JSON.parse(executed.content[0].text));
  assert.equal(executed.details,"已记录");
  assert.deepEqual(calls[0],{op:"desk",session:desk.sessionKey,agent:"instruction",
    invocation:calls[0].invocation,sender:"ou_a",tool:"trade_record",fields});
  assert.ok(calls[0].invocation);
  await tools.trade_record(run).execute("x",fields);
  await tools.trade_record(run).execute("y",fields);
  assert.equal(calls[0].invocation,calls[1].invocation);
  assert.notEqual(calls[1].invocation,calls[2].invocation);
  assert.equal(tools.strathive_desk,undefined);
  assert.equal(tools.trade_record(manager),null);
  for (const [tool,ctx,args] of [["strathive_call",manager,{tool:"trade_query",args:"{}"}],
      ["strathive_host",owner,{op:"list"}],["strategy_query",run,{}]]) {
    const result = await tools[tool](ctx).execute("id",args);
    assert.deepEqual(result.details, JSON.parse(result.content[0].text));
  }
});

test("Code Mode gets structured results and can resolve a warning without a new message", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const config = {directory,port:8644,owner:"owner",chat:"oc_group"};
  const ctx = {sessionKey:"agent:instruction:feishu:group:oc_group",agentId:"instruction",
    runId:"r",requesterSenderId:"feishu:owner"};
  const tools = {};
  plugin.register({pluginConfig:config,on(){},registerTool(factory,{name}){tools[name]=factory}});
  const manifest = JSON.parse(readFileSync(new URL("../src/strathive/coordination/plugin/openclaw.plugin.json",import.meta.url)));
  assert.deepEqual(Object.keys(tools).sort(), manifest.contracts.tools.sort());
  const replies = [{result:{recorded:1,results:[
    {status:"recorded",trade_id:1},{status:"warning",warning:"possible_duplicate",trade_ids:[1]}]}},
    {result:{status:"recorded",trade_id:2}}, {error:"not_found",message:"核对编号"}];
  const calls = [];
  t.mock.method(globalThis, "fetch", async (_,opts) => {
    calls.push(JSON.parse(opts.body));
    return {json:async()=>replies.shift()};
  });
  const trade={instruction_id:1,price:3.42,quantity:100};
  const fields = {trades:[trade,trade]};
  const out = await tools.trade_record(ctx).execute("first",fields);
  assert.deepEqual(calls[0].fields,fields);
  assert.equal(out.details.recorded,1);
  assert.deepEqual(out.details.results[1].trade_ids,[1]);
  const again=await tools.trade_record(ctx).execute("second",{...trade,distinct_fill:true});
  assert.equal(again.details.trade_id,2);
  assert.notEqual(calls[0].invocation,calls[1].invocation);
  const error = await tools.trade_query(ctx).execute("id",{trade_id:7});
  assert.deepEqual(error.details,{error:"not_found",message:"核对编号"});
  assert.deepEqual(JSON.parse(error.content[0].text),error.details);
});

test("daily summary and broker feedback stay on the instruction desk", () => {
  const tools = {};
  plugin.register({pluginConfig:{owner:"owner",chat:"oc_group"},
    registerTool(factory,{name}){tools[name]=factory}});
  const ctx = {sessionKey:"agent:instruction:feishu:group:oc_group", agentId:"instruction",
    requesterSenderId:"feishu:owner"};
  assert.equal(tools.instruction_query(ctx).parameters.properties.today_unfinished.type,"boolean");
  const fields=tools.instruction_feedback(ctx).parameters.properties;
  assert.ok(fields.action.enum.includes("cleared") && fields.action.enum.includes("cancelling"));
  assert.equal(fields.seen.type,"string");
  assert.equal(tools.trade_record(ctx).parameters.properties.use_remaining.type,"boolean");
  assert.equal(tools.instruction_feedback({...ctx,agentId:"main"}),null);
  assert.ok(tools.strathive_call(ctx));
});

test("advisor role and user provenance survive the plugin, internal sessions do not assert a sender", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true, force:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const tools = {}, calls = [];
  plugin.register({pluginConfig:{directory,port:8644,owner:"ou_owner",chat:"desk"},
    registerTool(factory,{name}){tools[name] = factory}});
  t.mock.method(globalThis, "fetch", async (_, opts) => {
    calls.push(JSON.parse(opts.body));
    return {json:async()=>({result:"ok"})};
  });
  const base = {requesterSenderId:"ou_owner",messageChannel:"feishu",inputProvenance:{kind:"external_user"}};
  const main = {...base,agentId:"main",sessionKey:"agent:main:feishu:direct:ou_owner"};
  const agentId = "sh-aaaaaaaaaaaa-7";
  const ctx = {...base,agentId,sessionKey:"agent:"+agentId+":feishu:group:oc_7"};
  await tools.strathive_host(main).execute("r",{op:"register",strategy:7,role:"advisor",mode:"managed"});
  assert.equal(calls.pop().role,"advisor");
  await tools.strathive_host(main).execute("d",{op:"dismiss",strategy:7,expected_agent:agentId});
  assert.equal(calls.pop().expected_agent,agentId);
  const command = {tool:"owner_confirm",args:JSON.stringify({code:"123"})};
  await tools.strathive_call(ctx).execute("auth",command);
  assert.equal(calls.pop().sender,"ou_owner");
  for(const change of [{inputProvenance:{kind:"internal_system"}},{requesterSenderId:"other"}]){
    await tools.strathive_call({...ctx,...change}).execute("denied",command);
    assert.equal(calls.pop().sender,undefined);
  }
  assert.equal(tools.strathive_host(ctx),null);
  assert.equal(tools.trade_record({...main,agentId:"instruction",sessionKey:"agent:instruction:feishu:group:desk"})
    .parameters.properties.intent_revision.type,"integer");
});

test("only Feishu inbound metadata can attest an owner reply", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true, force:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const calls = [], hooks = {};
  plugin.register({pluginConfig:{directory,port:8644,owner:"ou_owner",chat:"desk"},
    registerTool(){}, on(name,fn){hooks[name]=fn}});
  t.mock.method(globalThis, "fetch", async (_, opts) => {
    calls.push(JSON.parse(opts.body));
    return {json:async()=>({result:null})};
  });
  const ctx = {channelId:"feishu"};
  const event = {sessionKey:"agent:sh-aaaaaaaaaaaa-7:feishu:group:oc_chat",
    senderId:"ou_owner",content:"确认  F123456789",messageId:"om_reply",timestamp:123,replyToId:"om_ticket"};
  for (const change of [{senderId:"ou_other"},{sessionKey:"agent:instruction:feishu:group:desk"},
      {sessionKey:"agent:sh-aaaaaaaaaaaa-7:cron:daily"},{messageId:"fake"},{content:"普通讨论"}]) {
    await hooks.message_received({...event,...change},ctx);
  }
  await hooks.message_received(event,{channelId:"other"});
  assert.equal(calls.length,0);
  await hooks.message_received(event,ctx);
  await hooks.message_received({...event,content:'<at user_id="ou_bot">bot</at> 确认 F123456789'},ctx);
  assert.deepEqual(calls[0],calls[1]);
  const {createHash} = await import("node:crypto");
  assert.deepEqual(calls.pop(), {op:"owner_inbound",session:event.sessionKey,sender:"ou_owner",
    message_id:"om_reply",parent:"om_ticket",at:123,
    digest:createHash("sha256").update("确认 F123456789").digest("hex")});
});

test("guests get query results and explicit denials without owner credentials", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true, force:true}));
  writeFileSync(join(directory,"bridge.token"),"test");
  const tools = {};
  plugin.register({pluginConfig:{directory,port:8644,owner:"owner",chat:"desk"},
    registerTool(factory,{name}){tools[name]=factory}});
  const agentId = "sh-aaaaaaaaaaaa-7";
  const guest = {agentId,sessionKey:"agent:"+agentId+":feishu:group:oc_f",requesterSenderId:"family"};
  const desk = {...guest,agentId:"instruction",sessionKey:"agent:instruction:feishu:group:desk"};
  const calls = [];
  t.mock.method(globalThis,"fetch",async (_,opts)=>{
    const payload=JSON.parse(opts.body);
    calls.push(payload);
    return {json:async()=>payload.tool==="account_query" ? {result:[1]} : {error:"forbidden",message:"需要归属人"}};
  });
  assert.deepEqual((await tools.strathive_call(guest).execute("r",{tool:"account_query",args:"{}"})).details.result,[1]);
  assert.equal(calls[0].read_only,true);
  const denied=await tools.trade_record(desk).execute("w",{quantity:1});
  assert.equal(denied.details.message,"需要归属人");
  assert.match(denied.content[1].text,/操作人/);
  assert.ok(calls.every(p=>!p.sender));
  const bad=await tools.strathive_call(guest).execute("bad",{tool:"trade_query",args:"["});
  assert.equal(bad.details.error,"invalid_input");
  assert.equal(calls.length,2);
});
