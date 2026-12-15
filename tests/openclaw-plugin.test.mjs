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
    return {json: async () => ({result:"已记录"})};
  });
  const event = {senderId:"ou_a", messageId:"om_in", replyToId:"om_2", content:"untrusted"};
  const desk = {sessionKey:"agent:instruction:feishu:group:oc_d"};
  assert.equal(await hook(event, manager), undefined);
  assert.deepEqual(await hook({...event, senderId:"other"},desk), {handled:true});
  assert.deepEqual(await hook(event,desk), {handled:true, text:"已记录"});
  assert.deepEqual(calls, [{op:"reply",session:desk.sessionKey,sender:"ou_a",message:"om_in",parent:"om_2"}]);
});
