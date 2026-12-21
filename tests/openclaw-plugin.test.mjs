import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import plugin from "../src/strathive/coordination/plugin/index.js";

test("only the owner's assistant session can delegate, and desk tools require the owner in the dedicated group", async t => {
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
  const before = hooks.before_tool_call;
  assert.equal(before({toolName:"exec"}, direct).block, true);
  assert.equal(before({toolName:"exec"}, {...direct, requester:{senderId:"ou_a",channel:"feishu"}}), undefined);
  for (const ctx of [direct, {...owner, requesterSenderId:"stranger"}, {...owner, messageChannel:"telegram"},
      {...owner, inputProvenance:{kind:"inter_session",sourceTool:"sessions_send"}},
      {...owner, inputProvenance:{kind:"internal_system"}}]) {
    assert.equal(tools.strathive_host(ctx), null);
    assert.equal(tools.strathive_call(ctx), null);
  }
  const manager = {agentId, sessionKey:"agent:"+agentId+":feishu:group:oc_b"};
  const send = params => before({toolName:"sessions_send",params}, manager);
  assert.equal(send({sessionKey:direct.sessionKey}), undefined);
  assert.equal(send({sessionKey:"agent:main:main"}).block, true);
  assert.equal(send({agentId:"main", label:"other"}).block, true);
  assert.equal(send({sessionKey:"agent:data:feishu:group:oc_data"}), undefined);
  assert.ok(tools.strathive_host(owner));
  assert.ok(tools.strathive_call(manager));
  assert.ok(tools.strathive_call({...manager,sessionKey:"agent:"+agentId+":cron:daily:run:42"}));
  assert.equal(tools.strathive_call({...manager,backgroundRun:{}}),null);
  assert.equal(tools.strathive_host(manager), null);
  assert.equal(tools.strathive_host({...owner,backgroundRun:{}}), null);
  assert.equal(tools.strathive_call({...owner,sessionKey:"agent:main:main"}), null);
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url, "http://127.0.0.1:8644/bridge");
    assert.equal(opts.headers.Authorization, "Bearer test");
    calls.push(JSON.parse(opts.body));
    return {json: async () => ({result:"已记录"})};
  });
  const registration = {op:"register", strategy:5, mode:"managed", model:"openai/demo",
    runtime:"codex", thinking:"high", display_name:"自由探索经理"};
  const unsupported = await tools.strathive_host(owner).execute("register", {...registration,thinking:"adaptive"});
  assert.equal(unsupported.details.error,"invalid_thinking");
  assert.equal(calls.length,0);
  await tools.strathive_host(owner).execute("register", registration);
  assert.deepEqual(calls.pop(), {...registration, session:owner.sessionKey, agent:owner.agentId, sender:"ou_a"});
  await tools.strathive_call(owner).execute("list",{tool:"tools/list",args:"{}"});
  assert.equal(calls.pop().sender,"ou_a");
  const desk = {agentId:"instruction",sessionKey:"agent:instruction:feishu:group:oc_d"};
  assert.equal(tools.desk_context,undefined);
  assert.equal(tools.trade_record(owner),null);
  assert.equal(tools.trade_record({...desk,backgroundRun:{}}),null);
  assert.equal(tools.trade_record({...desk,requesterSenderId:"stranger"}),null);
  const run = {...desk,requesterSenderId:"ou_a"};
  assert.equal(tools.trade_record({...run,backgroundRun:{}}),null);
  assert.equal(tools.trade_record({...run,sessionKey:manager.sessionKey}),null);
  assert.equal(tools.trade_record({...desk,runId:"unverified"}),null);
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
