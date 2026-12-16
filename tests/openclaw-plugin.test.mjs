import {test} from "node:test";
import assert from "node:assert/strict";
import {mkdtempSync, rmSync, writeFileSync} from "node:fs";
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

import {attachCards} from "../src/strathive/coordination/plugin/cards.js";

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
