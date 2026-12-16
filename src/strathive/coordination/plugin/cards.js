// OpenClaw's Feishu parser discards action.form_value. Wrap the existing
// SDK handler before or after channel startup. Never open a second connection.
import {createRequire} from "node:module";
import {homedir} from "node:os";
import {join,resolve} from "node:path";
import {globSync,existsSync} from "node:fs";

const slot = Symbol.for("strathive.feishu.cards");
const trigger = "card.action.trigger";

export function attachCards(Dispatcher, config) {
  const proto = Dispatcher.prototype;
  if (proto[slot]) {
    proto[slot].config = config;
    return;
  }
  const register = proto.register;
  const invoke = proto.invokeWithHandle;
  const binding = {config, wrapped:new WeakSet()};
  proto[slot] = binding;

  function ready() {
    if (binding.timer) return;
    const ping = async () => {
      const {post,session,logger} = binding.config;
      try {
        const response = await post({op:"cards_ready",session},2000);
        if (!response.result?.ready) throw new Error("bridge rejected heartbeat");
        binding.failed = false;
      } catch {
        if (!binding.failed) logger?.warn("StratHive: cards_ready failed, check Bridge service, token and desk session.");
        binding.failed = true;
      }
    };
    void ping();
    binding.timer = setInterval(ping,20000);
    binding.timer.unref();
  }

  function wrap(prior) {
    const wrapped = async function(event) {
      const {chat, owner, post, session} = binding.config;
      const {value, form_value:fields = {}} = event.action ?? {};
      if (!value?.strathive || !value.version) return prior.call(this,event);
      const context = event.context ?? {};
      if ((context.open_chat_id ?? context.chat_id) !== chat || event.operator?.open_id !== owner) {
        return {toast:{type:"error",content:"请由本人在指令中台操作。"}};
      }
      try {
        const result = await post({op:"card",session,sender:owner,
          message:context.open_message_id ?? event.open_message_id,
          action:value.strathive,version:value.version,fields}, 2200);
        if (!result.result?.accepted) return {toast:{type:"error",content:result.message ?? "请核对最新卡片。"}};
        return {toast:{type:"info",content:"处理中，请查看卡片更新。"}};
      } catch {
        return {toast:{type:"error",content:"未取得回执，请先核对记录。"}};
      }
    };
    binding.wrapped.add(wrapped);
    return wrapped;
  }

  proto.register = function(handlers, ...rest) {
    const prior = handlers[trigger];
    if (typeof prior !== "function") return register.call(this,handlers,...rest);
    const registered = register.call(this,{...handlers,[trigger]:wrap(prior)},...rest);
    ready();
    return registered;
  };

  // Feishu may have registered before the plugin loaded. Install on the
  // existing Map before dispatch, leaving validation and parsing to the SDK.
  if (typeof invoke === "function") {
    proto.invokeWithHandle = function(...args) {
      const prior = this.handles?.get?.(trigger);
      if (typeof prior === "function" && !binding.wrapped.has(prior)) {
        this.handles.set(trigger,wrap(prior));
        ready();
      }
      return invoke.apply(this,args);
    };
  }
}

export function installCards(config, logger) {
  const root = process.env.OPENCLAW_STATE_DIR ?? join(homedir(),".openclaw");
  const require = createRequire(import.meta.url);
  const candidates = new Set();
  // Prefer the exact CJS module already used by the running gateway.
  for (const file of Object.keys(require.cache)) {
    if (file.endsWith("/@larksuiteoapi/node-sdk/lib/index.js")) candidates.add(file);
  }
  const packages = [
    join(root,"extensions/feishu/package.json"),
    join(homedir(),".local/opt/openclaw/node_modules/@openclaw/feishu/package.json")
  ];
  if (process.argv[1]) {
    const entry = resolve(process.argv[1]);
    const dirs = createRequire(entry).resolve.paths("@openclaw/feishu") ?? [];
    const installed = dirs.map(dir=>join(dir,"@openclaw/feishu/package.json")).find(existsSync);
    if (installed) packages.push(installed);
  }
  const pattern = "npm/projects/openclaw-feishu-*/node_modules/@openclaw/feishu/package.json";
  try {
    for (const file of globSync(pattern,{cwd:root})) packages.push(join(root,file));
  } catch {
    logger?.warn("StratHive: cannot scan OpenClaw npm projects.");
  }
  for (const file of packages) {
    if (!existsSync(file)) continue;
    try {
      candidates.add(createRequire(file).resolve("@larksuiteoapi/node-sdk"));
    } catch {
      logger?.warn("StratHive: cannot resolve Feishu SDK from " + file);
    }
  }
  let installed = false;
  for (const file of candidates) {
    try {
      const {EventDispatcher} = require(file);
      if (typeof EventDispatcher?.prototype.register !== "function") throw new Error();
      attachCards(EventDispatcher,{...config,logger});
      installed = true;
    } catch {
      logger?.warn("StratHive: unsupported Feishu SDK at " + file);
    }
  }
  if (!installed) logger?.warn("StratHive: Feishu card adapter unavailable, using text.");
}
