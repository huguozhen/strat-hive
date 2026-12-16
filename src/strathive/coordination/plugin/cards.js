// OpenClaw's Feishu parser discards action.form_value. Wrap the existing
// SDK registration before channel startup. Never open a second connection.
import {createRequire} from "node:module";
import {homedir} from "node:os";
import {join} from "node:path";
import {globSync} from "node:fs";

const slot = Symbol.for("strathive.feishu.cards");
const trigger = "card.action.trigger";

export function attachCards(Dispatcher, config) {
  const proto = Dispatcher.prototype;
  if (proto[slot]) {
    proto[slot].config = config;
    return;
  }
  const original = proto.register;
  const binding = {config};
  proto[slot] = binding;
  proto.register = function(handlers) {
    const prior = handlers[trigger];
    if (typeof prior !== "function") return original.call(this, handlers);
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
    const registered = original.call(this,{...handlers,[trigger]:wrapped});
    if (!binding.timer) {
      const ping = () => binding.config.post({op:"cards_ready",session:binding.config.session},2000).catch(()=>{});
      ping();
      binding.timer = setInterval(ping,20000);
      binding.timer.unref();
    }
    return registered;
  };
}

export function installCards(config, logger) {
  const root = process.env.OPENCLAW_STATE_DIR ?? join(homedir(),".openclaw");
  try {
    const paths = globSync(["npm/projects/openclaw-feishu-*/node_modules/@openclaw/feishu/package.json",
      "extensions/feishu/package.json"], {cwd:root});
    for (const file of paths) {
      const sdk = createRequire(join(root,file))("@larksuiteoapi/node-sdk");
      attachCards(sdk.EventDispatcher,config);
    }
    if (paths.length) return;
  } catch { /* Unknown SDK versions must not break the text channel. */ }
  logger?.warn("StratHive: Feishu card adapter unavailable, using text.");
}
