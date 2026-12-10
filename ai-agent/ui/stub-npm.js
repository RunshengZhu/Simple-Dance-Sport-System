// 附件解析类 npm 包的浏览器 stub（enableAttachments=false 时永不被调用）。
// 注意 esbuild 的 `import * as ns` 命名空间属性固定——代码访问到的具名导出必须逐个补全。
const anyStub = new Proxy(function () {}, {
  get: () => anyStub, apply: () => anyStub, set: () => true, construct: () => anyStub,
});
export default anyStub;
// pdfjs-dist
export const GlobalWorkerOptions = { set workerSrc(v) { /* ignore */ }, get workerSrc() { return ""; } };
export const getDocument = () => { throw new Error("PDF 解析未启用"); };
// docx-preview
export const parseAsync = () => { throw new Error("docx 解析未启用"); };
// xlsx
export const read = () => { throw new Error("xlsx 解析未启用"); };
export const utils = anyStub;
export const write = anyStub;
export const readFileSync = anyStub;
export const writeFile = anyStub;
// @lmstudio/sdk / ollama / jszip 具名补齐
export const LMStudioClient = anyStub;
export const renderAsync = () => { throw new Error("预览未启用"); };
export const Ollama = anyStub;
