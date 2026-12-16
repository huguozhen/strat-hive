import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync, mkdirSync, rmSync, writeFileSync} from "node:fs";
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
    registerTool, on(name, fn){assert.equal(name, "before_dispatch"); hook = fn}});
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
  assert.equal(tools.strathive_desk(owner),null);
  assert.equal(tools.strathive_desk({...desk,backgroundRun:{}}),null);
  assert.equal(tools.strathive_call(desk),null);
  await tools.strathive_desk(desk).execute("x",{action:"停止",turn:"abc",fields:'{"reason":"等待"}',op:"reply",message:"fake"});
  assert.deepEqual(calls[1],{op:"desk",session:desk.sessionKey,agent:"instruction",action:"停止",
    turn:"abc",fields:{reason:"等待"}});
  assert.deepEqual(await hook({...event,messageId:"om_confirm"},desk), {handled:true,text:"已记录"});
});

import {attachCards, installCards} from "../src/strathive/coordination/plugin/cards.js";

test("card adapter preserves submitted fields, checks actor and chat, and delegates unrelated events", async () => {
  class Dispatcher {
    register(handlers) { this.handler = handlers["card.action.trigger"]; return this; }
  }
  const sent = [];
  attachCards(Dispatcher, {owner:"owner", chat:"desk", session:"session",
    post:async body=>{sent.push(body);return {result:{accepted:true}}}});
  const dispatcher = new Dispatcher().register({"card.action.trigger":async () => "original"});
  const fields = {strategy_id:"1",security:"158041",side:"buy",price:"0.678",quantity:"3000",reason:"低开加仓"};
  const event = {operator:{open_id:"owner"},context:{open_chat_id:"desk",open_message_id:"om_test"},
    action:{value:{strathive:"submit",version:"v1"},form_value:fields}};
  assert.equal(await dispatcher.handler({action:{value:{other:1}}}),"original");
  assert.equal((await dispatcher.handler({...event,operator:{open_id:"other"}})).toast.type,"error");
  assert.equal((await dispatcher.handler({...event,context:{open_chat_id:"other"}})).toast.type,"error");
  assert.equal((await dispatcher.handler(event)).toast.type,"info");
  assert.deepEqual(sent,[{op:"cards_ready",session:"session"},
    {op:"card",session:"session",sender:"owner",message:"om_test",action:"submit",version:"v1",fields}]);
});

test("already registered dispatcher receives form on first SDK invocation", async () => {
  class Dispatcher {
    handles = new Map([["card.action.trigger",async () => "original"]]);
    register() {}
    invokeWithHandle(event) { return this.handles.get("card.action.trigger")(event); }
  }
  const d = new Dispatcher();
  const sent = [];
  attachCards(Dispatcher,{owner:"owner",chat:"desk",session:"session",
    post:async body=>{sent.push(body);return {result:{accepted:true,ready:true}}}});
  const event = {operator:{open_id:"owner"},context:{open_chat_id:"desk",open_message_id:"om_test"},
    action:{value:{strathive:"submit",version:"v1"},form_value:{quantity:"3000"}}};
  await d.invokeWithHandle(event);
  await d.invokeWithHandle(event);
  assert.deepEqual(sent.map(x=>x.op),["cards_ready","card","card"]);
  assert.deepEqual(sent[1].fields,event.action.form_value);
  assert.equal(await d.invokeWithHandle({}),"original");
});

test("gateway installation layout finds nested SDK without an extensions symlink", async t => {
  const home = mkdtempSync(join(tmpdir(),"strathive-"));
  const {HOME,OPENCLAW_STATE_DIR} = process.env;
  t.after(()=>{
    if (HOME === undefined) delete process.env.HOME; else process.env.HOME = HOME;
    if (OPENCLAW_STATE_DIR === undefined) delete process.env.OPENCLAW_STATE_DIR;
    else process.env.OPENCLAW_STATE_DIR = OPENCLAW_STATE_DIR;
    rmSync(home,{recursive:true});
  });
  process.env.HOME = home;
  process.env.OPENCLAW_STATE_DIR = home;
  const feishu = join(home,".local/opt/openclaw/node_modules/@openclaw/feishu");
  const sdk = join(feishu,"node_modules/@larksuiteoapi/node-sdk/lib");
  mkdirSync(sdk,{recursive:true});
  writeFileSync(join(feishu,"package.json"),"{}");
  writeFileSync(join(sdk,"../package.json"),'{"main":"lib/index.js"}');
  writeFileSync(join(sdk,"index.js"),"exports.EventDispatcher = class {register() {}};");
  const sent = [];
  installCards({session:"desk",post:async x=>{sent.push(x);return {result:{ready:true}}}},console);
  assert.deepEqual(sent,[]);
  const {EventDispatcher} = (await import(join(sdk,"index.js"))).default;
  new EventDispatcher().register({"card.action.trigger":async()=>{}});
  assert.deepEqual(sent,[{op:"cards_ready",session:"desk"}]);
});
