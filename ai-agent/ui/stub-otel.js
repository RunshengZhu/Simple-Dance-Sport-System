// otel stub: pi-ai 的 mistral SDK 可观测性可选依赖，浏览器端不需要
const noopSpan = { end: () => {}, setAttribute: () => {}, recordException: () => {}, setStatus: () => {} };
const noopTracer = { startActiveSpan: (n, cb) => cb(noopSpan), startSpan: () => noopSpan };
export const trace = { getTracer: () => noopTracer };
export const context = { active: {} };
export const propagation = { inject: () => {}, extract: (c) => c, keys: () => [] };
export const SpanStatusCode = { OK: 0, ERROR: 1, UNSET: 2 };
export const diag = { setLogger: () => {}, debug: () => {} };
export default {};
