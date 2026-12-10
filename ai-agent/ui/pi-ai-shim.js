// 浏览器端 pi-ai 轻量替身：只保留数据/工具层，stub 掉全部 provider SDK 执行路径。
// 浏览器 Agent 一律走 streamProxy（服务端代理），streamSimple/complete 永不被调用。
export { EventStream, AssistantMessageEventStream } from "@mariozechner/pi-ai/dist/utils/event-stream.js";
export { parseStreamingJson } from "@mariozechner/pi-ai/dist/utils/json-parse.js";
export { validateToolArguments } from "@mariozechner/pi-ai/dist/utils/validation.js";
export { StringEnum } from "@mariozechner/pi-ai/dist/utils/typebox-helpers.js";
export { getModel, getModels, getProviders, modelsAreEqual } from "@mariozechner/pi-ai/dist/models.js";
export const streamSimple = () => { throw new Error("streamSimple 不可用：浏览器端必须使用 streamFn=streamProxy"); };
export const complete = streamSimple;
