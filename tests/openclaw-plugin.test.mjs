import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import plugin from "../src/strathive/coordination/plugin/index.js";

test("only the owner's assistant session can delegate, and the desk claims only its own messages", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const tools = {}, calls = [];
  let hook;
  const agentId = "sh-aaaaaaaaaaaa-1";
  const registerTool = (factory, {name}) => {tools[name] = factory};
  plugin.register({pluginConfig:{directory, port:8644, owner:"ou_a", chat:"oc_d"},
    registerTool, on(name, fn){if(name==="before_dispatch") hook = fn;}});
  const owner = {agentId:"main", sessionKey:"agent:main:feishu:direct:ou_a"};
  const manager = {agentId, sessionKey:"agent:"+agentId+":feishu:group:oc_b"};
  assert.ok(tools.strathive_host(owner));
  assert.ok(tools.strathive_call(manager));
  assert.equal(tools.strathive_host(manager), null);
  assert.equal(tools.strathive_host({...owner,backgroundRun:{}}), null);
  assert.equal(tools.strathive_call({...owner,sessionKey:"agent:main:main"}), null);
  t.mock.method(globalThis, "fetch", async (url, opts) => {
    assert.equal(url, "http://127.0.0.1:8644/bridge");
    assert.equal(opts.headers.Authorization, "Bearer test");
    calls.push(JSON.parse(opts.body));
    return {json: async () => ({result:calls.length === 1 ? {dispatch:true} : "已记录"})};
  });
  const event = {senderId:"ou_a", messageId:"om_in", replyToId:"om_2", content:"untrusted"};
  const desk = {agentId:"instruction",sessionKey:"agent:instruction:feishu:group:oc_d"};
  assert.equal(await hook(event, manager), undefined);
  assert.deepEqual(await hook({...event, senderId:"other"},desk), {handled:true});
  assert.equal(await hook(event,desk), undefined);
  assert.deepEqual(calls, [{op:"reply",session:desk.sessionKey,sender:"ou_a",message:"om_in",parent:"om_2"}]);
  assert.equal(tools.trade_record(owner),null);
  assert.equal(tools.trade_record({...desk,backgroundRun:{}}),null);
  assert.equal(tools.trade_record({...desk,requesterSenderId:"stranger"}),null);
  const run = {...desk,runId:"run1",requesterSenderId:"ou_a"};
  assert.equal(tools.trade_record({...desk,runId:"unverified"}),null);
  const fields={instruction_id:28,price:"3.45",quantity:100};
  const executed = await tools.trade_record(run).execute("x",fields);
  assert.deepEqual(executed.details, JSON.parse(executed.content[0].text));
  assert.equal(executed.details,"已记录");
  assert.deepEqual(calls[1],{op:"desk",session:desk.sessionKey,agent:"instruction",run:"run1",sender:"ou_a",
    tool:"trade_record",fields});
  assert.equal(tools.strathive_desk,undefined);
  assert.equal(tools.trade_record(manager),null);
  for (const [tool,ctx,args] of [["strathive_call",manager,{tool:"trade_query",args:"{}"}],
      ["strathive_host",owner,{op:"list"}],["desk_context",run,{}]]) {
    const result = await tools[tool](ctx).execute("id",args);
    assert.deepEqual(result.details, JSON.parse(result.content[0].text));
  }
  await hook({...event,messageId:"card-action-xxx",content:"记录成交 #28 [sh:fill:abc]"},desk);
  assert.equal(calls.at(-1).actionText,"记录成交 #28 [sh:fill:abc]");
  await tools.desk_context(run).execute("id",{});
  assert.equal(calls.at(-1).run,"run1");
});

test("independent OpenClaw instances expose structured batch results and errors to Code Mode", async t => {
  const directory = mkdtempSync(join(tmpdir(), "strathive-"));
  t.after(() => rmSync(directory, {recursive:true}));
  writeFileSync(join(directory, "bridge.token"), "test");
  const config = {directory,port:8644,owner:"owner",chat:"oc_group"};
  const ctx = {sessionKey:"agent:instruction:feishu:group:oc_group",agentId:"instruction",
    runId:"r",requesterSenderId:"feishu:owner"};
  const tools = {};
  let hook;
  plugin.register({pluginConfig:config,on(name,fn){if (name==="before_dispatch") hook=fn},registerTool(){}});
  plugin.register({pluginConfig:config,on(){},registerTool(factory,{name}){tools[name]=factory}});
  const manifest = JSON.parse(readFileSync(new URL("../src/strathive/coordination/plugin/openclaw.plugin.json",import.meta.url)));
  assert.deepEqual(Object.keys(tools).sort(), manifest.contracts.tools.sort());
  const replies = [{result:{dispatch:true}},{result:{recorded:1,results:[
    {status:"recorded",trade_id:1},{status:"needs_input",missing:["price"]}]}},
    {error:"request_conflict",message:"核对当前消息"}];
  const calls = [];
  t.mock.method(globalThis, "fetch", async (_,opts) => {
    calls.push(JSON.parse(opts.body));
    return {json:async()=>replies.shift()};
  });
  await hook({senderId:"owner",messageId:"om_1"},ctx);
  const fields = {trades:[{instruction_id:1,price:"3.42",quantity:100},{instruction_id:2,quantity:200}]};
  const out = await tools.trade_record(ctx).execute("id",fields);
  assert.deepEqual(calls[1].fields,fields);
  assert.equal(calls[1].run,ctx.runId);
  assert.equal(out.details.recorded,1);
  assert.deepEqual(out.details.results[1].missing,["price"]);
  const error = await tools.desk_context(ctx).execute("id",{});
  assert.deepEqual(error.details,{error:"request_conflict",message:"核对当前消息"});
  assert.deepEqual(JSON.parse(error.content[0].text),error.details);
});
